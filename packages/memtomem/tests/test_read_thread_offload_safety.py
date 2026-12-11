"""Tests for _run_read_in_thread offloading and cancellation lease safety."""

from __future__ import annotations

import asyncio
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from memtomem.config import StorageConfig
from memtomem.models import Chunk, ChunkMetadata, ChunkType
from memtomem.storage.sqlite_backend import SqliteBackend


async def test_shared_reads_run_in_worker_thread_and_preserve_results(tmp_path: Path) -> None:
    storage = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "offload.db"))
    await storage.initialize()
    try:
        src = tmp_path / "doc.md"
        now = datetime.now(timezone.utc)
        await storage.upsert_chunks(
            [
                Chunk(
                    id=uuid.uuid4(),
                    content="hello offload world",
                    metadata=ChunkMetadata(
                        source_file=src,
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                        start_line=1,
                        end_line=2,
                        tags=["perf"],
                    ),
                    created_at=now,
                    updated_at=now,
                )
            ]
        )

        main_tid = threading.get_ident()
        observed_tids: list[int] = []
        orig_run = storage._run_read_in_thread

        async def _spy(db, fn):
            def _wrapped(conn):
                observed_tids.append(threading.get_ident())
                return fn(conn)

            return await orig_run(db, _wrapped)

        storage._run_read_in_thread = _spy  # type: ignore[method-assign]

        stats = await storage.get_stats()
        assert stats == {"total_chunks": 1, "total_sources": 1}

        listed = await storage.get_listed_stats(distribution=True)
        assert listed["stored_chunks"] == 1
        assert listed["listed_chunks"] == 1

        cov = await storage.get_dense_coverage()
        assert cov["total"] == 1

        dist = await storage.get_chunk_size_distribution()
        assert sum(b["count"] for b in dist) == 1

        files = await storage.get_source_files_with_counts()
        assert len(files) == 1

        summaries = await storage.get_source_summaries()
        assert len(summaries) == 1

        ai = await storage.get_all_ai_summaries()
        assert ai == {}

        tags = await storage.get_tag_counts()
        assert tags == [("perf", 1)]

        recalled = await storage.recall_chunks(limit=10)
        assert len(recalled) == 1

        found = await storage.search_source_files_by_content("offload")
        assert len(found) == 1

        assert len(observed_tids) == 10
        # With a pooled reader active, reads execute off the event-loop thread.
        assert storage._read_pool
        assert all(tid != main_tid for tid in observed_tids)
        assert storage._active_readers == 0
        assert not storage._in_use_readers
    finally:
        await storage.close()


async def test_cancelled_offloaded_read_waits_for_worker_and_releases_lease(
    tmp_path: Path,
) -> None:
    storage = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "cancel.db"))
    await storage.initialize()
    try:
        entered = threading.Event()
        release = threading.Event()

        def _slow_query(conn):
            entered.set()
            release.wait(timeout=5.0)
            return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]

        async def _reader():
            async with storage._lease_read_db() as db:
                return await storage._run_read_in_thread(db, _slow_query)

        task = asyncio.create_task(_reader())
        await asyncio.to_thread(entered.wait, 5.0)
        assert entered.is_set()

        # Cancel while worker thread is blocked; lease must stay held until worker returns.
        task.cancel()
        await asyncio.sleep(0.05)
        assert not task.done()

        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # After worker finishes and cancellation unwinds, zero leases leaked.
        assert storage._active_readers == 0
        assert not storage._in_use_readers
        # Subsequent read still succeeds cleanly on the same pool.
        assert (await storage.get_stats())["total_chunks"] == 0
    finally:
        await storage.close()
