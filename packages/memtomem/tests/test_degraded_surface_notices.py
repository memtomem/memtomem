"""Surfaces report when dense retrieval was suppressed or refused (#4454).

``mm search`` and ``mem_search`` already emit ``dense_degraded_hint`` when
another process resets the store's embedding model (or when the store opened
under a mismatch). These tests pin the remaining surfaces:

- ``mm shell``: ``search`` and ``ask`` (both non-empty and empty results)
- ``mem_timeline`` (both non-empty and empty results)
- ``mem_procedure_list`` (both non-empty and empty results)
- ``mem_conflict_check`` / ``detect_conflicts`` (``StaleQueryEmbeddingError``
  and open-time ``embedding_mismatch`` refuse instead of claiming "No conflicts")
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlite_vec

from helpers import StubCtx, make_chunk
from memtomem.cli.shell import _cmd_ask, _cmd_search
from memtomem.config import (
    IndexingConfig,
    Mem2MemConfig,
    MMRConfig,
    SearchConfig,
    SessionSummaryConfig,
    StorageConfig,
)
from memtomem.embedding.identity import EmbeddingIdentity, bind_embedding_identity
from memtomem.errors import StaleQueryEmbeddingError
from memtomem.generation import ComponentGeneration
from memtomem.search.conflict import detect_conflicts
from memtomem.search.pipeline import SearchPipeline
from memtomem.server.context import AppContext
from memtomem.server.tools.conflict import mem_conflict_check
from memtomem.server.tools.procedure import mem_procedure_list
from memtomem.server.tools.temporal import mem_timeline
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import serialize_f32

DIM = 8
OLD = EmbeddingIdentity("ollama", "model-old", DIM, "ollama:v1")
NEW = EmbeddingIdentity("ollama", "model-new", DIM, "ollama:v1")
OLD_VEC = [1.0] + [0.0] * (DIM - 1)


class _StubEmbedder:
    dimension = DIM

    def __init__(self, identity: EmbeddingIdentity = OLD) -> None:
        bind_embedding_identity(self, identity)

    async def embed_query(self, _query: str) -> list[float]:
        return list(OLD_VEC)

    async def embed_texts(self, texts: list[str], **_kwargs) -> list[list[float]]:
        return [list(OLD_VEC) for _ in texts]


def _backend(db_path: Path, identity: EmbeddingIdentity = OLD) -> SqliteBackend:
    return SqliteBackend(
        StorageConfig(sqlite_path=db_path),
        dimension=identity.dimension,
        embedding_provider=identity.provider,
        embedding_model=identity.model,
        embedding_policy_fingerprint=identity.policy_fingerprint,
        embedding_max_sequence_tokens=0,
    )


def _peer_switches(db_path: Path, identity: EmbeddingIdentity, *, reindex: bool = True) -> None:
    """Simulate another process resetting and re-indexing the store."""
    db = sqlite3.connect(db_path, isolation_level=None)
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TABLE chunks_vec")
        if identity.dimension:
            db.execute(
                f"CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[{identity.dimension}])"
            )
        if reindex and identity.dimension:
            vector = [0.0, 1.0] + [0.0] * (identity.dimension - 2)
            for (rowid,) in db.execute("SELECT rowid FROM chunks").fetchall():
                db.execute("INSERT INTO chunks_vec VALUES (?,?)", (rowid, serialize_f32(vector)))
        for key, value in (
            ("embedding_provider", identity.provider),
            ("embedding_model", identity.model),
            ("embedding_dimension", str(identity.dimension)),
            ("embedding_policy_fingerprint", identity.policy_fingerprint),
        ):
            db.execute("INSERT OR REPLACE INTO _memtomem_meta VALUES (?,?)", (key, value))
        db.execute("COMMIT")
    finally:
        db.close()


@pytest.fixture
async def live_store(tmp_path):
    """Real SQLite store seeded with a procedure note and an ordinary note."""
    db_path = tmp_path / "shared.db"
    storage = _backend(db_path)
    await storage.initialize()
    fixed_dt = datetime(2026, 4, 15, 12, 0, tzinfo=timezone.utc)

    alpha = make_chunk(
        "alpha deploy runbook uses staged canary traffic rollout",
        embedding=list(OLD_VEC),
        source=str(tmp_path / "alpha.md"),
    )
    alpha.created_at = fixed_dt

    proc = make_chunk(
        "procedure workflow steps for releasing hotfixes safely",
        embedding=list(OLD_VEC),
        source=str(tmp_path / "procedures" / "release.md"),
        tags=("procedure", "ops"),
    )
    proc.created_at = fixed_dt

    await storage.upsert_chunks([alpha, proc])
    embedder = _StubEmbedder(OLD)
    pipeline = SearchPipeline(
        storage=storage,
        embedder=embedder,
        config=SearchConfig(),
        mmr_config=MMRConfig(),
        session_summary_config=SessionSummaryConfig(),
    )
    config = Mem2MemConfig(
        storage=StorageConfig(sqlite_path=db_path),
        indexing=IndexingConfig(memory_dirs=[tmp_path], project_memory_dirs=[]),
    )
    comp = SimpleNamespace(
        config=config,
        storage=storage,
        embedder=embedder,
        search_pipeline=pipeline,
        generation=ComponentGeneration(),
    )
    try:
        yield db_path, comp
    finally:
        await storage.close()


def _ctx(comp) -> StubCtx:
    return StubCtx(AppContext.from_components(comp))


def _assert_stale_restart_hint(text: str) -> None:
    assert "dense retrieval did not contribute" in text
    assert "model-new" in text
    assert "restart this process" in text
    assert "reset" not in text.lower()


class TestShellDegradedNotices:
    @pytest.mark.asyncio
    async def test_shell_search_reports_degraded_hint_with_and_without_results(
        self, live_store, capsys, monkeypatch
    ):
        db_path, comp = live_store
        monkeypatch.setattr(
            "memtomem.server.tools.search._resolve_project_context_root", lambda _c: None
        )

        await _cmd_search(comp, ["alpha"])
        healthy_out = capsys.readouterr().out
        assert "alpha" in healthy_out
        assert "dense retrieval did not contribute" not in healthy_out
        assert "suppressed" not in healthy_out

        _peer_switches(db_path, NEW)

        # BM25 still matches "alpha deploy": results come back with the footer marker and restart hint.
        await _cmd_search(comp, ["alpha", "deploy"])
        hit_out = capsys.readouterr().out
        assert "(suppressed: embedding mismatch)" in hit_out
        _assert_stale_restart_hint(hit_out)

        # BM25 misses "nonexistent": empty output still prints the restart hint.
        await _cmd_search(comp, ["nonexistent-token-xyz"])
        miss_out = capsys.readouterr().out
        assert "No results found." in miss_out
        _assert_stale_restart_hint(miss_out)

    @pytest.mark.asyncio
    async def test_shell_ask_reports_degraded_hint_with_and_without_results(
        self, live_store, capsys, monkeypatch
    ):
        db_path, comp = live_store
        monkeypatch.setattr(
            "memtomem.server.tools.search._resolve_project_context_root", lambda _c: None
        )

        await _cmd_ask(comp, ["alpha"])
        healthy_out = capsys.readouterr().out
        assert "Answer based on the context above." in healthy_out
        assert "dense retrieval did not contribute" not in healthy_out

        _peer_switches(db_path, NEW)

        await _cmd_ask(comp, ["alpha", "deploy"])
        hit_out = capsys.readouterr().out
        assert "Answer based on the context above." in hit_out
        _assert_stale_restart_hint(hit_out)

        await _cmd_ask(comp, ["nonexistent-token-xyz"])
        miss_out = capsys.readouterr().out
        assert "No relevant memories found." in miss_out
        _assert_stale_restart_hint(miss_out)


class TestTemporalAndProcedureDegradedNotices:
    @pytest.mark.asyncio
    async def test_mem_timeline_reports_degraded_hint_with_and_without_results(self, live_store):
        db_path, comp = live_store
        ctx = _ctx(comp)

        healthy = await mem_timeline(topic="alpha", ctx=ctx)
        assert "Timeline for" in healthy
        assert "dense retrieval did not contribute" not in healthy

        _peer_switches(db_path, NEW)

        hit = await mem_timeline(topic="alpha deploy", ctx=ctx)
        assert "Timeline for" in hit
        _assert_stale_restart_hint(hit)

        miss = await mem_timeline(topic="nonexistent-token-xyz", ctx=ctx)
        assert "No memories found for topic 'nonexistent-token-xyz'." in miss
        _assert_stale_restart_hint(miss)

    @pytest.mark.asyncio
    async def test_mem_procedure_list_reports_degraded_hint_with_and_without_results(
        self, live_store
    ):
        db_path, comp = live_store
        ctx = _ctx(comp)

        healthy = await mem_procedure_list(ctx=ctx)
        assert "Procedures: 1 found" in healthy
        assert "dense retrieval did not contribute" not in healthy

        _peer_switches(db_path, NEW)

        hit = await mem_procedure_list(ctx=ctx)
        assert "Procedures: 1 found" in hit
        _assert_stale_restart_hint(hit)

        # Remove the procedure chunk so the listing query returns no rows while still stale.
        db = sqlite3.connect(db_path)
        try:
            db.execute("DELETE FROM chunks")
            db.commit()
        finally:
            db.close()

        miss = await mem_procedure_list(ctx=ctx)
        assert "No procedures found." in miss
        _assert_stale_restart_hint(miss)


class TestConflictCheckDegradedNotices:
    @pytest.mark.asyncio
    async def test_detect_conflicts_lets_stale_query_embedding_error_through(self, live_store):
        db_path, comp = live_store
        query = "completely different wording about blue green deployments"
        before = await detect_conflicts(query, comp.storage, comp.embedder, threshold=0.5)
        assert len(before) >= 1

        _peer_switches(db_path, NEW)
        with pytest.raises(StaleQueryEmbeddingError):
            await detect_conflicts(query, comp.storage, comp.embedder, threshold=0.5)

    @pytest.mark.asyncio
    async def test_mem_conflict_check_refuses_when_store_switched(self, live_store):
        db_path, comp = live_store
        ctx = _ctx(comp)
        query = "completely different wording about blue green deployments"

        before = await mem_conflict_check(content=query, threshold=0.5, ctx=ctx)
        assert "Potential conflicts" in before

        _peer_switches(db_path, NEW)
        after = await mem_conflict_check(content=query, threshold=0.5, ctx=ctx)
        assert after.startswith("Error: conflict check could not run")
        assert "No conflicts detected." not in after
        _assert_stale_restart_hint(after)

    @pytest.mark.asyncio
    async def test_mem_conflict_check_refuses_on_startup_mismatch_without_vec_table(self, tmp_path):
        db_path = tmp_path / "bm25_then_onnx.db"
        none_backend = _backend(db_path, EmbeddingIdentity("none", "", 0, "none:v1"))
        await none_backend.initialize()
        await none_backend.close()

        mismatched = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=DIM,
            embedding_provider="ollama",
            embedding_model="model-old",
            embedding_policy_fingerprint="ollama:v1",
            strict_dim_check=False,
        )
        await mismatched.initialize()
        try:
            assert isinstance(mismatched.embedding_mismatch, dict)
            comp = SimpleNamespace(
                config=Mem2MemConfig(
                    storage=StorageConfig(sqlite_path=db_path),
                    indexing=IndexingConfig(memory_dirs=[tmp_path], project_memory_dirs=[]),
                ),
                storage=mismatched,
                embedder=_StubEmbedder(OLD),
                search_pipeline=MagicMock(),
                generation=ComponentGeneration(),
            )
            out = await mem_conflict_check(content="anything", ctx=_ctx(comp))
            assert out.startswith("Error: conflict check could not run")
            assert "dense retrieval did not contribute" in out
            assert "mm embedding-reset" in out
        finally:
            await mismatched.close()

    @pytest.mark.asyncio
    async def test_mem_conflict_check_handles_stale_error_without_mismatch_attr(self, monkeypatch):
        from memtomem.server.tools import conflict as conflict_mod

        comp = SimpleNamespace(
            config=Mem2MemConfig(),
            storage=SimpleNamespace(embedding_mismatch=None),
            embedder=_StubEmbedder(OLD),
            search_pipeline=MagicMock(),
            generation=ComponentGeneration(),
        )
        app = AppContext.from_components(comp)
        monkeypatch.setattr(conflict_mod, "_get_app_initialized", AsyncMock(return_value=app))
        monkeypatch.setattr(
            "memtomem.server.tools.search._resolve_project_context_root", lambda _a: None
        )
        monkeypatch.setattr(
            "memtomem.search.conflict.detect_conflicts",
            AsyncMock(side_effect=StaleQueryEmbeddingError("stale")),
        )

        out = await mem_conflict_check(content="anything", ctx=SimpleNamespace())
        assert out.startswith("Error: conflict check could not run")
        assert "dense retrieval did not contribute" in out
