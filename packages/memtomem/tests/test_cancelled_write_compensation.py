"""Regression tests for cancelled or failed post-append writes (#4198).

Three tools built on ``_mem_add_core`` (``mem_candidate_review``,
``mem_scratch_promote``, ``mem_consolidate_apply``) hold pending state that a
naive ``except``/``finally`` would leave retryable after an append already
landed on disk. Under the MCP runtime, cancellation also repeats on every
event-loop cycle, so compensating ``await`` calls must stay shielded.
"""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import anyio
import pytest

from helpers import StubCtx
from memtomem.models import Chunk, ChunkMetadata
from memtomem.server.context import AppContext


class _HeldAppend:
    """Holds ``memory_writer.append_entry`` in its worker thread until released."""

    def __init__(self, monkeypatch) -> None:
        from memtomem.tools import memory_writer

        self.entered = threading.Event()
        self.release = threading.Event()
        real = memory_writer.append_entry

        def held(*args, **kwargs):
            self.entered.set()
            assert self.release.wait(20), "the test never released the append"
            return real(*args, **kwargs)

        monkeypatch.setattr(memory_writer, "append_entry", held)

    async def reached(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, 10), "the append was never reached"


class _CancelledCall:
    """A tool call in a task, cancelled once or through an ``anyio`` scope."""

    def __init__(self, coro, via: str) -> None:
        self._scope = anyio.CancelScope() if via == "anyio_scope" else None
        self.task = asyncio.create_task(self._scoped(coro) if self._scope else coro)

    async def _scoped(self, coro) -> None:
        with self._scope:
            await coro
            return
        raise asyncio.CancelledError

    def cancel(self) -> None:
        (self._scope or self.task).cancel()


def _count_text_in_tree(root: Path, needle: str) -> int:
    return sum(
        p.read_text(encoding="utf-8").count(needle) for p in root.rglob("*.md") if p.is_file()
    )


async def _run_cancelled_during_append(coro, append: _HeldAppend, via: str) -> None:
    call = _CancelledCall(coro, via)
    try:
        await append.reached()
        call.cancel()
        await asyncio.wait({call.task}, timeout=0.05)
        assert not call.task.done()
        append.release.set()
        with pytest.raises(asyncio.CancelledError):
            await call.task
    finally:
        append.release.set()
        await asyncio.gather(call.task, return_exceptions=True)


@pytest.fixture
async def tool_app(bm25_only_components):
    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    return app, mem_dir


class TestCancelledCandidateApproval:
    @staticmethod
    async def _propose(ctx: StubCtx, unique: str, key: str) -> str:
        from memtomem.server.tools.formation import mem_candidate_propose

        proposed = json.loads(
            await mem_candidate_propose(
                content=unique,
                source="test",
                source_ref="ref",
                idempotency_key=key,
                ctx=ctx,  # type: ignore[arg-type]
            )
        )
        assert proposed["ok"] is True
        return proposed["candidate_id"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["task_cancel", "anyio_scope"])
    async def test_cancelled_during_append_quarantines_and_retry_does_not_duplicate(
        self, tool_app, monkeypatch, via
    ):
        from memtomem.server.tools.formation import mem_candidate_review

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Approval candidate body written once."
        candidate_id = await self._propose(ctx, unique, f"k-{via}")

        # Yield inside the quarantine method so MCP's repeating cancel scope
        # would cancel an unshielded compensation.
        real_quarantine = app.storage.mark_claimed_candidate_write_uncertain

        async def yielding_quarantine(*args, **kwargs):
            await asyncio.sleep(0)
            return await real_quarantine(*args, **kwargs)

        monkeypatch.setattr(
            app.storage, "mark_claimed_candidate_write_uncertain", yielding_quarantine
        )

        append = _HeldAppend(monkeypatch)
        await _run_cancelled_during_append(
            mem_candidate_review(candidate_id=candidate_id, decision="approve", ctx=ctx),  # type: ignore[arg-type]
            append,
            via,
        )

        row = await app.storage.get_memory_candidate(candidate_id)
        assert row is not None and row["status"] == "write_uncertain"

        retry = json.loads(
            await mem_candidate_review(candidate_id=candidate_id, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        assert retry["ok"] is False
        assert "write_uncertain" in retry["reason"]
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_error_after_append_quarantines_instead_of_releasing(self, tool_app, monkeypatch):
        from memtomem.server.tools.formation import mem_candidate_review

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Approval candidate body surviving post-append error."
        candidate_id = await self._propose(ctx, unique, "k-err")

        async def fail_index(*args, **kwargs):
            raise RuntimeError("index exploded after append")

        monkeypatch.setattr(app.index_engine, "index_file", fail_index)

        reply = await mem_candidate_review(candidate_id=candidate_id, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        assert reply.startswith("Error:"), reply

        row = await app.storage.get_memory_candidate(candidate_id)
        assert row is not None and row["status"] == "write_uncertain"

        retry = json.loads(
            await mem_candidate_review(candidate_id=candidate_id, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        assert retry["ok"] is False
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_cancelled_before_append_releases_claim_for_retry(self, tool_app, monkeypatch):
        from memtomem.server.tools import memory_crud
        from memtomem.server.tools.formation import mem_candidate_review

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Approval candidate cancelled before append."
        candidate_id = await self._propose(ctx, unique, "k-before")

        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        occupied = asyncio.Event()
        real_refusal = memory_crud.append_size_refusal

        def occupy_the_worker(*args, **kwargs):
            loop.run_in_executor(None, release.wait, 20)
            occupied.set()
            return real_refusal(*args, **kwargs)

        monkeypatch.setattr(memory_crud, "append_size_refusal", occupy_the_worker)
        task = asyncio.create_task(
            mem_candidate_review(candidate_id=candidate_id, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        try:
            await occupied.wait()
            task.cancel()
            await asyncio.wait({task}, timeout=0.05)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await loop.run_in_executor(None, lambda: None)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        row = await app.storage.get_memory_candidate(candidate_id)
        assert row is not None and row["status"] == "pending"
        assert _count_text_in_tree(mem_dir, unique) == 0

        monkeypatch.undo()
        retry = json.loads(
            await mem_candidate_review(candidate_id=candidate_id, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        assert retry["ok"] is True and retry["status"] == "approved"
        assert _count_text_in_tree(mem_dir, unique) == 1


class TestCancelledScratchPromote:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["task_cancel", "anyio_scope"])
    async def test_cancelled_during_append_marks_promoted_and_retry_does_not_duplicate(
        self, tool_app, monkeypatch, via
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body promoted once."
        await mem_scratch_set(key="promote-k", value=unique, ctx=ctx)  # type: ignore[arg-type]

        real_promote = app.storage.scratch_promote

        async def yielding_promote(*args, **kwargs):
            await asyncio.sleep(0)
            return await real_promote(*args, **kwargs)

        monkeypatch.setattr(app.storage, "scratch_promote", yielding_promote)

        append = _HeldAppend(monkeypatch)
        await _run_cancelled_during_append(
            mem_scratch_promote(key="promote-k", ctx=ctx),  # type: ignore[arg-type]
            append,
            via,
        )

        entry = await app.storage.scratch_get("promote-k")
        assert entry is not None and entry["promoted"]

        retry = await mem_scratch_promote(key="promote-k", ctx=ctx)  # type: ignore[arg-type]
        assert "already promoted" in retry
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_error_after_append_marks_promoted_and_retry_does_not_duplicate(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body surviving post-append error."
        await mem_scratch_set(key="promote-err", value=unique, ctx=ctx)  # type: ignore[arg-type]

        async def fail_index(*args, **kwargs):
            raise RuntimeError("index exploded after append")

        monkeypatch.setattr(app.index_engine, "index_file", fail_index)

        reply = await mem_scratch_promote(key="promote-err", ctx=ctx)  # type: ignore[arg-type]
        assert reply.startswith("Error:"), reply

        entry = await app.storage.scratch_get("promote-err")
        assert entry is not None and entry["promoted"]

        retry = await mem_scratch_promote(key="promote-err", ctx=ctx)  # type: ignore[arg-type]
        assert "already promoted" in retry
        assert _count_text_in_tree(mem_dir, unique) == 1


class TestCancelledConsolidationApply:
    @staticmethod
    async def _seed_preview(app, mem_dir: Path) -> StubCtx:
        from memtomem.server.tools.consolidation import mem_consolidate

        ctx = StubCtx(app)
        note = mem_dir / "originals.md"
        originals = [
            Chunk(
                content=f"original chunk {i}",
                metadata=ChunkMetadata(source_file=note),
                embedding=[0.1] * 1024,
            )
            for i in range(2)
        ]
        await app.storage.upsert_chunks(originals)
        out = await mem_consolidate(min_group_size=2, ctx=ctx)  # type: ignore[arg-type]
        assert "original chunk" in out
        return ctx

    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["task_cancel", "anyio_scope"])
    async def test_cancelled_during_append_finishes_run_drops_preview_and_retry_does_not_duplicate(
        self, tool_app, monkeypatch, via
    ):
        from memtomem.server.tools.consolidation import mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await self._seed_preview(app, mem_dir)
        unique = "Consolidated summary written once."

        real_finish = app.storage.maintenance_run_finish
        real_delete = app.storage.scratch_delete

        async def yielding_finish(*args, **kwargs):
            await asyncio.sleep(0)
            return await real_finish(*args, **kwargs)

        async def yielding_delete(*args, **kwargs):
            await asyncio.sleep(0)
            return await real_delete(*args, **kwargs)

        monkeypatch.setattr(app.storage, "maintenance_run_finish", yielding_finish)
        monkeypatch.setattr(app.storage, "scratch_delete", yielding_delete)

        append = _HeldAppend(monkeypatch)
        await _run_cancelled_during_append(
            mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx),  # type: ignore[arg-type]
            append,
            via,
        )

        runs = await app.storage.maintenance_run_latest(kind="consolidate_apply", limit=1)
        assert len(runs) == 1 and runs[0]["status"] == "error"
        assert await app.storage.scratch_get("consolidation_groups") is None

        retry = await mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
        assert retry.startswith("Error: run mem_consolidate first"), retry
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_cancelled_while_queued_before_append_keeps_preview_for_retry(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools import memory_crud
        from memtomem.server.tools.consolidation import mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await self._seed_preview(app, mem_dir)
        unique = "Consolidated summary queued then retried."

        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        occupied = asyncio.Event()
        real_refusal = memory_crud.append_size_refusal

        def occupy_the_worker(*args, **kwargs):
            loop.run_in_executor(None, release.wait, 20)
            occupied.set()
            return real_refusal(*args, **kwargs)

        monkeypatch.setattr(memory_crud, "append_size_refusal", occupy_the_worker)
        task = asyncio.create_task(
            mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
        )
        try:
            await occupied.wait()
            task.cancel()
            await asyncio.wait({task}, timeout=0.05)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await loop.run_in_executor(None, lambda: None)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        runs = await app.storage.maintenance_run_latest(kind="consolidate_apply", limit=1)
        assert len(runs) == 1 and runs[0]["status"] == "error"
        assert await app.storage.scratch_get("consolidation_groups") is not None
        assert _count_text_in_tree(mem_dir, unique) == 0

        monkeypatch.undo()
        retry = await mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
        assert retry.startswith("Consolidation applied for group 0."), retry
        assert _count_text_in_tree(mem_dir, unique) == 1


# --- A second call while the first one's append is still running (#4259) -------------
#
# #4198's compensation runs once the first append has landed. A retry, or any second
# call on the same scratch key, that starts before then read the entry unpromoted (or
# the preview still present) and appended it again. Both tools now hold a per-key lock
# from their read to their last mark, so the second call waits and then reads what the
# first one left.


class _SecondCall:
    """Observes a second call reaching the key lock (or, unfixed, the write core)."""

    def __init__(self, monkeypatch) -> None:
        from memtomem.server.tools import memory_crud

        self.core_entries = 0
        self.progressed = asyncio.Event()
        real_core = memory_crud._mem_add_core

        async def counting_core(*args, **kwargs):
            self.core_entries += 1
            if self.core_entries > 1:
                self.progressed.set()
            return await real_core(*args, **kwargs)

        monkeypatch.setattr(memory_crud, "_mem_add_core", counting_core)
        real_lock = getattr(AppContext, "get_scratch_key_lock", None)

        def observed_lock(app, key):
            lock = real_lock(app, key)
            if lock.locked():
                self.progressed.set()
            return lock

        if real_lock is not None:
            monkeypatch.setattr(AppContext, "get_scratch_key_lock", observed_lock)

    async def reached(self) -> None:
        await asyncio.wait_for(self.progressed.wait(), 10)


async def _settle(*tasks: asyncio.Task | None) -> None:
    """Cancel what is still running and wait a bounded time for every task to end."""
    live = [t for t in tasks if t is not None]
    for t in live:
        if not t.done():
            t.cancel()
    if not live:
        return
    done, pending = await asyncio.wait(live, timeout=20)
    for t in done:
        if not t.cancelled():
            t.exception()  # retrieved, so a failure here is not reported as unhandled
    assert not pending, f"{len(pending)} task(s) still running after cleanup"


async def _first_held_then_second(first, second, append: _HeldAppend, monkeypatch, *, cancel):
    """Run ``first`` until its append is held, start ``second``, then release both."""
    observed = _SecondCall(monkeypatch)
    t1 = asyncio.create_task(first)
    t2: asyncio.Task | None = None
    try:
        await append.reached()
        if cancel:
            t1.cancel()
            await asyncio.wait({t1}, timeout=0.05)
            assert not t1.done()
        t2 = asyncio.create_task(second)
        await observed.reached()
        assert observed.core_entries == 1, "the second call entered the write core"
        assert not t2.done()
        append.release.set()
        r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2, return_exceptions=True), timeout=20)
    finally:
        append.release.set()
        await _settle(t1, t2)
    return r1, r2


class TestScratchPromoteSecondCallWhileHeld:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [True, False], ids=["retry_after_cancel", "concurrent"])
    async def test_second_promote_waits_and_is_refused(self, tool_app, monkeypatch, cancel):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body promoted while another promote waits."
        await mem_scratch_set(key="held-k", value=unique, ctx=ctx)  # type: ignore[arg-type]

        r1, r2 = await _first_held_then_second(
            mem_scratch_promote(key="held-k", ctx=ctx),  # type: ignore[arg-type]
            mem_scratch_promote(key="held-k", ctx=ctx),  # type: ignore[arg-type]
            _HeldAppend(monkeypatch),
            monkeypatch,
            cancel=cancel,
        )

        if cancel:
            assert isinstance(r1, asyncio.CancelledError)
        else:
            assert isinstance(r1, str) and r1.startswith("Promoted 'held-k'"), r1
        assert isinstance(r2, str) and "already promoted" in r2, r2
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_promotes_to_different_files_are_serialised(self, tool_app, monkeypatch):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body aimed at two different files."
        await mem_scratch_set(key="two-files", value=unique, ctx=ctx)  # type: ignore[arg-type]

        r1, r2 = await _first_held_then_second(
            mem_scratch_promote(key="two-files", file="first.md", ctx=ctx),  # type: ignore[arg-type]
            mem_scratch_promote(key="two-files", file="second.md", ctx=ctx),  # type: ignore[arg-type]
            _HeldAppend(monkeypatch),
            monkeypatch,
            cancel=False,
        )

        assert isinstance(r1, str) and r1.startswith("Promoted 'two-files'"), r1
        assert isinstance(r2, str) and "already promoted" in r2, r2
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_value_replaced_while_waiting_is_not_promoted(self, tool_app, monkeypatch):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        old, new = "Scratch value the first call writes.", "Scratch value set while waiting."
        await mem_scratch_set(key="replaced", value=old, ctx=ctx)  # type: ignore[arg-type]

        append = _HeldAppend(monkeypatch)
        observed = _SecondCall(monkeypatch)
        t1 = asyncio.create_task(mem_scratch_promote(key="replaced", ctx=ctx))  # type: ignore[arg-type]
        t2: asyncio.Task | None = None
        try:
            await append.reached()
            t2 = asyncio.create_task(mem_scratch_promote(key="replaced", ctx=ctx))  # type: ignore[arg-type]
            await observed.reached()
            await mem_scratch_set(key="replaced", value=new, ctx=ctx)  # type: ignore[arg-type]
            append.release.set()
            r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=20)
        finally:
            append.release.set()
            await _settle(t1, t2)

        assert r1.startswith("Promoted 'replaced'"), r1
        assert "changed while this call waited" in r2, r2
        assert _count_text_in_tree(mem_dir, old) == 1
        assert _count_text_in_tree(mem_dir, new) == 0
        entry = await app.storage.scratch_get("replaced")
        assert entry is not None and entry["value"] == new and not entry["promoted"]

    @pytest.mark.asyncio
    async def test_call_cancelled_while_waiting_writes_nothing_and_frees_the_lock(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body whose promote is cancelled while it waits for the key."
        await mem_scratch_set(key="waiting", value=unique, ctx=ctx)  # type: ignore[arg-type]

        observed = _SecondCall(monkeypatch)
        lock = app.get_scratch_key_lock("waiting")
        await lock.acquire()
        waiter: asyncio.Task | None = None
        try:
            waiter = asyncio.create_task(mem_scratch_promote(key="waiting", ctx=ctx))  # type: ignore[arg-type]
            await observed.reached()
            waiter.cancel()
            await asyncio.wait({waiter}, timeout=5)
            assert waiter.cancelled()
        finally:
            if lock.locked():
                lock.release()
            await _settle(waiter)

        assert observed.core_entries == 0
        assert _count_text_in_tree(mem_dir, unique) == 0
        entry = await app.storage.scratch_get("waiting")
        assert entry is not None and not entry["promoted"]
        again = await asyncio.wait_for(
            mem_scratch_promote(key="waiting", ctx=ctx),  # type: ignore[arg-type]
            timeout=10,
        )
        assert again.startswith("Promoted 'waiting'"), again
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_key_given_as_a_number_shares_the_rows_lock(self, tool_app, monkeypatch):
        """``mem_do`` can pass ``1`` where another caller passes ``"1"``: one row, one lock."""
        from memtomem.server.tools.meta import mem_do
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body under a numeric key."
        await mem_scratch_set(key="1", value=unique, ctx=ctx)  # type: ignore[arg-type]

        r1, r2 = await _first_held_then_second(
            mem_scratch_promote(key="1", ctx=ctx),  # type: ignore[arg-type]
            mem_do(action="scratch_promote", params={"key": 1}, ctx=ctx),  # type: ignore[arg-type]
            _HeldAppend(monkeypatch),
            monkeypatch,
            cancel=False,
        )

        assert isinstance(r1, str) and r1.startswith("Promoted '1'"), r1
        assert isinstance(r2, str) and "already promoted" in r2, r2
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_connection_contexts_of_one_runtime_share_the_lock(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        comp, mem_dir = bm25_only_components
        owner = AppContext.from_components(comp)
        ctx_a = StubCtx(AppContext.from_runtime_owner(owner))
        ctx_b = StubCtx(AppContext.from_runtime_owner(owner))
        unique = "Scratch body promoted through two connections."
        await mem_scratch_set(key="two-conns", value=unique, ctx=ctx_a)  # type: ignore[arg-type]

        r1, r2 = await _first_held_then_second(
            mem_scratch_promote(key="two-conns", ctx=ctx_a),  # type: ignore[arg-type]
            mem_scratch_promote(key="two-conns", ctx=ctx_b),  # type: ignore[arg-type]
            _HeldAppend(monkeypatch),
            monkeypatch,
            cancel=False,
        )

        assert isinstance(r1, str) and r1.startswith("Promoted 'two-conns'"), r1
        assert isinstance(r2, str) and "already promoted" in r2, r2
        assert _count_text_in_tree(mem_dir, unique) == 1


class TestConsolidationApplySecondCallWhileHeld:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("cancel", [True, False], ids=["retry_after_cancel", "concurrent"])
    async def test_second_apply_waits_and_is_refused(self, tool_app, monkeypatch, cancel):
        from memtomem.server.tools.consolidation import mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await TestCancelledConsolidationApply._seed_preview(app, mem_dir)
        unique = "Consolidated summary written while another apply waits."

        r1, r2 = await _first_held_then_second(
            mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx),  # type: ignore[arg-type]
            mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx),  # type: ignore[arg-type]
            _HeldAppend(monkeypatch),
            monkeypatch,
            cancel=cancel,
        )

        if cancel:
            assert isinstance(r1, asyncio.CancelledError)
        else:
            assert isinstance(r1, str) and r1.startswith("Consolidation applied"), r1
        assert isinstance(r2, str) and r2.startswith("Error: run mem_consolidate first"), r2
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_preview_replaced_while_waiting_is_not_applied(self, tool_app, monkeypatch):
        from memtomem.server.tools.consolidation import mem_consolidate, mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await TestCancelledConsolidationApply._seed_preview(app, mem_dir)
        first, second = "Summary of the first scan.", "Summary queued against the first scan."

        append = _HeldAppend(monkeypatch)
        observed = _SecondCall(monkeypatch)
        t1 = asyncio.create_task(mem_consolidate_apply(group_id=0, summary=first, ctx=ctx))  # type: ignore[arg-type]
        t2: asyncio.Task | None = None
        try:
            await append.reached()
            t2 = asyncio.create_task(
                mem_consolidate_apply(group_id=0, summary=second, ctx=ctx)  # type: ignore[arg-type]
            )
            await observed.reached()
            other = mem_dir / "other.md"
            await app.storage.upsert_chunks(
                [
                    Chunk(
                        content=f"other chunk {i}",
                        metadata=ChunkMetadata(source_file=other),
                        embedding=[0.1] * 1024,
                    )
                    for i in range(2)
                ]
            )
            rescan = await mem_consolidate(min_group_size=2, source_filter="other.md", ctx=ctx)  # type: ignore[arg-type]
            assert "other chunk" in rescan
            new_preview = await app.storage.scratch_get("consolidation_groups")
            append.release.set()
            r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), timeout=20)
        finally:
            append.release.set()
            await _settle(t1, t2)

        assert r1.startswith("Consolidation applied"), r1
        assert "preview changed while this call waited" in r2, r2
        assert _count_text_in_tree(mem_dir, second) == 0
        kept = await app.storage.scratch_get("consolidation_groups")
        assert kept is not None and kept["value"] == new_preview["value"]


class TestConsolidationApplyExpiredWhileWaiting:
    @pytest.mark.asyncio
    async def test_preview_expiring_while_waiting_is_not_applied(self, tool_app, monkeypatch):
        from datetime import datetime, timedelta, timezone

        from memtomem.server.tools.consolidation import mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await TestCancelledConsolidationApply._seed_preview(app, mem_dir)
        unique = "Summary of a preview that expired while this call waited."
        observed = _SecondCall(monkeypatch)
        lock = app.get_scratch_key_lock("consolidation_groups")
        await lock.acquire()
        waiter: asyncio.Task | None = None
        try:
            waiter = asyncio.create_task(
                mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
            )
            await observed.reached()
            # The same preview, now past its expiry: the value comparison alone passes.
            entry = await app.storage.scratch_get("consolidation_groups")
            past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
            await app.storage.scratch_set("consolidation_groups", entry["value"], expires_at=past)
            lock.release()
            out = await asyncio.wait_for(waiter, timeout=10)
        finally:
            if lock.locked():
                lock.release()
            await _settle(waiter)

        assert "stale" in out, out
        assert observed.core_entries == 0
        assert _count_text_in_tree(mem_dir, unique) == 0
        assert await app.storage.scratch_get("consolidation_groups") is None


class TestScratchKeyLockRegistry:
    @pytest.mark.asyncio
    async def test_lock_is_shared_while_held_and_dropped_once_released(self, tool_app):
        import gc

        app, _ = tool_app
        lock = app.get_scratch_key_lock("k")
        async with lock:
            assert app.get_scratch_key_lock("k") is lock
            assert AppContext.from_runtime_owner(app).get_scratch_key_lock("k") is lock
        del lock
        gc.collect()
        assert "k" not in app._scratch_key_locks


# --- Compensation when another task holds the SQLite writer (#4275) ------------------


class _HeldWriter:
    """Holds ``storage.transaction(wait=5)`` in a background task until freed."""

    def __init__(self, storage) -> None:
        self._storage = storage
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def acquire(self) -> None:
        async def _hold() -> None:
            async with self._storage.transaction(wait=5):
                self.entered.set()
                await self.release.wait()

        self.task = asyncio.create_task(_hold())
        await asyncio.wait_for(self.entered.wait(), timeout=10)

    async def free(self) -> None:
        self.release.set()
        if self.task is not None:
            await asyncio.wait_for(self.task, timeout=10)


def _observe_writer_wait(storage, monkeypatch) -> asyncio.Event:
    waiting = asyncio.Event()
    real_wait = storage._wait_for_writer_idle

    async def observed(*args, **kwargs):
        waiting.set()
        return await real_wait(*args, **kwargs)

    monkeypatch.setattr(storage, "_wait_for_writer_idle", observed)
    return waiting


class TestCompensationWithHeldWriter:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("repeat_cancel", [False, True], ids=["once", "repeated_cancel"])
    async def test_scratch_promote_waits_for_writer_under_budget(
        self, tool_app, monkeypatch, repeat_cancel
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body promoted once while writer is held briefly."
        await mem_scratch_set(key="held-under", value=unique, ctx=ctx)  # type: ignore[arg-type]

        append = _HeldAppend(monkeypatch)
        observed = _SecondCall(monkeypatch)
        waiting = _observe_writer_wait(app.storage, monkeypatch)
        writer = _HeldWriter(app.storage)

        t1 = asyncio.create_task(mem_scratch_promote(key="held-under", ctx=ctx))  # type: ignore[arg-type]
        t2: asyncio.Task | None = None
        try:
            await append.reached()
            t1.cancel()
            await asyncio.wait({t1}, timeout=0.05)
            t2 = asyncio.create_task(mem_scratch_promote(key="held-under", ctx=ctx))  # type: ignore[arg-type]
            await observed.reached()
            await writer.acquire()
            append.release.set()
            await asyncio.wait_for(waiting.wait(), timeout=10)
            await asyncio.sleep(0.02)
            assert not t1.done()
            if repeat_cancel:
                t1.cancel("second")
                await asyncio.sleep(0.01)
                t1.cancel("third")
                await asyncio.sleep(0.01)
                assert not t1.done()
            await writer.free()
            r1, r2 = await asyncio.wait_for(
                asyncio.gather(t1, t2, return_exceptions=True), timeout=20
            )
        finally:
            append.release.set()
            await writer.free()
            await _settle(t1, t2)

        assert isinstance(r1, asyncio.CancelledError)
        assert isinstance(r2, str) and "already promoted" in r2, r2
        entry = await app.storage.scratch_get("held-under")
        assert entry is not None and entry["promoted"]
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_scratch_promote_writer_past_wait_refuses_queued_retry_and_resets_on_new_set(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        monkeypatch.setattr("memtomem.storage.mixins.scratch.WRITER_WAIT_S", 0.1)
        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body promoted once when writer exceeds wait."
        await mem_scratch_set(key="held-past", value=unique, ctx=ctx)  # type: ignore[arg-type]

        append = _HeldAppend(monkeypatch)
        observed = _SecondCall(monkeypatch)
        writer = _HeldWriter(app.storage)

        t1 = asyncio.create_task(mem_scratch_promote(key="held-past", ctx=ctx))  # type: ignore[arg-type]
        t2: asyncio.Task | None = None
        try:
            await append.reached()
            t1.cancel()
            await asyncio.wait({t1}, timeout=0.05)
            t2 = asyncio.create_task(mem_scratch_promote(key="held-past", ctx=ctx))  # type: ignore[arg-type]
            await observed.reached()
            await writer.acquire()
            append.release.set()
            r1, r2 = await asyncio.wait_for(
                asyncio.gather(t1, t2, return_exceptions=True), timeout=20
            )
        finally:
            append.release.set()
            await writer.free()
            await _settle(t1, t2)

        assert isinstance(r1, asyncio.CancelledError)
        assert isinstance(r2, str) and "could not be marked promoted" in r2, r2
        assert _count_text_in_tree(mem_dir, unique) == 1

        # Subsequent retry after writer is freed still refuses.
        retry = await mem_scratch_promote(key="held-past", ctx=ctx)  # type: ignore[arg-type]
        assert "could not be marked promoted" in retry, retry
        assert _count_text_in_tree(mem_dir, unique) == 1

        # Overwriting with mem_scratch_set clears the uncertain marker.
        replacement = "Replacement scratch body after uncertain promote."
        await mem_scratch_set(key="held-past", value=replacement, ctx=ctx)  # type: ignore[arg-type]
        promoted = await mem_scratch_promote(key="held-past", ctx=ctx)  # type: ignore[arg-type]
        assert promoted.startswith("Promoted 'held-past'"), promoted
        assert _count_text_in_tree(mem_dir, replacement) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("repeat_cancel", [False, True], ids=["once", "repeated_cancel"])
    async def test_consolidate_apply_waits_for_writer_under_budget(
        self, tool_app, monkeypatch, repeat_cancel
    ):
        from memtomem.server.tools.consolidation import mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await TestCancelledConsolidationApply._seed_preview(app, mem_dir)
        unique = "Consolidated summary written once while writer held briefly."

        append = _HeldAppend(monkeypatch)
        observed = _SecondCall(monkeypatch)
        waiting = _observe_writer_wait(app.storage, monkeypatch)
        writer = _HeldWriter(app.storage)

        t1 = asyncio.create_task(mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx))  # type: ignore[arg-type]
        t2: asyncio.Task | None = None
        try:
            await append.reached()
            t1.cancel()
            await asyncio.wait({t1}, timeout=0.05)
            t2 = asyncio.create_task(mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx))  # type: ignore[arg-type]
            await observed.reached()
            await writer.acquire()
            append.release.set()
            await asyncio.wait_for(waiting.wait(), timeout=10)
            await asyncio.sleep(0.02)
            assert not t1.done()
            if repeat_cancel:
                t1.cancel("second")
                await asyncio.sleep(0.01)
                t1.cancel("third")
                await asyncio.sleep(0.01)
                assert not t1.done()
            await writer.free()
            r1, r2 = await asyncio.wait_for(
                asyncio.gather(t1, t2, return_exceptions=True), timeout=20
            )
        finally:
            append.release.set()
            await writer.free()
            await _settle(t1, t2)

        assert isinstance(r1, asyncio.CancelledError)
        assert isinstance(r2, str) and r2.startswith("Error: run mem_consolidate first"), r2
        runs = await app.storage.maintenance_run_latest(kind="consolidate_apply", limit=1)
        assert len(runs) == 1 and runs[0]["status"] == "error"
        assert await app.storage.scratch_get("consolidation_groups") is None
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_consolidate_apply_writer_past_wait_refuses_queued_retry(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.consolidation import mem_consolidate, mem_consolidate_apply

        monkeypatch.setattr("memtomem.storage.mixins.scratch.WRITER_WAIT_S", 0.1)
        monkeypatch.setattr("memtomem.storage.mixins.maintenance_runs.WRITER_WAIT_S", 0.1)
        app, mem_dir = tool_app
        ctx = await TestCancelledConsolidationApply._seed_preview(app, mem_dir)
        unique = "Consolidated summary written once when writer exceeds wait."

        append = _HeldAppend(monkeypatch)
        observed = _SecondCall(monkeypatch)
        writer = _HeldWriter(app.storage)

        t1 = asyncio.create_task(mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx))  # type: ignore[arg-type]
        t2: asyncio.Task | None = None
        try:
            await append.reached()
            t1.cancel()
            await asyncio.wait({t1}, timeout=0.05)
            t2 = asyncio.create_task(mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx))  # type: ignore[arg-type]
            await observed.reached()
            await writer.acquire()
            append.release.set()
            r1, r2 = await asyncio.wait_for(
                asyncio.gather(t1, t2, return_exceptions=True), timeout=20
            )
        finally:
            append.release.set()
            await writer.free()
            await _settle(t1, t2)

        assert isinstance(r1, asyncio.CancelledError)
        assert isinstance(r2, str) and "could not be discarded" in r2, r2
        assert _count_text_in_tree(mem_dir, unique) == 1

        # Subsequent retry after writer is freed still refuses.
        retry = await mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
        assert "could not be discarded" in retry, retry
        assert _count_text_in_tree(mem_dir, unique) == 1

        # A fresh mem_consolidate scan replaces the preview and clears the marker.
        rescan = await mem_consolidate(min_group_size=2, ctx=ctx)  # type: ignore[arg-type]
        assert "original chunk" in rescan
        second_summary = "Consolidated summary from fresh scan."
        applied = await mem_consolidate_apply(group_id=0, summary=second_summary, ctx=ctx)  # type: ignore[arg-type]
        assert applied.startswith("Consolidation applied"), applied
        assert _count_text_in_tree(mem_dir, second_summary) == 1

    @pytest.mark.asyncio
    async def test_consolidate_apply_expired_preview_waits_for_key_lock_before_dropping(
        self, tool_app, monkeypatch
    ):
        from datetime import datetime, timedelta, timezone

        from memtomem.server.tools.consolidation import mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await TestCancelledConsolidationApply._seed_preview(app, mem_dir)
        entry = await app.storage.scratch_get("consolidation_groups")
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
        await app.storage.scratch_set("consolidation_groups", entry["value"], expires_at=past)

        lock = app.get_scratch_key_lock("consolidation_groups")
        await lock.acquire()
        observed = _SecondCall(monkeypatch)
        t: asyncio.Task | None = None
        try:
            t = asyncio.create_task(
                mem_consolidate_apply(group_id=0, summary="never written", ctx=ctx)  # type: ignore[arg-type]
            )
            await observed.reached()
            await asyncio.sleep(0.02)
            assert not t.done()
            # Not dropped while the lock is held by another apply.
            assert await app.storage.scratch_get("consolidation_groups") is not None
            lock.release()
            out = await asyncio.wait_for(t, timeout=10)
        finally:
            if lock.locked():
                lock.release()
            await _settle(t)

        assert "stale" in out, out
        assert await app.storage.scratch_get("consolidation_groups") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("repeat_cancel", [False, True], ids=["once", "repeated_cancel"])
    async def test_candidate_review_quarantine_waits_for_writer_under_budget(
        self, tool_app, monkeypatch, repeat_cancel
    ):
        from memtomem.server.tools.formation import mem_candidate_review

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Candidate body quarantined while writer held briefly."
        cid = await TestCancelledCandidateApproval._propose(ctx, unique, f"w-under-{repeat_cancel}")

        append = _HeldAppend(monkeypatch)
        waiting = _observe_writer_wait(app.storage, monkeypatch)
        writer = _HeldWriter(app.storage)

        t1 = asyncio.create_task(
            mem_candidate_review(candidate_id=cid, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        try:
            await append.reached()
            t1.cancel()
            await asyncio.wait({t1}, timeout=0.05)
            await writer.acquire()
            append.release.set()
            await asyncio.wait_for(waiting.wait(), timeout=10)
            await asyncio.sleep(0.02)
            assert not t1.done()
            if repeat_cancel:
                t1.cancel("second")
                await asyncio.sleep(0.01)
                t1.cancel("third")
                await asyncio.sleep(0.01)
                assert not t1.done()
            await writer.free()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(t1, timeout=10)
        finally:
            append.release.set()
            await writer.free()
            await _settle(t1)

        row = await app.storage.get_memory_candidate(cid)
        assert row is not None and row["status"] == "write_uncertain"
        retry = json.loads(
            await mem_candidate_review(candidate_id=cid, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        assert retry["ok"] is False
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_candidate_review_quarantine_writer_past_wait_blocks_retry(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.formation import mem_candidate_review

        monkeypatch.setattr("memtomem.storage.mixins.formation.WRITER_WAIT_S", 0.1)
        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Candidate body written once when quarantine writer wait times out."
        cid = await TestCancelledCandidateApproval._propose(ctx, unique, "w-past")

        append = _HeldAppend(monkeypatch)
        writer = _HeldWriter(app.storage)

        t1 = asyncio.create_task(
            mem_candidate_review(candidate_id=cid, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        try:
            await append.reached()
            t1.cancel()
            await asyncio.wait({t1}, timeout=0.05)
            await writer.acquire()
            append.release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(t1, timeout=10)
        finally:
            append.release.set()
            await writer.free()
            await _settle(t1)

        row = await app.storage.get_memory_candidate(cid)
        assert row is not None and row["status"] == "writing"
        retry = json.loads(
            await mem_candidate_review(candidate_id=cid, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        assert retry["ok"] is False
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("repeat_cancel", [False, True], ids=["once", "repeated_cancel"])
    async def test_candidate_review_release_waits_for_writer_under_budget(
        self, tool_app, monkeypatch, repeat_cancel
    ):
        from memtomem.server.tools import memory_crud
        from memtomem.server.tools.formation import mem_candidate_review

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Candidate body cancelled before append while writer held briefly."
        cid = await TestCancelledCandidateApproval._propose(ctx, unique, f"rel-{repeat_cancel}")

        ready_to_cancel = asyncio.Event()
        proceed = asyncio.Event()
        real_append_settled = memory_crud._append_settled

        async def paused_before_append(*args, **kwargs):
            ready_to_cancel.set()
            await proceed.wait()
            return await real_append_settled(*args, **kwargs)

        monkeypatch.setattr(memory_crud, "_append_settled", paused_before_append)
        waiting = _observe_writer_wait(app.storage, monkeypatch)
        writer = _HeldWriter(app.storage)

        t1 = asyncio.create_task(
            mem_candidate_review(candidate_id=cid, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        try:
            await asyncio.wait_for(ready_to_cancel.wait(), timeout=10)
            await writer.acquire()
            t1.cancel()
            await asyncio.wait_for(waiting.wait(), timeout=10)
            await asyncio.sleep(0.02)
            assert not t1.done()
            if repeat_cancel:
                t1.cancel("second")
                await asyncio.sleep(0.01)
                t1.cancel("third")
                await asyncio.sleep(0.01)
                assert not t1.done()
            await writer.free()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(t1, timeout=10)
        finally:
            proceed.set()
            await writer.free()
            await _settle(t1)

        row = await app.storage.get_memory_candidate(cid)
        assert row is not None and row["status"] == "pending"
        assert _count_text_in_tree(mem_dir, unique) == 0

        monkeypatch.undo()
        retry = json.loads(
            await mem_candidate_review(candidate_id=cid, decision="approve", ctx=ctx)  # type: ignore[arg-type]
        )
        assert retry["ok"] is True and retry["status"] == "approved"
        assert _count_text_in_tree(mem_dir, unique) == 1
