"""Regression tests for cancelled locked memory-file writes (#4038).

Every async memory-file write (forward or rollback) runs on a worker thread
inside a file lock. Cancelling the awaiting task must wait for a running
worker thread before unwinding the lock span, so another writer or index pass
cannot acquire the lock mid-write.
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import anyio
import pytest

from helpers import StubCtx
from memtomem.context._atomic import async_memory_file_lock
from memtomem.indexing.engine import PrivacyRejection
from memtomem.server.context import AppContext
from memtomem.server.tools._provenance import PROVENANCE_KIND


class _HeldWorker:
    """Holds a monkeypatched sync worker function in its thread until released."""

    def __init__(self, monkeypatch, target: object, attr: str) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        real = getattr(target, attr)

        def held(*args, **kwargs):
            self.entered.set()
            assert self.release.wait(20), f"the test never released {attr}"
            return real(*args, **kwargs)

        monkeypatch.setattr(target, attr, held)

    async def reached(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, 10), "worker was never reached"


class _CancelledCall:
    """A coroutine in a task, cancelled once or via an ``anyio.CancelScope``."""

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


def _patch_cli_components(monkeypatch, comp) -> None:
    @asynccontextmanager
    async def fake_cli_components(*_args, **_kwargs):
        yield comp

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_cli_components)


async def _assert_lock_held_until_released(
    call: _CancelledCall,
    worker: _HeldWorker,
    target: Path,
    *,
    extra_check: Callable[[], None] | None = None,
) -> None:
    """Cancel *call* while *worker* is paused and verify *target* stays locked."""
    try:
        await worker.reached()
        call.cancel()
        await asyncio.wait({call.task}, timeout=0.1)
        assert not call.task.done()
        if extra_check is not None:
            extra_check()
        # A second writer/indexer trying to take the lock must time out while
        # the worker thread is still active inside the lock span.
        with pytest.raises(TimeoutError):
            async with async_memory_file_lock(target, timeout=0.05):
                pass
        worker.release.set()
        with pytest.raises(asyncio.CancelledError):
            await call.task
    finally:
        worker.release.set()
        await asyncio.gather(call.task, return_exceptions=True)

    # Once settled and unwound, the lock is free again.
    async with async_memory_file_lock(target, timeout=1.0):
        pass


async def _seed_note(
    app: AppContext, mem_dir: Path, *, filename: str = "note.md"
) -> tuple[Path, str]:
    from memtomem.server.tools.memory_crud import mem_add

    reply = await mem_add(
        content="Initial body content.",
        title="Original Title",
        file=filename,
        ctx=StubCtx(app),  # type: ignore[arg-type]
    )
    assert reply.startswith("Memory added"), reply
    path = mem_dir / filename
    rows = app.storage._get_db().execute("SELECT id, source_file FROM chunks").fetchall()
    matching = [row[0] for row in rows if Path(row[1]).resolve() == path.resolve()]
    assert len(matching) == 1
    return path, str(matching[0])


async def _seed_candidate(storage, *, session_id: str, content: str) -> str:
    await storage.create_session(session_id, "planner", "default", {})
    candidate_id = str(uuid4())
    now = datetime.now(timezone.utc)
    inserted = await storage.add_memory_candidate(
        {
            "id": candidate_id,
            "session_id": session_id,
            "kind": "decision",
            "operation": "create",
            "destination": "daily",
            "content": content,
            "confidence": 0.9,
            "extractor_version": "test-v1",
            "fingerprint": f"fp-{candidate_id}",
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(days=7)).isoformat(),
        }
    )
    assert inserted
    return candidate_id


@pytest.fixture
async def tool_app(bm25_only_components):
    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    return app, mem_dir


class TestMcpRewriteCancellation:
    """MCP ``mem_edit`` / ``mem_delete`` forward rewrite and rollback (#4038)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["task_cancel", "anyio_scope"])
    @pytest.mark.parametrize("op", ["edit", "delete"])
    async def test_cancel_during_rewrite_holds_lock_and_flags_session(
        self, tool_app, monkeypatch, op, via
    ):
        from memtomem.server.tools import memory_crud
        from memtomem.server.tools.memory_crud import mem_delete, mem_edit
        from memtomem.tools import memory_writer

        app, mem_dir = tool_app
        path, chunk_id = await _seed_note(app, mem_dir)

        session_id = "sess-rewrite-cancel"
        await app.storage.create_session(
            session_id, "planner", "default", {"provenance": PROVENANCE_KIND}
        )
        app.current_session_id = session_id

        invalidated: list[None] = []
        real_invalidate = app.search_pipeline.invalidate_cache

        def spy_invalidate() -> None:
            invalidated.append(None)
            real_invalidate()

        monkeypatch.setattr(app.search_pipeline, "invalidate_cache", spy_invalidate)

        attr = "replace_chunk_body" if op == "edit" else "remove_lines"
        worker = _HeldWorker(monkeypatch, memory_writer, attr)
        coro = (
            mem_edit(chunk_id=chunk_id, new_content="Updated body.", ctx=StubCtx(app))  # type: ignore[arg-type]
            if op == "edit"
            else mem_delete(chunk_id=chunk_id, ctx=StubCtx(app))  # type: ignore[arg-type]
        )
        call = _CancelledCall(coro, via)

        # Hold L1 lock verification inside the pause window as well.
        await _assert_lock_held_until_released(
            call,
            worker,
            path,
            extra_check=lambda: assert_l1_locked(app, path),
        )
        assert not app.get_memory_file_lock(path).locked()
        assert invalidated
        text = path.read_text(encoding="utf-8")
        if op == "edit":
            assert "Updated body." in text
        else:
            assert "Initial body content." not in text
        session = await app.storage.get_session(session_id)
        assert session is not None
        assert session["metadata"].get("provenance_incomplete") is True
        assert session_id not in app._untracked_in_flight
        # Ensure memory_crud still exposes _append_settled cleanly.
        assert hasattr(memory_crud, "_append_settled")

    @pytest.mark.asyncio
    async def test_cancel_during_rollback_holds_lock_until_restored(self, tool_app, monkeypatch):
        from memtomem.server.tools.memory_crud import mem_edit
        from memtomem.server.tools import memory_crud

        app, mem_dir = tool_app
        path, chunk_id = await _seed_note(app, mem_dir)
        before = path.read_text(encoding="utf-8")

        async def reject_after_write(*_args, **_kwargs):
            raise PrivacyRejection(path=path, hit_count=1, scope="user", decision="blocked")

        monkeypatch.setattr(app.index_engine, "index_file", reject_after_write)
        worker = _HeldWorker(monkeypatch, memory_crud, "restore_pre_image_quietly")
        call = _CancelledCall(
            mem_edit(chunk_id=chunk_id, new_content="Updated body.", ctx=StubCtx(app)),  # type: ignore[arg-type]
            "anyio_scope",
        )
        await _assert_lock_held_until_released(
            call,
            worker,
            path,
            extra_check=lambda: assert_l1_locked(app, path),
        )
        assert path.read_text(encoding="utf-8") == before

    @pytest.mark.asyncio
    async def test_queued_rewrite_cancelled_before_start_is_dropped(self, tool_app, monkeypatch):
        from memtomem.server.tools.memory_crud import mem_edit
        from memtomem.tools import memory_writer

        app, mem_dir = tool_app
        path, chunk_id = await _seed_note(app, mem_dir)
        before = path.read_text(encoding="utf-8")

        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        occupied = asyncio.Event()
        real_preflight = app.index_engine.preflight_mutation

        def occupy_worker(*args, **kwargs):
            # Queue a blocker behind preflight, before mutate is submitted.
            loop.run_in_executor(None, release.wait, 20)
            occupied.set()
            return real_preflight(*args, **kwargs)

        called: list[None] = []
        real_replace = memory_writer.replace_chunk_body

        def spy_replace(*args, **kwargs):
            called.append(None)
            return real_replace(*args, **kwargs)

        monkeypatch.setattr(app.index_engine, "preflight_mutation", occupy_worker)
        monkeypatch.setattr(memory_writer, "replace_chunk_body", spy_replace)

        task = asyncio.create_task(
            mem_edit(chunk_id=chunk_id, new_content="Should not land.", ctx=StubCtx(app))  # type: ignore[arg-type]
        )
        try:
            await asyncio.wait_for(occupied.wait(), timeout=10)
            await asyncio.sleep(0.02)
            task.cancel()
            await asyncio.wait({task}, timeout=0.05)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await loop.run_in_executor(None, lambda: None)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert called == []
        assert path.read_text(encoding="utf-8") == before


def assert_l1_locked(app: AppContext, path: Path) -> None:
    assert app.get_memory_file_lock(path).locked()


class TestWebRewriteAndDeleteCancellation:
    """Web ``PATCH /api/chunks/{id}`` and ``DELETE /api/chunks/{id}`` (#4038)."""

    @pytest.mark.asyncio
    async def test_web_edit_cancel_during_mutate_holds_lock_and_invalidates(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.web.routes import chunks as chunks_route
        from memtomem.web.schemas.sources import EditRequest

        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        path, chunk_id = await _seed_note(app, mem_dir)

        invalidated: list[None] = []
        monkeypatch.setattr(
            comp.search_pipeline, "invalidate_cache", lambda: invalidated.append(None)
        )
        worker = _HeldWorker(monkeypatch, chunks_route, "replace_chunk_body")
        call = _CancelledCall(
            chunks_route.edit_chunk(
                UUID(chunk_id),
                EditRequest(new_content="Web edited body."),
                storage=comp.storage,
                index_engine=comp.index_engine,
                search_pipeline=comp.search_pipeline,
                config=comp.config,
            ),
            "task_cancel",
        )
        await _assert_lock_held_until_released(call, worker, path)
        assert "Web edited body." in path.read_text(encoding="utf-8")
        assert invalidated

    @pytest.mark.asyncio
    async def test_web_edit_cancel_during_rollback_holds_lock(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.tools import memory_mutation
        from memtomem.web.routes.chunks import edit_chunk
        from memtomem.web.schemas.sources import EditRequest

        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        path, chunk_id = await _seed_note(app, mem_dir)
        before = path.read_text(encoding="utf-8")

        async def reject(*_args, **_kwargs):
            raise PrivacyRejection(path=path, hit_count=1, scope="user", decision="blocked")

        monkeypatch.setattr(comp.index_engine, "index_file", reject)
        worker = _HeldWorker(monkeypatch, memory_mutation, "restore_pre_image_quietly")
        call = _CancelledCall(
            edit_chunk(
                UUID(chunk_id),
                EditRequest(new_content="Web edited body."),
                storage=comp.storage,
                index_engine=comp.index_engine,
                search_pipeline=comp.search_pipeline,
                config=comp.config,
            ),
            "task_cancel",
        )
        await _assert_lock_held_until_released(call, worker, path)
        assert path.read_text(encoding="utf-8") == before

    @pytest.mark.asyncio
    async def test_web_delete_cancel_during_remove_holds_lock_and_invalidates(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.web.routes import chunks as chunks_route

        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        path, chunk_id = await _seed_note(app, mem_dir)

        invalidated: list[None] = []
        monkeypatch.setattr(
            comp.search_pipeline, "invalidate_cache", lambda: invalidated.append(None)
        )
        worker = _HeldWorker(monkeypatch, chunks_route, "remove_lines")
        call = _CancelledCall(
            chunks_route.delete_chunk(
                UUID(chunk_id),
                confirm_project_shared=False,
                storage=comp.storage,
                index_engine=comp.index_engine,
                config=comp.config,
                search_pipeline=comp.search_pipeline,
            ),
            "task_cancel",
        )
        await _assert_lock_held_until_released(call, worker, path)
        assert "Initial body content." not in path.read_text(encoding="utf-8")
        assert invalidated

    @pytest.mark.asyncio
    async def test_web_delete_cancel_during_rollback_holds_lock(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.web.routes import chunks as chunks_route

        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        path, chunk_id = await _seed_note(app, mem_dir)
        before = path.read_text(encoding="utf-8")

        async def reject(*_args, **_kwargs):
            raise PrivacyRejection(path=path, hit_count=1, scope="user", decision="blocked")

        monkeypatch.setattr(comp.index_engine, "index_file", reject)
        worker = _HeldWorker(monkeypatch, chunks_route, "restore_pre_image_quietly")
        call = _CancelledCall(
            chunks_route.delete_chunk(
                UUID(chunk_id),
                confirm_project_shared=False,
                storage=comp.storage,
                index_engine=comp.index_engine,
                config=comp.config,
                search_pipeline=comp.search_pipeline,
            ),
            "task_cancel",
        )
        await _assert_lock_held_until_released(call, worker, path)
        assert path.read_text(encoding="utf-8") == before


class TestCliAndWebAppendCancellation:
    """CLI ``mm add``, CLI ``mm review``, Web ``POST /api/add``, Web scratch promote (#4038)."""

    @pytest.mark.asyncio
    async def test_cli_add_cancel_during_append_holds_lock(self, bm25_only_components, monkeypatch):
        from memtomem.cli import memory as cli_memory
        from memtomem.tools import memory_writer

        comp, mem_dir = bm25_only_components
        _patch_cli_components(monkeypatch, comp)
        target = mem_dir / "cli-note.md"

        worker = _HeldWorker(monkeypatch, memory_writer, "append_entry")
        call = _CancelledCall(
            cli_memory._add(
                content="CLI note body.",
                title="CLI Note",
                tags=[],
                file_name="cli-note.md",
            ),
            "task_cancel",
        )
        await _assert_lock_held_until_released(call, worker, target)
        assert "CLI note body." in target.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_cli_review_approve_cancel_holds_lock_and_quarantines(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.cli import review_cmd
        from memtomem.tools import memory_writer

        comp, mem_dir = bm25_only_components
        _patch_cli_components(monkeypatch, comp)

        candidate_id = await _seed_candidate(
            comp.storage,
            session_id="sess-review-cli",
            content="CLI approval body written once.",
        )

        worker = _HeldWorker(monkeypatch, memory_writer, "append_entry")
        call = _CancelledCall(
            review_cmd._decide(candidate_id, "approved", "cli-test", "ok"),
            "task_cancel",
        )
        try:
            await worker.reached()
            call.cancel()
            await asyncio.wait({call.task}, timeout=0.1)
            assert not call.task.done()
            # The daily file hasn't been created yet while held inside
            # append_entry, so probe the lock on the expected daily filename via
            # its sidecar.
            locks = list(mem_dir.glob(".*.md.lock"))
            assert len(locks) == 1
            expected_target = mem_dir / locks[0].name.removeprefix(".").removesuffix(".lock")
            with pytest.raises(TimeoutError):
                async with async_memory_file_lock(expected_target, timeout=0.05):
                    pass
            worker.release.set()
            with pytest.raises(asyncio.CancelledError):
                await call.task
        finally:
            worker.release.set()
            await asyncio.gather(call.task, return_exceptions=True)

        written_files = list(mem_dir.glob("*.md"))
        assert (
            sum(
                p.read_text(encoding="utf-8").count("CLI approval body written once.")
                for p in written_files
            )
            == 1
        )
        row = await comp.storage.get_memory_candidate(candidate_id)
        assert row is not None
        assert row["status"] == "write_uncertain"

    @pytest.mark.asyncio
    async def test_cli_review_approve_queued_cancel_releases_candidate(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.cli import review_cmd
        from memtomem.tools import memory_mutation, memory_writer

        comp, mem_dir = bm25_only_components
        _patch_cli_components(monkeypatch, comp)

        candidate_id = await _seed_candidate(
            comp.storage,
            session_id="sess-review-cli-queued",
            content="Queued approval never lands.",
        )

        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        occupied = asyncio.Event()
        real_preflight = memory_mutation.preflight_refusal

        async def occupy_after_preflight(*args, **kwargs):
            res = await real_preflight(*args, **kwargs)
            loop.run_in_executor(None, release.wait, 20)
            occupied.set()
            return res

        monkeypatch.setattr(memory_mutation, "preflight_refusal", occupy_after_preflight)
        called: list[None] = []
        real_append = memory_writer.append_entry

        def spy_append(*args, **kwargs):
            called.append(None)
            return real_append(*args, **kwargs)

        monkeypatch.setattr(memory_writer, "append_entry", spy_append)

        task = asyncio.create_task(review_cmd._decide(candidate_id, "approved", "cli-test", "ok"))
        try:
            await asyncio.wait_for(occupied.wait(), timeout=10)
            await asyncio.sleep(0.02)
            task.cancel()
            await asyncio.wait({task}, timeout=0.05)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await loop.run_in_executor(None, lambda: None)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert called == []
        row = await comp.storage.get_memory_candidate(candidate_id)
        assert row is not None
        assert row["status"] == "pending"

    @pytest.mark.asyncio
    async def test_web_add_cancel_during_append_holds_lock_and_invalidates(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.web.routes import system as web_system
        from memtomem.web.routes.system_indexing import add_memory
        from memtomem.web.schemas.memory import AddMemoryRequest

        comp, mem_dir = bm25_only_components
        target = mem_dir / "web-add.md"
        invalidated: list[None] = []
        monkeypatch.setattr(
            comp.search_pipeline, "invalidate_cache", lambda: invalidated.append(None)
        )

        worker = _HeldWorker(monkeypatch, web_system, "append_entry")
        call = _CancelledCall(
            add_memory(
                AddMemoryRequest(content="Web add body.", file="web-add.md"),
                request=SimpleNamespace(),  # type: ignore[arg-type]
                index_engine=comp.index_engine,
                storage=comp.storage,
                config=comp.config,
                server_project_root=None,
                search_pipeline=comp.search_pipeline,
            ),
            "task_cancel",
        )
        await _assert_lock_held_until_released(call, worker, target)
        assert "Web add body." in target.read_text(encoding="utf-8")
        assert invalidated

    @pytest.mark.asyncio
    async def test_web_scratch_promote_cancel_holds_lock_and_marks_promoted(
        self, bm25_only_components, monkeypatch
    ):
        from memtomem.tools import memory_writer
        from memtomem.web.routes.scratch import promote_scratch
        from memtomem.web.schemas.scratch import ScratchPromoteRequest

        comp, mem_dir = bm25_only_components
        target = mem_dir / "scratch-web.md"
        await comp.storage.scratch_set("k-web", "Web scratch body written once.")

        invalidated: list[None] = []
        monkeypatch.setattr(
            comp.search_pipeline, "invalidate_cache", lambda: invalidated.append(None)
        )

        worker = _HeldWorker(monkeypatch, memory_writer, "append_entry")
        call = _CancelledCall(
            promote_scratch(
                "k-web",
                ScratchPromoteRequest(file=str(target)),
                storage=comp.storage,
                config=comp.config,
                index_engine=comp.index_engine,
                search_pipeline=comp.search_pipeline,
            ),
            "task_cancel",
        )
        await _assert_lock_held_until_released(call, worker, target)
        assert target.read_text(encoding="utf-8").count("Web scratch body written once.") == 1
        assert invalidated

        entry = await comp.storage.scratch_get("k-web")
        assert entry is not None
        assert entry["promoted"] is True

        # A retry must be refused with 409 rather than appending a second copy.
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as excinfo:
            await promote_scratch(
                "k-web",
                ScratchPromoteRequest(file=str(target)),
                storage=comp.storage,
                config=comp.config,
                index_engine=comp.index_engine,
                search_pipeline=comp.search_pipeline,
            )
        assert excinfo.value.status_code == 409
        assert target.read_text(encoding="utf-8").count("Web scratch body written once.") == 1

    @pytest.mark.asyncio
    async def test_web_scratch_promote_retry_while_append_running_returns_409(
        self, bm25_only_components, monkeypatch
    ):
        from fastapi import HTTPException

        from memtomem.tools import memory_writer
        from memtomem.web.routes.scratch import promote_scratch
        from memtomem.web.schemas.scratch import ScratchPromoteRequest

        comp, mem_dir = bm25_only_components
        target_a = mem_dir / "scratch-web-a.md"
        target_b = mem_dir / "scratch-web-b.md"
        await comp.storage.scratch_set("k-web-inflight", "Web scratch inflight body.")

        worker = _HeldWorker(monkeypatch, memory_writer, "append_entry")
        call = _CancelledCall(
            promote_scratch(
                "k-web-inflight",
                ScratchPromoteRequest(file=str(target_a)),
                storage=comp.storage,
                config=comp.config,
                index_engine=comp.index_engine,
                search_pipeline=comp.search_pipeline,
            ),
            "task_cancel",
        )
        try:
            assert await asyncio.to_thread(worker.entered.wait, 10)
            call.cancel()
            await asyncio.wait({call.task}, timeout=0.05)
            assert not call.task.done()

            with pytest.raises(HTTPException) as excinfo:
                await promote_scratch(
                    "k-web-inflight",
                    ScratchPromoteRequest(file=str(target_b)),
                    storage=comp.storage,
                    config=comp.config,
                    index_engine=comp.index_engine,
                    search_pipeline=comp.search_pipeline,
                )
            assert excinfo.value.status_code == 409
            assert "already in progress" in str(excinfo.value.detail)
        finally:
            worker.release.set()
            await asyncio.gather(call.task, return_exceptions=True)

        assert target_a.read_text(encoding="utf-8").count("Web scratch inflight body.") == 1
        assert not target_b.exists()
