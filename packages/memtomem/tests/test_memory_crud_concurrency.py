"""Concurrency pins for the MCP memory-CRUD write path (issue #1570).

``mem_edit`` / ``mem_delete`` rewrite a chunk's source markdown by line
range (``replace_chunk_body`` / ``remove_lines``) and re-index; ``mem_add``
appends and re-indexes. Before #1570 none of these serialized the
read → rewrite → re-index → rollback span, so two concurrent tool calls on
the same file could lose an update, splice over an unrelated entry with a
stale line range, or have one call's rollback erase another's committed
write. The fix holds ``AppContext.get_memory_file_lock(path)`` across each
span; these tests reproduce the corruption without the lock (a/b) and pin
the lock's behaviour (c/d).

Gate mechanics: ``replace_chunk_body`` runs inside ``asyncio.to_thread``, so
the interleave is driven with a ``threading.Event`` the worker blocks on
while the test coroutine advances the loop; ``index_file`` is async, so its
gate uses an ``asyncio.Event``.
"""

from __future__ import annotations

import asyncio
import os
import threading
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from helpers import StubCtx
from memtomem.errors import NamespaceResolutionError, StorageError, TransactionOwnedError
from memtomem.models import Chunk, ChunkMetadata, IndexingStats
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.tools import memory_writer
from memtomem.tools.memory_writer import RestoreOutcome, SourceRemovedError

from ._writer_overlap import SOMEBODY_ELSES, HeldDuringRewrite, change_after_restore


async def _chunks_by_start_line(comp, path):
    chunks = await comp.storage.list_chunks_by_source(path.resolve())
    return sorted(chunks, key=lambda c: c.metadata.start_line)


class TestMemEditConcurrency:
    @pytest.mark.asyncio
    async def test_stale_line_range_does_not_corrupt_sibling(
        self, bm25_only_components, monkeypatch
    ):
        """Two ``mem_edit`` calls on different chunks of one file: the second
        must not overwrite the first with a stale line range. Regression pin —
        fails before the per-file lock (the blocked edit resumes with a range
        that a concurrent growing edit already shifted).

        The earlier chunk (Alpha) is grown by +2 lines while the later chunk's
        (Beta) edit is parked mid-rewrite. Without the lock, Beta's resumed
        rewrite splices at its pre-shift range and mangles the file.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(
            content="Alpha body original", title="Alpha", file="d.md", ctx=ctx
        )
        await memory_crud.mem_add(content="Beta body original", title="Beta", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        alpha, beta = await _chunks_by_start_line(comp, f)

        entered = threading.Event()
        release = threading.Event()
        real_replace = memory_writer.replace_chunk_body
        seen: list[int] = []

        def gated_replace(*args, **kwargs):
            # ``*args, **kwargs``: the helper takes ``expected_identity`` since
            # #2367, and a wrapper that named its parameters would have to be
            # edited every time the signature grows — a stub that drops a kwarg
            # silently tests a call the production path never makes.
            first = not seen
            seen.append(1)
            if first:
                entered.set()
                release.wait(10)
            return real_replace(*args, **kwargs)

        monkeypatch.setattr(memory_writer, "replace_chunk_body", gated_replace)

        # Beta's edit reaches the gated rewrite first and parks there.
        t_beta = asyncio.create_task(
            memory_crud.mem_edit(chunk_id=str(beta.id), new_content="BETA NEW BODY", ctx=ctx)
        )
        await asyncio.to_thread(entered.wait, 10)

        # Alpha grows by +2 lines (1 body line → 3), shifting Beta downward.
        t_alpha = asyncio.create_task(
            memory_crud.mem_edit(
                chunk_id=str(alpha.id), new_content="ALPHA NEW\nline2\nline3", ctx=ctx
            )
        )
        for _ in range(50):
            await asyncio.sleep(0)
        release.set()
        await asyncio.gather(t_alpha, t_beta)

        final = f.read_text(encoding="utf-8")
        assert final.count("## Alpha") == 1
        assert final.count("## Beta") == 1
        assert "line3" in final  # Alpha's grown body survived intact
        assert "BETA NEW BODY" in final
        assert "Alpha body original" not in final
        assert "Beta body original" not in final

    @pytest.mark.asyncio
    async def test_rollback_does_not_erase_concurrent_append(self, bm25_only_components):
        """An edit whose re-index fails rolls the file back to its own
        pre-image. A ``mem_add`` that committed during the edit's span must
        survive that rollback. Regression pin — fails before the per-file
        lock (the append lands mid-span and the rollback's ``write_text``
        erases it).
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)

        entered = asyncio.Event()
        release = asyncio.Event()
        real_index = app.index_engine.index_file
        reindex_calls = 0

        async def gated_index(path, *args, **kwargs):
            nonlocal reindex_calls
            reindex_calls += 1
            if reindex_calls == 1:  # the edit's forward re-index
                entered.set()
                await release.wait()
                raise RuntimeError("boom")
            return await real_index(path, *args, **kwargs)

        app.index_engine.index_file = gated_index  # type: ignore[method-assign]

        t_edit = asyncio.create_task(
            memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT BODY", ctx=ctx)
        )
        await entered.wait()  # edit is parked before raising, holding the lock

        t_add = asyncio.create_task(
            memory_crud.mem_add(content="INJECTED", title="Injected", file="d.md", ctx=ctx)
        )
        # Pre-fix: the append lands on disk within a handful of iterations
        # (no lock). Post-fix: it is blocked on the lock, so INJECTED never
        # appears — the poll exhausts its small budget and release proceeds
        # anyway. Budget kept short (~200ms worst case) because exhausting
        # it is the expected steady-state on fixed code.
        for _ in range(40):
            if "INJECTED" in f.read_text(encoding="utf-8"):
                break
            await asyncio.sleep(0.005)
        release.set()
        out_edit, _ = await asyncio.gather(t_edit, t_add)

        assert "rolled back" in out_edit
        final = f.read_text(encoding="utf-8")
        assert "INJECTED" in final  # the concurrent append was not erased
        by_source = await comp.storage.list_chunks_by_source(f.resolve())
        assert any("INJECTED" in c.content for c in by_source)

    @pytest.mark.asyncio
    async def test_chunk_deleted_while_waiting_for_lock(self, bm25_only_components):
        """If a chunk is deleted while an edit waits on the per-file lock, the
        edit re-fetches fresh under the lock, sees it gone, and returns "not
        found" without touching the file.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)

        lock = app.get_memory_file_lock(f)
        await lock.acquire()
        try:
            t_edit = asyncio.create_task(
                memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="NEW", ctx=ctx)
            )
            for _ in range(20):  # let the edit prefetch and park on the lock
                await asyncio.sleep(0)
            await comp.storage.delete_by_source(f.resolve())
            f.write_text("", encoding="utf-8")
        finally:
            lock.release()

        out = await t_edit
        assert out == f"Error: chunk {alpha.id} not found."
        assert f.read_text(encoding="utf-8") == ""  # edit did not write


class TestBulkDeleteSerialization:
    """The bulk ``mem_delete`` branches (``source_file=`` / ``namespace=``)
    only remove index rows, so a concurrent locked CRUD span whose
    incremental ``index_file`` lands *after* the bulk delete re-upserts the
    whole file and silently resurrects the rows the delete just removed.
    Both branches must serialize on the same per-file lock(s).
    """

    @pytest.mark.asyncio
    async def test_bulk_source_delete_not_resurrected_by_inflight_edit(self, bm25_only_components):
        """``mem_delete(source_file=...)`` racing an in-flight ``mem_edit`` on
        the same file must order after the edit's re-index — final state has
        zero rows for the file. Regression pin — fails before the bulk branch
        takes the per-file lock (the delete lands mid-span and the edit's
        re-index resurrects every chunk).
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        await memory_crud.mem_add(content="Beta body", title="Beta", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        alpha, _beta = await _chunks_by_start_line(comp, f)

        entered = asyncio.Event()
        release = asyncio.Event()
        real_index = app.index_engine.index_file

        async def gated_index(path, *args, **kwargs):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await real_index(path, *args, **kwargs)

        app.index_engine.index_file = gated_index  # type: ignore[method-assign]

        t_edit = asyncio.create_task(
            memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDITED", ctx=ctx)
        )
        await entered.wait()  # edit holds the file lock, parked inside re-index

        t_delete = asyncio.create_task(memory_crud.mem_delete(source_file=str(f), ctx=ctx))
        for _ in range(50):  # give the delete every chance to (wrongly) run mid-span
            await asyncio.sleep(0)
        release.set()
        out_edit, out_delete = await asyncio.gather(t_edit, t_delete)

        assert "Memory updated" in out_edit
        assert "Removed" in out_delete
        remaining = await comp.storage.list_chunks_by_source(f.resolve())
        assert remaining == []  # bulk delete was not resurrected by the edit

    @pytest.mark.asyncio
    async def test_bulk_namespace_delete_not_resurrected_by_inflight_add(
        self, bm25_only_components
    ):
        """``mem_delete(namespace=...)`` racing an in-flight ``mem_add`` into
        the same namespace/file must order after the add's re-index. Regression
        pin — fails before the namespace branch locks the namespace's source
        files.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(
            content="Seed body", title="Seed", file="d.md", namespace="nsx", ctx=ctx
        )
        f = mem_dir / "d.md"

        entered = asyncio.Event()
        release = asyncio.Event()
        real_index = app.index_engine.index_file
        gate_armed = True  # seed add above already indexed; gate the next nsx call

        async def gated_index(path, *args, **kwargs):
            nonlocal gate_armed
            if gate_armed and kwargs.get("namespace") == "nsx":
                gate_armed = False
                entered.set()
                await release.wait()
            return await real_index(path, *args, **kwargs)

        app.index_engine.index_file = gated_index  # type: ignore[method-assign]

        t_add = asyncio.create_task(
            memory_crud.mem_add(
                content="Second body", title="Second", file="d.md", namespace="nsx", ctx=ctx
            )
        )
        await entered.wait()  # add holds the file lock, parked inside index

        t_delete = asyncio.create_task(memory_crud.mem_delete(namespace="nsx", ctx=ctx))
        for _ in range(50):
            await asyncio.sleep(0)
        release.set()
        _out_add, out_delete = await asyncio.gather(t_add, t_delete)

        assert "Removed" in out_delete
        remaining = await comp.storage.list_chunks_by_source(f.resolve())
        assert remaining == []  # namespace delete ordered after the add's index


class TestNamespaceResolutionUnderLock:
    @pytest.mark.asyncio
    async def test_namespace_resolved_at_write_time_not_lock_wait_time(self, bm25_only_components):
        """``mem_add`` without an explicit namespace derives it from the
        active agent session. The derivation must happen *after* the per-file
        lock is acquired: if the session changes while the add waits on the
        lock, the entry must land under the namespace active at write time,
        not a stale ``agent-runtime:<old-agent>`` captured before the wait.
        Regression pin for the lock refactor hoisting the resolution above
        the lock.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)
        f = mem_dir / "d.md"

        app.current_agent_id = "alpha"  # active session → agent-runtime:alpha
        lock = app.get_memory_file_lock(f)
        await lock.acquire()
        try:
            t_add = asyncio.create_task(
                memory_crud.mem_add(content="Late body", title="Late", file="d.md", ctx=ctx)
            )
            for _ in range(20):  # let the add reach the lock wait
                await asyncio.sleep(0)
            app.current_agent_id = None  # session ends while the add waits
        finally:
            lock.release()

        out = await t_add
        assert "Memory added" in out
        (chunk,) = await comp.storage.list_chunks_by_source(f.resolve())
        assert chunk.metadata.namespace != "agent-runtime:alpha"


class TestLockKeyCanonicalization:
    @pytest.mark.asyncio
    async def test_case_variant_spellings_share_one_lock(self, bm25_only_components):
        """On case-insensitive filesystems (macOS APFS default, Windows NTFS)
        ``Notes.md`` and ``notes.md`` are the same file, so they must share one
        lock — otherwise the original #1570 corruption recurs across the two
        spellings. The key case-folds unconditionally: on case-sensitive
        filesystems that only makes two genuinely distinct files share a lock
        (needless serialization, never corruption).
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        assert app.get_memory_file_lock(mem_dir / "Notes.md") is app.get_memory_file_lock(
            mem_dir / "notes.md"
        )


class TestLockedChunkHelper:
    @pytest.mark.asyncio
    async def test_rekeys_onto_moved_file(self, bm25_only_components):
        """``_locked_chunk`` learns the path from an unlocked fetch, then
        re-fetches under the lock; if the file moved between the two fetches
        it re-keys onto the new path and holds that file's lock.
        """
        comp, tmp = bm25_only_components
        app = AppContext.from_components(comp)
        p1 = (tmp / "before.md").resolve()
        p2 = (tmp / "after.md").resolve()
        uid = uuid4()

        def _chunk(path):
            return Chunk(content="body", metadata=ChunkMetadata(source_file=path))

        # prefetch → p1, first locked re-fetch → p2 (moved), second → p2 (settled)
        app.storage.get_chunk = AsyncMock(  # type: ignore[method-assign]
            side_effect=[_chunk(p1), _chunk(p2), _chunk(p2)]
        )

        async with memory_crud._locked_chunk(app, uid, str(uid)) as (chunk, err, _held):
            assert err is None
            assert chunk is not None
            assert chunk.metadata.source_file == p2
            assert app.get_memory_file_lock(p2).locked()
            assert not app.get_memory_file_lock(p1).locked()
            # #1587: the span now also holds the cross-process sidecar (L2) for
            # the settled path — its lockfile exists while we hold it.
            from memtomem.context._atomic import _lock_path_for

            assert _lock_path_for(p2).exists()

    @pytest.mark.asyncio
    async def test_perpetually_moving_file_returns_retryable_error(self, bm25_only_components):
        """A chunk whose file keeps moving exhausts the bounded retry and
        returns a retryable error instead of looping forever.
        """
        comp, tmp = bm25_only_components
        app = AppContext.from_components(comp)
        uid = uuid4()

        def _chunk(n):
            return Chunk(
                content="body", metadata=ChunkMetadata(source_file=(tmp / f"m{n}.md").resolve())
            )

        # prefetch + one re-fetch per retry, each a new path → never settles.
        app.storage.get_chunk = AsyncMock(  # type: ignore[method-assign]
            side_effect=[_chunk(0), _chunk(1), _chunk(2), _chunk(3)]
        )

        async with memory_crud._locked_chunk(app, uid, str(uid)) as (chunk, err, _held):
            assert chunk is None
            assert err is not None
            assert err.kind == "moving"
            assert "being moved concurrently" in str(err)


class TestRollbackAgainstExternalRemoval:
    """#2347: the rollback must not recreate a source another process removed,
    and a restore that fails itself must not replace the failure it is rolling
    back. The locks bind cooperating CRUD writers; an outside ``rm`` / ``mv``
    lands anyway, which is what these drive.
    """

    @staticmethod
    def _failing_index(app, sabotage, exc):
        """First ``index_file`` call runs *sabotage* then raises *exc*.

        Later calls (the rollback re-index) delegate to the real engine, the
        idiom ``test_rollback_does_not_erase_concurrent_append`` already uses.
        """
        real_index = app.index_engine.index_file
        calls = 0

        async def gated_index(path, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                sabotage()
                raise exc
            return await real_index(path, *args, **kwargs)

        app.index_engine.index_file = gated_index  # type: ignore[method-assign]

    @pytest.mark.asyncio
    async def test_edit_does_not_recreate_a_source_removed_during_the_reindex(
        self, bm25_only_components
    ):
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._failing_index(app, f.unlink, RuntimeError("boom"))

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert not f.exists()  # the pre-image was NOT written back
        assert "removed by another process" in out
        assert "rolled back" not in out
        assert await comp.storage.list_chunks_by_source(f.resolve())
        assert await comp.storage.is_source_held(f)
        assert "hidden from search" in out

    @pytest.mark.asyncio
    async def test_edit_leaves_a_source_replaced_during_the_reindex_as_found(
        self, bm25_only_components
    ):
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)

        def replace_the_source():
            other = mem_dir / "other.md"
            other.write_text("# Somebody else's file\n", encoding="utf-8")
            os.replace(other, f)

        self._failing_index(app, replace_the_source, RuntimeError("boom"))

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert "replaced by another process" in out
        assert f.read_text(encoding="utf-8") == "# Somebody else's file\n"

    @pytest.mark.asyncio
    async def test_edit_reports_a_failed_restore_without_hiding_the_cause(
        self, bm25_only_components, monkeypatch
    ):
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._failing_index(app, lambda: None, RuntimeError("boom"))
        monkeypatch.setattr(
            memory_crud, "restore_pre_image_quietly", lambda *_: RestoreOutcome.failed
        )

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        # The rollback's own failure is reported, and so is what it was
        # rolling back — pre-#2347 the second half was lost.
        assert "rollback failed too" in out
        assert "boom" in out

    @pytest.mark.asyncio
    async def test_a_retryable_failure_with_a_clean_restore_is_still_retryable(
        self, bm25_only_components
    ):
        """The pin the ``RetryableError`` re-raise never had."""
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        before = f.read_text(encoding="utf-8")
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._failing_index(app, lambda: None, NamespaceResolutionError("store down"))

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert out.startswith("Error (retryable)")
        assert f.read_text(encoding="utf-8") == before

    @pytest.mark.asyncio
    async def test_a_retryable_failure_over_a_removed_source_reports_the_removal(
        self, bm25_only_components
    ):
        """ "Retryable" is a claim that the pre-state is back. It is not, here:
        the file is gone, and a retry would answer "not found" without ever
        telling the caller why.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._failing_index(app, f.unlink, NamespaceResolutionError("store down"))

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert not out.startswith("Error (retryable)")
        assert "removed by another process" in out
        assert not f.exists()

    @pytest.mark.asyncio
    async def test_removed_source_reports_held_chunks(self, bm25_only_components):
        """An absent source retains chunks but the rollback hides them."""
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._failing_index(app, f.unlink, RuntimeError("boom"))
        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert "removed by another process" in out
        # The rows really are still there, but cannot enter ordinary search.
        assert await comp.storage.list_chunks_by_source(f.resolve()) != []
        assert await comp.storage.is_source_held(f)
        assert "hidden from search" in out

    @pytest.mark.asyncio
    async def test_it_does_not_call_a_reindex_that_reported_errors_reconciled(
        self, bm25_only_components
    ):
        """The re-index reports per-file trouble in ``stats.errors``, not by
        raising, so reading only the exception would call it a clean reconcile.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)

        calls = 0

        async def gated_index(path, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                f.unlink()
                raise RuntimeError("boom")
            return IndexingStats(
                total_files=1,
                total_chunks=0,
                indexed_chunks=0,
                skipped_chunks=0,
                deleted_chunks=0,
                duration_ms=0.0,
                errors=("could not read the file",),
            )

        app.index_engine.index_file = gated_index  # type: ignore[method-assign]

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert "may still be searchable" in out
        assert "mem_index" in out

    @pytest.mark.asyncio
    async def test_a_failing_index_check_does_not_mask_the_original_error(
        self, bm25_only_components
    ):
        """The verification query sits inside the rollback handler, so it obeys
        the rule this whole issue is about: a cleanup step that fails must not
        replace the failure being rolled back.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._failing_index(app, f.unlink, RuntimeError("boom"))
        app.storage.list_chunks_by_source = AsyncMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("storage down")
        )

        invalidations = 0
        real_invalidate = app.search_pipeline.invalidate_cache

        def counting_invalidate(*args, **kwargs):
            nonlocal invalidations
            invalidations += 1
            return real_invalidate(*args, **kwargs)

        app.search_pipeline.invalidate_cache = counting_invalidate  # type: ignore[method-assign]

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        # The body's failure survives, the removal is still explained, and the
        # unverifiable index is reported as such rather than as a purge.
        assert "boom" in out
        assert "removed by another process" in out
        assert "may still be searchable" in out
        # The cache invalidation after the check still ran.
        assert invalidations >= 1

    @pytest.mark.asyncio
    async def test_delete_shares_the_removal_contract(self, bm25_only_components):
        """The twin branch words it the same way — one ``_rollback_error``."""
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._failing_index(app, f.unlink, RuntimeError("boom"))

        out = await memory_crud.mem_delete(chunk_id=str(alpha.id), ctx=ctx)

        assert not f.exists()
        assert "delete failed" in out
        assert "removed by another process" in out

    @pytest.mark.parametrize("op", ["edit", "delete"])
    @pytest.mark.asyncio
    async def test_restore_without_identity_after_move_and_replace_is_not_retryable(
        self, bm25_only_components, monkeypatch, op
    ):
        """#4057: when ``PreImage.identity`` is ``None`` (``st_ino == 0``), a
        move-and-replace between the write and rollback leaves the edit/delete in
        the moved file. Neither ``mem_edit`` nor ``mem_delete`` may re-raise
        ``RetryableError`` as ``Error (retryable):``."""
        from memtomem.tools.memory_writer import PreImage, read_bound_pre_image

        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        await memory_crud.mem_add(content="Beta body", title="Beta", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        before = f.read_bytes()
        alpha, _beta = await _chunks_by_start_line(comp, f)

        def blind_read(path):
            pre, source_path = read_bound_pre_image(path)
            return PreImage(data=pre.data, identity=None), source_path

        monkeypatch.setattr(memory_crud, "read_bound_pre_image", blind_read)

        moved = mem_dir / "moved.md"

        def move_and_replace() -> None:
            replacement = mem_dir / "replacement.md"
            replacement.write_text("# Somebody else's file\n", encoding="utf-8")
            os.replace(f, moved)
            os.replace(replacement, f)

        self._failing_index(app, move_and_replace, NamespaceResolutionError("store down"))

        if op == "edit":
            out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)
        else:
            out = await memory_crud.mem_delete(chunk_id=str(alpha.id), ctx=ctx)

        assert not out.startswith("Error (retryable)")
        assert out.startswith("Error:")
        assert "could not be verified" in out
        assert "rolled back" not in out
        assert f.read_bytes() == before
        moved_text = moved.read_text(encoding="utf-8")
        if op == "edit":
            assert "EDIT" in moved_text
        else:
            assert "Alpha body" not in moved_text and "Beta body" in moved_text


class TestForwardWriteAgainstExternalRemoval:
    """#2367: the *edit itself* must not recreate or splice a changed source.

    ``TestRollbackAgainstExternalRemoval`` above drives the same removal into
    the rollback. This class drives it into the window one layer earlier —
    between the pre-image read and the helper's own write — where a plain
    ``write_text`` put the deleted note back on disk with the edit applied and
    reported success.
    """

    @staticmethod
    def _sabotage_after_pre_image(monkeypatch, sabotage):
        """Run *sabotage* on the source right after the span reads its pre-image.

        Hooked there rather than on the helper: it is the real gap the issue
        describes, and it leaves the production write untouched so the refusal
        under test is the helper's own.
        """
        real_read = memory_crud.read_bound_pre_image

        def read_then_sabotage(path):
            read = real_read(path)
            sabotage(path)
            return read

        monkeypatch.setattr(memory_crud, "read_bound_pre_image", read_then_sabotage)

    @staticmethod
    def _count_restores(monkeypatch):
        """Count restore calls; a write that refused has nothing to put back."""
        real_restore = memory_crud.restore_pre_image_quietly
        calls: list[int] = []

        def counting_restore(path, pre_image):
            calls.append(1)
            return real_restore(path, pre_image)

        monkeypatch.setattr(memory_crud, "restore_pre_image_quietly", counting_restore)
        return calls

    #: The file that takes the source's place. Deliberately *longer* than the
    #: chunk's line range: a stranger short enough to fail
    #: ``_validate_line_range`` would be refused by that check instead, and the
    #: test would pass without the identity check ever running.
    STRANGER = (
        "## Stranger\n\nsomebody else's note\n\nline five\nline six\nline seven\nline eight\n"
    )

    @classmethod
    def _replace_with_a_stranger(cls, path):
        newcomer = path.with_name("stranger.md")
        newcomer.write_text(cls.STRANGER, encoding="utf-8")
        os.replace(newcomer, path)

    @pytest.mark.asyncio
    async def test_edit_does_not_recreate_a_source_removed_before_the_write(
        self, bm25_only_components, monkeypatch
    ):
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        # Only the file, never the directory: the span holds the sidecar in it,
        # and Windows refuses to remove a tree with an open handle inside.
        self._sabotage_after_pre_image(monkeypatch, lambda path: path.unlink())

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert not f.exists()  # the note the user deleted stayed deleted
        assert "removed by another process" in out
        assert "rolled back" not in out
        assert await comp.storage.list_chunks_by_source(f.resolve())
        assert await comp.storage.is_source_held(f)
        assert "hidden from search" in out

    @pytest.mark.asyncio
    async def test_edit_leaves_a_source_replaced_before_the_write_as_found(
        self, bm25_only_components, monkeypatch
    ):
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._sabotage_after_pre_image(monkeypatch, self._replace_with_a_stranger)

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        # The stranger's file is not spliced at the old file's line numbers.
        assert f.read_text(encoding="utf-8") == self.STRANGER
        assert "replaced by another process" in out
        assert "EDIT" not in f.read_text(encoding="utf-8")

    @pytest.mark.asyncio
    async def test_delete_does_not_recreate_a_source_removed_before_the_write(
        self, bm25_only_components, monkeypatch
    ):
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._sabotage_after_pre_image(monkeypatch, lambda path: path.unlink())

        out = await memory_crud.mem_delete(chunk_id=str(alpha.id), ctx=ctx)

        assert not f.exists()
        assert "delete failed" in out
        assert "removed by another process" in out

    @pytest.mark.asyncio
    async def test_delete_leaves_a_source_replaced_before_the_write_as_found(
        self, bm25_only_components, monkeypatch
    ):
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        self._sabotage_after_pre_image(monkeypatch, self._replace_with_a_stranger)

        out = await memory_crud.mem_delete(chunk_id=str(alpha.id), ctx=ctx)

        assert f.read_text(encoding="utf-8") == self.STRANGER
        assert "replaced by another process" in out

    @pytest.mark.asyncio
    async def test_a_refused_write_is_not_rolled_back(self, bm25_only_components, monkeypatch):
        """Nothing was written, so nothing is restored.

        Restoring anyway is not merely redundant: where the filesystem cannot
        answer identity the restore proceeds on existence alone, so a file that
        reappeared in the meantime would be overwritten with the pre-image of a
        write that never happened — the very resurrection this closes.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        restores = self._count_restores(monkeypatch)
        self._sabotage_after_pre_image(monkeypatch, lambda path: path.unlink())

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert restores == []
        assert "removed by another process" in out

    @pytest.mark.asyncio
    async def test_a_refusal_after_the_write_landed_is_still_rolled_back(
        self, bm25_only_components
    ):
        """The exemption is about *when*, not about the exception's type.

        The MCP twin of ``test_memory_mutation``'s pin, and it needs its own:
        this handler covers the re-index plus the cache and provenance work
        after it, so a ``SourceChangedError`` arriving from a later stage names
        a mutation that already landed. The two copies of this contract have
        drifted before, which is what ``test_memory_rollback_parity`` exists
        for — but parity is structural, and this is behaviour.
        """
        comp, mem_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await memory_crud.mem_add(content="Alpha body", title="Alpha", file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        (alpha,) = await _chunks_by_start_line(comp, f)
        before = f.read_text(encoding="utf-8")

        # The write succeeds; the re-index *after* it raises the refusal.
        real_index = app.index_engine.index_file
        calls = 0

        async def late_refusal(path, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise SourceRemovedError("late")
            return await real_index(path, *args, **kwargs)

        app.index_engine.index_file = late_refusal  # type: ignore[method-assign]

        out = await memory_crud.mem_edit(chunk_id=str(alpha.id), new_content="EDIT", ctx=ctx)

        assert f.read_text(encoding="utf-8") == before  # rolled back, not skipped
        assert "rolled back" in out


_UNREAD_PASS = IndexingStats(
    # What an index pass returns for a file it could not read: no error, not current (#3168).
    total_files=1,
    total_chunks=0,
    indexed_chunks=0,
    skipped_chunks=0,
    deleted_chunks=0,
    duration_ms=0.0,
)


@pytest.mark.parametrize("op", ["edit", "delete"])
class TestBusyWriterAfterTheLockedReread:
    """#4648: a held writer is retryable at every point of an edit or delete.

    Only while that is true: nothing was written, or the file and its index rows
    are both confirmed to be back.
    """

    @staticmethod
    async def _noted(components):
        comp, mem_dir = components
        ctx = StubCtx(AppContext.from_components(comp))
        for name in ("Alpha", "Beta"):
            await memory_crud.mem_add(content=f"{name} body", title=name, file="d.md", ctx=ctx)
        f = mem_dir / "d.md"
        return comp, ctx, f, await _chunks_by_start_line(comp, f)

    @staticmethod
    async def _run(op, chunk, ctx) -> str:
        if op == "edit":
            return await memory_crud.mem_edit(chunk_id=str(chunk.id), new_content="EDIT", ctx=ctx)
        return await memory_crud.mem_delete(chunk_id=str(chunk.id), ctx=ctx)

    @staticmethod
    def _rows(chunks):
        return [(c.content, c.metadata.start_line, c.metadata.end_line) for c in chunks]

    @pytest.mark.parametrize(
        ("when", "writer", "expected"),
        [
            ("scope", "task", "Error (retryable): the store's writer is busy; nothing was changed"),
            ("index", "task", "Error (retryable): the store's writer is busy; the {op} was rolled"),
            (
                "index",
                "connection",
                "Error (retryable): the store's writer is busy; the {op} was rolled",
            ),
            ("index_and_rollback", "task", "Error: the source file was restored, but the index"),
            (
                "index_and_rollback",
                "connection",
                "Error: the source file was restored, but the index",
            ),
        ],
    )
    async def test_the_answer_follows_what_was_restored(
        self, bm25_only_components, monkeypatch, op, when, writer, expected
    ):
        comp, ctx, f, chunks = await self._noted(bm25_only_components)
        before = f.read_bytes()
        monkeypatch.setattr("memtomem.indexing.engine.WRITER_WAIT_S", 0.05)
        held = HeldDuringRewrite(comp.index_engine, comp.storage, when, writer)
        try:
            out = await self._run(op, chunks[0], ctx)
        finally:
            await held.finish()

        assert held.reached
        assert held.passes == (0 if when == "scope" else 2)
        assert out.startswith(expected.format(op=op)), out
        assert f.read_bytes() == before
        assert self._rows(await _chunks_by_start_line(comp, f)) == self._rows(chunks)

    async def test_an_unconfirmed_index_is_not_retryable(self, bm25_only_components, op):
        """A rollback pass without errors has not indexed the file unless it says so."""
        comp, ctx, f, chunks = await self._noted(bm25_only_components)
        comp.index_engine.index_file = AsyncMock(
            side_effect=[TransactionOwnedError("busy"), _UNREAD_PASS]
        )

        out = await self._run(op, chunks[0], ctx)

        assert out.startswith("Error: the source file was restored, but the index"), out

    async def test_another_storage_failure_is_not_retryable(self, bm25_only_components, op):
        comp, ctx, f, chunks = await self._noted(bm25_only_components)
        real = comp.index_engine.index_file
        comp.index_engine.index_file = AsyncMock(
            side_effect=[StorageError("disk I/O error"), await real(f)]
        )

        out = await self._run(op, chunks[0], ctx)

        assert out == f"Error: {op} failed and rolled back: disk I/O error"

    async def test_a_source_removed_meanwhile_is_reported_as_removed(
        self, bm25_only_components, op
    ):
        comp, ctx, f, chunks = await self._noted(bm25_only_components)
        real, passes = comp.index_engine.index_file, 0

        async def index_file(*args, **kwargs):
            nonlocal passes
            passes += 1
            if passes == 1:
                f.unlink()
                raise TransactionOwnedError("busy")
            return await real(*args, **kwargs)

        comp.index_engine.index_file = index_file

        out = await self._run(op, chunks[0], ctx)

        assert out.startswith("Error: ") and "removed by another process" in out, out

    @pytest.mark.parametrize("how", ["replaced", "edited"])
    async def test_a_file_changed_after_the_restore_is_not_called_rolled_back(
        self, bm25_only_components, op, how
    ):
        """The rollback's pass says some file is indexed, not that it is the restored one."""
        comp, ctx, f, chunks = await self._noted(bm25_only_components)
        rollback = change_after_restore(comp.index_engine, f, how)

        out = await self._run(op, chunks[0], ctx)

        (stats,) = rollback
        assert stats.current_files == 1 and not stats.errors
        assert out.startswith("Error: the source file was restored, but the index"), out
        assert f.read_text(encoding="utf-8") == SOMEBODY_ELSES
