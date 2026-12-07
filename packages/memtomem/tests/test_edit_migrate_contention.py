"""A real ``memory-migrate`` raced against a real chunk edit, across processes (#2326).

The #2317 tests pin that ``mem_edit`` and ``PATCH /api/chunks/{id}`` judge Gate B
on the chunk re-fetched *under* the source file's L1+L2 locks, with a sequenced
``get_chunk`` double that flips the scope at a fixed path. That shape is real
(an incremental re-index re-derives scope from the path), but nothing in it
holds a lock: a lock span that was wrong would keep those tests green. And a
migrate changes path *and* scope in one statement, which drives branches the
same-path double excludes on purpose: the MCP re-key onto the moved file, the
web ``"moved"`` 409 and the lock-timeout refusal.

Here a spawned child process runs the migrate itself (``_memory_migrate_run``,
the body of ``mm context memory-migrate`` without its Click argument parsing,
with ``cli_components`` handed the child's own components over the same SQLite
file), and this process runs the edit through the real surface. Real sidecar
flocks decide who waits. Three orderings:

* ``edit_first`` — the edit holds L2; the migrate is started while it does and
  contends for the source sidecar. The edit is parked at the re-fetch under the
  lock and, when it writes, at the rewrite; at each park the *child* probes the
  source sidecar and must find it held by another process.
* ``migrate_first`` — the migrate holds both sidecars, the file already moved
  and the row not yet updated; the parent checks the exact sidecars and their
  order, probes both, starts the edit and releases the migrate once the edit
  has reached L2.
* ``lock_timeout`` — as ``migrate_first``, with a short CRUD budget and the
  migrate released only after the edit gave up.

Each case asserts the exact response, where the edited body ended up (in the
index and in the file, separately), the rewrite calls, and the consent lines.
The issue's invariant is stated once, in ``_assert_consent_follows_the_write``:
an edit that wrote into ``project_shared`` left exactly one consent line naming
its surface, and one that wrote into ``user``, or did not write, left none. It
is keyed to the tier the edit wrote into, which Gate B judged on the fresh
chunk — not the tier the note ends up in, which the migrate decides under its
own consent (logged in the child).

What this does **not** prove, deliberately left to a follow-up issue:

* that the contender's first OS lock attempt came before the release — the
  ``acquiring`` signal both orderings release on is sent before the real lock
  primitive runs;
* that L2 is held continuously between two ownership checkpoints, or from the
  last checkpoint to the SQLite commit of the edit's re-index or the migrate's
  row update;
* that the MCP edit, after re-keying onto the moved file, holds the
  *destination* sidecar.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import multiprocessing as mp
import queue
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import StubCtx, consent_lines

# spawn: the only start method that gives a separate process its own flocks on
# every OS in the CI matrix (Windows and macOS default to it anyway).
_CTX = mp.get_context("spawn")
#: Bound on every wait between the two processes. Reaching it is a stalled
#: harness and fails the test; it never decides an ordering.
_WAIT_S = 30.0
_ORIGINAL = "original team rule body"
_EDITED = "edited body written while a migrate raced it"
_NOTE = f"## team rule\n\n{_ORIGINAL}\n"
_GATE_B_REFUSAL = (
    "Error: editing scope='project_shared' chunks requires confirm_project_shared=True."
)
_MOVED_DETAIL = "Chunk moved by a concurrent migration; retry."
_LOCKED_DETAIL = "Memory file is locked by another writer; try again."


# --------------------------------------------------------------- lock probe


async def _probe(lock_path: Path) -> str:
    """``"contended"`` when another process holds *lock_path*'s flock, else ``"free"``.

    Only the cross-process timeout counts as contention: it is raised after a
    failed ``LOCK_NB`` attempt. The in-process one is raised before any OS
    attempt, so it says nothing about another process, and fails the probe.
    """
    from memtomem.context._atomic import async_file_lock

    try:
        async with async_file_lock(lock_path, timeout=0.05):
            return "free"
    except TimeoutError as exc:
        if "(held by another process)" in str(exc):
            return "contended"
        raise AssertionError(f"probe never reached the OS lock: {exc}") from None


# ------------------------------------------------------- child: the migrate


def _child(cfg: dict, cmd_q, out_q) -> None:
    """Spawned target: serve probes, then run one real migrate."""
    try:
        result = asyncio.run(_child_main(cfg, cmd_q, out_q))
    except BaseException as exc:  # reported, never swallowed: the parent fails on it
        result = ("error", repr(exc))
    out_q.put(result)


async def _child_main(cfg: dict, cmd_q, out_q) -> tuple[str, object]:
    import os

    import memtomem.cli._bootstrap as bootstrap
    from memtomem.cli.context_cmd import _memory_migrate_run
    from memtomem.config import Mem2MemConfig
    from memtomem.context import _atomic
    from memtomem.server.component_factory import close_components, create_components

    config = Mem2MemConfig()
    config.storage.sqlite_path = Path(cfg["db"])
    config.indexing.memory_dirs = [Path(cfg["user_dir"])]
    config.indexing.project_memory_dirs = [Path(cfg["shared_dir"])]
    config.embedding.dimension = 1024
    config.search.enable_dense = False
    comp = await create_components(config, load_ambient_config=False)
    try:

        @asynccontextmanager
        async def _components(*_args, **_kwargs):
            yield comp

        bootstrap.cli_components = _components
        os.chdir(cfg["proj"])

        real_detached = _atomic.async_detached_source_lock
        real_lock = _atomic.async_file_lock

        @asynccontextmanager
        async def _reporting_detached(source, *, timeout):
            out_q.put(("acquiring-runtime", str(source)))
            async with real_detached(source, timeout=timeout):
                yield

        @asynccontextmanager
        async def _reporting_lock(lock_path, *, timeout):
            out_q.put(("acquiring", str(lock_path)))
            async with real_lock(lock_path, timeout=timeout):
                out_q.put(("acquired", str(lock_path)))
                yield

        hold = {"on": False}
        real_update = comp.storage.update_chunks_scope_for_source

        async def _held_update(*args, **kwargs):
            # Both sidecars held, the file already moved, the row not yet
            # updated: the in-between state an edit can meet.
            if hold["on"]:
                out_q.put(("holding", None))
                msg = await asyncio.to_thread(cmd_q.get, True, _WAIT_S)
                if msg != ("release",):
                    raise AssertionError(f"expected release, got {msg!r}")
            return await real_update(*args, **kwargs)

        comp.storage.update_chunks_scope_for_source = _held_update
        out_q.put(("ready", None))
        while True:
            cmd = await asyncio.to_thread(cmd_q.get, True, _WAIT_S)
            if cmd[0] == "probe":
                out_q.put(("probe", await _probe(Path(cmd[1]))))
                continue
            if cmd[0] != "migrate":
                raise AssertionError(f"unexpected command {cmd!r}")
            hold["on"] = cmd[1]
            # Installed only now, so the probes above used the real primitive.
            _atomic.async_detached_source_lock = _reporting_detached
            _atomic.async_file_lock = _reporting_lock
            # Captured, not echoed: the plan and summary lines carry ``✓`` and
            # ``→``, which a cp1252 stdout (a spawned child on Windows CI)
            # cannot encode. The capture is the MCP wrapper's own path.
            await _memory_migrate_run(
                [Path(cfg["src"])],
                cfg["from_scope"],
                cfg["to_scope"],
                apply_=True,
                yes=True,
                confirm_project_shared=True,
                stdout_buf=[],
                stderr_buf=[],
            )
            break
    finally:
        await close_components(comp)
    return ("done", None)


# ------------------------------------------------------------------- cases


@dataclass(frozen=True)
class Case:
    surface: str  # "mcp" | "web"
    from_scope: str
    to_scope: str
    ordering: str  # "edit_first" | "migrate_first" | "lock_timeout"
    confirm: bool

    @property
    def id(self) -> str:
        direction = "user-to-shared" if self.from_scope == "user" else "shared-to-user"
        return f"{self.surface}-{direction}-{self.ordering}-{'confirm' if self.confirm else 'noconfirm'}"


@dataclass(frozen=True)
class Expected:
    response: str  # "updated" | "gate_b" | "moved" | "locked" | "needs_confirmation"
    written_tier: str | None  # the tier the edit's rewrite went into, or None


def _expected(case: Case) -> Expected:
    """The outcome table of the plan, row for row."""
    to_shared = case.to_scope == "project_shared"
    if case.ordering == "lock_timeout":
        return Expected("locked", None)
    if case.ordering == "edit_first":
        # The edit judges the pre-migrate row, in the source tier.
        if case.from_scope == "project_shared" and not case.confirm:
            return Expected("gate_b" if case.surface == "mcp" else "needs_confirmation", None)
        return Expected("updated", case.from_scope)
    # migrate_first: the edit's re-fetch under the lock sees the moved row.
    if case.surface == "web":
        return Expected("moved", None)
    if to_shared and not case.confirm:
        return Expected("gate_b", None)
    return Expected("updated", case.to_scope)


_CASES = [
    Case(surface, f, t, ordering, confirm)
    for surface in ("mcp", "web")
    for f, t in (("user", "project_shared"), ("project_shared", "user"))
    for ordering in ("edit_first", "migrate_first")
    for confirm in (False, True)
] + [Case(surface, "user", "project_shared", "lock_timeout", False) for surface in ("mcp", "web")]


# ----------------------------------------------------------- parent helpers


@dataclass
class _Contender:
    """The child process running the migrate, and the two queues to it."""

    process: object
    cmd_q: object
    out_q: object
    msgs: list = field(default_factory=list)
    done: bool = False
    exitcode: int | None = None

    def send(self, cmd: tuple) -> None:
        self.cmd_q.put(cmd)

    def release_if_running(self) -> None:
        """Let a migrate parked at its row update go on; no-op once it finished."""
        if self.done or self.process.pid is None or not self.process.is_alive():
            return
        with contextlib.suppress(OSError, ValueError):
            self.cmd_q.put(("release",))

    async def next(self) -> tuple[str, object]:
        try:
            msg = await asyncio.to_thread(self.out_q.get, True, _WAIT_S)
        except queue.Empty:
            last = self.msgs[-1] if self.msgs else None
            raise AssertionError(
                f"child sent nothing within the wait bound; last message: {last!r}"
            ) from None
        self.msgs.append(msg)
        return msg

    async def until(self, kind: str, payload=None) -> None:
        """Read messages until ``(kind, payload)``; fail on the child's error."""
        while True:
            msg = await self.next()
            if msg[0] == "error":
                raise AssertionError(f"child failed: {msg[1]}")
            if msg[0] == kind and (payload is None or msg[1] == payload):
                if kind == "done":
                    self.done = True
                return

    async def probe(self, lock_path: Path) -> str:
        self.send(("probe", str(lock_path)))
        msg = await self.next()
        assert msg[0] == "probe", msg
        return str(msg[1])


@asynccontextmanager
async def _contender(cfg: dict):
    """Start the child and wait until it is ready; always reap it on exit.

    The exit does only process and queue work, synchronously, so neither a
    cancelled test nor an edit left pending can keep the child from being
    reaped: the child needs nothing from this event loop to exit.
    """
    cmd_q, out_q = _CTX.Queue(), _CTX.Queue()
    contender = _Contender(_CTX.Process(target=_child, args=(cfg, cmd_q, out_q)), cmd_q, out_q)
    try:
        contender.process.start()
        await contender.until("ready")
        yield contender
    finally:
        try:
            contender.release_if_running()
            if contender.process.pid is not None:
                _reap(contender.process)
                contender.exitcode = contender.process.exitcode
                if contender.exitcode is not None:
                    contender.process.close()
        finally:
            for q in (cmd_q, out_q):
                q.cancel_join_thread()
                q.close()


async def _settle(edit: asyncio.Task | None) -> None:
    """Bring a pending edit to an end, bounded, and retrieve its outcome."""
    if edit is None:
        return
    if not edit.done():
        await asyncio.wait({edit}, timeout=10)
    if not edit.done():
        edit.cancel()
        await asyncio.wait({edit}, timeout=10)
    if edit.done() and not edit.cancelled():
        edit.exception()  # retrieved, so a failure here is not reported twice


async def _result(edit: asyncio.Task):
    """The edit's result, waited for without cancelling it on the bound.

    ``asyncio.wait_for`` would cancel and then wait for the cancellation to
    finish, so a stalled edit could keep the test from ever reaching the
    cleanup that releases the child. On the bound the edit is left pending
    for that cleanup instead.
    """
    done, _ = await asyncio.wait({edit}, timeout=_WAIT_S)
    if not done:
        raise AssertionError("edit did not return within the wait bound")
    return edit.result()


async def _signal_or_finish(signal: asyncio.Future, edit: asyncio.Task) -> None:
    """Wait for *signal*; an edit that returns first never reached the park."""
    done, _ = await asyncio.wait(
        {signal, edit}, timeout=_WAIT_S, return_when=asyncio.FIRST_COMPLETED
    )
    if signal in done:
        return
    if edit in done:
        raise AssertionError(f"edit returned before the park: {edit.result()!r}")
    raise AssertionError("park not reached within the wait bound")


def _assert_consent_follows_the_write(lines: list[str], case: Case, exp: Expected) -> None:
    """#2326's invariant: no unconfirmed write into ``project_shared``, and no
    consent recorded for a write that needed none."""
    surface = "mem_edit" if case.surface == "mcp" else "web_api_chunk_edit"
    if exp.written_tier == "project_shared":
        assert len(lines) == 1, lines
        assert f"project_shared.confirmed_via={surface}," in lines[0], lines
    else:
        assert lines == [], lines


# -------------------------------------------------------------------- test


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.id)
async def test_edit_races_a_real_memory_migrate(
    case: Case, bm25_only_components, monkeypatch, tmp_path, caplog
):
    from memtomem import privacy
    from memtomem.context import _atomic
    from memtomem.context._atomic import memory_lock_path
    from memtomem.server.context import AppContext
    from memtomem.server.tools import memory_crud
    from memtomem.tools import memory_mutation, memory_writer
    from memtomem.web.routes import chunks as chunks_route

    privacy.reset_for_tests()
    comp, mem_dir = bm25_only_components
    # Resolved everywhere: tmp_path sits under a symlink on macOS, the migrate
    # checks ``relative_to`` lexically and the ADR-0036 boundary compares exactly.
    user_dir = mem_dir.resolve()
    proj = (tmp_path / "proj").resolve()
    (proj / ".git").mkdir(parents=True)
    shared_dir = proj / ".memtomem" / "memories"
    shared_dir.mkdir(parents=True)
    comp.config.indexing.memory_dirs = [user_dir]
    comp.config.indexing.project_memory_dirs = [shared_dir]

    tier_dir = {"user": user_dir, "project_shared": shared_dir}
    src = tier_dir[case.from_scope] / "rule.md"
    tgt = tier_dir[case.to_scope] / "rule.md"
    # Bytes, not ``write_text``: Windows would write CRLF, and a CRLF note is
    # refused before the rewrite (#3793) — a refusal this test is not about.
    src.write_bytes(_NOTE.encode("utf-8"))
    await comp.index_engine.index_file(src)
    rows = await comp.storage.list_chunks_by_source(src)
    assert len(rows) == 1 and rows[0].metadata.scope == case.from_scope, rows
    chunk_id = str(rows[0].id)
    seeded_id, seeded_content = rows[0].id, rows[0].content
    src_sidecar, tgt_sidecar = memory_lock_path(src), memory_lock_path(tgt)

    # Both surfaces resolve the caller's project context to ``proj``.
    monkeypatch.setattr(
        "memtomem.server.tools.search._resolve_project_context_root", lambda _app: proj
    )
    monkeypatch.setattr(chunks_route, "_boundary", lambda _config: proj)
    if case.ordering == "lock_timeout":
        monkeypatch.setattr(_atomic, "_CRUD_SIDECAR_LOCK_BUDGET_S", 0.5)

    app_ctx = AppContext.from_components(comp)
    loop = asyncio.get_running_loop()
    exp = _expected(case)

    # Park (1): the writer re-fetch under the lock, after the real read.
    at_refetch, go_refetch = loop.create_future(), asyncio.Event()
    real_get_chunk = comp.storage.get_chunk

    async def _parked_get_chunk(*args, **kwargs):
        row = await real_get_chunk(*args, **kwargs)
        if kwargs.get("read_writer") and not at_refetch.done():
            at_refetch.set_result(None)
            await go_refetch.wait()
        return row

    # Park (2) and the rewrite spy: every call recorded, in every case.
    rewrites: list[Path] = []
    at_rewrite, go_rewrite = threading.Event(), threading.Event()
    rewrite_done = threading.Event()
    real_replace = memory_writer.replace_chunk_body

    def _spied_replace(file_path, *args, **kwargs):
        rewrites.append(Path(file_path))
        at_rewrite.set()
        try:
            if not go_rewrite.wait(_WAIT_S):
                raise AssertionError("rewrite park was never released")
            return real_replace(file_path, *args, **kwargs)
        finally:
            rewrite_done.set()

    # The surface's L2 entry: the edit has learned the lock key and asks for it.
    at_l2 = loop.create_future()
    l1_held_at_l2: list[bool] = []
    #: ``(path, budget, outcome)`` per L2 acquire: ``"acquired"``, or the
    #: ``TimeoutError`` the real primitive raised before acquiring.
    l2_calls: list[tuple[Path, float, str]] = []
    real_l2 = _atomic.async_memory_file_lock

    @asynccontextmanager
    async def _l2_entry(data_path, *, timeout):
        if case.surface == "mcp":
            key = AppContext.memory_file_lock_key(data_path)
            l1_held_at_l2.append(app_ctx.get_memory_file_lock(key).locked())
        if not at_l2.done():
            at_l2.set_result(None)
        entered = False
        try:
            async with real_l2(data_path, timeout=timeout) as held:
                entered = True
                l2_calls.append((Path(data_path), timeout, "acquired"))
                yield held
        except TimeoutError as exc:
            if not entered:
                l2_calls.append((Path(data_path), timeout, str(exc)))
            raise

    if case.ordering == "edit_first":
        monkeypatch.setattr(comp.storage, "get_chunk", _parked_get_chunk)
    else:
        go_rewrite.set()
    if case.surface == "mcp":
        monkeypatch.setattr(memory_writer, "replace_chunk_body", _spied_replace)
        monkeypatch.setattr(_atomic, "async_memory_file_lock", _l2_entry)
    else:
        monkeypatch.setattr(chunks_route, "replace_chunk_body", _spied_replace)
        monkeypatch.setattr(memory_mutation, "async_memory_file_lock", _l2_entry)

    async def _edit():
        if case.surface == "mcp":
            return await memory_crud.mem_edit(
                chunk_id=chunk_id,
                new_content=_EDITED,
                confirm_project_shared=case.confirm,
                ctx=StubCtx(app_ctx),
            )
        app = _web_app(comp)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.patch(
                f"/api/chunks/{chunk_id}",
                json={"new_content": _EDITED, "confirm_project_shared": case.confirm},
            )

    cfg = {
        "db": str(comp.config.storage.sqlite_path),
        "user_dir": str(user_dir),
        "shared_dir": str(shared_dir),
        "proj": str(proj),
        "src": str(src),
        "from_scope": case.from_scope,
        "to_scope": case.to_scope,
    }
    edit: asyncio.Task | None = None
    rewrite_finished = True
    async with _contender(cfg) as contender:
        try:
            with caplog.at_level(logging.WARNING, logger="memtomem.privacy"):
                if case.ordering == "edit_first":
                    edit = asyncio.create_task(_edit())
                    await _signal_or_finish(at_refetch, edit)
                    assert await contender.probe(src_sidecar) == "contended"
                    last_gate = go_refetch.set
                    if exp.written_tier is not None:
                        go_refetch.set()
                        reached = asyncio.ensure_future(asyncio.to_thread(at_rewrite.wait, _WAIT_S))
                        await _signal_or_finish(reached, edit)
                        assert at_rewrite.is_set(), "rewrite park not reached"
                        assert await contender.probe(src_sidecar) == "contended"
                        last_gate = go_rewrite.set
                    contender.send(("migrate", False))
                    await contender.until("acquiring-runtime", str(src))
                    last_gate()
                    go_rewrite.set()
                    result = await _result(edit)
                else:
                    contender.send(("migrate", True))
                    await contender.until("holding")
                    acquired = [m[1] for m in contender.msgs if m[0] == "acquired"]
                    assert acquired == sorted([str(src_sidecar), str(tgt_sidecar)]), acquired
                    assert src.exists() is False and tgt.exists(), "migrate held before its move"
                    assert await _probe(src_sidecar) == "contended"
                    assert await _probe(tgt_sidecar) == "contended"
                    edit = asyncio.create_task(_edit())
                    if case.ordering == "migrate_first":
                        await _signal_or_finish(at_l2, edit)
                        contender.send(("release",))
                        result = await _result(edit)
                    else:
                        result = await _result(edit)
                        # The edit gave up on the real sidecar, at the patched
                        # budget, while the child still held it.
                        assert len(l2_calls) == 1, l2_calls
                        path, budget, outcome = l2_calls[0]
                        assert (path, budget) == (src, 0.5), l2_calls
                        assert "(held by another process)" in outcome, l2_calls
                        contender.send(("release",))
                lines = consent_lines(caplog)
            await contender.until("done")
        finally:
            # Everything the edit can wait on is opened (the parent's gates and
            # a migrate parked at its row update), then the edit is settled.
            # The child itself is reaped by ``_contender``'s exit.
            go_refetch.set()
            go_rewrite.set()
            at_rewrite.set()  # frees a waiter thread a failed case left parked
            contender.release_if_running()
            await _settle(edit)
            if rewrites:
                rewrite_finished = await asyncio.to_thread(rewrite_done.wait, 10)
    assert rewrite_finished, "rewrite thread did not finish"
    assert contender.exitcode == 0, (contender.exitcode, contender.msgs)

    # --- the response
    _assert_response(case, exp, result, src, tgt)
    if case.surface == "mcp" and case.ordering != "edit_first":
        assert l1_held_at_l2 and all(l1_held_at_l2), l1_held_at_l2
    if case.surface == "mcp" and case.ordering == "edit_first":
        assert l1_held_at_l2 == [True], l1_held_at_l2

    # --- the rewrite: none on a refusal, exactly one on the path the table names
    if exp.written_tier is None:
        assert rewrites == [], rewrites
    else:
        assert rewrites == [tier_dir[exp.written_tier] / "rule.md"], rewrites

    # --- the migrate landed, and the note is where it says
    assert not src.exists() and tgt.exists()
    assert await comp.storage.count_chunks_by_source(src) == 0
    landed = await comp.storage.list_chunks_by_source(tgt)
    assert len(landed) == 1, landed
    assert landed[0].metadata.scope == case.to_scope, landed
    on_disk = tgt.read_text(encoding="utf-8")
    if exp.written_tier is None:
        # The migrate is the only writer here, and it keeps the row's id.
        assert landed[0].id == seeded_id, landed
        assert landed[0].content == seeded_content, landed
        assert on_disk == _NOTE, on_disk
    else:
        assert _EDITED in landed[0].content and _ORIGINAL not in landed[0].content, landed
        assert _EDITED in on_disk and _ORIGINAL not in on_disk, on_disk

    _assert_consent_follows_the_write(lines, case, exp)


def _reap(child) -> None:
    """Bounded join, then terminate, then kill: never an untimed wait."""
    child.join(_WAIT_S)
    if child.is_alive():
        child.terminate()
        child.join(10)
    if child.is_alive():
        child.kill()
        child.join(10)


def _web_app(comp):
    from memtomem.web.app import create_app

    app = create_app(lifespan=None, mode="dev")
    app.state.csrf_enforce = False
    app.state.storage = comp.storage
    app.state.search_pipeline = comp.search_pipeline
    app.state.index_engine = comp.index_engine
    app.state.config = comp.config
    return app


def _assert_response(case: Case, exp: Expected, result, src: Path, tgt: Path) -> None:
    if case.surface == "mcp":
        assert isinstance(result, str), result
        if exp.response == "updated":
            written = src if case.ordering == "edit_first" else tgt
            assert result.startswith(f"Memory updated in {written}\n"), result
        elif exp.response == "gate_b":
            assert result.startswith(_GATE_B_REFUSAL), result
        elif exp.response == "locked":
            assert "source file is locked by another process" in result, result
        else:
            raise AssertionError(f"no MCP row for {exp.response}")
        return
    body = result.json()
    if exp.response == "updated":
        assert result.status_code == 200, body
        # A ``ChunkOut``. Its echo is read after the lock is released, so
        # whether it shows the migrated row is the race's, not this test's;
        # where the edit landed is asserted on the store and the file.
        assert body.get("status") != "needs_confirmation", body
        assert "id" in body and "content" in body, body
    elif exp.response == "needs_confirmation":
        assert result.status_code == 200, body
        assert body["status"] == "needs_confirmation", body
        assert body["confirm"] == "confirm_project_shared", body
    elif exp.response == "moved":
        assert result.status_code == 409, body
        assert body["detail"] == _MOVED_DETAIL, body
    elif exp.response == "locked":
        assert result.status_code == 503, body
        assert body["detail"] == _LOCKED_DETAIL, body
    else:
        raise AssertionError(f"no web row for {exp.response}")
