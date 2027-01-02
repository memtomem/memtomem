"""Watching a call queue on the writer lock while another task owns it.

The writer-wait tests start a call, wait until it is queued on the store's
writer lock behind an owner, release the owner, and check the call's outcome.
:func:`until_queued` is that wait. It returns what it saw on its last look, so
a failure names which of these happened:

- the call finished before a writer wait was observed;
- the ceiling ran out with the call still running, which says nothing about
  the call: a slow runner looks the same (#3451).

The owner is any object with ``task`` (``None`` until it is started) and
``entered`` (an ``asyncio.Event`` set once it holds the writer).
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from memtomem.errors import TransactionOwnedError
from memtomem.models import IndexingStats

# How long a watched call may take to reach the writer, to be collected after
# the owner is released, or an owner to take the writer. This only stops a hung
# test: running out of it is reported as "could not tell", never as a refusal.
CEILING_S = 60.0

_POLL_S = 0.005


def _now() -> float:
    """The clock the ceiling is measured on. The harness's own test drives it."""
    return asyncio.get_running_loop().time()


def queued_on_writer(storage) -> bool:
    """Whether a task is queued on the writer lock (test-only peek at asyncio)."""
    return any(not w.cancelled() for w in (storage._writer_lock._waiters or ()))


@dataclass(frozen=True, repr=False)
class Queued:
    """One look at the overlap. True when the call was queued behind the owner.

    Its text is the diagnosis, so a bare ``assert queued`` reports it.
    """

    started: bool
    entered: bool
    waiting: bool
    done: bool
    waited_s: float
    ceiling_s: float

    def __bool__(self) -> bool:
        return self.entered and self.waiting and not self.done

    def __repr__(self) -> str:
        seen = (
            f"owner started={self.started}, entered={self.entered}, waiter visible={self.waiting}"
        )
        if self:
            return f"queued on the writer after {self.waited_s:.2f}s ({seen})"
        if self.done:
            return (
                f"the call finished before a writer wait was observed, "
                f"after {self.waited_s:.2f}s ({seen})"
            )
        return (
            f"could not tell: gave up after {self.waited_s:.2f}s (ceiling {self.ceiling_s:g}s) "
            f"with the call still running and no wait behind the owner observed ({seen})"
        )


async def until_queued(storage, owner, task, *, ceiling_s: float = CEILING_S) -> Queued:
    """Look until ``task`` is queued behind ``owner``, is done, or the ceiling runs out."""
    began = _now()
    while True:
        seen = Queued(
            started=owner.task is not None,
            entered=owner.entered.is_set(),
            waiting=queued_on_writer(storage),
            done=task.done(),
            waited_s=_now() - began,
            ceiling_s=ceiling_s,
        )
        if seen or seen.done or seen.waited_s > ceiling_s:
            return seen
        await asyncio.sleep(_POLL_S)


class TaskWriter:
    """Another task of this process that owns the writer from ``start`` to ``finish``."""

    def __init__(self, storage) -> None:
        self._transaction = storage.transaction
        self.entered, self._release = asyncio.Event(), asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        async with self._transaction():
            self.entered.set()
            await self._release.wait()

    async def start(self) -> None:
        self.task = asyncio.create_task(self._run())
        await asyncio.wait_for(self.entered.wait(), CEILING_S)

    async def finish(self) -> None:
        self._release.set()
        if self.task is not None:
            await self.task


class ConnectionWriter:
    """A second SQLite connection that holds the write lock, as another process does.

    It blocks writes only: a read on the store's own writer still succeeds.
    """

    def __init__(self, storage) -> None:
        self._storage = storage
        self._db: sqlite3.Connection | None = None

    async def start(self) -> None:
        # The store's own busy timeout is 10 s.
        self._storage._get_db().execute("PRAGMA busy_timeout=50")
        self._db = sqlite3.connect(self._storage.db_path, isolation_level=None)
        self._db.execute("BEGIN IMMEDIATE")

    async def finish(self) -> None:
        if self._db is not None:
            self._db.execute("ROLLBACK")
            self._db.close()
            self._db = None


WRITERS = {"task": TaskWriter, "connection": ConnectionWriter}


class HeldDuringRewrite:
    """Holds the writer at one point of a by-id edit or delete.

    ``scope``: from the check before the rewrite. ``index``: during the index pass
    after it, and free again for the rollback's pass. ``index_and_rollback``:
    during both. ``reached`` says the point was met, so an answer from an
    earlier busy check cannot pass for the one under test.
    """

    def __init__(self, engine, storage, when: str, writer: str) -> None:
        self._writer = WRITERS[writer](storage)
        self._refusal, self._index = engine.rewrite_refusal, engine.index_file
        self._when = when
        self.passes = 0
        self.reached = False
        engine.rewrite_refusal, engine.index_file = self._check, self._pass

    async def _hold(self) -> None:
        self.reached = True
        await self._writer.start()

    async def _check(self, *args, **kwargs):
        if self._when == "scope":
            await self._hold()
        return await self._refusal(*args, **kwargs)

    async def _pass(self, *args, **kwargs):
        self.passes += 1
        if self.passes == 1 and self._when != "scope":
            await self._hold()
        elif self.passes == 2 and self._when == "index":
            await self._writer.finish()
        return await self._index(*args, **kwargs)

    async def finish(self) -> None:
        await self._writer.finish()


SOMEBODY_ELSES = "# Other\n\nsomebody else's text\n"


def change_after_restore(engine, note: Path, how: str) -> list[IndexingStats]:
    """Busy in the index pass; another program changes ``note`` before the rollback's pass.

    The restore has succeeded by then, and the pass indexes what it finds. ``how``
    is ``replaced`` (another file at the path) or ``edited`` (the same file).
    Returns a list that gets the rollback pass's stats.
    """
    index, forward, rollback = engine.index_file, True, []

    async def index_file(*args, **kwargs):
        nonlocal forward
        if forward:
            forward = False
            raise TransactionOwnedError("busy")
        if how == "replaced":
            other = note.with_name("other.tmp")
            other.write_text(SOMEBODY_ELSES, encoding="utf-8")
            os.replace(other, note)
        else:
            note.write_text(SOMEBODY_ELSES, encoding="utf-8")
        rollback.append(await index(*args, **kwargs))
        return rollback[-1]

    engine.index_file = index_file
    return rollback
