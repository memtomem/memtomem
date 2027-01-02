"""Concurrency hardening tests for SqliteBackend's reader pool.

Covers:
1. ``transaction(wait=...)`` (#2860): competing tasks that opt in queue in
   FIFO order. A waiter that times out or is cancelled, before or after it was
   granted the slot, does not stall the ones behind it. Newcomers never
   overtake the queue, including in the moment after the owner exits and
   before the next waiter resumes. ``close()`` refuses queued waiters. The
   default ``transaction()`` never queues. Every production call site is
   classified as opted in or not.
2. Same-task nested ``transaction()`` fails immediately with ``StorageError``
   (never self-deadlocks in the writer queue).
3. Unowned ``db.in_transaction`` on the writer connection fails immediately
   with ``StorageError``.
4. Concurrent ``bm25_search`` and ``dense_search`` calls lease distinct pool
   connections, queue when concurrency exceeds pool size, and run in worker
   threads without sharing a single ``sqlite3.Connection`` concurrently.
5. A sync reader never receives a leased pool connection.
6. Cancelling a caller whose read runs in a worker thread keeps the lease until
   the worker returns, so neither another lease nor ``close()`` gets the
   connection while the worker still uses it -- including when every Task is
   cancelled at once, as ``asyncio.run`` does on shutdown.
7. ``close()`` waits for in-flight leased readers to drain before closing pool
   connections, still closes them when it is cancelled mid-drain, and rejects
   new read/write requests during shutdown with
   ``StorageError("Database is closing")``.
8. The task that owns ``transaction()`` never waits for a pooled reader
   (#2863): on an exhausted pool it reads on a private connection, opened and
   closed around that read without suspending, which sees committed rows only,
   is evicted from both per-connection caches, and wakes no queued reader.
   Every other task still queues, and a free pooled reader is still taken first.
   The private reader opens the store ``initialize()`` opened, even after a
   chdir, and its SQL runs in a worker thread that a cancel waits for.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

import memtomem
from memtomem.config import StorageConfig
from memtomem.errors import ConfigError, StorageError, TransactionOwnedError
from memtomem.models import Chunk, ChunkMetadata, ChunkType
from memtomem.storage.base import WRITER_WAIT_S
from memtomem.storage.sqlite_backend import SqliteBackend


def _make_chunk(
    content: str,
    *,
    source: Path,
    line: int = 1,
    embedding: list[float] | None = None,
) -> Chunk:
    return Chunk(
        id=uuid4(),
        content=content,
        embedding=embedding or [0.1, 0.2, 0.3, 0.4],
        metadata=ChunkMetadata(
            source_file=source,
            heading_hierarchy=("Test",),
            chunk_type=ChunkType.RAW_TEXT,
            start_line=line,
            end_line=line + 2,
            namespace="default",
        ),
    )


# Longer than a worker that a failing test leaves parked can take to return: those wait
# at most ``release.wait(10)``. (The private-reader test's ``release.wait(30)`` is
# released and joined in its own ``finally``, before teardown.) Such a lease still ends
# inside the budget, so it is neither reported as a leak nor has its connection closed
# under the worker.
READER_SETTLE_S = 30.0


async def _close_reporting_reader_leaks(
    backend: SqliteBackend, *, settle_timeout: float = READER_SETTLE_S
) -> str | None:
    """Close ``backend`` even when a test leaked reader bookkeeping, and describe the leak.

    ``close()`` waits for ``_readers_drained`` and holds a cancel until it is set, so a
    leaked count would hang teardown instead of reporting the test's own failure. Give
    in-flight readers ``settle_timeout`` to finish, record what is still out of balance,
    reset it so that ``close()`` finishes, and close. A cancel during the settle
    propagates without a reset or a close: a worker may still own its connection then.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + settle_timeout
    # Re-checked after each wake: a task left running by the test can take a new lease,
    # and clear the event again, before this one resumes.
    while not backend._readers_drained.is_set():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(backend._readers_drained.wait(), remaining)
    leaks = []
    if backend._active_readers != 0:
        leaks.append(f"_active_readers={backend._active_readers}")
    if backend._in_use_readers:
        leaks.append(f"_in_use_readers={sorted(backend._in_use_readers)}")
    if backend._private_readers:
        leaks.append(f"_private_readers={sorted(backend._private_readers)}")
    if not backend._readers_drained.is_set():
        leaks.append("_readers_drained unset")
    if leaks:
        backend._active_readers = 0
        backend._in_use_readers.clear()
        backend._private_readers.clear()
        backend._readers_drained.set()
    await backend.close()
    return ", ".join(leaks) or None


@pytest.fixture
async def storage(tmp_path: Path):
    cfg = StorageConfig(sqlite_path=str(tmp_path / "phase2_concurrency.db"))
    backend = SqliteBackend(cfg, dimension=4)
    await backend.initialize()
    try:
        yield backend
    finally:
        leak = await _close_reporting_reader_leaks(backend)
        if leak is not None:
            pytest.fail(f"reader-count imbalance after the test: {leak}")


async def _until(predicate, timeout: float = 2.0) -> None:
    """Yield to the loop until ``predicate()`` holds; queue order is never left to a sleep."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0)


def _live_waiters(storage: SqliteBackend) -> list[asyncio.Future]:
    """The writer lock's queued futures that are not cancelled (test-only peek at asyncio)."""
    return [w for w in (storage._writer_lock._waiters or ()) if not w.cancelled()]


async def _queue_writer(storage: SqliteBackend, name: str, order: list[str], tmp_path: Path):
    """Queue behind the current owner, record entry, and commit one chunk."""
    async with storage.transaction(wait=5.0):
        order.append(name)
        chunk = _make_chunk(f"{name} queued write", source=tmp_path / f"{name}.md")
        await storage.upsert_chunks([chunk])


async def _enter(storage: SqliteBackend, wait: float) -> None:
    async with storage.transaction(wait=wait):
        pass


def _assert_writer_idle(storage: SqliteBackend) -> None:
    assert storage._transaction_owner is None
    assert not storage._writer_lock.locked()
    assert not _live_waiters(storage)


class _Holder:
    """A task that owns the writer until ``release`` is set, then runs ``after``.

    ``before_exit`` runs synchronously as the last step inside the transaction,
    so nothing else gets the loop between it and the exit.
    """

    def __init__(self, storage: SqliteBackend, after=None, before_exit=None) -> None:
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self._storage, self._after, self._before_exit = storage, after, before_exit
        self.task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        async with self._storage.transaction():
            self.entered.set()
            await self.release.wait()
            if self._before_exit is not None:
                self._before_exit()
        # No await since the exit: the lock has been handed to the head waiter,
        # which has not resumed yet.
        if self._after is not None:
            await self._after()

    async def start(self) -> _Holder:
        self.task = asyncio.create_task(self._run())
        entered = asyncio.ensure_future(self.entered.wait())
        await asyncio.wait({entered, self.task}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
        if not self.entered.is_set():
            entered.cancel()
            if self.task.done():
                self.task.result()  # the holder's own failure
            raise AssertionError("holder never entered its transaction")
        return self


async def _queue(storage: SqliteBackend, coro, count: int) -> asyncio.Task:
    """Start ``coro`` and wait until the writer lock has ``count`` live waiters."""
    task = asyncio.create_task(coro)
    await _until(lambda: len(_live_waiters(storage)) == count)
    return task


async def test_queued_writers_enter_in_fifo_order(storage: SqliteBackend, tmp_path: Path):
    order: list[str] = []
    holder = await _Holder(storage).start()
    waiters = [
        await _queue(storage, _queue_writer(storage, name, order, tmp_path), i)
        for i, name in enumerate(["w1", "w2", "w3"], start=1)
    ]
    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, *waiters), 5)
    assert order == ["w1", "w2", "w3"]
    _assert_writer_idle(storage)
    assert (await storage.get_stats())["total_chunks"] == 3


async def test_timed_out_waiter_does_not_stall_the_one_behind_it(
    storage: SqliteBackend, tmp_path: Path
):
    order: list[str] = []
    holder = await _Holder(storage).start()
    impatient = await _queue(storage, _enter(storage, 0.05), 1)
    follower = await _queue(storage, _queue_writer(storage, "follower", order, tmp_path), 2)

    with pytest.raises(TransactionOwnedError, match="timed out waiting for writer lock"):
        await impatient
    assert len(_live_waiters(storage)) == 1

    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, follower), 5)
    assert order == ["follower"]
    _assert_writer_idle(storage)
    assert (await storage.get_stats())["total_chunks"] == 1


async def test_cancelled_queued_waiter_leaves_the_queue(storage: SqliteBackend, tmp_path: Path):
    order: list[str] = []
    holder = await _Holder(storage).start()
    first = await _queue(storage, _queue_writer(storage, "first", order, tmp_path), 1)
    second = await _queue(storage, _queue_writer(storage, "second", order, tmp_path), 2)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert len(_live_waiters(storage)) == 1

    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, second), 5)
    assert order == ["second"]
    _assert_writer_idle(storage)


async def test_waiter_cancelled_after_its_grant_hands_the_lock_on(
    storage: SqliteBackend, tmp_path: Path
):
    """The owner's exit grants ``first``; ``first`` is cancelled before it resumes."""
    order: list[str] = []
    tasks: dict[str, asyncio.Task] = {}
    granted_before_cancel: list[bool] = []

    async def after() -> None:
        granted_before_cancel.append(_live_waiters(storage)[0].done())
        tasks["first"].cancel()

    holder = await _Holder(storage, after).start()
    tasks["first"] = await _queue(storage, _queue_writer(storage, "first", order, tmp_path), 1)
    second = await _queue(storage, _queue_writer(storage, "second", order, tmp_path), 2)

    holder.release.set()
    await holder.task
    with pytest.raises(asyncio.CancelledError):
        await tasks["first"]
    await asyncio.wait_for(second, 5)
    assert granted_before_cancel == [True]
    assert order == ["second"]
    _assert_writer_idle(storage)


async def test_default_transaction_is_refused_without_an_await_while_held(
    storage: SqliteBackend,
):
    """While a task owns the writer, ``wait <= 0`` (and NaN) refuse synchronously, as on main."""
    holder = await _Holder(storage).start()
    for wait in (0.0, -1.0, float("nan")):
        enter = storage.transaction(wait=wait).__aenter__()
        # The first step must raise: a suspension here would be a queued wait.
        with pytest.raises(TransactionOwnedError, match="retry after it completes"):
            enter.send(None)
        enter.close()
        assert not _live_waiters(storage)
    holder.release.set()
    await holder.task
    _assert_writer_idle(storage)


async def test_default_newcomer_in_the_handoff_window_is_refused(
    storage: SqliteBackend, tmp_path: Path
):
    """Lock handed to ``queued`` but not yet resumed: a ``wait=0`` entry must not take it."""
    order: list[str] = []
    refusal: list[BaseException] = []

    async def after() -> None:
        assert storage._transaction_owner is None
        assert not storage._writer_lock.locked() and _live_waiters(storage)[0].done()
        try:
            async with storage.transaction():
                order.append("newcomer-default")
        except TransactionOwnedError as exc:
            refusal.append(exc)

    holder = await _Holder(storage, after).start()
    queued = await _queue(storage, _queue_writer(storage, "queued", order, tmp_path), 1)
    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, queued), 5)
    # Order only: the refusal yields once, so ``queued`` may finish meanwhile.
    assert len(refusal) == 1
    assert order == ["queued"]
    _assert_writer_idle(storage)


async def test_waiting_newcomer_in_the_handoff_window_enters_after_the_head(
    storage: SqliteBackend, tmp_path: Path
):
    """A ``wait > 0`` entry arriving while the grant is pending queues behind it."""
    order: list[str] = []

    async def after() -> None:
        assert storage._transaction_owner is None
        assert not storage._writer_lock.locked() and _live_waiters(storage)[0].done()
        async with storage.transaction(wait=5.0):
            order.append("newcomer-waiting")

    holder = await _Holder(storage, after).start()
    queued = await _queue(storage, _queue_writer(storage, "queued", order, tmp_path), 1)
    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, queued), 5)
    assert order == ["queued", "newcomer-waiting"]
    _assert_writer_idle(storage)


@pytest.mark.parametrize("wait", [0.0, 0.5])
async def test_cancelled_sole_waiter_does_not_block_a_newcomer(storage: SqliteBackend, wait: float):
    """The sole waiter is cancelled, the owner exits before its cleanup runs.

    The cancel is issued inside the owner's transaction, as its last step, and
    the newcomer enters right after the exit with no await in between. So the
    cancelled waiter's cleanup has not run, and its future is still queued, when
    the newcomer arrives. With the writer idle, the newcomer must enter at once.
    The hand-rolled queue let that stale future refuse a ``wait=0`` newcomer
    and made a ``wait > 0`` one wait out its whole budget.
    """
    entered: list[float] = []
    stale_queued_at_entry: list[bool] = []
    tasks: dict[str, asyncio.Task] = {}

    def cancel_sole() -> None:
        tasks["sole"].cancel()

    async def after() -> None:
        waiters = list(storage._writer_lock._waiters or ())
        assert waiters and all(w.cancelled() for w in waiters), "the race needs a stale waiter"
        async with storage.transaction(wait=wait):
            # Still queued means the newcomer got in without yielding the loop.
            stale_queued_at_entry.append(
                any(w.cancelled() for w in storage._writer_lock._waiters or ())
            )
            entered.append(wait)

    holder = _Holder(storage, after, before_exit=cancel_sole)
    await holder.start()
    tasks["sole"] = await _queue(storage, _enter(storage, 5.0), 1)
    holder.release.set()
    await asyncio.wait_for(holder.task, 5)
    assert entered == [wait]
    assert stale_queued_at_entry == [True]
    with pytest.raises(asyncio.CancelledError):
        await tasks["sole"]
    _assert_writer_idle(storage)


async def test_unowned_open_transaction_refuses_before_queueing(
    storage: SqliteBackend, tmp_path: Path
):
    """With the owner gone and a grant pending, an unowned transaction is refused by both budgets."""
    order: list[str] = []
    refusals: list[tuple[float, BaseException]] = []

    async def after() -> None:
        assert storage._db is not None
        storage._db.execute("BEGIN IMMEDIATE")
        try:
            for wait in (0.0, 0.5):
                try:
                    async with storage.transaction(wait=wait):
                        order.append(f"entered-{wait}")
                except StorageError as exc:
                    refusals.append((wait, exc))
                assert len(_live_waiters(storage)) == 1
        finally:
            storage._db.rollback()

    holder = await _Holder(storage, after).start()
    queued = await _queue(storage, _queue_writer(storage, "queued", order, tmp_path), 1)
    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, queued), 5)
    assert [w for w, _ in refusals] == [0.0, 0.5]
    for _, exc in refusals:
        assert type(exc) is StorageError
        assert "already has an open transaction" in str(exc)
    assert order == ["queued"]
    _assert_writer_idle(storage)


async def test_a_waiter_refused_after_acquiring_hands_the_lock_on(
    storage: SqliteBackend, tmp_path: Path
):
    """The head acquires but is refused before ``BEGIN``; the next waiter still enters."""
    order: list[str] = []
    tasks: dict[str, asyncio.Task] = {}

    async def after() -> None:
        assert storage._db is not None
        storage._db.execute("BEGIN IMMEDIATE")  # opened between grant and resume
        await _until(lambda: tasks["head"].done())
        storage._db.rollback()

    holder = await _Holder(storage, after).start()
    tasks["head"] = await _queue(storage, _queue_writer(storage, "head", order, tmp_path), 1)
    tasks["next"] = await _queue(storage, _queue_writer(storage, "next", order, tmp_path), 2)
    holder.release.set()
    await asyncio.wait_for(holder.task, 5)
    with pytest.raises(StorageError, match="already has an open transaction"):
        await tasks["head"]
    await asyncio.wait_for(tasks["next"], 5)
    assert order == ["next"]
    _assert_writer_idle(storage)


async def test_delete_by_namespace_is_refused_while_a_grant_is_pending(
    storage: SqliteBackend, tmp_path: Path
):
    """The documented exception: a default caller that main would have let in.

    ``delete_by_namespace``'s own ``_get_db()`` sees no owner, so it reaches
    ``transaction()``, which refuses it rather than letting it ahead of the
    waiter the owner's exit has just granted.
    """
    order: list[str] = []
    refusal: list[BaseException] = []

    async def after() -> None:
        try:
            await storage.delete_by_namespace("default")
        except TransactionOwnedError as exc:
            refusal.append(exc)

    holder = await _Holder(storage, after).start()
    queued = await _queue(storage, _queue_writer(storage, "queued", order, tmp_path), 1)
    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, queued), 5)
    assert len(refusal) == 1
    assert order == ["queued"]
    assert (await storage.get_stats())["total_chunks"] == 1


async def test_a_wait_that_runs_out_on_a_closing_store_reports_closing(storage: SqliteBackend):
    """Unit test of the timeout translation: closing wins over the ownership error.

    ``_closing`` is set directly while an owner holds the lock, so the waiter's
    timeout can take no other path. This is not a claim that ``close()`` can run
    while a task owns the writer.
    """
    holder = await _Holder(storage).start()
    waiter = await _queue(storage, _enter(storage, 0.05), 1)
    storage._closing = True
    try:
        with pytest.raises(StorageError, match="Database is closing") as info:
            await asyncio.wait_for(waiter, 5)
        assert not isinstance(info.value, TransactionOwnedError)
    finally:
        storage._closing = False
    holder.release.set()
    await holder.task
    _assert_writer_idle(storage)


async def test_close_refuses_each_writer_queued_behind_a_released_owner(
    storage: SqliteBackend, tmp_path: Path
):
    """Each queued writer acquires in turn and is refused by the closing store."""
    order: list[str] = []

    async def after() -> None:
        await storage.close()  # before any waiter resumes; nothing to drain

    holder = await _Holder(storage, after).start()
    queued = [
        await _queue(storage, _queue_writer(storage, name, order, tmp_path), i)
        for i, name in enumerate(["first", "second", "third"], start=1)
    ]
    holder.release.set()
    await asyncio.wait_for(holder.task, 5)
    for task in queued:
        with pytest.raises(StorageError, match="Database is closing"):
            await asyncio.wait_for(task, 5)
    assert order == []
    _assert_writer_idle(storage)


# ---- _get_db_when_idle (#3173) ---------------------------------------------


async def _read_when_idle(storage: SqliteBackend, wait: float) -> int:
    db = await storage._get_db_when_idle(wait=wait)
    return db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]


async def test_writer_read_with_no_owner_returns_the_writer_at_once(storage: SqliteBackend):
    assert await storage._get_db_when_idle(wait=5.0) is storage._db
    _assert_writer_idle(storage)


async def test_writer_read_by_the_owner_itself_does_not_wait(storage: SqliteBackend):
    async with storage.transaction():
        # ``asyncio.timeout``, not ``wait_for``: the read must run in this task.
        async with asyncio.timeout(1):
            assert await storage._get_db_when_idle(wait=5.0) is storage._db


async def test_writer_read_waits_for_a_foreign_owner(storage: SqliteBackend, tmp_path: Path):
    holder = await _Holder(storage).start()
    reader = await _queue(storage, _read_when_idle(storage, 5.0), 1)
    assert not reader.done()
    holder.release.set()
    await holder.task
    assert await asyncio.wait_for(reader, 5) == 0
    _assert_writer_idle(storage)


async def test_writer_read_times_out_with_an_ownership_error(storage: SqliteBackend):
    holder = await _Holder(storage).start()
    try:
        with pytest.raises(TransactionOwnedError, match="timed out waiting for writer lock"):
            await storage._get_db_when_idle(wait=0.05)
    finally:
        holder.release.set()
        await holder.task
    _assert_writer_idle(storage)


async def test_writer_read_that_runs_out_on_a_closing_store_reports_closing(
    storage: SqliteBackend,
):
    """As for ``transaction()``: ``_closing`` is set directly while an owner holds."""
    holder = await _Holder(storage).start()
    reader = await _queue(storage, _read_when_idle(storage, 0.05), 1)
    storage._closing = True
    try:
        with pytest.raises(StorageError, match="Database is closing") as info:
            await asyncio.wait_for(reader, 5)
        assert not isinstance(info.value, TransactionOwnedError)
    finally:
        storage._closing = False
    holder.release.set()
    await holder.task
    _assert_writer_idle(storage)


async def test_writer_read_refuses_an_unowned_open_transaction_and_leaves_it(
    storage: SqliteBackend,
):
    assert storage._db is not None
    storage._db.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(StorageError, match="already has an open transaction"):
            await storage._get_db_when_idle(wait=5.0)
        assert storage._db.in_transaction
    finally:
        storage._db.rollback()


async def test_writer_read_refuses_an_unowned_transaction_found_after_the_wait(
    storage: SqliteBackend,
):
    """The owner leaves a raw transaction open on its way out; the waiter must not read it."""
    assert storage._db is not None
    db = storage._db

    async def leave_open() -> None:
        # After the owner's commit, before the reader resumes.
        db.execute("BEGIN IMMEDIATE")

    holder = await _Holder(storage, leave_open).start()
    reader = await _queue(storage, _read_when_idle(storage, 5.0), 1)
    holder.release.set()
    await holder.task
    try:
        with pytest.raises(StorageError, match="already has an open transaction"):
            await asyncio.wait_for(reader, 5)
        assert db.in_transaction
    finally:
        db.rollback()
    _assert_writer_idle(storage)


async def test_writer_read_in_the_handoff_window_does_not_queue(
    storage: SqliteBackend, tmp_path: Path
):
    """The lock is granted to a queued writer that has not resumed: the read goes first.

    It holds nothing, so the queued writer then enters as it would have.
    """
    order: list[str] = []

    async def after() -> None:
        assert storage._transaction_owner is None
        assert not storage._writer_lock.locked() and _live_waiters(storage)[0].done()
        db = await storage._get_db_when_idle(wait=5.0)
        db.execute("SELECT 1").fetchone()
        order.append("reader")

    holder = await _Holder(storage, after).start()
    queued = await _queue(storage, _queue_writer(storage, "queued", order, tmp_path), 1)
    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, queued), 5)
    assert order == ["reader", "queued"]
    _assert_writer_idle(storage)


async def test_writer_read_queues_behind_a_writer_already_waiting(
    storage: SqliteBackend, tmp_path: Path
):
    """While an owner holds, a read that arrives after a queued writer waits for both."""
    order: list[str] = []

    async def read() -> None:
        await _read_when_idle(storage, 5.0)
        order.append("reader")

    holder = await _Holder(storage).start()
    queued = await _queue(storage, _queue_writer(storage, "queued", order, tmp_path), 1)
    reader = await _queue(storage, read(), 2)
    holder.release.set()
    await asyncio.wait_for(asyncio.gather(holder.task, queued, reader), 5)
    assert order == ["queued", "reader"]
    _assert_writer_idle(storage)


async def test_a_cancelled_writer_read_leaves_the_lock_usable(storage: SqliteBackend):
    holder = await _Holder(storage).start()
    reader = await _queue(storage, _read_when_idle(storage, 5.0), 1)
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    holder.release.set()
    await holder.task
    async with storage.transaction(wait=1.0):
        pass
    _assert_writer_idle(storage)


#: Production ``transaction()`` call sites and whether each opts into waiting
#: (#2860). A new site must be added here, deciding which it is.
_TRANSACTION_SITES = {
    # The hold release after a clean pass (#3173), _hold_relinked_key (#3164),
    # _hold_waiting, the retained-source release and the non-regular-file
    # delete (#3173), the exclusion purge (#3171), the empty-file delete
    # (#3173), the per-file chunk write.
    "indexing/engine.py": [True, True, True, True, True, True, True, True],
    # The description cache write after the LLM calls (#3173).
    "indexing/chunk_context.py": [True],
    # The summary delete and write after the LLM call (#3173), and the bulk
    # regenerate's write after its LLM call (#3179).
    "indexing/summarizer.py": [True, True, True],
    # The record of deferred edits (#4047), and the relinked leaf's hold after
    # the link check (#3181).
    "indexing/watcher.py": [True, True],
    "search/decay.py": [True],
    "search/dedup.py": [True],
    # mem_dedup_remove checks the pair and rechecks the keeper (#3419, #3425).
    "server/tools/dedup_decay.py": [True, True],
    "server/tools/hermes_mirror.py": [True, True],
    # Each imported file's tag merge after its index pass (#3186).
    "server/tools/importers.py": [True],
    # _gated_delete_transaction: mem_delete's Gate-B probe and its source or
    # namespace delete in one transaction (#3202).
    # The second site is _mutate_file_and_reindex: the rows a checked duplicate
    # removal left, read on the writer after the index pass (#3426).
    "server/tools/memory_crud.py": [True, True],
    "server/tools/consolidation.py": [True],
    # Tag rename, delete and merge, writer before the tag lock (#3182).
    "services/tag_management.py": [True, True, True],
    # Batch hold/release writes in hold_orphans (#3112).
    "storage/orphan_detect.py": [False],
    "storage/sqlite_backend.py": [False],
    # Each chunk's tag write after the extraction (#3181).
    "tools/auto_tag.py": [True],
    "tools/consolidation_engine.py": [True],
    "tools/entity_backfill.py": [False],
    "tools/export_import.py": [True],
    # auto_archive, auto_expire, auto_promote (#3110).
    "tools/policy_engine.py": [True, True, True],
    # writer_transaction, the web routes' waiting transaction (#3182).
    "web/routes/_writer_wait.py": [True],
    # Writes that follow the append and index of a web write (#3181): the
    # index-only chunk delete, the promote mark, the memory-dir remove sweep and
    # the add's tag merge.
    "web/routes/chunks.py": [True],
    "web/routes/scratch.py": [True],
    "web/routes/system_config.py": [True],
    "web/routes/system_indexing.py": [True],
}


def _transaction_sites(source: str, where: str) -> list[bool]:
    """Whether each ``.transaction(...)`` call in ``source`` waits, in line order.

    A form this cannot classify fails instead of being skipped: ``.transaction``
    used other than as a direct call (an alias, a reference passed on),
    ``getattr(..., "transaction")``, and unpacked or positional arguments.
    """
    tree = ast.parse(source)
    called = {
        id(n.func)
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
    }
    sites: list[tuple[int, bool]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "transaction":
            if id(node) not in called:
                raise AssertionError(f"{where}:{node.lineno}: .transaction not called directly")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) > 1
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "transaction"
        ):
            raise AssertionError(f"{where}:{node.lineno}: transaction reached through getattr")
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "transaction"
        ):
            continue
        if node.args or any(kw.arg is None for kw in node.keywords):
            raise AssertionError(f"{where}:{node.lineno}: transaction() arguments not readable")
        waits = [kw for kw in node.keywords if kw.arg == "wait"]
        if waits and not (
            isinstance(waits[0].value, ast.Name) and waits[0].value.id == "WRITER_WAIT_S"
        ):
            raise AssertionError(
                f"{where}:{node.lineno}: waits on something other than WRITER_WAIT_S"
            )
        sites.append((node.lineno, bool(waits)))
    return [waits for _, waits in sorted(sites)]


def test_every_transaction_call_site_is_classified():
    src = Path(memtomem.__file__).parent
    found: dict[str, list[bool]] = {}
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src).as_posix()
        sites = _transaction_sites(path.read_text(encoding="utf-8"), rel)
        if sites:
            found[rel] = sites
    assert found == _TRANSACTION_SITES
    assert WRITER_WAIT_S == 5.0


@pytest.mark.parametrize(
    "source",
    [
        'storage.transaction(**{"wait": WRITER_WAIT_S})',
        "storage.transaction(WRITER_WAIT_S)",
        'getattr(storage, "transaction")()',
        "tx = storage.transaction\ntx()",
        "run(storage.transaction)",
        "storage.transaction(wait=1.0)",
    ],
)
def test_call_site_scanner_refuses_what_it_cannot_classify(source: str):
    with pytest.raises(AssertionError):
        _transaction_sites(source, "<case>")


def test_call_site_scanner_classifies_direct_calls():
    source = "a.transaction(wait=WRITER_WAIT_S)\nb.transaction()\n"
    assert _transaction_sites(source, "<case>") == [True, False]


async def test_nested_same_task_transaction_refused_immediately(storage: SqliteBackend):
    """Same-task nested transaction() raises StorageError immediately without queuing."""
    async with storage.transaction():
        with pytest.raises(StorageError, match="Nested transactions are not supported"):
            async with storage.transaction():
                pass


async def test_unowned_open_transaction_refused_immediately(storage: SqliteBackend):
    """An open SQLite transaction not owned by transaction() is refused immediately."""
    assert storage._db is not None
    storage._db.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(StorageError, match="already has an open transaction"):
            async with storage.transaction():
                pass
    finally:
        storage._db.rollback()


async def test_concurrent_bm25_and_dense_search_never_share_reader_conn(
    storage: SqliteBackend, tmp_path: Path
):
    """Concurrent searches lease exclusive readers and queue safely when concurrency > pool size."""
    chunks = [
        _make_chunk(
            f"concurrency search target {i}",
            source=tmp_path / f"s{i}.md",
            line=1,
            embedding=[0.1 * (i + 1), 0.2, 0.3, 0.4],
        )
        for i in range(5)
    ]
    await storage.upsert_chunks(chunks)

    active_conn_ids: set[int] = set()
    overlap_detected = False
    orig_run_read = storage._run_read_in_thread

    async def tracked_run_read(conn, fn):
        nonlocal overlap_detected
        cid = id(conn)
        if cid in active_conn_ids:
            overlap_detected = True
        active_conn_ids.add(cid)
        try:
            await asyncio.sleep(0.01)
            return await orig_run_read(conn, fn)
        finally:
            active_conn_ids.discard(cid)

    storage._run_read_in_thread = tracked_run_read  # type: ignore[method-assign]

    # Run 8 concurrent searches (4 BM25 + 4 Dense) against a 2-connection read pool
    tasks = []
    for _ in range(4):
        tasks.append(
            asyncio.create_task(
                storage.bm25_search("concurrency search target", project_context_root=None)
            )
        )
        tasks.append(
            asyncio.create_task(
                storage.dense_search([0.1, 0.2, 0.3, 0.4], top_k=5, project_context_root=None)
            )
        )

    results = await asyncio.gather(*tasks)
    assert not overlap_detected, "Two concurrent searches shared the same reader connection!"
    for res in results:
        assert len(res) >= 1
    assert storage._active_readers == 0
    assert not storage._in_use_readers


async def test_sync_lease_never_shares_a_leased_reader(storage: SqliteBackend):
    """With every pooled reader leased, a sync reader gets a connection of its own.

    The async leases may be held by worker threads mid-query; handing the sync
    caller one of them would run two threads on one ``sqlite3.Connection``.
    """
    pool = list(storage._read_pool)
    assert pool, "fixture must build a read pool"
    async with contextlib.AsyncExitStack() as stack:
        leased = [await stack.enter_async_context(storage._lease_read_db()) for _ in pool]
        assert {id(c) for c in leased} == {id(c) for c in pool}
        with storage._lease_read_db_sync() as db:
            assert all(db is not c for c in pool)
            assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
            private = db
        with pytest.raises(sqlite3.ProgrammingError):
            private.execute("SELECT 1")
        assert id(private) not in storage._schema_checked_at
    assert storage._active_readers == 0
    assert not storage._in_use_readers


async def test_cancelled_reader_keeps_its_lease_until_the_worker_returns(storage: SqliteBackend):
    """A thread cannot be cancelled, so its caller's lease must outlive the cancel."""
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow(conn: sqlite3.Connection) -> int:
        started.set()
        release.wait(10)
        try:
            return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        finally:
            finished.set()

    async def reader() -> int:
        async with storage._lease_read_db() as db:
            return await storage._run_read_in_thread(db, slow)

    task = asyncio.create_task(reader())
    await asyncio.to_thread(started.wait, 10)
    task.cancel()
    await asyncio.sleep(0.05)
    # Cancelled twice over: still waiting on the worker, lease still held.
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    assert storage._active_readers == 1
    assert len(storage._in_use_readers) == 1

    close_task = asyncio.create_task(storage.close())
    await asyncio.sleep(0.05)
    assert not close_task.done(), "close() must wait for the cancelled reader's worker"

    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()
    await close_task
    assert storage._active_readers == 0


async def test_reader_lease_outlives_a_cancel_of_every_task(storage: SqliteBackend):
    """``asyncio.run`` shutdown cancels every Task; the lease must still wait for the thread."""
    started = threading.Event()
    finished = threading.Event()
    worker_error: list[BaseException] = []

    def slow(conn: sqlite3.Connection) -> int:
        started.set()
        time.sleep(0.3)
        try:
            return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        except BaseException as exc:
            worker_error.append(exc)
            raise
        finally:
            finished.set()

    async def reader() -> int:
        async with storage._lease_read_db() as db:
            return await storage._run_read_in_thread(db, slow)

    task = asyncio.create_task(reader())
    await asyncio.to_thread(started.wait, 10)
    me = asyncio.current_task()
    for other in asyncio.all_tasks():
        if other is not me:
            other.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert finished.is_set(), "the reader task ended while its worker was still running"
    # close() also clears the pool's lease records, which would hide a leaked lease.
    assert not storage._in_use_readers, "the cancelled reader did not return its pooled connection"
    await storage.close()
    assert not worker_error


async def test_cancelled_close_still_closes_every_connection(tmp_path: Path):
    """Cancelling close() mid-drain must not leave the store open and refusing leases."""
    backend = SqliteBackend(
        StorageConfig(sqlite_path=str(tmp_path / "close_cancel.db")), dimension=4
    )
    await backend.initialize()
    pool = list(backend._read_pool)
    started = threading.Event()

    def slow(conn: sqlite3.Connection) -> int:
        started.set()
        time.sleep(0.3)
        return conn.execute("SELECT 1").fetchone()[0]

    async def reader() -> int:
        async with backend._lease_read_db() as db:
            return await backend._run_read_in_thread(db, slow)

    read_task = asyncio.create_task(reader())
    await asyncio.to_thread(started.wait, 10)
    close_task = asyncio.create_task(backend.close())
    await asyncio.sleep(0.05)
    read_task.cancel()
    close_task.cancel()
    results = await asyncio.gather(read_task, close_task, return_exceptions=True)

    assert all(isinstance(r, asyncio.CancelledError) for r in results)
    assert backend._db is None
    for conn in pool:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


async def test_close_waits_for_active_readers_and_rejects_new_requests(tmp_path: Path):
    """close() waits for in-flight leased readers to finish and rejects new reads/writes."""
    cfg = StorageConfig(sqlite_path=str(tmp_path / "phase2_close_drain.db"))
    backend = SqliteBackend(cfg, dimension=4)
    await backend.initialize()

    reader_leased = asyncio.Event()
    release_reader = asyncio.Event()
    close_finished = False

    async def slow_reader() -> int:
        async with backend._lease_read_db() as db:
            reader_leased.set()
            await release_reader.wait()
            return db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]

    reader_task = asyncio.create_task(slow_reader())
    await reader_leased.wait()

    async def run_close() -> None:
        nonlocal close_finished
        await backend.close()
        close_finished = True

    close_task = asyncio.create_task(run_close())
    await asyncio.sleep(0.02)
    # close() must still be waiting for slow_reader to release its lease
    assert not close_finished

    # While closing, new read or write requests must fail closed
    with pytest.raises(StorageError, match="Database is closing"):
        async with backend._lease_read_db():
            pass
    with pytest.raises(StorageError, match="Database is closing"):
        backend._get_db()

    release_reader.set()
    count = await reader_task
    assert count == 0
    await close_task
    assert close_finished


# ---- #2863: the transaction owner never waits for a pooled reader -----------


async def _lease_every_pooled_reader(
    storage: SqliteBackend, stack: contextlib.AsyncExitStack, *, keep: int = 0
) -> list[sqlite3.Connection]:
    """Lease all but ``keep`` pooled readers on ``stack``; return the whole pool."""
    pool = list(storage._read_pool)
    assert pool, "fixture must build a read pool"
    for _ in range(len(pool) - keep):
        await stack.enter_async_context(storage._lease_read_db())
    return pool


async def _in_owned_transaction(storage: SqliteBackend, body):
    """Run ``await body()`` in a task that owns ``transaction()``, bounded in that task."""

    async def run():
        async with asyncio.timeout(2):
            async with storage.transaction():
                return await body()

    return await asyncio.create_task(run())


async def test_transaction_owner_reads_without_waiting_for_a_pooled_reader(
    storage: SqliteBackend,
):
    """With every pooled reader leased, the owner reads on a private one at once.

    Waiting would hold the writer while the owner is idle, and every other
    ``transaction()`` would be refused or spend its wait on it.
    """
    loop = asyncio.get_running_loop()
    seen: dict = {}
    async with contextlib.AsyncExitStack() as stack:
        pool = await _lease_every_pooled_reader(storage, stack)

        async def body() -> None:
            ran: list[bool] = []
            loop.call_soon(ran.append, True)
            async with storage._lease_read_db() as db:
                seen["suspended"] = bool(ran)
                seen["conn"] = db
                seen["schema_checked"] = id(db) in storage._schema_checked_at
                seen["active"] = storage._active_readers
                seen["vec_rows"] = storage._cached_vec_row_count(db)
                seen["vec_cached"] = id(db) in storage._vec_count_cache
                seen["rows"] = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            # Nor while the private reader is released.
            seen["suspended_on_release"] = bool(ran)

        await _in_owned_transaction(storage, body)

        private = seen["conn"]
        assert all(private is not c for c in pool)
        assert seen["suspended"] is False
        assert seen["suspended_on_release"] is False
        assert seen["schema_checked"] is True
        assert seen["active"] == len(pool) + 1
        assert seen["vec_cached"] is True
        assert (seen["vec_rows"], seen["rows"]) == (0, 0)
        with pytest.raises(sqlite3.ProgrammingError):
            private.execute("SELECT 1")
        assert id(private) not in storage._schema_checked_at
        assert id(private) not in storage._vec_count_cache
        assert storage._in_use_readers == {id(c) for c in pool}
        assert storage._active_readers == len(pool)
    assert storage._active_readers == 0
    assert not storage._in_use_readers


async def test_entity_sync_inside_a_transaction_does_not_wait_for_a_reader(
    storage: SqliteBackend, tmp_path: Path
):
    """The chain seen inside consolidation, import and indexing transactions.

    ``sync_entities_for_chunks`` reads the backfill marker through a plain
    reader lease while its caller owns the writer.
    """
    from memtomem.storage.mixins.entities import ENTITY_BACKFILL_DONE, ENTITY_BACKFILL_STALE
    from memtomem.tools.entity_sync import sync_entities_for_chunks

    await storage.entity_backfill_set_state(ENTITY_BACKFILL_DONE)
    chunk = _make_chunk("entity sync while the pool is held", source=tmp_path / "entity.md")
    await storage.upsert_chunks([chunk])

    async with contextlib.AsyncExitStack() as stack:
        await _lease_every_pooled_reader(storage, stack)
        await _in_owned_transaction(
            storage, lambda: sync_entities_for_chunks(storage, [chunk], enabled=False)
        )
        # The writer is free again while every pooled reader is still leased.
        _assert_writer_idle(storage)
    # Read only now: the getter is itself a plain lease.
    assert await storage.entity_backfill_get_state() == ENTITY_BACKFILL_STALE


async def test_private_owner_lease_reads_the_committed_snapshot(
    storage: SqliteBackend, tmp_path: Path
):
    """A private reader is a reader: it does not see the owner's uncommitted rows."""
    await storage.upsert_chunks([_make_chunk("committed", source=tmp_path / "a.md")])
    async with contextlib.AsyncExitStack() as stack:
        pool = await _lease_every_pooled_reader(storage, stack)

        async def body() -> tuple[int, int]:
            await storage.upsert_chunks([_make_chunk("uncommitted", source=tmp_path / "b.md")])
            on_writer = storage._get_db().execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            async with storage._lease_read_db() as db:
                assert all(db is not c for c in pool)
                return on_writer, db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]

        assert await _in_owned_transaction(storage, body) == (2, 1)


async def test_owner_private_lease_keeps_a_queued_readers_place(storage: SqliteBackend):
    """Releasing a private reader frees no pooled one, so it wakes no waiter.

    A woken waiter that finds nothing free queues again at the back.
    """
    got: list[sqlite3.Connection] = []

    async def queued() -> None:
        async with storage._lease_read_db() as db:
            got.append(db)

    async with contextlib.AsyncExitStack() as outer:
        pool = await _lease_every_pooled_reader(storage, outer, keep=1)
        async with contextlib.AsyncExitStack() as last:
            released = await last.enter_async_context(storage._lease_read_db())
            queued_task = asyncio.create_task(queued())
            await _until(lambda: len(storage._reader_waiters) == 1)
            waiter = storage._reader_waiters[0]

            async def body() -> None:
                async with storage._lease_read_db() as db:
                    assert all(db is not c for c in pool)

            await _in_owned_transaction(storage, body)
            assert not waiter.done()
            assert list(storage._reader_waiters) == [waiter]
        await asyncio.wait_for(queued_task, 2)
        assert got == [released]


async def test_private_owner_lease_cleans_up_when_the_schema_check_raises(
    storage: SqliteBackend,
):
    """The private reader is closed, forgotten and un-counted when its lease fails."""
    checked: list[sqlite3.Connection] = []
    real_check = storage._check_schema_current

    def refuse(conn: sqlite3.Connection) -> None:
        # Fill both caches first, so their absence afterwards is the cleanup's doing.
        checked.append(conn)
        real_check(conn)
        storage._cached_vec_row_count(conn)
        assert id(conn) in storage._schema_checked_at
        assert id(conn) in storage._vec_count_cache
        raise StorageError("schema check refused (test)")

    async with contextlib.AsyncExitStack() as stack:
        pool = await _lease_every_pooled_reader(storage, stack)

        async def body() -> None:
            # Installed after entry: ``transaction()`` runs the same check on the writer.
            storage._check_schema_current = refuse  # type: ignore[method-assign]
            try:
                async with storage._lease_read_db():
                    raise AssertionError("the lease must not be handed out")
            finally:
                del storage.__dict__["_check_schema_current"]

        with pytest.raises(StorageError, match="schema check refused"):
            await _in_owned_transaction(storage, body)

        assert len(checked) == 1
        private = checked[0]
        assert all(private is not c for c in pool)
        with pytest.raises(sqlite3.ProgrammingError):
            private.execute("SELECT 1")
        assert id(private) not in storage._schema_checked_at
        assert id(private) not in storage._vec_count_cache
        assert storage._active_readers == len(pool)
    _assert_writer_idle(storage)


async def test_owner_with_a_free_reader_still_takes_a_pooled_one(storage: SqliteBackend):
    """The private reader is only the exhausted-pool fallback."""
    pool = list(storage._read_pool)

    async def body() -> sqlite3.Connection:
        async with storage._lease_read_db() as db:
            return db

    conn = await _in_owned_transaction(storage, body)
    assert any(conn is c for c in pool)


async def test_non_owner_still_waits_on_an_exhausted_pool(storage: SqliteBackend):
    """Only the task that owns the transaction skips the queue, not any task while one is open."""
    got: list[sqlite3.Connection] = []

    async def reader() -> None:
        async with storage._lease_read_db() as db:
            got.append(db)

    holder = await _Holder(storage).start()
    try:
        async with contextlib.AsyncExitStack() as outer:
            await _lease_every_pooled_reader(storage, outer, keep=1)
            async with contextlib.AsyncExitStack() as last:
                released = await last.enter_async_context(storage._lease_read_db())
                task = asyncio.create_task(reader())
                await _until(lambda: len(storage._reader_waiters) == 1)
                for _ in range(5):
                    await asyncio.sleep(0)
                assert not task.done()
            await asyncio.wait_for(task, 2)
            assert got == [released]
    finally:
        holder.release.set()
        assert holder.task is not None
        await holder.task


def _main_file(conn: sqlite3.Connection) -> str:
    return next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")


async def _owner_and_sync_private_counts(backend: SqliteBackend) -> tuple[int, int]:
    """Row counts read by the owner's private reader and by a sync private reader."""
    async with contextlib.AsyncExitStack() as stack:
        await _lease_every_pooled_reader(backend, stack)

        async def body() -> int:
            async with backend._lease_read_db() as db:
                return db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]

        owner_rows = await _in_owned_transaction(backend, body)
        with backend._lease_read_db_sync() as db:
            assert all(db is not c for c in backend._read_pool)
            sync_rows = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    return owner_rows, sync_rows


async def test_private_readers_open_the_writers_file_after_a_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A private reader opens the file the writer opened, not ``sqlite_path`` spelled again."""
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    home.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(home)
    backend = SqliteBackend(StorageConfig(sqlite_path="relative.db"), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=tmp_path / "a.md")])
        monkeypatch.chdir(elsewhere)
        assert await _owner_and_sync_private_counts(backend) == (1, 1)
        assert list(elsewhere.iterdir()) == []
    finally:
        monkeypatch.chdir(home)
        await backend.close()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="not verified: whether the Win32 VFS reports a symlink's target in database_list",
)
async def test_private_readers_open_the_writers_file_after_a_symlink_retarget(tmp_path: Path):
    """Retargeting a symlinked directory after initialize does not move the readers."""
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    link = tmp_path / "link"
    link.symlink_to(first, target_is_directory=True)
    backend = SqliteBackend(StorageConfig(sqlite_path=str(link / "store.db")), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=tmp_path / "a.md")])
        link.unlink()
        link.symlink_to(second, target_is_directory=True)
        assert await _owner_and_sync_private_counts(backend) == (1, 1)
        assert list(second.iterdir()) == []
    finally:
        await backend.close()


@pytest.mark.parametrize(
    "spelling", ["file:literal.db", "file:{abs}/x.db", "file:x.db?mode=memory"]
)
async def test_a_file_uri_target_is_refused_before_anything_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
):
    """``file:`` names no store a reader can reopen, so ``initialize()`` refuses it."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    configured = spelling.format(abs=(tmp_path / "abs").as_posix())
    backend = SqliteBackend(StorageConfig(sqlite_path=configured), dimension=4)
    with pytest.raises(ConfigError) as refused:
        await backend.initialize()
    from memtomem.storage.sqlite_backend import FILE_URI_STORE_REFUSAL

    assert refused.value.public_message == FILE_URI_STORE_REFUSAL
    assert "file:" not in FILE_URI_STORE_REFUSAL.replace("`file:`", "")
    assert backend._db is None
    assert backend._reader_target is None
    assert list(tmp_path.rglob("*")) == [work]
    await backend.close()


async def test_rebuild_fts_rebuilds_the_writers_store_after_a_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """``rebuild_fts`` opens the file the writer opened, not ``sqlite_path`` spelled again."""
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    home.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(home)
    backend = SqliteBackend(StorageConfig(sqlite_path="relative.db"), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=tmp_path / "a.md")])
        monkeypatch.chdir(elsewhere)
        assert await backend.rebuild_fts() == 1
        assert list(elsewhere.iterdir()) == []
    finally:
        monkeypatch.chdir(home)
        await backend.close()


async def test_the_watcher_journal_writes_the_writers_store_after_a_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The watcher's journal writer opens the file the writer opened, not the spelling."""
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    home.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(home)
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path="relative.db"), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        monkeypatch.chdir(elsewhere)
        assert backend.queue_source_check_sync(source) is True
        assert list(elsewhere.iterdir()) == []
        assert await backend.is_source_pending(source)
    finally:
        monkeypatch.chdir(home)
        await backend.close()


@pytest.mark.skipif(sys.platform == "win32", reason="an open SQLite file cannot be unlinked")
async def test_the_watcher_journal_does_not_recreate_a_removed_store(tmp_path: Path):
    """A delete callback after the store file was removed must not leave an empty one (#4015)."""
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    db_path = store_dir / "store.db"
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(db_path)), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        for name in ("store.db", "store.db-wal", "store.db-shm"):
            (store_dir / name).unlink(missing_ok=True)
        with pytest.raises(sqlite3.OperationalError):
            backend.queue_source_check_sync(source)
        assert sorted(p.name for p in store_dir.iterdir()) == []
    finally:
        await backend.close()


async def test_the_watcher_journal_does_not_create_a_missing_target(tmp_path: Path):
    """The journal opens the writer's file read-write, never with create permission (#4015)."""
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / "store.db")), dimension=4)
    await backend.initialize()
    missing = tmp_path / "gone" / "missing.db"
    missing.parent.mkdir()
    real_target = backend._reader_target
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        backend._reader_target = str(missing)
        with pytest.raises(sqlite3.OperationalError):
            backend.queue_source_check_sync(source)
        assert sorted(p.name for p in missing.parent.iterdir()) == []
    finally:
        backend._reader_target = real_target
        await backend.close()


async def test_the_watcher_journal_refuses_an_in_memory_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An in-memory store has no file to journal to; the refusal says so (#4015)."""
    monkeypatch.chdir(tmp_path)
    backend = SqliteBackend(StorageConfig(sqlite_path=":memory:"), dimension=4)
    await backend.initialize()
    try:
        with pytest.raises(StorageError, match="no file to journal to"):
            backend.queue_source_check_sync(tmp_path / "a.md")
        assert sorted(p.name for p in tmp_path.iterdir()) == []
    finally:
        await backend.close()


async def test_the_watcher_journal_reopens_a_store_named_with_uri_characters(tmp_path: Path):
    """Characters a URI would read as delimiters or escapes stay part of the filename."""
    name = "store #1 %23?.db" if sys.platform != "win32" else "store #1 %23.db"
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / name)), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        assert backend.queue_source_check_sync(source) is True
        assert await backend.is_source_pending(source)
        assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".db") == [name]
    finally:
        await backend.close()


async def test_the_watcher_journal_accepts_a_path_from_its_getter(tmp_path: Path):
    """The getter is typed ``str | Path | None``; a ``Path`` still journals."""
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / "store.db")), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        target = Path(backend._reader_target or "")
        assert target.is_absolute()
        backend._holds._sqlite_path_getter = lambda: target
        assert backend.queue_source_check_sync(source) is True
        assert await backend.is_source_pending(source)
    finally:
        await backend.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows verbatim path prefix")
async def test_the_watcher_journal_reopens_a_verbatim_windows_store(tmp_path: Path):
    """A ``\\\\?\\`` store spelling reaches SQLite unchanged through the journal's URI."""
    source = tmp_path / "a.md"
    configured = "\\\\?\\" + str(tmp_path / "store.db")
    backend = SqliteBackend(StorageConfig(sqlite_path=configured), dimension=4)
    await backend.initialize()
    try:
        assert (backend._reader_target or "").startswith("\\\\?\\")
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        assert backend.queue_source_check_sync(source) is True
        assert await backend.is_source_pending(source)
    finally:
        await backend.close()


@pytest.mark.parametrize(
    "target",
    [
        "C:\\a\\s.db",
        "\\\\srv\\sh\\x.db",
        "\\\\localhost\\sh\\x.db",
        "\\\\?\\C:\\a\\s.db",
        "\\\\?\\UNC\\srv\\sh\\x.db",
        "\\\\.\\C:\\a\\s.db",
        "/a/b.db",
        "//a/b.db",
        "/a/s #1 %23?&=é.db",
    ],
)
def test_the_journal_uri_carries_the_target_unchanged_and_no_authority(target: str):
    """No host can land in the URI authority, and SQLite decodes the path back to the target."""
    from urllib.parse import unquote, urlsplit

    from memtomem.storage.sqlite_source_holds_ops import _existing_store_uri

    uri = _existing_store_uri(target)
    assert uri.startswith("file:")
    assert not uri.startswith("file://")
    assert uri.endswith("?mode=rw")
    assert urlsplit(uri).netloc == ""
    assert unquote(uri[len("file:") : -len("?mode=rw")]) == target


# ---- #4062: the reader pool and rebuild_fts never create a store -------------


async def test_private_readers_do_not_create_a_missing_target(tmp_path: Path):
    """A private reader on a vanished store is an error, not a new empty one (#4062)."""
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / "store.db")), dimension=4)
    await backend.initialize()
    missing = tmp_path / "gone" / "missing.db"
    missing.parent.mkdir()
    real_target = backend._reader_target
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        backend._reader_target = str(missing)
        async with contextlib.AsyncExitStack() as stack:
            await _lease_every_pooled_reader(backend, stack)
            with pytest.raises(sqlite3.OperationalError):
                with backend._lease_read_db_sync() as db:
                    db.execute("SELECT COUNT(*) FROM chunks").fetchone()
        assert sorted(p.name for p in missing.parent.iterdir()) == []
    finally:
        backend._reader_target = real_target
        await backend.close()


async def test_rebuild_fts_does_not_create_a_missing_target(tmp_path: Path):
    """``rebuild_fts`` opens the writer's file read-write, never with create permission (#4062)."""
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / "store.db")), dimension=4)
    await backend.initialize()
    missing = tmp_path / "gone" / "missing.db"
    missing.parent.mkdir()
    real_target = backend._reader_target
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        backend._reader_target = str(missing)
        with pytest.raises(sqlite3.OperationalError):
            await backend.rebuild_fts()
        assert sorted(p.name for p in missing.parent.iterdir()) == []
    finally:
        backend._reader_target = real_target
        await backend.close()


@pytest.mark.skipif(sys.platform == "win32", reason="an open SQLite file cannot be unlinked")
async def test_private_readers_do_not_recreate_a_removed_store(tmp_path: Path):
    """A private reader on a store removed under the open backend is an error (#4062)."""
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(store_dir / "store.db")), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        for name in ("store.db", "store.db-wal", "store.db-shm"):
            (store_dir / name).unlink(missing_ok=True)
        async with contextlib.AsyncExitStack() as stack:
            await _lease_every_pooled_reader(backend, stack)
            with pytest.raises(sqlite3.OperationalError):
                with backend._lease_read_db_sync() as db:
                    db.execute("SELECT COUNT(*) FROM chunks").fetchone()
        assert sorted(p.name for p in store_dir.iterdir()) == []
    finally:
        await backend.close()


@pytest.mark.skipif(sys.platform == "win32", reason="an open SQLite file cannot be unlinked")
async def test_rebuild_fts_does_not_recreate_a_removed_store(tmp_path: Path):
    """``rebuild_fts`` on a store removed under the open backend is an error (#4062)."""
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(store_dir / "store.db")), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        for name in ("store.db", "store.db-wal", "store.db-shm"):
            (store_dir / name).unlink(missing_ok=True)
        with pytest.raises(sqlite3.OperationalError):
            await backend.rebuild_fts()
        assert sorted(p.name for p in store_dir.iterdir()) == []
    finally:
        await backend.close()


async def test_private_reader_and_rebuild_fts_still_serve_an_existing_store(
    storage: SqliteBackend, tmp_path: Path
):
    """On a store that is still there, the no-create opens read and rebuild as before (#4062)."""
    source = tmp_path / "a.md"
    await storage.upsert_chunks([_make_chunk("rebuild me", source=source)])
    async with contextlib.AsyncExitStack() as stack:
        await _lease_every_pooled_reader(storage, stack)
        with storage._lease_read_db_sync() as db:
            assert all(db is not c for c in storage._read_pool)
            assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    assert await storage.rebuild_fts() == 1
    assert len(await storage.bm25_search("rebuild", project_context_root=None)) == 1


async def test_private_reader_and_rebuild_fts_reopen_a_store_named_with_uri_characters(
    tmp_path: Path,
):
    """URI delimiter characters in the store's name stay part of the filename (#4062)."""
    name = "store #1 %23?.db" if sys.platform != "win32" else "store #1 %23.db"
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / name)), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        async with contextlib.AsyncExitStack() as stack:
            await _lease_every_pooled_reader(backend, stack)
            with backend._lease_read_db_sync() as db:
                assert all(db is not c for c in backend._read_pool)
                assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
        assert await backend.rebuild_fts() == 1
        assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".db") == [name]
    finally:
        await backend.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows verbatim path prefix")
async def test_private_reader_and_rebuild_fts_reopen_a_verbatim_windows_store(tmp_path: Path):
    """A ``\\\\?\\`` store spelling reaches SQLite unchanged through the readers' URI (#4062)."""
    source = tmp_path / "a.md"
    configured = "\\\\?\\" + str(tmp_path / "store.db")
    backend = SqliteBackend(StorageConfig(sqlite_path=configured), dimension=4)
    await backend.initialize()
    try:
        assert (backend._reader_target or "").startswith("\\\\?\\")
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        async with contextlib.AsyncExitStack() as stack:
            await _lease_every_pooled_reader(backend, stack)
            with backend._lease_read_db_sync() as db:
                assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
        assert await backend.rebuild_fts() == 1
    finally:
        await backend.close()


async def test_an_in_memory_store_lends_private_readers_and_never_lands_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A ``:memory:`` store keeps its private memory readers and creates no file (#4062)."""
    monkeypatch.chdir(tmp_path)
    backend = SqliteBackend(StorageConfig(sqlite_path=":memory:"), dimension=4)
    await backend.initialize()
    try:
        async with contextlib.AsyncExitStack() as stack:
            await _lease_every_pooled_reader(backend, stack)
            with backend._lease_read_db_sync() as db:
                assert all(db is not c for c in backend._read_pool)
                assert db.execute("SELECT 1").fetchone() == (1,)
        with pytest.raises(sqlite3.OperationalError):
            await backend.rebuild_fts()
        assert list(tmp_path.iterdir()) == []
    finally:
        await backend.close()


async def test_the_watcher_journal_refuses_after_a_refused_reinitialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A late journal call never falls back to a spelling ``initialize()`` refused."""
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / "store.db")), dimension=4)
    await backend.initialize()
    await backend.upsert_chunks([_make_chunk("in the store", source=source)])
    await backend.close()
    with pytest.raises(StorageError, match="not initialized"):
        backend.queue_source_check_sync(source)
    backend._config = StorageConfig(sqlite_path="file:other.db")
    with pytest.raises(ConfigError):
        await backend.initialize()
    with pytest.raises(StorageError, match="not initialized"):
        backend.queue_source_check_sync(source)
    assert not (tmp_path / "file:other.db").exists()
    await backend.close()


async def test_a_refused_reinitialize_does_not_reopen_a_closing_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The refusal comes before ``initialize()`` clears ``_closing``, so leases stay refused."""
    monkeypatch.chdir(tmp_path)
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / "store.db")), dimension=4)
    await backend.initialize()
    reader_leased = asyncio.Event()
    release_reader = asyncio.Event()

    async def slow_reader() -> None:
        async with backend._lease_read_db():
            reader_leased.set()
            await release_reader.wait()

    reader_task = asyncio.create_task(slow_reader())
    await reader_leased.wait()
    close_task = asyncio.create_task(backend.close())
    await asyncio.sleep(0.02)
    assert not close_task.done()
    try:
        backend._config = StorageConfig(sqlite_path="file:other.db")
        with pytest.raises(ConfigError):
            await backend.initialize()
        with pytest.raises(StorageError, match="Database is closing"):
            async with backend._lease_read_db():
                pass
    finally:
        release_reader.set()
        await reader_task
        await close_task


async def test_a_failed_initialize_leaves_no_target_for_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A start that fails after the journal is wired refuses it until a start succeeds."""
    import memtomem.storage.sqlite_backend as backend_module

    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(tmp_path / "store.db")), dimension=4)
    await backend.initialize()
    await backend.upsert_chunks([_make_chunk("in the store", source=source)])
    await backend.close()

    def _fail(_db: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("injected")

    monkeypatch.setattr(backend_module, "rekey_legacy_source_keys", _fail)
    with pytest.raises(StorageError):
        await backend.initialize()
    assert backend._holds is not None
    with pytest.raises(StorageError, match="not initialized"):
        backend.queue_source_check_sync(source)

    monkeypatch.undo()
    await backend.initialize()
    try:
        assert backend.queue_source_check_sync(source) is True
    finally:
        await backend.close()


async def test_a_refused_reinitialize_leaves_an_open_backend_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Refusing a ``file:`` re-initialize changes nothing on a backend still open."""
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    home.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(home)
    source = tmp_path / "a.md"
    backend = SqliteBackend(StorageConfig(sqlite_path="relative.db"), dimension=4)
    await backend.initialize()
    try:
        await backend.upsert_chunks([_make_chunk("in the store", source=source)])
        target = backend._reader_target
        backend._config = StorageConfig(sqlite_path="file:other.db")
        with pytest.raises(ConfigError):
            await backend.initialize()
        assert backend._reader_target == target
        monkeypatch.chdir(elsewhere)
        assert await _owner_and_sync_private_counts(backend) == (1, 1)
        assert backend.queue_source_check_sync(source) is True
        assert list(elsewhere.iterdir()) == []
    finally:
        monkeypatch.chdir(home)
        await backend.close()


async def test_pooled_readers_open_the_file_the_writer_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The pool is bound to the writer's file even if the cwd changes as the writer opens.

    ``initialize`` makes the path absolute before the open (#4014), so the writer
    opens in the directory it started in, and the pool and ``db_path`` follow it.
    """
    import memtomem.storage.sqlite_backend as backend_module

    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    home.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(home)
    real_connect = sqlite3.connect
    moved: list[bool] = []

    def connect_after_a_chdir(*args, **kwargs):
        if not moved:
            moved.append(True)
            os.chdir(elsewhere)  # the writer's open, right after the path was read
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(backend_module.sqlite3, "connect", connect_after_a_chdir)
    backend = SqliteBackend(StorageConfig(sqlite_path="relative.db"), dimension=4)
    try:
        await backend.initialize()
    finally:
        monkeypatch.setattr(backend_module.sqlite3, "connect", real_connect)
    try:
        assert moved == [True]
        assert backend._db is not None
        writer_file = _main_file(backend._db)
        assert Path(writer_file).parent == home.resolve()
        assert {_main_file(c) for c in backend._read_pool} == {writer_file}
        assert backend.db_path.parent.resolve() == home.resolve()
        assert list(elsewhere.iterdir()) == []
    finally:
        monkeypatch.chdir(home)
        await backend.close()


# ---- db_path names the file initialize opened (#4014) ----------------------
#
# ``db_path`` places the export/import provenance key next to the database.
# Spelled from ``sqlite_path`` again, a relative value named another directory's
# key after a chdir.


async def test_db_path_names_the_file_initialize_opened_after_a_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from memtomem.provenance import key_path_for_db

    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    home.mkdir()
    elsewhere.mkdir()
    monkeypatch.chdir(home)
    backend = SqliteBackend(StorageConfig(sqlite_path="relative.db"), dimension=4)
    await backend.initialize()
    try:
        monkeypatch.chdir(elsewhere)
        assert backend.db_path.is_absolute()
        assert backend.db_path.name == "relative.db"
        assert backend.db_path.parent.resolve() == home.resolve()
        assert key_path_for_db(backend.db_path).parent.resolve() == home.resolve()
        assert Path(_main_file(backend._db)).parent == home.resolve()
    finally:
        monkeypatch.chdir(home)
        await backend.close()
    # Closed, it is the configured spelling again.
    assert backend.db_path == Path("relative.db")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink semantics")
async def test_db_path_keeps_a_symlinked_database_files_own_name(tmp_path: Path):
    """The key stays beside the configured name, not beside the link's target."""
    from memtomem.provenance import key_path_for_db

    real_dir, link_dir = tmp_path / "real", tmp_path / "links"
    real_dir.mkdir()
    link_dir.mkdir()
    sqlite3.connect(real_dir / "store.db").close()
    link = link_dir / "linked.db"
    link.symlink_to(real_dir / "store.db")
    backend = SqliteBackend(StorageConfig(sqlite_path=str(link)), dimension=4)
    await backend.initialize()
    try:
        assert backend.db_path == link
        assert key_path_for_db(backend.db_path) == link_dir / "linked.provenance_key"
    finally:
        await backend.close()


async def test_db_path_of_an_in_memory_store_opens_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.chdir(tmp_path)
    backend = SqliteBackend(StorageConfig(sqlite_path=":memory:"), dimension=4)
    await backend.initialize()
    try:
        assert backend.db_path == Path(":memory:")
        assert _main_file(backend._db) == ""
        assert list(tmp_path.iterdir()) == []
    finally:
        await backend.close()


async def test_db_path_after_a_failed_initialize_is_the_configured_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A failure after the writer opened clears the opened path with the writer."""
    import memtomem.storage.sqlite_backend as backend_module
    from memtomem.errors import StorageStartupError

    monkeypatch.chdir(tmp_path)

    def no_extension(conn):
        raise sqlite3.OperationalError("extension refused")

    monkeypatch.setattr(backend_module.sqlite_vec, "load", no_extension)
    backend = SqliteBackend(StorageConfig(sqlite_path="store.db"), dimension=4)
    with pytest.raises(StorageStartupError):
        await backend.initialize()
    assert backend._db is None
    assert backend.db_path == Path("store.db")


async def test_private_owner_reader_runs_its_sql_in_a_worker_thread(storage: SqliteBackend):
    """An owner's search on an exhausted pool does not run its SQL on the event loop."""
    loop_thread = threading.get_ident()
    async with contextlib.AsyncExitStack() as stack:
        pool = await _lease_every_pooled_reader(storage, stack)

        def read(conn: sqlite3.Connection) -> tuple[int, int]:
            return threading.get_ident(), conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]

        async def body() -> tuple[int, int]:
            async with storage._lease_read_db() as db:
                assert all(db is not c for c in pool)
                return await storage._run_read_in_thread(db, read)

        worker_thread, rows = await _in_owned_transaction(storage, body)
    assert worker_thread != loop_thread
    assert rows == 0
    assert not storage._private_readers


async def test_cancelled_owner_keeps_its_private_reader_until_the_worker_returns(
    storage: SqliteBackend,
):
    """The private reader is closed only after its worker thread has finished with it."""
    loop_thread = threading.get_ident()
    started, release = threading.Event(), threading.Event()
    private: list[sqlite3.Connection] = []
    worker: dict = {}

    def slow(conn: sqlite3.Connection) -> int:
        worker["thread"] = threading.get_ident()
        started.set()
        if worker["thread"] == loop_thread:
            return -1  # inline: waiting here would block the loop that releases it
        release.wait(30)
        try:
            worker["rows"] = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        except BaseException as exc:
            worker["error"] = exc
            raise
        return worker["rows"]

    async def owner() -> int:
        async with storage.transaction():
            async with storage._lease_read_db() as db:
                private.append(db)
                return await storage._run_read_in_thread(db, slow)

    async with contextlib.AsyncExitStack() as stack:
        pool = await _lease_every_pooled_reader(storage, stack)
        task = asyncio.create_task(owner())
        try:
            assert await asyncio.to_thread(started.wait, 10), "the worker never started"
            assert worker["thread"] != loop_thread
            task.cancel()
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.sleep(0.05)
            assert not task.done()
            assert [id(c) for c in private] == list(storage._private_readers)
            assert storage._active_readers == len(pool) + 1
        finally:
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        assert task.cancelled()
        # The worker queried an open connection; only then was the lease closed.
        assert "error" not in worker and worker["rows"] == 0
        with pytest.raises(sqlite3.ProgrammingError):
            private[0].execute("SELECT 1")
        assert not storage._private_readers
        assert storage._active_readers == len(pool)
    _assert_writer_idle(storage)


@pytest.fixture
async def spied_backend(tmp_path: Path):
    """A fresh backend whose ``close()`` records the drain state it is entered with.

    The spy refuses to wait on an unset ``_readers_drained`` (raising instead), so a
    helper that failed to reset the state makes these tests fail rather than hang.
    Teardown resets the synthetic state and closes through the real ``close()``, so a
    failing test does not leave the store open.
    """
    backend = SqliteBackend(
        StorageConfig(sqlite_path=str(tmp_path / "leak_helper.db")), dimension=4
    )
    await backend.initialize()
    real_close = backend.close
    calls: list[dict] = []

    async def spied_close() -> None:
        calls.append(
            {
                "drained": backend._readers_drained.is_set(),
                "active": backend._active_readers,
                "in_use": set(backend._in_use_readers),
                "private": set(backend._private_readers),
            }
        )
        if not backend._readers_drained.is_set():
            raise AssertionError("close() entered with _readers_drained unset")
        await real_close()

    backend.close = spied_close  # type: ignore[method-assign]
    try:
        yield backend, calls
    finally:
        backend._active_readers = 0
        backend._in_use_readers.clear()
        backend._private_readers.clear()
        backend._readers_drained.set()
        if backend._db is not None:
            await real_close()


async def _settling_helper(backend: SqliteBackend) -> asyncio.Task[str | None]:
    """Start the helper and return once it waits on the drain event.

    A helper that never reaches the wait is cancelled and joined before the failure is
    raised, and one that already ended surfaces its own exception.
    """
    helper = asyncio.create_task(_close_reporting_reader_leaks(backend, settle_timeout=30))
    try:
        await _until(
            lambda: helper.done() or backend._readers_drained._waiters  # type: ignore[attr-defined]
        )
        if helper.done():
            helper.result()  # an early exception is raised here, not hidden
            raise AssertionError("the helper returned without waiting on the drain event")
    except BaseException:
        await _finish(helper)
        raise
    return helper


async def _finish(helper: asyncio.Task) -> None:
    """Cancel and join a helper a failing test left behind, without waiting past 5 s."""
    if not helper.done():
        helper.cancel()
    await asyncio.wait({helper}, timeout=5)
    if helper.done() and not helper.cancelled():
        helper.exception()  # retrieved, so it is not logged as never retrieved


def _leak_active(backend: SqliteBackend) -> None:
    backend._increment_active_readers()


def _leak_in_use(backend: SqliteBackend) -> None:
    backend._in_use_readers.add(12345)


def _leak_private(backend: SqliteBackend) -> None:
    backend._private_readers.add(67890)


def _leak_event(backend: SqliteBackend) -> None:
    backend._readers_drained.clear()


@pytest.mark.parametrize(
    ("leak", "expected"),
    [
        # The increment also clears the event, which is what close() waits on.
        (_leak_active, "_active_readers=1, _readers_drained unset"),
        (_leak_in_use, "_in_use_readers=[12345]"),
        (_leak_private, "_private_readers=[67890]"),
        (_leak_event, "_readers_drained unset"),
    ],
    ids=["active", "in_use", "private", "event"],
)
async def test_teardown_helper_reports_and_resets_each_reader_leak(
    spied_backend, leak, expected: str
):
    """#3978: a leaked reader count is reported and reset, so teardown's close() finishes."""
    backend, calls = spied_backend
    leak(backend)
    helper = asyncio.create_task(_close_reporting_reader_leaks(backend, settle_timeout=0.05))
    try:
        # ``asyncio.wait`` is bounded even for a helper that held a cancel until the
        # event is set, which ``asyncio.wait_for`` would wait out.
        done, _ = await asyncio.wait({helper}, timeout=10)
        assert helper in done, "the helper did not finish inside its settle budget"
        assert helper.result() == expected
        assert calls == [{"drained": True, "active": 0, "in_use": set(), "private": set()}]
        assert backend._db is None
    finally:
        if not helper.done():
            backend._readers_drained.set()  # let a stuck helper end before it is joined
        await _finish(helper)


async def test_teardown_helper_reports_nothing_for_a_clean_store(spied_backend):
    backend, calls = spied_backend

    assert await _close_reporting_reader_leaks(backend, settle_timeout=0.05) is None
    assert len(calls) == 1
    assert backend._db is None


async def test_teardown_helper_cancelled_while_settling_neither_resets_nor_closes(
    spied_backend,
):
    """A worker may still own its connection while the helper settles; a cancel leaves it."""
    backend, calls = spied_backend
    backend._increment_active_readers()
    helper = await _settling_helper(backend)
    try:
        helper.cancel()
        # ``asyncio.wait`` neither cancels nor awaits past its timeout, so a helper that
        # held the cancel fails here instead of hanging the test.
        done, _ = await asyncio.wait({helper}, timeout=5)
        assert helper in done, "the helper held the cancel"
        assert helper.cancelled()

        assert calls == []
        assert backend._active_readers == 1
        assert not backend._readers_drained.is_set()
        assert backend._db is not None
    finally:
        await _finish(helper)


async def test_teardown_helper_waits_for_a_lease_that_drains_while_it_settles(
    spied_backend,
):
    """A lease that ends inside the settle budget is neither reported nor reset."""
    backend, calls = spied_backend
    backend._increment_active_readers()
    helper = await _settling_helper(backend)
    try:
        backend._decrement_active_readers()
        done, _ = await asyncio.wait({helper}, timeout=5)
        assert helper in done, "the helper did not wake when the lease drained"
        assert helper.result() is None
        assert len(calls) == 1
        assert backend._db is None
    finally:
        await _finish(helper)


async def test_teardown_helper_keeps_waiting_when_a_new_lease_clears_the_event(
    spied_backend,
):
    """The wake is re-checked: a lease taken before the helper resumes is still waited for."""
    backend, calls = spied_backend
    backend._increment_active_readers()
    helper = await _settling_helper(backend)
    try:
        # Released and re-taken in one loop turn: the event is set, which wakes the
        # helper's wait, and cleared again before the helper runs.
        backend._decrement_active_readers()
        backend._increment_active_readers()
        await asyncio.sleep(0.05)
        assert not helper.done(), "the helper took a re-taken lease for a leak"
        assert calls == []

        backend._decrement_active_readers()
        done, _ = await asyncio.wait({helper}, timeout=5)
        assert helper in done, "the helper did not wake when the lease drained"
        assert helper.result() is None
        assert len(calls) == 1
    finally:
        await _finish(helper)
