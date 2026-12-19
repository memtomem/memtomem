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

    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["task_cancel", "anyio_scope"])
    async def test_retry_while_cancelled_append_is_running_refuses_and_does_not_duplicate(
        self, tool_app, monkeypatch, via
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body claimed before append."
        await mem_scratch_set(key="promote-k", value=unique, ctx=ctx)  # type: ignore[arg-type]

        append = _HeldAppend(monkeypatch)
        call = _CancelledCall(mem_scratch_promote(key="promote-k", ctx=ctx), via)  # type: ignore[arg-type]
        try:
            await append.reached()
            call.cancel()
            await asyncio.wait({call.task}, timeout=0.05)
            assert not call.task.done()

            # A retry started while the first append is still running must be
            # refused immediately instead of seeing the key unpromoted.
            retry = await mem_scratch_promote(key="promote-k", ctx=ctx)  # type: ignore[arg-type]
            assert retry.startswith("Error:") and "already in progress" in retry

            append.release.set()
            with pytest.raises(asyncio.CancelledError):
                await call.task
        finally:
            append.release.set()
            await asyncio.gather(call.task, return_exceptions=True)

        entry = await app.storage.scratch_get("promote-k")
        assert entry is not None and entry["promoted"] and not entry["claimed"]
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_concurrent_promote_past_initial_read_refuses_second_and_writes_once(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body concurrent promote race."
        await mem_scratch_set(key="promote-race", value=unique, ctx=ctx)  # type: ignore[arg-type]

        real_get = app.storage.scratch_get
        both_read = asyncio.Event()
        reads = 0

        async def sync_initial_read(key: str):
            nonlocal reads
            entry = await real_get(key)
            reads += 1
            if reads == 2:
                both_read.set()
            elif reads == 1:
                await asyncio.wait_for(both_read.wait(), timeout=5)
            return entry

        monkeypatch.setattr(app.storage, "scratch_get", sync_initial_read)
        append = _HeldAppend(monkeypatch)

        first_task = asyncio.create_task(
            mem_scratch_promote(key="promote-race", file=str(mem_dir / "a.md"), ctx=ctx)  # type: ignore[arg-type]
        )
        second_task = asyncio.create_task(
            mem_scratch_promote(key="promote-race", file=str(mem_dir / "b.md"), ctx=ctx)  # type: ignore[arg-type]
        )
        try:
            await append.reached()
            monkeypatch.setattr(app.storage, "scratch_get", real_get)
            done, pending = await asyncio.wait({first_task, second_task}, timeout=2.0)
            assert len(done) == 1 and len(pending) == 1
            loser_reply = next(iter(done)).result()
            assert loser_reply.startswith("Error:") and "already in progress" in loser_reply

            append.release.set()
            winner_reply = await next(iter(pending))
            assert winner_reply.startswith("Promoted 'promote-race'")
        finally:
            append.release.set()
            await asyncio.gather(first_task, second_task, return_exceptions=True)

        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_pre_append_failure_after_claim_releases_key_for_retry(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.scratch import mem_scratch_promote, mem_scratch_set
        from memtomem.source_provenance import AppendRefusedError
        from memtomem.tools import memory_writer

        app, mem_dir = tool_app
        ctx = StubCtx(app)
        unique = "Scratch body released on pre-append failure."
        await mem_scratch_set(key="promote-rel", value=unique, ctx=ctx)  # type: ignore[arg-type]

        real_append = memory_writer.append_entry

        def fail_before_writing(*args, **kwargs):
            raise AppendRefusedError("refused before write")

        monkeypatch.setattr(memory_writer, "append_entry", fail_before_writing)
        refusal = await mem_scratch_promote(key="promote-rel", ctx=ctx)  # type: ignore[arg-type]
        assert "refused before write" in refusal

        entry = await app.storage.scratch_get("promote-rel")
        assert entry is not None and not entry["promoted"] and not entry["claimed"]
        assert _count_text_in_tree(mem_dir, unique) == 0

        monkeypatch.setattr(memory_writer, "append_entry", real_append)
        retry = await mem_scratch_promote(key="promote-rel", ctx=ctx)  # type: ignore[arg-type]
        assert retry.startswith("Promoted 'promote-rel'")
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

    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["task_cancel", "anyio_scope"])
    async def test_retry_while_cancelled_append_is_running_refuses_and_does_not_duplicate(
        self, tool_app, monkeypatch, via
    ):
        from memtomem.server.tools.consolidation import mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await self._seed_preview(app, mem_dir)
        unique = "Consolidated summary claimed before append."

        append = _HeldAppend(monkeypatch)
        call = _CancelledCall(
            mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx),  # type: ignore[arg-type]
            via,
        )
        try:
            await append.reached()
            call.cancel()
            await asyncio.wait({call.task}, timeout=0.05)
            assert not call.task.done()

            # A retry started while the first append is still running must see
            # the preview claimed and refuse immediately.
            retry = await mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
            assert retry.startswith("Error:") and "already in progress" in retry

            append.release.set()
            with pytest.raises(asyncio.CancelledError):
                await call.task
        finally:
            append.release.set()
            await asyncio.gather(call.task, return_exceptions=True)

        runs = await app.storage.maintenance_run_latest(kind="consolidate_apply", limit=2)
        assert len(runs) == 1 and runs[0]["status"] == "error"
        assert await app.storage.scratch_get("consolidation_groups") is None
        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_concurrent_apply_past_initial_read_refuses_second_and_writes_once(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.consolidation import mem_consolidate_apply

        app, mem_dir = tool_app
        ctx = await self._seed_preview(app, mem_dir)
        unique = "Consolidated summary concurrent apply race."

        real_get = app.storage.scratch_get
        both_read = asyncio.Event()
        reads = 0

        async def sync_initial_read(key: str):
            nonlocal reads
            entry = await real_get(key)
            if key == "consolidation_groups" and reads < 2:
                reads += 1
                if reads == 2:
                    both_read.set()
                else:
                    await asyncio.wait_for(both_read.wait(), timeout=5)
            return entry

        monkeypatch.setattr(app.storage, "scratch_get", sync_initial_read)
        append = _HeldAppend(monkeypatch)

        first_task = asyncio.create_task(
            mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
        )
        second_task = asyncio.create_task(
            mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
        )
        try:
            await append.reached()
            monkeypatch.setattr(app.storage, "scratch_get", real_get)
            done, pending = await asyncio.wait({first_task, second_task}, timeout=2.0)
            assert len(done) == 1 and len(pending) == 1
            loser_reply = next(iter(done)).result()
            assert loser_reply.startswith("Error:") and "already in progress" in loser_reply

            append.release.set()
            winner_reply = await next(iter(pending))
            assert winner_reply.startswith("Consolidation applied for group 0.")
        finally:
            append.release.set()
            await asyncio.gather(first_task, second_task, return_exceptions=True)

        assert _count_text_in_tree(mem_dir, unique) == 1

    @pytest.mark.asyncio
    async def test_pre_append_failure_after_claim_releases_preview_for_retry(
        self, tool_app, monkeypatch
    ):
        from memtomem.server.tools.consolidation import mem_consolidate_apply
        from memtomem.source_provenance import AppendRefusedError
        from memtomem.tools import memory_writer

        app, mem_dir = tool_app
        ctx = await self._seed_preview(app, mem_dir)
        unique = "Consolidated summary released on pre-append failure."

        real_append = memory_writer.append_entry

        def fail_before_writing(*args, **kwargs):
            raise AppendRefusedError("refused before write")

        monkeypatch.setattr(memory_writer, "append_entry", fail_before_writing)
        refusal = await mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
        assert "refused before write" in refusal

        preview = await app.storage.scratch_get("consolidation_groups")
        assert preview is not None and not preview["claimed"]
        assert _count_text_in_tree(mem_dir, unique) == 0

        monkeypatch.setattr(memory_writer, "append_entry", real_append)
        retry = await mem_consolidate_apply(group_id=0, summary=unique, ctx=ctx)  # type: ignore[arg-type]
        assert retry.startswith("Consolidation applied for group 0."), retry
        assert _count_text_in_tree(mem_dir, unique) == 1
