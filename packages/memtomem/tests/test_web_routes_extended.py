"""Extended web route tests covering tags, timeline, evaluation, scratch,
namespaces, dedup, decay, export, and procedures endpoints.

Uses the same httpx AsyncClient + ASGITransport pattern as test_web_routes.py
with mocked app.state dependencies.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.constants import InvalidNameError, validate_namespace
from memtomem.errors import (
    NamespaceConflictError,
    NamespaceMutationBusyError,
    NamespaceMutationLockError,
)
from memtomem.models import Chunk, ChunkMetadata
from memtomem.search.dedup import DedupCoverage, DedupScanner
from memtomem.storage.base import NamespaceRenameResult
from memtomem.web.app import create_app
from .helpers import clean_preflight, isolate_config_paths, set_home


# ---------------------------------------------------------------------------
# Stub objects
# ---------------------------------------------------------------------------

CHUNK_ID = uuid.uuid4()


def _make_test_chunk(
    chunk_id: uuid.UUID | None = None,
    content: str = "test chunk content",
    source: str = "/tmp/test.md",
    tags: tuple[str, ...] = ("tag1",),
    namespace: str = "default",
) -> Chunk:
    return Chunk(
        content=content,
        metadata=ChunkMetadata(
            source_file=Path(source),
            heading_hierarchy=("Overview",),
            tags=tags,
            namespace=namespace,
            start_line=1,
            end_line=5,
        ),
        id=chunk_id or CHUNK_ID,
        content_hash="abc123",
        embedding=[0.1] * 768,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


@dataclass
class FakeConfig:
    class _Embedding:
        provider = "ollama"
        model = "nomic-embed-text"
        dimension = 768
        base_url = "http://localhost:11434"
        batch_size = 64
        onnx_batch_size = 8
        max_sequence_tokens = 1024
        onnx_cpu_mem_arena = False
        api_key = ""

    class _Storage:
        backend = "sqlite"
        sqlite_path = Path("/tmp/test.db")
        collection_name = "memories"

    class _Search:
        default_top_k = 10
        bm25_candidates = 50
        dense_candidates = 50
        rrf_k = 60
        enable_bm25 = True
        enable_dense = True
        tokenizer = "unicode61"
        rrf_weights = [1.0, 1.0]
        system_namespace_prefixes: list[str] = []

    class _Indexing:
        memory_dirs = [Path("/tmp/memories")]
        project_memory_dirs: list[Path] = []
        supported_extensions = frozenset({".md", ".json"})
        max_chunk_tokens = 512
        min_chunk_tokens = 128
        target_chunk_tokens = 384
        chunk_overlap_tokens = 0
        structured_chunk_mode = "original"
        # Mirrors ``IndexingConfig.extract_entities`` (#2145) — the import route
        # reads it to decide whether imported chunks get entities (#2155).
        extract_entities = True

        def all_index_roots(self):
            # Mirror ``IndexingConfig.all_index_roots`` — coerce each
            # entry to ``Path`` so the helper honours its declared
            # return type even when a test (or
            # ``load_config_overrides``) assigns raw ``str`` values.
            return [Path(d) for d in (*self.memory_dirs, *self.project_memory_dirs)]

    class _Decay:
        enabled = False
        half_life_days = 30.0

    class _MMR:
        enabled = False
        lambda_param = 0.7

    class _Namespace:
        default_namespace = "default"
        enable_auto_ns = False
        rules: list = []

    class _Hooks:
        target_scope = "user"

    embedding = _Embedding()
    storage = _Storage()
    search = _Search()
    indexing = _Indexing()
    decay = _Decay()
    mmr = _MMR()
    namespace = _Namespace()
    hooks = _Hooks()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_config_paths(monkeypatch, tmp_path_factory) -> Path:
    """Point the ``~/.memtomem`` config layer at a throwaway directory.

    The config and memory-directory handlers in ``routes/system.py`` — ``GET``
    and ``PATCH /config``, ``POST /config/save``, ``POST /memory-dirs/add`` and
    ``/memory-dirs/remove`` — start with :func:`hot_reload.reload_if_stale`,
    which stats ``config.json`` plus the ``config.d`` fragments and — on a
    mismatch — rebuilds a real :class:`Mem2MemConfig` from them. (Other write
    handlers such as ``/reset`` and ``/fts-rebuild`` do not; they touch storage,
    not config.) Unisolated, the rebuild reads the *developer's*
    ``~/.memtomem/config.json``: ``TestConfigPatch`` asserted the code default
    ``embedding.onnx_batch_size == 8`` and read whatever the developer had
    pinned instead (#2386 — E5 profiles ship ``4``).

    Hot reload skips the legacy migration (#2419), but explicit save handlers
    still write configuration. Redirecting both module constants — the
    ``config.d`` directory as well, or fragments would still be read out of
    the real home — keeps this file's mocked app off the real config in both
    directions.

    Patch the constants rather than ``HOME``: ``Path("~/...").expanduser()``
    resolves at access time, so either works, but the constants are the
    narrower target and are the pattern the config tests already use (see
    ``test_cpu_embedding_profiles.py``).
    """
    return isolate_config_paths(monkeypatch, tmp_path_factory.mktemp("memtomem-home"))


@pytest.fixture
def app(_isolated_config_paths: Path):
    """Create an app without lifespan and wire mock state."""
    application = create_app(lifespan=None, mode="dev")

    # -- storage mock --
    storage = AsyncMock()
    storage.get_stats = AsyncMock(return_value={"total_chunks": 42, "total_sources": 3})
    storage.get_chunk_size_distribution = AsyncMock(return_value=[])
    storage.get_chunk = AsyncMock(return_value=_make_test_chunk())
    storage.get_all_source_files = AsyncMock(return_value=[Path("/tmp/test.md")])
    storage.list_chunks_by_source = AsyncMock(return_value=[_make_test_chunk()])
    # The listing's one chunk is not a masked projection.
    storage.source_has_redacted_chunks = AsyncMock(return_value=False)
    storage.delete_chunks = AsyncMock()
    storage.delete_by_source = AsyncMock(return_value=1)
    storage.upsert_chunks = AsyncMock()
    storage.stored_embedding_info = None
    storage.embedding_mismatch = None
    storage.reset_all = AsyncMock(return_value={"chunks": 42, "chunks_fts": 42, "chunks_vec": 42})

    # tags
    storage.get_tag_counts = AsyncMock(return_value=[("python", 10), ("memory", 5), ("docs", 2)])
    storage.count_chunks_by_tag = AsyncMock(return_value=2)
    storage.list_chunks_by_tag = AsyncMock(return_value=[_make_test_chunk()])
    storage.rename_tag = AsyncMock(return_value=2)
    storage.delete_tag = AsyncMock(return_value=2)
    storage.merge_tags = AsyncMock(return_value=2)
    # Service acquires storage._tag_write_lock — give the mock a real Lock
    # so the ``async with`` context works.
    import asyncio as _asyncio

    storage._tag_write_lock = _asyncio.Lock()
    # Routes that wait for the writer enter ``storage.transaction(wait=...)``.
    import contextlib as _contextlib

    storage.transaction = MagicMock(side_effect=lambda **_: _contextlib.nullcontext())

    # timeline / recall
    storage.recall_chunks = AsyncMock(return_value=[_make_test_chunk()])

    # evaluation / health report
    storage.get_health_report = AsyncMock(
        return_value={
            "total_chunks": 42,
            "access_coverage": {"accessed": 10, "total": 42, "pct": 23.8},
            "tag_coverage": {"tagged": 30, "total": 42, "pct": 71.4},
            "dead_memories_pct": 76.2,
            "top_accessed": [],
            "namespace_distribution": [{"namespace": "default", "count": 42}],
            "sessions": {"total": 5, "active": 1},
            "working_memory": {"total": 3, "promoted": 1},
            "cross_references": 7,
        }
    )

    # scratch
    storage.scratch_list = AsyncMock(
        return_value=[
            {
                "key": "current_task",
                "value": "writing tests",
                "session_id": None,
                "created_at": "2026-01-01T00:00:00Z",
                "expires_at": None,
                "promoted": 0,
            }
        ]
    )

    # namespaces
    storage.list_namespace_meta = AsyncMock(
        return_value=[
            {
                "namespace": "default",
                "chunk_count": 30,
                "description": "General",
                "color": "#3b82f6",
            },
            {
                "namespace": "work",
                "chunk_count": 12,
                "description": "Work notes",
                "color": "#ef4444",
            },
        ]
    )
    storage.list_namespaces = AsyncMock(return_value=[("default", 30), ("work", 12)])
    storage.list_listed_namespaces = AsyncMock(return_value=[("default", 30), ("work", 12)])
    _ns_counts = {"default": 30, "work": 12}
    storage.count_namespace_stored_and_listed = AsyncMock(
        side_effect=lambda ns, **_kw: (_ns_counts.get(ns, 0), _ns_counts.get(ns, 0))
    )
    storage.get_namespace_meta = AsyncMock(
        return_value={"description": "General", "color": "#3b82f6"}
    )

    # procedures — _get_db() returns a mock connection
    mock_db = MagicMock()
    mock_db.execute.return_value.fetchall.return_value = []
    storage._get_db = MagicMock(return_value=mock_db)

    # -- embedder mock --
    embedder = AsyncMock()
    embedder.embed_texts = AsyncMock(return_value=[[0.1] * 768])
    embedder.embed_query = AsyncMock(return_value=[0.1] * 768)

    # -- search pipeline mock --
    search_pipeline = AsyncMock()
    search_pipeline.apply_config = MagicMock()  # synchronous on the real pipeline
    search_pipeline.invalidate_cache = MagicMock()
    # No reranker in use. A mock attribute would read as an active remote one,
    # which a reload turns off.
    search_pipeline.live_rerank_config = None

    # -- index engine mock --
    index_engine = AsyncMock()
    # Synchronous predicate: an ``AsyncMock`` attribute would return a truthy
    # coroutine and read as "excluded" to every write guard (#2488).
    index_engine.is_excluded = MagicMock(return_value=False)
    index_engine.is_read_only_source = MagicMock(return_value=False)
    index_engine.is_managed_source = MagicMock(return_value=True)
    index_engine.preflight_mutation = MagicMock(side_effect=clean_preflight)
    index_engine.rewrite_refusal = AsyncMock(return_value=None)

    # -- dedup scanner mock --
    dedup_scanner = AsyncMock()
    dedup_scanner.scan_with_coverage = AsyncMock(
        return_value=(
            [],
            DedupCoverage(pool=0, eligible=0, near_search_enabled=True, probed=0, without_vector=0),
        )
    )

    # Wire into app.state
    application.state.storage = storage
    application.state.embedder = embedder
    application.state.search_pipeline = search_pipeline
    application.state.index_engine = index_engine
    application.state.config = FakeConfig()
    application.state.dedup_scanner = dedup_scanner
    application.state.project_root = Path("/tmp/test-project")

    return application


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------------------
# GET /api/tags
# ---------------------------------------------------------------------------


class TestTags:
    async def test_list_tags_returns_all(self, client: AsyncClient):
        resp = await client.get("/api/tags")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 3
        assert len(data["tags"]) == 3
        assert data["tags"][0]["tag"] == "python"
        assert data["tags"][0]["count"] == 10

    async def test_list_tags_uses_live_project_boundary(
        self, app, client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        project_root = tmp_path / "project"
        project_root.mkdir()
        monkeypatch.chdir(project_root)
        app.state.config.indexing.project_memory_dirs = [project_root / ".memtomem" / "memories"]

        resp = await client.get("/api/tags")

        assert resp.status_code == 200
        assert (
            app.state.storage.get_tag_counts.await_args.kwargs["project_context_root"]
            == project_root.resolve()
        )

    async def test_list_tags_pagination(self, client: AsyncClient):
        resp = await client.get("/api/tags", params={"limit": 1, "offset": 1})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 3  # total is full count
        assert len(data["tags"]) == 1  # only 1 returned
        assert data["tags"][0]["tag"] == "memory"

    async def test_list_tags_empty(self, app, client: AsyncClient):
        app.state.storage.get_tag_counts.return_value = []
        resp = await client.get("/api/tags")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert data["tags"] == []


# ---------------------------------------------------------------------------
# PUT /api/tags/{name}, DELETE /api/tags/{name}, POST /api/tags/merge
# ---------------------------------------------------------------------------


class TestTagManagementRoutes:
    async def test_rename_apply_returns_count_and_invalidates(self, app, client: AsyncClient):
        resp = await client.put(
            "/api/tags/old_tag",
            json={"new_name": "new_tag"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["tag"] == "new_tag"
        assert data["affected_chunks"] == 2
        assert data["dry_run"] is False
        assert data["samples"] == []
        app.state.storage.rename_tag.assert_awaited_once_with("old_tag", "new_tag")
        app.state.search_pipeline.invalidate_cache.assert_called_once()

    async def test_rename_dry_run_skips_apply_and_returns_samples(self, app, client: AsyncClient):
        resp = await client.put(
            "/api/tags/old_tag",
            params={"dry_run": "true"},
            json={"new_name": "new_tag"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["dry_run"] is True
        assert data["affected_chunks"] == 2  # from count_chunks_by_tag mock
        assert len(data["samples"]) == 1
        # apply must not have happened
        app.state.storage.rename_tag.assert_not_called()
        app.state.search_pipeline.invalidate_cache.assert_not_called()

    async def test_rename_empty_new_name_returns_400(self, app, client: AsyncClient):
        resp = await client.put(
            "/api/tags/old_tag",
            json={"new_name": ""},
        )
        assert resp.status_code == 400

    async def test_delete_apply_invalidates_cache(self, app, client: AsyncClient):
        resp = await client.delete("/api/tags/doomed")
        assert resp.status_code == 200
        data = resp.json()
        assert data["tag"] == "doomed"
        assert data["affected_chunks"] == 2
        assert data["dry_run"] is False
        app.state.storage.delete_tag.assert_awaited_once_with("doomed")
        app.state.search_pipeline.invalidate_cache.assert_called_once()

    async def test_delete_dry_run_skips_apply(self, app, client: AsyncClient):
        resp = await client.delete("/api/tags/doomed", params={"dry_run": "true"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["dry_run"] is True
        app.state.storage.delete_tag.assert_not_called()
        app.state.search_pipeline.invalidate_cache.assert_not_called()

    async def test_merge_apply_invalidates_cache(self, app, client: AsyncClient):
        resp = await client.post(
            "/api/tags/merge",
            json={"sources": ["py", "python3"], "target": "python"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["tag"] == "python"
        assert data["affected_chunks"] == 2
        assert data["dry_run"] is False
        # storage.merge_tags called with the deduped source set
        app.state.storage.merge_tags.assert_awaited_once()
        called_sources = app.state.storage.merge_tags.await_args.args[0]
        assert set(called_sources) == {"py", "python3"}
        assert app.state.storage.merge_tags.await_args.args[1] == "python"
        app.state.search_pipeline.invalidate_cache.assert_called_once()

    async def test_merge_empty_target_returns_400(self, app, client: AsyncClient):
        resp = await client.post(
            "/api/tags/merge",
            json={"sources": ["py"], "target": ""},
        )
        assert resp.status_code == 400

    async def test_merge_only_target_in_sources_returns_zero_no_invalidate(
        self, app, client: AsyncClient
    ):
        resp = await client.post(
            "/api/tags/merge",
            json={"sources": ["python"], "target": "python"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["affected_chunks"] == 0
        app.state.storage.merge_tags.assert_not_called()
        app.state.search_pipeline.invalidate_cache.assert_not_called()


# ---------------------------------------------------------------------------
# GET /api/timeline
# ---------------------------------------------------------------------------


class TestTimeline:
    async def test_timeline_returns_chunks(self, client: AsyncClient):
        resp = await client.get("/api/timeline")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert len(data["chunks"]) == 1
        assert data["chunks"][0]["content"] == "test chunk content"

    async def test_timeline_with_days_param(self, client: AsyncClient):
        resp = await client.get("/api/timeline", params={"days": 7})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 0

    async def test_timeline_empty(self, app, client: AsyncClient):
        app.state.storage.recall_chunks.return_value = []
        resp = await client.get("/api/timeline")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert data["chunks"] == []
        assert data["has_more"] is False

    async def test_timeline_exact_limit_is_not_truncated(self, app, client: AsyncClient):
        app.state.storage.recall_chunks.return_value = [
            _make_test_chunk(uuid.uuid4(), content=f"chunk {idx}") for idx in range(3)
        ]
        resp = await client.get("/api/timeline", params={"limit": 3})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 3
        assert len(data["chunks"]) == 3
        assert data["has_more"] is False
        assert app.state.storage.recall_chunks.await_args.kwargs["limit"] == 4

    async def test_timeline_reports_has_more_when_extra_row_exists(self, app, client: AsyncClient):
        app.state.storage.recall_chunks.return_value = [
            _make_test_chunk(uuid.uuid4(), content=f"chunk {idx}") for idx in range(4)
        ]
        resp = await client.get("/api/timeline", params={"limit": 3})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 3
        assert len(data["chunks"]) == 3
        assert data["has_more"] is True

    async def test_timeline_blank_namespace_normalizes_to_default_view(
        self, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        # Call timeline with omitted namespace
        await client.get("/api/timeline")
        omitted_filter = app.state.storage.recall_chunks.await_args.kwargs["namespace_filter"]

        # Call timeline with blank namespace param
        resp = await client.get("/api/timeline", params={"namespace": ""})
        assert resp.status_code == 200
        blank_filter = app.state.storage.recall_chunks.await_args.kwargs["namespace_filter"]

        # Blank namespace must normalize to None, matching the omitted namespace behavior (#3275)
        assert blank_filter == omitted_filter

        # Also verify with configured system prefixes
        monkeypatch.setattr(
            app.state.config.search,
            "system_namespace_prefixes",
            ["archive:", "agent-runtime:"],
        )
        resp_sys = await client.get("/api/timeline", params={"namespace": ""})
        assert resp_sys.status_code == 200
        sys_filter = app.state.storage.recall_chunks.await_args.kwargs["namespace_filter"]
        assert sys_filter.namespaces == ()
        assert sys_filter.exclude_prefixes == ("archive:", "agent-runtime:")

    async def test_timeline_malformed_namespace_is_422(self, app, client: AsyncClient):
        # Same status as /api/search, /api/procedures and /api/chunks/{id}/similar
        # for filter syntax that cannot be parsed (#3288).
        resp = await client.get("/api/timeline", params={"namespace": "a,b*"})
        assert resp.status_code == 422
        assert "comma list" in resp.json()["detail"]
        app.state.storage.recall_chunks.assert_not_awaited()


# ---------------------------------------------------------------------------
# GET /api/eval  (evaluation / health report)
# ---------------------------------------------------------------------------


class TestEvaluation:
    async def test_eval_returns_report(self, client: AsyncClient):
        resp = await client.get("/api/eval")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_chunks"] == 42
        assert "access_coverage" in data
        assert "tag_coverage" in data
        assert "dead_memories_pct" in data
        assert data["sessions"]["total"] == 5

    async def test_eval_with_namespace_filter(self, client: AsyncClient):
        resp = await client.get("/api/eval", params={"namespace": "work"})
        assert resp.status_code == 200
        # The mock returns the same report regardless; just verify it passes through
        data = resp.json()
        assert "total_chunks" in data

    async def test_eval_drops_deregistered_project_boundary(
        self, app, client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        project_root = tmp_path / "project"
        project_root.mkdir()
        monkeypatch.chdir(project_root)
        app.state.config.indexing.project_memory_dirs = [project_root / ".memtomem" / "memories"]
        first = await client.get("/api/eval")
        assert first.status_code == 200
        assert (
            app.state.storage.get_health_report.await_args.kwargs["project_context_root"]
            == project_root.resolve()
        )

        app.state.config.indexing.project_memory_dirs = []
        second = await client.get("/api/eval")
        assert second.status_code == 200
        assert app.state.storage.get_health_report.await_args.kwargs["project_context_root"] is None


# ---------------------------------------------------------------------------
# GET /api/scratch
# ---------------------------------------------------------------------------


class TestScratch:
    async def test_list_scratch_items(self, client: AsyncClient):
        resp = await client.get("/api/scratch")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 1
        assert data["entries"][0]["key"] == "current_task"
        assert data["entries"][0]["value"] == "writing tests"

    async def test_list_scratch_empty(self, app, client: AsyncClient):
        app.state.storage.scratch_list.return_value = []
        resp = await client.get("/api/scratch")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert data["entries"] == []


# ---------------------------------------------------------------------------
# GET /api/namespaces
# ---------------------------------------------------------------------------


class TestNamespaces:
    async def test_list_namespaces(self, client: AsyncClient):
        resp = await client.get("/api/namespaces")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 2
        ns_names = [ns["namespace"] for ns in data["namespaces"]]
        assert "default" in ns_names
        assert "work" in ns_names

    async def test_list_namespaces_includes_metadata(self, client: AsyncClient):
        resp = await client.get("/api/namespaces")
        assert resp.status_code == 200
        data = resp.json()
        default_ns = next(ns for ns in data["namespaces"] if ns["namespace"] == "default")
        assert default_ns["chunk_count"] == 30
        assert default_ns["description"] == "General"


# ---------------------------------------------------------------------------
# GET /api/dedup/candidates  (dedup scan)
# ---------------------------------------------------------------------------


class TestDedup:
    async def test_dedup_scan_empty(self, client: AsyncClient):
        resp = await client.get("/api/dedup/candidates")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert data["candidates"] == []

    @pytest.mark.parametrize("limit", [0, -1])
    async def test_dedup_scan_rejects_non_positive_limit(self, app, client: AsyncClient, limit):
        resp = await client.get("/api/dedup/candidates", params={"limit": limit})

        assert resp.status_code == 422
        assert resp.json()["detail"][0]["loc"] == ["query", "limit"]
        app.state.dedup_scanner.scan_with_coverage.assert_not_awaited()

    async def test_dedup_scan_reports_what_it_covered(self, app, client: AsyncClient):
        # ``scanned_chunks`` used to echo the requested ``max_scan``; it is the
        # pool the scan actually selected, which a small store keeps below it.
        app.state.dedup_scanner.scan_with_coverage = AsyncMock(
            return_value=(
                [],
                DedupCoverage(
                    pool=37, eligible=412, near_search_enabled=True, probed=30, without_vector=7
                ),
            )
        )
        resp = await client.get(
            "/api/dedup/candidates",
            params={"threshold": 0.85, "limit": 50, "max_scan": 200},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["scanned_chunks"] == 37
        assert data["eligible_chunks"] == 412
        assert data["probed_chunks"] == 30
        assert data["chunks_without_vector"] == 7
        assert data["near_search_enabled"] is True
        assert data["same_source_read_only_pairs"] == 0
        # No cursor was sent and none comes back; the defaults of a coverage
        # that names no position.
        assert (data["after"], data["next_after"]) == (None, None)
        assert (data["remaining_chunks"], data["pairs_found"]) == (0, 0)
        app.state.dedup_scanner.scan_with_coverage.assert_awaited_once_with(
            threshold=0.85, limit=50, max_scan=200, after=None, offset=0
        )

    @pytest.mark.parametrize(
        "typed",
        ["00000000-0000-0000-0000-0000000001f4", "{00000000-0000-0000-0000-0000000001F4}"],
        ids=["as-printed", "braces-uppercase"],
    )
    async def test_dedup_scan_continues_after_a_chunk_id(self, app, client: AsyncClient, typed):
        cursor, following = uuid.UUID(int=500), uuid.UUID(int=1000)
        app.state.dedup_scanner.scan_with_coverage = AsyncMock(
            return_value=(
                [],
                DedupCoverage(
                    pool=500,
                    eligible=39458,
                    near_search_enabled=True,
                    probed=500,
                    without_vector=0,
                    pairs_found=57,
                    after=cursor,
                    remaining=38458,
                    next_after=following,
                ),
            )
        )

        resp = await client.get("/api/dedup/candidates", params={"after": typed})

        assert resp.status_code == 200
        data = resp.json()
        assert data["after"] == "00000000-0000-0000-0000-0000000001f4"
        assert data["next_after"] == "00000000-0000-0000-0000-0000000003e8"
        assert data["remaining_chunks"] == 38458
        # ``total`` is what came back; ``pairs_found`` is what ``limit`` cut from.
        assert (data["total"], data["pairs_found"]) == (0, 57)
        app.state.dedup_scanner.scan_with_coverage.assert_awaited_once_with(
            threshold=0.92, limit=100, max_scan=500, after=cursor, offset=0
        )

    async def test_dedup_scan_passes_the_pair_offset_and_echoes_it(self, app, client: AsyncClient):
        app.state.dedup_scanner.scan_with_coverage = AsyncMock(
            return_value=(
                [],
                DedupCoverage(
                    pool=3,
                    eligible=3,
                    near_search_enabled=True,
                    probed=3,
                    without_vector=0,
                    pairs_found=501,
                ),
            )
        )

        # Past the last of 501 pairs, so the scanner's empty page is what a
        # real scan returns there.
        resp = await client.get("/api/dedup/candidates", params={"offset": 501})

        assert resp.status_code == 200
        data = resp.json()
        assert (data["offset"], data["total"], data["pairs_found"]) == (501, 0, 501)
        app.state.dedup_scanner.scan_with_coverage.assert_awaited_once_with(
            threshold=0.92, limit=100, max_scan=500, after=None, offset=501
        )

    async def test_dedup_scan_without_an_offset_echoes_zero(self, client: AsyncClient):
        resp = await client.get("/api/dedup/candidates")

        assert resp.status_code == 200
        assert resp.json()["offset"] == 0

    @pytest.mark.parametrize("offset", [-1, "x"], ids=["negative", "not-a-number"])
    async def test_dedup_scan_rejects_an_offset_that_is_not_a_count(
        self, app, client: AsyncClient, offset
    ):
        resp = await client.get("/api/dedup/candidates", params={"offset": offset})

        assert resp.status_code == 422
        app.state.dedup_scanner.scan_with_coverage.assert_not_awaited()

    @pytest.mark.parametrize("typed", ["not-an-id", "", "500"])
    async def test_dedup_scan_rejects_an_after_that_is_not_a_chunk_id(
        self, app, client: AsyncClient, typed
    ):
        resp = await client.get("/api/dedup/candidates", params={"after": typed})

        assert resp.status_code == 422
        assert resp.json()["detail"] == f"after must be a chunk id, got {typed!r}"
        app.state.dedup_scanner.scan_with_coverage.assert_not_awaited()

    @pytest.mark.parametrize(
        "threshold",
        [-0.1, 1.5, "NaN", "inf"],
        ids=["threshold-neg", "threshold-above-1", "nan", "inf"],
    )
    async def test_dedup_scan_rejects_a_threshold_outside_0_to_1(
        self, app, client: AsyncClient, threshold
    ):
        # The tool and the scheduled job refuse these values; the route passed
        # them to the scanner unchecked and answered 200 (#3562).
        resp = await client.get("/api/dedup/candidates", params={"threshold": threshold})

        assert resp.status_code == 422
        (error,) = resp.json()["detail"]
        assert error["loc"] == ["query", "threshold"]
        app.state.dedup_scanner.scan_with_coverage.assert_not_awaited()

    @pytest.mark.parametrize(
        ("params", "forwarded"),
        [
            ({"limit": 1}, {"threshold": 0.92, "limit": 1}),
            # No upper bound: the route is the one surface that can list a
            # pool's pairs past the 500th in one call; ``offset`` pages them.
            ({"limit": 1001}, {"threshold": 0.92, "limit": 1001}),
            ({"threshold": 0.0}, {"threshold": 0.0, "limit": 100}),
            ({"threshold": 1.0}, {"threshold": 1.0, "limit": 100}),
        ],
        ids=["limit-1", "limit-1001", "threshold-0", "threshold-1"],
    )
    async def test_dedup_scan_takes_the_bounds(self, app, client: AsyncClient, params, forwarded):
        resp = await client.get("/api/dedup/candidates", params=params)

        assert resp.status_code == 200
        app.state.dedup_scanner.scan_with_coverage.assert_awaited_once_with(
            **forwarded, max_scan=500, after=None, offset=0
        )

    def test_dedup_scan_declares_no_upper_bound_on_limit(self, app):
        # Forwarding 1001 above would still pass under a higher cap; the
        # declared schema says there is none.
        (operation,) = app.openapi()["paths"]["/api/dedup/candidates"].values()
        schemas = {p["name"]: p["schema"] for p in operation["parameters"]}
        assert schemas["limit"].get("minimum") == 1
        assert {"maximum", "exclusiveMaximum"}.isdisjoint(schemas["limit"])
        assert (schemas["threshold"]["minimum"], schemas["threshold"]["maximum"]) == (0.0, 1.0)

    async def test_dedup_scan_walks_a_real_store_with_next_after(
        self, app, client: AsyncClient, bm25_only_components
    ):
        # The tests above stand in for the scanner. This one runs the route
        # over a SQLite store: each response's ``next_after``, sent back as
        # ``after``, selects the chunks after the last pool.
        comp, mem_dir = bm25_only_components

        async def index(name: str, body: str) -> str:
            path = mem_dir / name
            path.write_text(body, encoding="utf-8")
            assert not (await comp.index_engine.index_file(path)).errors
            (row,) = await comp.storage.list_chunks_by_source(path.resolve(), limit=None)
            return str(row.id)

        ids = sorted(
            [await index(f"note-{i}.md", f"# Topic {i}\n\nbody number {i}.\n") for i in range(4)]
        )
        # Two copies whose ids sort above every other chunk's, so the walk
        # reaches the pair in its last pool.
        indexed = [
            await index(f"copy-{n}.md", "# Topic\n\nduplicateword shared body.\n") for n in range(2)
        ]
        copies = [f"ffffffff-ffff-4fff-8fff-00000000000{n}" for n in range(2)]
        db = comp.storage._get_db()
        for stored, moved in zip(indexed, copies, strict=True):
            db.execute("UPDATE chunks SET id=? WHERE id=?", (moved, stored))
        db.commit()
        app.state.dedup_scanner = DedupScanner(comp.storage)

        walked: list[dict] = []
        after = None
        for _ in range(4):
            params = {"max_scan": 2} if after is None else {"max_scan": 2, "after": after}
            resp = await client.get("/api/dedup/candidates", params=params)
            assert resp.status_code == 200
            walked.append(resp.json())
            after = walked[-1]["next_after"]
            if after is None:
                break

        assert [
            (d["after"], d["scanned_chunks"], d["remaining_chunks"], d["next_after"])
            for d in walked
        ] == [
            (None, 2, 4, ids[1]),
            (ids[1], 2, 2, ids[3]),
            (ids[3], 2, 0, None),
        ]
        assert [(d["eligible_chunks"], d["total"]) for d in walked] == [(6, 0), (6, 0), (6, 1)]
        (pair,) = walked[2]["candidates"]
        assert {pair["chunk_a"]["id"], pair["chunk_b"]["id"]} == set(copies)

    async def test_dedup_scan_reports_left_out_read_only_pairs(self, app, client: AsyncClient):
        # #3418: pairs of read-only chunks from one file are not candidates; the
        # count is the panel's only sign that the scan hid any.
        app.state.dedup_scanner.scan_with_coverage = AsyncMock(
            return_value=(
                [],
                DedupCoverage(
                    pool=5,
                    eligible=5,
                    near_search_enabled=True,
                    probed=5,
                    without_vector=0,
                    same_source_read_only=3,
                ),
            )
        )
        resp = await client.get("/api/dedup/candidates")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert data["same_source_read_only_pairs"] == 3

    @pytest.mark.parametrize("max_scan", [0, -1])
    async def test_dedup_scan_rejects_non_positive_max_scan(
        self, app, client: AsyncClient, max_scan
    ):
        resp = await client.get("/api/dedup/candidates", params={"max_scan": max_scan})
        assert resp.status_code == 422
        app.state.dedup_scanner.scan_with_coverage.assert_not_awaited()

    async def test_dedup_scan_timeout_returns_408(
        self,
        app,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ):
        async def slow_scan(**_kwargs):
            await asyncio.sleep(0.05)
            return [], DedupCoverage(
                pool=0, eligible=0, near_search_enabled=True, probed=0, without_vector=0
            )

        app.state.dedup_scanner.scan_with_coverage = AsyncMock(side_effect=slow_scan)
        monkeypatch.setattr("memtomem.web.routes.dedup._DEDUP_SCAN_TIMEOUT", 0.001)

        resp = await client.get("/api/dedup/candidates", params={"max_scan": 500})

        assert resp.status_code == 408
        assert resp.json()["detail"] == (
            "Dedup scan timed out after 0.001s. Try reducing max_scan (current: 500)."
        )

    async def test_dedup_merge_invalidates_cache(self, app, client: AsyncClient):
        """A merge rewrites the kept chunk's tags and deletes the losers, so
        cached results can name chunks that no longer exist (#2157)."""
        app.state.dedup_scanner.merge = AsyncMock(return_value=2)
        resp = await client.post(
            "/api/dedup/merge",
            json={"keep_id": str(uuid.uuid4()), "delete_ids": [str(uuid.uuid4())]},
        )
        assert resp.status_code == 200
        assert resp.json()["deleted"] == 2
        app.state.search_pipeline.invalidate_cache.assert_called_once()

    async def test_dedup_merge_empty_delete_ids_does_not_invalidate(self, app, client: AsyncClient):
        """``merge`` returns 0 without reading or writing for an empty list —
        dropping the cache (and the LLM expansion cache with it) buys
        nothing (#2157)."""
        app.state.dedup_scanner.merge = AsyncMock(return_value=0)
        resp = await client.post(
            "/api/dedup/merge",
            json={"keep_id": str(uuid.uuid4()), "delete_ids": []},
        )
        assert resp.status_code == 200
        assert resp.json()["deleted"] == 0
        app.state.dedup_scanner.merge.assert_not_called()
        app.state.search_pipeline.invalidate_cache.assert_not_called()

    async def test_dedup_merge_invalid_uuid_does_not_invalidate(self, app, client: AsyncClient):
        """A 422 rejection writes nothing — keep the cache (#2157)."""
        resp = await client.post(
            "/api/dedup/merge",
            json={"keep_id": "not-a-uuid", "delete_ids": []},
        )
        assert resp.status_code == 422
        app.state.search_pipeline.invalidate_cache.assert_not_called()

    async def test_dedup_merge_keeper_in_delete_ids_is_400(self, app, client: AsyncClient):
        """The scanner's refusal reaches the client as a 400 with its reason (#2787)."""
        from memtomem.search.dedup import DedupScanner
        from test_dedup import _FakeStorage, _mk

        keep, dup = _mk("same"), _mk("same")
        storage = _FakeStorage([keep, dup])
        app.state.dedup_scanner = DedupScanner(storage)

        resp = await client.post(
            "/api/dedup/merge",
            json={"keep_id": str(keep.id), "delete_ids": [str(keep.id), str(dup.id)]},
        )

        assert resp.status_code == 400
        assert resp.json()["detail"].startswith("keep_id is also listed in delete_ids")
        assert {c.id for c in storage._chunks} == {keep.id, dup.id}

    async def test_dedup_merge_failure_still_invalidates(self, app, client: AsyncClient):
        """A failed merge normally writes nothing, but the invalidation does
        not depend on where the failure happened (#2157)."""
        app.state.dedup_scanner.merge = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await client.post(
                "/api/dedup/merge",
                json={"keep_id": str(uuid.uuid4()), "delete_ids": [str(uuid.uuid4())]},
            )
        app.state.search_pipeline.invalidate_cache.assert_called_once()


# ---------------------------------------------------------------------------
# GET /api/decay/scan
# ---------------------------------------------------------------------------


class TestDecay:
    async def test_decay_scan(self, client: AsyncClient):
        with patch("memtomem.web.routes.decay.expire_chunks") as mock_expire:
            from memtomem.search.decay import ExpireStats

            mock_expire.return_value = ExpireStats(
                total_chunks=42, expired_chunks=5, deleted_chunks=0
            )
            resp = await client.get("/api/decay/scan")
            assert resp.status_code == 200
            data = resp.json()
            assert data["total_chunks"] == 42
            assert data["expired_chunks"] == 5
            assert data["dry_run"] is True

    async def test_decay_scan_with_params(self, client: AsyncClient):
        with patch("memtomem.web.routes.decay.expire_chunks") as mock_expire:
            from memtomem.search.decay import ExpireStats

            mock_expire.return_value = ExpireStats(
                total_chunks=100, expired_chunks=20, deleted_chunks=0
            )
            resp = await client.get("/api/decay/scan", params={"max_age_days": 60.0})
            assert resp.status_code == 200
            data = resp.json()
            assert data["expired_chunks"] == 20

    async def test_decay_expire_apply_invalidates_cache(self, app, client: AsyncClient):
        """A non-dry-run expire deletes chunks — the search cache must not
        keep serving them for the rest of the TTL window (#2157)."""
        with patch("memtomem.web.routes.decay.expire_chunks") as mock_expire:
            from memtomem.search.decay import ExpireStats

            mock_expire.return_value = ExpireStats(
                total_chunks=42, expired_chunks=5, deleted_chunks=5
            )
            resp = await client.post(
                "/api/decay/expire", json={"max_age_days": 90.0, "dry_run": False}
            )
            assert resp.status_code == 200
            assert resp.json()["deleted_chunks"] == 5
        app.state.search_pipeline.invalidate_cache.assert_called_once()

    async def test_decay_expire_no_candidates_does_not_invalidate(self, app, client: AsyncClient):
        """An applied run that found nothing to expire wrote nothing — the
        same gate the MCP twin uses (#2157)."""
        with patch("memtomem.web.routes.decay.expire_chunks") as mock_expire:
            from memtomem.search.decay import ExpireStats

            mock_expire.return_value = ExpireStats(
                total_chunks=42, expired_chunks=0, deleted_chunks=0
            )
            resp = await client.post(
                "/api/decay/expire", json={"max_age_days": 90.0, "dry_run": False}
            )
            assert resp.status_code == 200
        app.state.search_pipeline.invalidate_cache.assert_not_called()

    async def test_decay_expire_dry_run_does_not_invalidate(self, app, client: AsyncClient):
        """A dry-run performs no writes — keep the cache (#2157)."""
        with patch("memtomem.web.routes.decay.expire_chunks") as mock_expire:
            from memtomem.search.decay import ExpireStats

            mock_expire.return_value = ExpireStats(
                total_chunks=42, expired_chunks=5, deleted_chunks=0
            )
            resp = await client.post(
                "/api/decay/expire", json={"max_age_days": 90.0, "dry_run": True}
            )
            assert resp.status_code == 200
        app.state.search_pipeline.invalidate_cache.assert_not_called()

    async def test_decay_expire_failure_does_not_invalidate(self, app, client: AsyncClient):
        """The single ``delete_chunks`` call this route can reach rolls itself
        back on failure, so a raised expiry committed nothing (#2157)."""
        with patch("memtomem.web.routes.decay.expire_chunks") as mock_expire:
            mock_expire.side_effect = RuntimeError("boom")
            with pytest.raises(RuntimeError, match="boom"):
                await client.post(
                    "/api/decay/expire", json={"max_age_days": 90.0, "dry_run": False}
                )
        app.state.search_pipeline.invalidate_cache.assert_not_called()


# ---------------------------------------------------------------------------
# GET /api/export  (export chunks as JSON)
# ---------------------------------------------------------------------------


class TestExport:
    async def test_export_returns_json_bundle(self, client: AsyncClient):
        with patch("memtomem.tools.export_import.export_chunks") as mock_export:
            from memtomem.tools.export_import import ExportBundle

            bundle = ExportBundle(
                exported_at="2026-01-01T00:00:00Z",
                total_chunks=2,
                chunks=[
                    {"content": "chunk1", "source_file": "/tmp/a.md"},
                    {"content": "chunk2", "source_file": "/tmp/b.md"},
                ],
            )
            mock_export.return_value = bundle

            resp = await client.get("/api/export")
            assert resp.status_code == 200
            assert resp.headers["content-type"] == "application/json"
            data = resp.json()
            assert data["total_chunks"] == 2
            assert len(data["chunks"]) == 2

    async def test_export_with_filters(self, client: AsyncClient):
        with patch("memtomem.tools.export_import.export_chunks") as mock_export:
            from memtomem.tools.export_import import ExportBundle

            bundle = ExportBundle(
                exported_at="2026-01-01T00:00:00Z",
                total_chunks=1,
                chunks=[{"content": "filtered", "source_file": "/tmp/a.md"}],
            )
            mock_export.return_value = bundle

            resp = await client.get(
                "/api/export",
                params={"source": "a.md", "tag": "python", "namespace": "work"},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["total_chunks"] == 1

    async def test_export_stats(self, client: AsyncClient):
        with patch("memtomem.storage.sqlite_export.read_export", new_callable=AsyncMock) as count:
            count.return_value = (42, 2)
            resp = await client.get("/api/export/stats")
            assert resp.status_code == 200
            data = resp.json()
            assert data["total_chunks"] == 42
            assert data["omitted_held_sources"] == 2
            assert count.call_args.kwargs["count_only"] is True


# ---------------------------------------------------------------------------
# GET /api/procedures
# ---------------------------------------------------------------------------


class TestProcedures:
    async def test_list_procedures_empty(self, client: AsyncClient):
        resp = await client.get("/api/procedures")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] == 0
        assert data["procedures"] == []


class TestSettingsSync:
    """Tests for the settings-sync route (record-format hooks).

    The ``target_scope=user`` path resolves to
    ``Path.home() / ".claude" / "settings.json"`` — see
    :func:`memtomem.context.settings.resolve_scope_path`. Every test here
    runs against a throwaway home so neither the developer's nor the CI
    runner's real settings file is ever opened (#1892).
    """

    @pytest.fixture(autouse=True)
    def _isolated_home(self, monkeypatch, tmp_path_factory):
        """Redirect ``Path.home()`` at the env level for this whole class.

        These tests used to write the *real* ``~/.claude/settings.json``
        and put it back in a ``finally``, with the only copy held in a
        local variable. Any non-graceful exit — a ``pkill``, a CI job
        timeout, an IDE stop button — skipped the restore and destroyed
        the file; the next test then read the wreckage as its own backup
        and faithfully restored that instead, so the loss looked like a
        stable state rather than a fault. Isolating the home removes the
        need for the restore dance entirely.

        ``set_home`` sets ``USERPROFILE`` as well as ``HOME`` because
        ``Path.home()`` consults it first on Windows, where a bare
        ``HOME`` override is silently ignored.

        The home comes from ``tmp_path_factory``, **not** from ``tmp_path``:
        most tests here set ``project_root = tmp_path``, and the host-write
        gate refuses a target only when it is *outside* the project root
        (``_is_under_project_root``, ``context/settings.py``). A home nested
        under ``tmp_path`` would sit inside the project root and silently
        disarm that gate for any future POST-sync test in this class.

        Creating ``.claude/`` is load-bearing, not cosmetic:
        ``ClaudeSettingsGenerator.is_available()`` probes for that directory,
        so without it every sync result would come back ``skipped`` — and
        whether it happened to exist would depend on the machine.
        """
        home = tmp_path_factory.mktemp("settings_sync_home")
        (home / ".claude").mkdir()
        set_home(monkeypatch, home)
        return home

    @staticmethod
    def _rule(matcher: str = "", command: str = "echo ok") -> dict:
        return {"matcher": matcher, "hooks": [{"type": "command", "command": command}]}

    async def test_no_source_returns_no_source(self, app, client: AsyncClient, tmp_path):
        """When .memtomem/settings.json doesn't exist, status is no_source."""
        app.state.project_root = tmp_path
        resp = await client.get("/api/settings-sync")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "no_source"
        # Issue #962: response must surface ``target_scope`` so the Web
        # UI can render a scope-accurate target label. Web routes default
        # to the same project_shared tier as the other Context Gateway
        # surfaces.
        assert data["target_scope"] == "project_shared"

    async def test_target_scope_surfaces_project_shared(self, app, client: AsyncClient, tmp_path):
        """Issue #962: when the active scope is ``project_shared``, the
        GET response surfaces that value so the Web UI does not lie
        with a hardcoded ``User target:`` label.
        """
        app.state.project_root = tmp_path
        resp = await client.get("/api/settings-sync?target_scope=project_shared")
        assert resp.status_code == 200
        data = resp.json()
        assert data["target_scope"] == "project_shared"

    async def test_target_scope_surfaces_project_local(self, app, client: AsyncClient, tmp_path):
        """Issue #962 sibling: ``project_local`` scope round-trips too."""
        app.state.project_root = tmp_path
        resp = await client.get("/api/settings-sync?target_scope=project_local")
        assert resp.status_code == 200
        data = resp.json()
        assert data["target_scope"] == "project_local"

    async def test_in_sync(self, app, client: AsyncClient, tmp_path):
        """When hooks are identical in both files, status is in_sync."""
        rule = self._rule("Write", "echo ok")
        hooks = {"hooks": {"PostToolUse": [rule]}}

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps(hooks), encoding="utf-8")

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps(hooks), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.get("/api/settings-sync?target_scope=user")
        data = resp.json()
        assert data["status"] == "in_sync"
        assert len(data["hooks"]["synced"]) == 1
        assert data["hooks"]["synced"][0]["event"] == "PostToolUse"
        assert data["hooks"]["synced"][0]["matcher"] == "Write"

    async def test_conflict_detected(self, app, client: AsyncClient, tmp_path):
        """Same event+matcher but different config → status is conflicts."""
        canonical_rule = self._rule("Write", "echo new")
        target_rule = self._rule("Write", "echo old")

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [canonical_rule]}}), encoding="utf-8"
        )

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {"PostToolUse": [target_rule]}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.get("/api/settings-sync?target_scope=user")
        data = resp.json()
        assert data["status"] == "conflicts"
        assert len(data["hooks"]["conflicts"]) == 1
        c = data["hooks"]["conflicts"][0]
        assert c["event"] == "PostToolUse"
        assert c["matcher"] == "Write"
        assert c["existing"]["hooks"][0]["command"] == "echo old"
        assert c["proposed"]["hooks"][0]["command"] == "echo new"

    async def test_pending_hooks(self, app, client: AsyncClient, tmp_path):
        """Rules in canonical but not in target are pending."""
        rule = self._rule("Write", "echo hi")

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": {"PostToolUse": [rule]}}), encoding="utf-8")

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.get("/api/settings-sync?target_scope=user")
        data = resp.json()
        assert data["status"] == "out_of_sync"
        assert len(data["hooks"]["pending"]) == 1
        assert data["hooks"]["pending"][0]["event"] == "PostToolUse"

    @pytest.mark.parametrize(
        "bad_matcher", [None, 7, ["Write"], {"tool": "Write"}], ids=["null", "int", "list", "dict"]
    )
    @pytest.mark.parametrize("side", ["canonical", "target"], ids=["canonical", "target"])
    async def test_non_string_matcher_does_not_break_the_panel(
        self, app, client: AsyncClient, tmp_path, bad_matcher, side
    ):
        """A malformed ``matcher`` must not 500 the hooks panel (#1983).

        This comparison keys rules by ``(event, matcher)``, so a list or dict
        one raised ``TypeError: unhashable type`` out of the route — the same
        user typo that used to crash the fan-out. Both files are hand-edited,
        so both sides get the drop; the healthy rule beside it still shows.
        """
        bad = self._rule("", "echo bad")
        bad["matcher"] = bad_matcher
        good = self._rule("Write", "echo good")

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        target = Path.home() / ".claude" / "settings.json"
        canonical_rules = [bad, good] if side == "canonical" else [good]
        target_rules = [bad, good] if side == "target" else [good]
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": canonical_rules}}), encoding="utf-8"
        )
        target.write_text(json.dumps({"hooks": {"PostToolUse": target_rules}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.get("/api/settings-sync?target_scope=user")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] != "error", data
        rows = [
            row for bucket in ("synced", "pending", "conflicts") for row in data["hooks"][bucket]
        ] + data["target_hooks"]["configured"]
        commands = [
            h.get("command")
            for row in rows
            for h in (row.get("rule") or row.get("existing") or {}).get("hooks", [])
        ]
        assert "echo good" in commands, data
        assert "echo bad" not in commands, data
        # The drop is visible, not silent (#1986 review): the canonical side
        # reports the fan-out's warning text, the target side reports a
        # malformed row naming the event and the offending type.
        if side == "canonical":
            assert any("non-string matcher" in w for w in data["matcher_warnings"]), data
        else:
            assert data["target_hooks"]["malformed"] == [
                {
                    "event": "PostToolUse",
                    "matcher_type": type(bad_matcher).__name__,
                    "rule_index": 0,
                    "owned": False,
                }
            ], data

    @pytest.mark.parametrize(
        "bad_matcher", [None, 7, ["Write"], {"tool": "Write"}], ids=["null", "int", "list", "dict"]
    )
    async def test_malformed_owned_target_rule_is_reported_out_of_sync(
        self, app, client: AsyncClient, tmp_path, bad_matcher
    ):
        """The panel mirrors the merge (#1986 review): an ownership-marked
        target rule with a malformed matcher is one the next sync PRUNES —
        pre-validation releases really did write such rules — so it must count
        toward ``out_of_sync``, in both the canonical-empty branch and the
        main diff path, and be listed as an owned malformed row.
        """
        bad = self._rule("", "echo bad")
        bad["matcher"] = bad_matcher
        owned_bad = self._rule("", "echo owned")
        owned_bad["matcher"] = bad_matcher
        owned_bad["hooks"][0]["statusMessage"] = "memtomem · PostToolUse"

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": {"PostToolUse": [bad]}}), encoding="utf-8")
        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {"PostToolUse": [owned_bad]}}), encoding="utf-8")
        app.state.project_root = tmp_path

        # Canonical-empty branch (every canonical rule dropped).
        resp = await client.get("/api/settings-sync?target_scope=user")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "out_of_sync", data
        assert data["target_hooks"]["malformed"][0]["owned"] is True, data

        # Main diff path: a healthy canonical rule beside it, already synced —
        # the malformed owned rule alone must keep the status out_of_sync.
        good = self._rule("Write", "echo good")
        canonical.write_text(json.dumps({"hooks": {"PostToolUse": [good]}}), encoding="utf-8")
        stamped_good = self._rule("Write", "echo good")
        stamped_good["hooks"][0]["statusMessage"] = "memtomem · PostToolUse"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [owned_bad, stamped_good]}}), encoding="utf-8"
        )
        resp = await client.get("/api/settings-sync?target_scope=user")
        assert resp.json()["status"] == "out_of_sync", resp.json()

    async def test_canonical_only_malformed_surfaces_warnings(
        self, app, client: AsyncClient, tmp_path
    ):
        """A canonical whose ONLY rule is malformed must not render as a bare
        "no hooks" (#1986 review): the GET carries the fan-out's drop warning
        so the panel can say WHY the rule the user just authored is invisible.
        """
        bad = self._rule("", "echo bad")
        bad["matcher"] = ["Write"]
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": {"PostToolUse": [bad]}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.get("/api/settings-sync?target_scope=user")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "no_hooks", data
        assert any("non-string matcher" in w for w in data["matcher_warnings"]), data

    async def test_dedup_when_target_has_multiple_same_matcher_rules(
        self, app, client: AsyncClient, tmp_path
    ):
        """Pin: target rules with the same (event, matcher) should not collapse during indexing.

        The user can keep two PostToolUse rules under the same matcher (or
        omit the matcher on both — record-format hooks allow that). Earlier
        the route indexed ``target_index`` as ``dict[(event, matcher), dict]``,
        so the second rule silently shadowed the first. A byte-identical
        canonical contribution then mismatched the second and reported a
        false-positive conflict. Mirrors the merge-side fix in PR #844 for
        the corresponding silent-collapse bug on the conflict reporter
        path.
        """
        existing_a = self._rule("Write", "echo first")
        existing_b = self._rule("Write", "echo second")
        # Canonical is byte-identical to the user's first rule.
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": {"PostToolUse": [existing_a]}}), encoding="utf-8")

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [existing_a, existing_b]}}),
            encoding="utf-8",
        )
        app.state.project_root = tmp_path

        resp = await client.get("/api/settings-sync?target_scope=user")
        data = resp.json()

        assert data["status"] == "in_sync"  # was "conflicts" before the fix
        assert data["hooks"]["conflicts"] == []
        assert len(data["hooks"]["synced"]) == 1
        assert data["hooks"]["synced"][0]["matcher"] == "Write"

    async def test_resolve_replaces_rule(self, app, client: AsyncClient, tmp_path):
        """POST /resolve replaces the target's rule with canonical version."""
        canonical_rule = self._rule("Write", "echo new")
        target_rule = self._rule("Write", "echo old")

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [canonical_rule]}}), encoding="utf-8"
        )

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {"PostToolUse": [target_rule]}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Write", "action": "use_proposed"},
        )
        data = resp.json()
        assert data["status"] == "ok"

        updated = json.loads(target.read_text(encoding="utf-8"))
        assert updated["hooks"]["PostToolUse"][0]["hooks"][0]["command"] == "echo new"

    async def test_resolve_missing_canonical_returns_404(self, app, client: AsyncClient, tmp_path):
        """POST /resolve when canonical file doesn't exist returns HTTP 404."""
        # No .memtomem/settings.json created in tmp_path
        app.state.project_root = tmp_path
        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Write", "action": "use_proposed"},
        )
        assert resp.status_code == 404
        assert resp.json()["detail"]["error_kind"] == "missing"
        assert "Canonical source does not exist" in resp.json()["detail"]["message"]

    async def test_resolve_unknown_action_returns_400(self, app, client: AsyncClient, tmp_path):
        """POST /resolve with invalid action returns HTTP 400."""
        app.state.project_root = tmp_path
        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Write", "action": "bad_action"},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"]["error_kind"] == "validation"
        assert "Unknown action" in resp.json()["detail"]["message"]

    async def test_resolve_missing_rule_returns_404(self, app, client: AsyncClient, tmp_path):
        """POST /resolve for non-existent rule returns HTTP 404."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": {}}), encoding="utf-8")

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Write", "action": "use_proposed"},
        )
        assert resp.status_code == 404
        assert resp.json()["detail"]["error_kind"] == "missing"
        assert "not in canonical source" in resp.json()["detail"]["message"]

    async def test_resolve_array_form_canonical_hooks_returns_422(
        self, app, client: AsyncClient, tmp_path
    ):
        """Array-form canonical hooks (valid JSON, wrong shape) escaped the
        canonical-side read as an AttributeError 500 while the GET diff
        reports a structured shape error — mirror the target-side guard
        instead (#1247 id 51). Fires before the target file is touched, so
        no target fixture is needed."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": [self._rule("Write")]}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Write", "action": "use_proposed"},
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error_kind"] == "validation"
        assert "Canonical hooks is not a record" in resp.json()["detail"]["message"]

    async def test_resolve_non_list_canonical_event_returns_422(
        self, app, client: AsyncClient, tmp_path
    ):
        """A non-list canonical event value must 422 like the target-side
        guard, not crash mid-iteration (#1247 id 51)."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": {"PostToolUse": 42}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Write", "action": "use_proposed"},
        )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error_kind"] == "validation"
        assert "Canonical hook event is not a list" in resp.json()["detail"]["message"]

    async def test_resolve_missing_hooks_key_stays_404(self, app, client: AsyncClient, tmp_path):
        """Regression guard for the shape fix (#1247 id 51, Codex design
        round): a canonical with NO hooks key keeps the legacy "rule not
        found" 404 — the record guard must not turn the missing-key case
        into a 422."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"editor": "vim"}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Write", "action": "use_proposed"},
        )
        assert resp.status_code == 404
        assert resp.json()["detail"]["error_kind"] == "missing"
        assert "not in canonical source" in resp.json()["detail"]["message"]

    async def test_conflict_payload_carries_rule_identity(self, app, client: AsyncClient, tmp_path):
        """Issue #1112: each conflict row exposes a stable identity for both
        the target row (``target_rule_index`` + ``target_rule_hash``) and the
        proposed canonical rule (``proposed_hash``) so the resolve endpoint can
        address the exact row."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo new")]}}),
            encoding="utf-8",
        )
        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo old")]}}),
            encoding="utf-8",
        )
        app.state.project_root = tmp_path

        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        c = data["hooks"]["conflicts"][0]
        assert c["target_rule_index"] == 0
        assert isinstance(c["target_rule_hash"], str) and len(c["target_rule_hash"]) == 64
        assert isinstance(c["proposed_hash"], str) and len(c["proposed_hash"]) == 64
        # Target identity hashes the unstamped on-disk row; the proposed
        # identity hashes the marker-stamped canonical rule, so they differ.
        assert c["target_rule_hash"] != c["proposed_hash"]

    async def test_resolve_replaces_rule_by_identity(self, app, client: AsyncClient, tmp_path):
        """Issue #1112: the single-conflict case resolves via exact identity
        (regression) — the row addressed by index+hash is replaced with the
        proposed canonical rule."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo new")]}}),
            encoding="utf-8",
        )
        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo old")]}}),
            encoding="utf-8",
        )
        app.state.project_root = tmp_path

        c = (await client.get("/api/settings-sync?target_scope=user")).json()["hooks"]["conflicts"][
            0
        ]
        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={
                "event": "PostToolUse",
                "matcher": "Write",
                "action": "use_proposed",
                "rule_index": c["target_rule_index"],
                "rule_hash": c["target_rule_hash"],
                "proposed_hash": c["proposed_hash"],
            },
        )
        assert resp.json()["status"] == "ok"
        updated = json.loads(target.read_text(encoding="utf-8"))
        assert updated["hooks"]["PostToolUse"][0]["hooks"][0]["command"] == "echo new"

    async def test_two_same_matcher_conflicts_resolve_independently(
        self, app, client: AsyncClient, tmp_path
    ):
        """Issue #1112: two canonical rules under one matcher each conflict with
        a *distinct* user row. Resolving the conflict bound to the Nth row must
        update that Nth row and leave the others alone — the by-label bug would
        have rewritten row 0 and left the real conflict unresolved."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            self._rule("Write", "echo c1"),
                            self._rule("Write", "echo c2"),
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            self._rule("Write", "echo u1"),
                            self._rule("Write", "echo u2"),
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        app.state.project_root = tmp_path

        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        assert data["status"] == "conflicts"
        conflicts = data["hooks"]["conflicts"]
        assert len(conflicts) == 2
        by_index = {c["target_rule_index"]: c for c in conflicts}
        # Distinct target rows — not both pointing at the first slot.
        assert set(by_index) == {0, 1}
        assert by_index[1]["existing"]["hooks"][0]["command"] == "echo u2"
        assert by_index[1]["proposed"]["hooks"][0]["command"] == "echo c2"

        # Resolve only the row-1 conflict.
        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={
                "event": "PostToolUse",
                "matcher": "Write",
                "action": "use_proposed",
                "rule_index": by_index[1]["target_rule_index"],
                "rule_hash": by_index[1]["target_rule_hash"],
                "proposed_hash": by_index[1]["proposed_hash"],
            },
        )
        assert resp.json()["status"] == "ok"
        rules = json.loads(target.read_text(encoding="utf-8"))["hooks"]["PostToolUse"]
        assert rules[0]["hooks"][0]["command"] == "echo u1"  # untouched
        assert rules[1]["hooks"][0]["command"] == "echo c2"  # the Nth row

        # Resolving the row-0 conflict (its identity is still valid since
        # row 0 was untouched) replaces the first row with the first rule.
        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={
                "event": "PostToolUse",
                "matcher": "Write",
                "action": "use_proposed",
                "rule_index": by_index[0]["target_rule_index"],
                "rule_hash": by_index[0]["target_rule_hash"],
                "proposed_hash": by_index[0]["proposed_hash"],
            },
        )
        assert resp.json()["status"] == "ok"
        rules = json.loads(target.read_text(encoding="utf-8"))["hooks"]["PostToolUse"]
        assert rules[0]["hooks"][0]["command"] == "echo c1"
        assert rules[1]["hooks"][0]["command"] == "echo c2"

    async def test_resolve_stale_hash_returns_aborted(self, app, client: AsyncClient, tmp_path):
        """Issue #1112: an out-of-date ``rule_hash`` (the row moved or changed
        under the client) aborts with a clear message instead of silently
        replacing the wrong row."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo new")]}}),
            encoding="utf-8",
        )
        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo old")]}}),
            encoding="utf-8",
        )
        app.state.project_root = tmp_path

        c = (await client.get("/api/settings-sync?target_scope=user")).json()["hooks"]["conflicts"][
            0
        ]
        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={
                "event": "PostToolUse",
                "matcher": "Write",
                "action": "use_proposed",
                "rule_index": c["target_rule_index"],
                "rule_hash": "0" * 64,  # stale / wrong identity
                "proposed_hash": c["proposed_hash"],
            },
        )
        # Stale-write aborts are HTTP 409, matching the
        # Skills/Commands/Agents envelope contract (#1229).
        assert resp.status_code == 409
        body = resp.json()
        assert body["status"] == "aborted"
        assert "changed" in body["reason"].lower()
        # No silent mis-resolve: the target row is left exactly as it was.
        rules = json.loads(target.read_text(encoding="utf-8"))["hooks"]["PostToolUse"]
        assert rules[0]["hooks"][0]["command"] == "echo old"

    async def test_more_canonical_than_user_rows_stays_conflict_not_pending(
        self, app, client: AsyncClient, tmp_path
    ):
        """Issue #1112 (Codex r1): when canonical emits more colliding rules
        under a matcher than there are user rows, the overflow must remain a
        conflict — ``_merge_hooks_record`` warns and never appends while a
        same-matcher user rule exists, so reporting the overflow as ``pending``
        ("will be added") would lie about what a sync does."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            self._rule("Write", "echo c1"),
                            self._rule("Write", "echo c2"),
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo u1")]}}),
            encoding="utf-8",
        )
        app.state.project_root = tmp_path

        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        assert data["status"] == "conflicts"
        # Both canonical rules collide with the single user row → two
        # conflicts, zero pending (a sync would emit two warnings, add none).
        assert len(data["hooks"]["conflicts"]) == 2
        assert data["hooks"]["pending"] == []

    async def test_resolve_partial_identity_returns_400(self, app, client: AsyncClient, tmp_path):
        """Issue #1112 (Codex r2): rule identity is all-or-nothing. A request
        with a target row identity but no ``proposed_hash`` would pin the exact
        row yet pick the first canonical same-matcher rule — wrong when canonical
        is duplicated — so it is rejected rather than silently mis-resolved."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo new")]}}),
            encoding="utf-8",
        )
        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo old")]}}),
            encoding="utf-8",
        )
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={
                "event": "PostToolUse",
                "matcher": "Write",
                "action": "use_proposed",
                "rule_index": 0,
                "rule_hash": "a" * 64,
                # proposed_hash deliberately omitted → partial identity.
            },
        )
        assert resp.status_code == 400
        assert resp.json()["detail"]["error_kind"] == "validation"
        assert "Partial rule identity" in resp.json()["detail"]["message"]
        # Target untouched by the rejected request.
        rules = json.loads(target.read_text(encoding="utf-8"))["hooks"]["PostToolUse"]
        assert rules[0]["hooks"][0]["command"] == "echo old"

    async def test_marked_rule_differing_is_not_conflict(self, app, client: AsyncClient, tmp_path):
        """ADR-0019: a memtomem-marked target rule that differs is a pending
        update (a plain re-sync fixes it), not a user conflict (issue #1110)."""
        canonical_rule = self._rule("Write", "mm index --v2")
        # Target rule is memtomem-owned (statusMessage marker) with the old command.
        marked = {
            "matcher": "Write",
            "hooks": [
                {
                    "type": "command",
                    "command": "mm index --v1",
                    "statusMessage": "memtomem · PostToolUse",
                }
            ],
        }

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [canonical_rule]}}), encoding="utf-8"
        )

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {"PostToolUse": [marked]}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.get("/api/settings-sync?target_scope=user")
        data = resp.json()
        assert data["status"] != "conflicts"
        assert data["hooks"]["conflicts"] == []
        assert len(data["hooks"]["pending"]) == 1
        assert data["hooks"]["pending"][0]["matcher"] == "Write"

    async def test_resolve_writes_ownership_marker(self, app, client: AsyncClient, tmp_path):
        """ADR-0019: resolving via 'use memtomem's version' writes a *marked*
        rule, so a later GET reports it synced rather than re-flagging it."""
        canonical_rule = self._rule("Write", "echo new")
        target_rule = self._rule("Write", "echo old")

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [canonical_rule]}}), encoding="utf-8"
        )

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {"PostToolUse": [target_rule]}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/settings-sync/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Write", "action": "use_proposed"},
        )
        assert resp.json()["status"] == "ok"

        written = json.loads(target.read_text(encoding="utf-8"))
        handler = written["hooks"]["PostToolUse"][0]["hooks"][0]
        assert handler["statusMessage"].startswith("memtomem · ")

        # A follow-up sync status read sees it as synced, not a conflict.
        resp2 = await client.get("/api/settings-sync?target_scope=user")
        data = resp2.json()
        assert data["status"] == "in_sync"
        assert data["hooks"]["conflicts"] == []

    async def test_diff_mirrors_merge_owned_slot_fifo(self, app, client: AsyncClient, tmp_path):
        """ADR-0019: with two canonical rules at one matcher and a target that
        has one owned + one user rule there, the GET diff consumes the single
        owned slot (1 pending) and reports the leftover as a conflict — matching
        what a sync actually does (Codex review)."""
        marked = {
            "matcher": "Write",
            "hooks": [
                {
                    "type": "command",
                    "command": "mm a --v1",
                    "statusMessage": "memtomem · PostToolUse",
                }
            ],
        }
        user_rule = self._rule("Write", "echo user")

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            self._rule("Write", "mm a --v2"),
                            self._rule("Write", "mm b"),
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [marked, user_rule]}}), encoding="utf-8"
        )
        app.state.project_root = tmp_path

        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        # One owned slot → one managed-update pending; the second canonical
        # rule has no slot and collides with the user rule → one conflict.
        assert len(data["hooks"]["pending"]) == 1
        assert len(data["hooks"]["conflicts"]) == 1
        assert data["hooks"]["conflicts"][0]["existing"]["hooks"][0]["command"] == "echo user"

    async def test_diff_consumes_owned_slot_before_user_equality(
        self, app, client: AsyncClient, tmp_path
    ):
        """ADR-0019: a stale owned rule + a user rule that equals canonical (same
        matcher) → the owned slot is consumed first, so GET reports the update as
        pending (the sync still replaces the stale rule), not a false in_sync."""
        marked_stale = {
            "matcher": "Write",
            "hooks": [
                {
                    "type": "command",
                    "command": "mm a --v1",
                    "statusMessage": "memtomem · PostToolUse",
                }
            ],
        }
        user_equal = self._rule("Write", "mm a --v2")  # functionally == canonical

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "mm a --v2")]}}),
            encoding="utf-8",
        )

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [marked_stale, user_equal]}}), encoding="utf-8"
        )
        app.state.project_root = tmp_path

        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        assert data["status"] == "out_of_sync"
        assert len(data["hooks"]["pending"]) == 1
        assert data["hooks"]["conflicts"] == []

    async def test_diff_owned_target_only_is_out_of_sync(self, app, client: AsyncClient, tmp_path):
        """ADR-0019: a memtomem-owned rule under an event canonical no longer
        emits is pruned by a sync, so GET reports out_of_sync (not in_sync) even
        when every canonical rule is already synced."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "mm index")]}}),
            encoding="utf-8",
        )
        # Target: the PostToolUse rule already synced (marked), plus a stale
        # memtomem-owned SessionStart rule the canonical no longer emits.
        synced_marked = {
            "matcher": "Write",
            "hooks": [
                {
                    "type": "command",
                    "command": "mm index",
                    "statusMessage": "memtomem · PostToolUse",
                }
            ],
        }
        stale_owned = {
            "matcher": "",
            "hooks": [
                {"type": "command", "command": "mm log", "statusMessage": "memtomem · SessionStart"}
            ],
        }

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [synced_marked], "SessionStart": [stale_owned]}}),
            encoding="utf-8",
        )
        app.state.project_root = tmp_path

        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        assert data["status"] == "out_of_sync"  # stale owned rule will be pruned
        assert data["hooks"]["conflicts"] == []
        assert data["hooks"]["pending"] == []  # nothing to add; only a removal

    async def test_diff_surplus_owned_duplicate_is_out_of_sync(
        self, app, client: AsyncClient, tmp_path
    ):
        """ADR-0019: two memtomem-owned rules at one matcher but a single
        canonical rule → the surplus owned rule will be pruned, so GET reports
        out_of_sync even though the first owned rule is already synced."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "mm index")]}}),
            encoding="utf-8",
        )
        o1 = {
            "matcher": "Write",
            "hooks": [
                {
                    "type": "command",
                    "command": "mm index",
                    "statusMessage": "memtomem · PostToolUse",
                }
            ],
        }
        o2 = {
            "matcher": "Write",
            "hooks": [
                {
                    "type": "command",
                    "command": "mm index --dup",
                    "statusMessage": "memtomem · PostToolUse",
                }
            ],
        }

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {"PostToolUse": [o1, o2]}}), encoding="utf-8")
        app.state.project_root = tmp_path

        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        assert data["status"] == "out_of_sync"  # surplus owned rule will be pruned
        assert data["hooks"]["conflicts"] == []
        assert len(data["hooks"]["synced"]) == 1  # first owned rule matches canonical

    async def test_diff_empty_canonical_owned_target_is_out_of_sync(
        self, app, client: AsyncClient, tmp_path
    ):
        """ADR-0019: an empty canonical still prunes memtomem-owned target rules,
        so GET reports out_of_sync (not no_hooks); a target with only user rules
        stays no_hooks."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": {}}), encoding="utf-8")

        owned = {
            "matcher": "Write",
            "hooks": [
                {
                    "type": "command",
                    "command": "mm index",
                    "statusMessage": "memtomem · PostToolUse",
                }
            ],
        }

        target = Path.home() / ".claude" / "settings.json"
        # Owned rule present → a sync prunes it → out_of_sync.
        target.write_text(json.dumps({"hooks": {"PostToolUse": [owned]}}), encoding="utf-8")
        app.state.project_root = tmp_path
        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        assert data["status"] == "out_of_sync"

        # Only user rules → nothing for memtomem to do → no_hooks.
        target.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Bash", "echo user")]}}),
            encoding="utf-8",
        )
        data = (await client.get("/api/settings-sync?target_scope=user")).json()
        assert data["status"] == "no_hooks"

    # -- URL alias tests (/api/context/settings/*) ----------------------------

    async def test_alias_get_context_settings(self, app, client: AsyncClient, tmp_path):
        """GET /api/context/settings returns same result as /api/settings-sync."""
        app.state.project_root = tmp_path
        resp = await client.get("/api/context/settings")
        assert resp.status_code == 200
        assert resp.json()["status"] == "no_source"

    async def test_alias_post_context_settings_sync(self, app, client: AsyncClient, tmp_path):
        """POST /api/context/settings/sync runs the settings merge."""
        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(json.dumps({"hooks": {}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/context/settings/sync",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 200
        assert "results" in resp.json()

    async def test_post_refuses_host_write_by_default(
        self, app, client: AsyncClient, tmp_path, _isolated_home
    ):
        """``POST /api/settings-sync`` without a body refuses host writes by
        default — review item 1 on PR #484. Library-level gate threading."""
        project = tmp_path / "proj"
        project.mkdir()
        canonical = project / ".memtomem" / "settings.json"
        canonical.parent.mkdir(parents=True)
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo")]}}),
            encoding="utf-8",
        )
        app.state.project_root = project

        resp = await client.post(
            "/api/settings-sync?target_scope=user",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 200
        results = resp.json()["results"]
        claude = next(r for r in results if r["name"] == "claude_settings")
        assert claude["status"] == "needs_confirmation"
        assert "outside the project root" in claude["reason"]
        assert not (_isolated_home / ".claude" / "settings.json").exists()

    async def test_post_proceeds_with_allow_host_writes_true(
        self, app, client: AsyncClient, tmp_path, _isolated_home
    ):
        project = tmp_path / "proj"
        project.mkdir()
        canonical = project / ".memtomem" / "settings.json"
        canonical.parent.mkdir(parents=True)
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [self._rule("Write", "echo")]}}),
            encoding="utf-8",
        )
        app.state.project_root = project

        resp = await client.post(
            "/api/settings-sync?target_scope=user",
            json={"allow_host_writes": True},
        )
        assert resp.status_code == 200
        results = resp.json()["results"]
        claude = next(r for r in results if r["name"] == "claude_settings")
        assert claude["status"] == "ok"
        assert (_isolated_home / ".claude" / "settings.json").is_file()

    async def test_alias_post_context_settings_resolve(self, app, client: AsyncClient, tmp_path):
        """POST /api/context/settings/resolve resolves a hook conflict."""
        canonical_rule = self._rule("Edit", "echo v2")
        target_rule = self._rule("Edit", "echo v1")

        canonical = tmp_path / ".memtomem" / "settings.json"
        canonical.parent.mkdir()
        canonical.write_text(
            json.dumps({"hooks": {"PostToolUse": [canonical_rule]}}), encoding="utf-8"
        )

        target = Path.home() / ".claude" / "settings.json"
        target.write_text(json.dumps({"hooks": {"PostToolUse": [target_rule]}}), encoding="utf-8")
        app.state.project_root = tmp_path

        resp = await client.post(
            "/api/context/settings/resolve?target_scope=user",
            json={"event": "PostToolUse", "matcher": "Edit", "action": "use_proposed"},
        )
        data = resp.json()
        assert data["status"] == "ok"

        updated = json.loads(target.read_text(encoding="utf-8"))
        assert updated["hooks"]["PostToolUse"][0]["hooks"][0]["command"] == "echo v2"


# ---------------------------------------------------------------------------
# PATCH /api/config  (config mutation)
# ---------------------------------------------------------------------------


class TestConfigPatch:
    async def test_patch_mutable_field(self, client: AsyncClient):
        """Patching a mutable field succeeds and returns applied change."""
        resp = await client.patch(
            "/api/config",
            json={"search": {"default_top_k": 20}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["applied"]) == 1
        assert data["applied"][0]["field"] == "search.default_top_k"
        assert data["applied"][0]["new_value"] == "20"

    async def test_patch_onnx_batch_size_runtime_field(self, app, client: AsyncClient):
        resp = await client.patch(
            "/api/config",
            json={"embedding": {"onnx_batch_size": 4}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["applied"] == [
            {
                "field": "embedding.onnx_batch_size",
                "old_value": "8",
                "new_value": "4",
            }
        ]
        assert app.state.config.embedding.onnx_batch_size == 4

    async def test_patch_reads_the_isolated_override_file(
        self, client: AsyncClient, _isolated_config_paths: Path
    ):
        """The reload ahead of a patch reads the *fixture's* ``config.json``.

        Pins the ``_CONFIG_OVERRIDE_PATH`` half of ``_isolated_config_paths``:
        drop that redirect and this handler reads the real
        ``~/.memtomem/config.json`` again, whose ``onnx_batch_size`` is not 6.
        """
        from memtomem.config import _override_path

        (_isolated_config_paths / "config.json").write_text(
            json.dumps({"embedding": {"onnx_batch_size": 6}}), encoding="utf-8"
        )
        # Behaviour alone would still pass if the real file happened to hold 6.
        assert _override_path() == _isolated_config_paths / "config.json"

        resp = await client.patch(
            "/api/config",
            json={"embedding": {"onnx_batch_size": 4}},
        )
        assert resp.status_code == 200
        assert resp.json()["applied"] == [
            {
                "field": "embedding.onnx_batch_size",
                "old_value": "6",
                "new_value": "4",
            }
        ]

    async def test_patch_reads_the_isolated_config_d_fragments(
        self, client: AsyncClient, _isolated_config_paths: Path
    ):
        """Same, for the ``config.d`` half of the redirect.

        ``current_signature`` and the rebuild resolve fragments through their
        own module constant, so patching only ``_CONFIG_OVERRIDE_PATH`` would
        still let the real ``~/.memtomem/config.d`` reach the config the
        handler serves.
        """
        from memtomem.config import _config_d_path

        fragments = _isolated_config_paths / "config.d"
        fragments.mkdir()
        (fragments / "10-batch.json").write_text(
            json.dumps({"embedding": {"onnx_batch_size": 6}}), encoding="utf-8"
        )
        assert _config_d_path() == fragments

        resp = await client.patch(
            "/api/config",
            json={"embedding": {"onnx_batch_size": 4}},
        )
        assert resp.status_code == 200
        assert resp.json()["applied"] == [
            {
                "field": "embedding.onnx_batch_size",
                "old_value": "6",
                "new_value": "4",
            }
        ]

    async def test_patch_sequence_cap_is_restart_only(self, client: AsyncClient):
        resp = await client.patch(
            "/api/config",
            json={"embedding": {"max_sequence_tokens": 2048}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["applied"] == []
        assert "embedding.max_sequence_tokens: read-only field" in data["rejected"]

    async def test_patch_cpu_mem_arena_is_restart_only(self, client: AsyncClient):
        resp = await client.patch(
            "/api/config",
            json={"embedding": {"onnx_cpu_mem_arena": True}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["applied"] == []
        assert "embedding.onnx_cpu_mem_arena: read-only field" in data["rejected"]

    async def test_patch_readonly_field_rejected(self, client: AsyncClient):
        """Patching a read-only field is rejected."""
        resp = await client.patch(
            "/api/config",
            json={"embedding": {"provider": "openai"}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["applied"]) == 0
        assert any("read-only" in r for r in data["rejected"])

    async def test_patch_unknown_section_rejected(self, client: AsyncClient):
        """Unknown sections are reported in rejected list."""
        resp = await client.patch(
            "/api/config",
            json={"nonexistent": {"key": "val"}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["applied"]) == 0
        assert any("nonexistent" in r for r in data["rejected"])

    async def test_save_config(self, client: AsyncClient):
        """POST /api/config/save persists config.

        Patch the *route module's* binding, like ``test_patch_namespace_rules``
        below — patching ``memtomem.config.save_config_overrides`` misses the
        ``from memtomem.config import ...`` binding in ``routes/system.py``, so
        the real saver ran against the developer's ``~/.memtomem/config.json``
        (masked while leaked langfuse env kept its validation green, #1508).
        """
        with patch("memtomem.web.routes.system.save_config_overrides"):
            resp = await client.post("/api/config/save")
            assert resp.status_code == 200
            data = resp.json()
            assert data["ok"] is True

    async def test_patch_namespace_rules(self, app, client: AsyncClient):
        """PATCH /api/config accepts list[NamespacePolicyRule] as JSON-compatible dicts."""
        from memtomem.config import NamespacePolicyRule

        with patch("memtomem.web.routes.system.save_config_overrides"):
            resp = await client.patch(
                "/api/config",
                json={
                    "namespace": {
                        "rules": [
                            {"path_glob": "docs/**/*.md", "namespace": "docs"},
                            {"path_glob": "work/**/*.md", "namespace": "work"},
                        ]
                    }
                },
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data["applied"]) == 1
        assert data["applied"][0]["field"] == "namespace.rules"
        # Runtime config actually holds validated model instances.
        rules = app.state.config.namespace.rules
        assert len(rules) == 2
        assert all(isinstance(r, NamespacePolicyRule) for r in rules)
        assert rules[0].namespace == "docs"
        assert rules[1].namespace == "work"

    @pytest.mark.parametrize("pattern", ["", "!", "foo\\", "[z-a]", "[Z-a]"])
    async def test_patch_namespace_rules_validation_error(
        self, app, client: AsyncClient, _isolated_config_paths: Path, pattern
    ):
        """Invalid globs are rejected before mutation or persistence (#2432)."""
        path = _isolated_config_paths / "config.json"
        path.write_text(
            json.dumps({"namespace": {"rules": [{"path_glob": "docs/**", "namespace": "docs"}]}}),
            encoding="utf-8",
        )
        before = path.read_bytes()
        # Let the initial hot reload install the persisted baseline first.
        assert (await client.get("/api/config")).status_code == 200
        prior = app.state.config.namespace.rules
        assert prior[0].namespace == "docs"
        with patch("memtomem.web.routes.system.save_config_overrides") as save:
            resp = await client.patch(
                "/api/config",
                json={"namespace": {"rules": [{"path_glob": pattern, "namespace": "x"}]}},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["applied"]) == 0
        assert any("namespace.rules" in r for r in data["rejected"])
        assert any("path_glob" in r for r in data["rejected"])
        assert app.state.config.namespace.rules is prior
        assert path.read_bytes() == before
        save.assert_not_called()

    async def test_patch_supported_extensions(self, app, client: AsyncClient):
        """PATCH /api/config accepts indexing.supported_extensions as list[str].

        Regression guard for the MUTABLE_FIELDS entry added with the chip-input
        Settings UI (#584): if the entry is dropped, this PATCH falls through to
        ``read-only`` rejection and the GUI silently fails.
        """
        with patch("memtomem.web.routes.system.save_config_overrides"):
            resp = await client.patch(
                "/api/config",
                json={"indexing": {"supported_extensions": [".md", ".org", ".rst"]}},
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data["applied"]) == 1
        assert data["applied"][0]["field"] == "indexing.supported_extensions"
        # Compare as set — runtime ``setattr`` bypasses pydantic re-validation,
        # so the live container may be a list rather than the declared
        # ``frozenset[str]``. Both are accepted downstream.
        assert set(app.state.config.indexing.supported_extensions) == {
            ".md",
            ".org",
            ".rst",
        }


# ---------------------------------------------------------------------------
# Namespace CRUD
# ---------------------------------------------------------------------------


class TestNamespaceCRUD:
    async def test_get_namespace_info(self, client: AsyncClient):
        resp = await client.get("/api/namespaces/default")
        assert resp.status_code == 200
        data = resp.json()
        assert data["namespace"] == "default"
        assert data["chunk_count"] == 30
        assert data["description"] == "General"

    async def test_get_namespace_not_found(self, app, client: AsyncClient):
        app.state.storage.list_namespaces.return_value = [("default", 30), ("work", 12)]
        resp = await client.get("/api/namespaces/nonexistent")
        assert resp.status_code == 404

    async def test_update_namespace_meta(self, client: AsyncClient):
        resp = await client.patch(
            "/api/namespaces/default",
            json={"description": "Updated", "color": "#00ff00"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["namespace"] == "default"

    async def test_rename_namespace(self, app, client: AsyncClient):
        app.state.storage.rename_namespace = AsyncMock(
            return_value=NamespaceRenameResult(chunks_moved=30, metadata_renamed=True, merged=False)
        )
        app.state.storage.count_namespace_stored_and_listed = AsyncMock(return_value=(30, 30))
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "general"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["namespace"] == "general"
        assert data["chunk_count"] == 30

    async def test_rename_busy_is_retryable_503_and_claims_no_change(self, client: AsyncClient):
        with patch(
            "memtomem.web.routes.namespaces.namespace_management.rename_namespace",
            new=AsyncMock(side_effect=NamespaceMutationBusyError("snapshot changed")),
        ):
            resp = await client.post(
                "/api/namespaces/default/rename",
                json={"new_name": "general"},
            )

        assert resp.status_code == 503, resp.text
        assert "nothing was changed" in resp.json()["detail"]
        assert "/" not in resp.json()["detail"]

    async def test_rename_permanent_lock_failure_is_409_not_503_retryable(
        self, client: AsyncClient, caplog
    ):
        """A permanent sidecar/path failure must not return 503 or advise a retry (#4262)."""
        failing_path = "/tmp/locked-dir/.note.md.lock"
        with patch(
            "memtomem.web.routes.namespaces.namespace_management.rename_namespace",
            new=AsyncMock(
                side_effect=NamespaceMutationLockError(
                    f"Namespace mutation failed at {failing_path} (Permission denied); "
                    "nothing was changed in this operation.",
                    path=failing_path,
                )
            ),
        ):
            resp = await client.post(
                "/api/namespaces/default/rename",
                json={"new_name": "general"},
            )

        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert "nothing was changed" in detail
        assert "retry" not in detail.lower()
        assert "/" not in detail
        assert any(failing_path in r.getMessage() for r in caplog.records)

    async def test_rename_merge_reports_resulting_total(self, app, client: AsyncClient):
        """On a merge the moved count and the namespace's size differ.

        Reporting the moved count would contradict the list / info endpoints
        the UI reads right after the rename.
        """
        app.state.storage.rename_namespace = AsyncMock(
            return_value=NamespaceRenameResult(chunks_moved=2, metadata_renamed=False, merged=True)
        )
        app.state.storage.count_namespace_stored_and_listed = AsyncMock(return_value=(7, 7))
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "general", "merge": True},
        )
        assert resp.status_code == 200
        assert resp.json()["chunk_count"] == 7

    async def test_rename_receipt_reports_dropped_duplicates(self, app, client: AsyncClient):
        """A merge deletes the source's copy of chunks the target had — never silently."""
        app.state.storage.rename_namespace = AsyncMock(
            return_value=NamespaceRenameResult(
                chunks_moved=2, metadata_renamed=False, merged=True, duplicates_dropped=3
            )
        )
        app.state.storage.count_namespace_stored_and_listed = AsyncMock(return_value=(7, 7))
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "general", "merge": True},
        )
        assert resp.json()["duplicates_dropped"] == 3

    async def test_rename_missing_source_is_404(self, app, client: AsyncClient):
        """An all-zero result means the source held nothing — not a successful rename."""
        app.state.storage.rename_namespace = AsyncMock(
            return_value=NamespaceRenameResult(chunks_moved=0, metadata_renamed=False, merged=False)
        )
        app.state.storage.count_namespace_stored_and_listed = AsyncMock(return_value=(12, 12))
        resp = await client.post(
            "/api/namespaces/ghost/rename",
            json={"new_name": "general"},
        )
        assert resp.status_code == 404

    async def test_rename_namespace_conflict_is_409(self, app, client: AsyncClient):
        app.state.storage.rename_namespace = AsyncMock(
            side_effect=NamespaceConflictError("target already exists", reason_code="target_exists")
        )
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "general"},
        )
        assert resp.status_code == 409

    async def test_conflict_detail_is_actionable_on_this_surface(self, app, client: AsyncClient):
        """The UI has no merge affordance — don't tell the user to pass merge=True."""
        app.state.storage.rename_namespace = AsyncMock(
            side_effect=NamespaceConflictError(
                "Cannot rename namespace 'default' to 'general': target already exists "
                "(3 chunk(s), metadata row: yes)",
                reason_code="target_exists",
            )
        )
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "general"},
        )
        detail = resp.json()["detail"]
        assert "merge" not in detail and "ns_assign" not in detail

    async def test_conflict_detail_names_the_remedy_the_ui_has(self, app, client: AsyncClient):
        app.state.storage.rename_namespace = AsyncMock(
            side_effect=NamespaceConflictError("target already exists", reason_code="target_exists")
        )
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "general"},
        )
        assert "Choose a different name" in resp.json()["detail"]

    async def test_rename_onto_itself_is_409_not_500(self, app, client: AsyncClient):
        """Deterministic client input — must not land on the generic 500 handler."""
        app.state.storage.rename_namespace = AsyncMock(
            side_effect=NamespaceConflictError(
                "Cannot rename namespace onto itself", reason_code="same_name"
            )
        )
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "default"},
        )
        assert resp.status_code == 409

    async def test_rename_merge_rejects_stringified_bool(self, client: AsyncClient):
        """``merge`` is StrictBool: consolidation needs literal consent."""
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "general", "merge": "true"},
        )
        assert resp.status_code == 422

    async def test_rename_namespace_empty_name_rejected(self, client: AsyncClient):
        """Empty new_name is rejected by Pydantic min_length=1."""
        resp = await client.post(
            "/api/namespaces/default/rename",
            json={"new_name": ""},
        )
        assert resp.status_code == 422

    @pytest.mark.parametrize(
        "new_name",
        ["agent-runtime:foo:bar", "foo::bar", "a b", "!system", "a,b", "x*y"],
    )
    async def test_rename_refuses_new_name_mem_ns_rename_refuses(
        self, app, client: AsyncClient, new_name: str
    ):
        """``new_name`` gets the MCP tool's gate: 400, the same message, no storage call."""
        app.state.storage.reset_mock()
        resp = await client.post("/api/namespaces/default/rename", json={"new_name": new_name})
        assert resp.status_code == 400
        with pytest.raises(InvalidNameError) as expected:
            validate_namespace(new_name)
        assert resp.json()["detail"] == str(expected.value)
        # Not even the candidate read the rename coordinator starts with.
        assert app.state.storage.method_calls == []

    async def test_rename_moves_a_stored_name_that_fails_validation(self, app, client: AsyncClient):
        """The path name is matched as stored, so a literal ``!system`` can be renamed out."""
        app.state.storage.rename_namespace = AsyncMock(
            return_value=NamespaceRenameResult(chunks_moved=4, metadata_renamed=False, merged=False)
        )
        app.state.storage.count_namespace_stored_and_listed = AsyncMock(return_value=(4, 4))
        resp = await client.post("/api/namespaces/!system/rename", json={"new_name": "rescued"})
        assert resp.status_code == 200
        assert resp.json()["namespace"] == "rescued"
        assert app.state.storage.rename_namespace.await_args.args[:2] == ("!system", "rescued")

    async def test_delete_namespace(self, app, client: AsyncClient):
        app.state.storage.delete_by_namespace = AsyncMock(return_value=30)
        resp = await client.delete("/api/namespaces/default")
        assert resp.status_code == 200
        data = resp.json()
        assert data["deleted"] == 30


# ---------------------------------------------------------------------------
# Namespace tier split (ADR-0007 PR-A)
# ---------------------------------------------------------------------------


class TestNamespaceProdTier:
    """In ``prod`` mode the read+cosmetic surface (GET list, PATCH metadata)
    is mounted; the structural admin surface (per-NS info GET, rename,
    delete) returns 404. The dev-mode counterparts already pass via
    ``TestNamespaceCRUD`` — this class pins the asymmetry.
    """

    @pytest.fixture
    async def prod_client(self):
        application = create_app(lifespan=None, mode="prod")
        storage = AsyncMock()
        storage.transaction = MagicMock(side_effect=lambda **_: contextlib.nullcontext())
        storage.list_namespace_meta = AsyncMock(
            return_value=[
                {
                    "namespace": "default",
                    "chunk_count": 1,
                    "description": "",
                    "color": "",
                }
            ]
        )
        storage.list_namespaces = AsyncMock(return_value=[("default", 1)])
        storage.list_listed_namespaces = AsyncMock(return_value=[("default", 1)])
        storage.count_namespace_stored_and_listed = AsyncMock(return_value=(1, 1))
        storage.set_namespace_meta = AsyncMock()
        storage.get_namespace_meta = AsyncMock(
            return_value={"description": "Updated", "color": "#abcdef"}
        )
        application.state.storage = storage
        application.state.config = FakeConfig()
        transport = ASGITransport(app=application)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c

    async def test_list_endpoint_open_in_prod(self, prod_client: AsyncClient):
        resp = await prod_client.get("/api/namespaces")
        assert resp.status_code == 200

    async def test_patch_metadata_open_in_prod(self, prod_client: AsyncClient):
        resp = await prod_client.patch(
            "/api/namespaces/default",
            json={"description": "Updated", "color": "#abcdef"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["namespace"] == "default"
        assert data["description"] == "Updated"

    async def test_per_namespace_info_blocked_in_prod(self, prod_client: AsyncClient):
        resp = await prod_client.get("/api/namespaces/default")
        assert resp.status_code == 404

    async def test_rename_blocked_in_prod(self, prod_client: AsyncClient):
        resp = await prod_client.post(
            "/api/namespaces/default/rename",
            json={"new_name": "general"},
        )
        assert resp.status_code == 404

    async def test_delete_blocked_in_prod(self, prod_client: AsyncClient):
        resp = await prod_client.delete("/api/namespaces/default")
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Scratch workspace CRUD
# ---------------------------------------------------------------------------


class TestScratchCRUD:
    async def test_set_scratch(self, app, client: AsyncClient):
        app.state.storage.scratch_set = AsyncMock()
        resp = await client.post(
            "/api/scratch",
            json={"key": "task", "value": "write tests"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["key"] == "task"

    async def test_set_scratch_with_ttl(self, app, client: AsyncClient):
        app.state.storage.scratch_set = AsyncMock()
        resp = await client.post(
            "/api/scratch",
            json={"key": "tmp", "value": "ephemeral", "ttl_minutes": 60},
        )
        assert resp.status_code == 200
        app.state.storage.scratch_set.assert_called_once()
        # Verify expires_at was computed (non-None)
        call_kwargs = app.state.storage.scratch_set.call_args
        assert call_kwargs.kwargs.get("expires_at") is not None

    async def test_delete_scratch(self, app, client: AsyncClient):
        app.state.storage.scratch_delete = AsyncMock(return_value=True)
        resp = await client.delete("/api/scratch/task")
        assert resp.status_code == 200
        data = resp.json()
        assert data["key"] == "task"
        assert data["deleted"] is True

    async def test_promote_scratch(self, app, client: AsyncClient):
        app.state.storage.scratch_get = AsyncMock(
            return_value={"key": "note", "value": "promote me"}
        )
        app.state.storage.scratch_promote = AsyncMock()
        with patch("memtomem.tools.memory_writer.append_entry"):
            resp = await client.post(
                "/api/scratch/note/promote",
                json={},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["promoted"] is True
            assert data["key"] == "note"

    async def test_promote_scratch_not_found(self, app, client: AsyncClient):
        app.state.storage.scratch_get = AsyncMock(return_value=None)
        resp = await client.post(
            "/api/scratch/missing/promote",
            json={},
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Watchdog endpoints
# ---------------------------------------------------------------------------


class TestWatchdog:
    async def test_status_disabled(self, client: AsyncClient):
        """When no watchdog is configured, returns enabled=false."""
        resp = await client.get("/api/watchdog/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["enabled"] is False

    async def test_status_enabled(self, app, client: AsyncClient):
        mock_wd = MagicMock()
        mock_wd.get_status.return_value = {
            "enabled": True,
            "checks": {"storage": "ok"},
        }
        app.state.health_watchdog = mock_wd
        resp = await client.get("/api/watchdog/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["enabled"] is True
        assert "checks" in data

    async def test_history(self, app, client: AsyncClient):
        mock_wd = MagicMock()
        mock_wd.get_trends.return_value = {"check": "storage", "points": []}
        app.state.health_watchdog = mock_wd
        resp = await client.get(
            "/api/watchdog/history",
            params={"check": "storage", "hours": 24},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["check"] == "storage"

    async def test_run_disabled(self, client: AsyncClient):
        """POST /watchdog/run returns 400 when not configured."""
        resp = await client.post("/api/watchdog/run")
        assert resp.status_code == 400
        data = resp.json()
        assert data["enabled"] is False

    async def test_run_enabled(self, app, client: AsyncClient):
        mock_wd = AsyncMock()
        mock_wd.run_now = AsyncMock(return_value={"storage": "ok", "embedding": "ok"})
        app.state.health_watchdog = mock_wd
        resp = await client.post("/api/watchdog/run")
        assert resp.status_code == 200
        data = resp.json()
        assert data["storage"] == "ok"


# ---------------------------------------------------------------------------
# POST /api/export/import
# ---------------------------------------------------------------------------


class TestImport:
    async def test_import_json_bundle(self, client: AsyncClient):
        with patch("memtomem.tools.export_import.import_chunks") as mock_imp:
            from types import SimpleNamespace

            mock_imp.return_value = SimpleNamespace(
                total_chunks=5,
                imported_chunks=4,
                skipped_chunks=1,
                failed_chunks=0,
                conflict_skipped_chunks=0,
                updated_chunks=0,
                restored_relations=3,
                skipped_relations=2,
                failed_relations=1,
                warnings=["missing_source_files"],
                missing_source_files=2,
                unavailable_source_files=0,
            )
            resp = await client.post(
                "/api/export/import",
                files={"file": ("export.json", b'{"chunks":[]}', "application/json")},
            )
            assert resp.status_code == 200
            data = resp.json()
            assert data["total_chunks"] == 5
            assert data["imported_chunks"] == 4
            relation_counts = [
                data["restored_relations"],
                data["skipped_relations"],
                data["failed_relations"],
            ]
            assert relation_counts == [3, 2, 1]

    async def test_a_moved_embedding_policy_is_a_409_with_its_recovery(self, client: AsyncClient):
        from memtomem.errors import EmbeddingPolicyChangedError

        error = EmbeddingPolicyChangedError.vetted("policy moved; run embedding-reset")
        with patch("memtomem.tools.export_import.import_chunks", side_effect=error):
            resp = await client.post(
                "/api/export/import",
                files={"file": ("export.json", b'{"chunks":[]}', "application/json")},
            )
        assert resp.status_code == 409
        assert resp.json()["detail"] == {
            "detail": "embedding_policy_changed",
            "message": "policy moved; run embedding-reset",
        }

    async def test_import_rejects_non_json(self, client: AsyncClient):
        resp = await client.post(
            "/api/export/import",
            files={"file": ("data.csv", b"a,b,c", "text/csv")},
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# POST /api/reset
# ---------------------------------------------------------------------------


class TestResetAll:
    async def test_reset_returns_deleted_counts(self, client: AsyncClient):
        resp = await client.post("/api/reset")
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True
        assert data["deleted"]["chunks"] == 42
        assert data["total_deleted"] > 0

    async def test_reset_calls_storage_reset_all(self, app, client: AsyncClient):
        resp = await client.post("/api/reset")
        assert resp.status_code == 200
        app.state.storage.reset_all.assert_awaited_once()


# ---------------------------------------------------------------------------
# Integration test — real SQLite storage
# ---------------------------------------------------------------------------


class TestNamespaceIntegration:
    """End-to-end namespace CRUD with real SQLite storage."""

    @pytest.fixture
    async def real_client(self, tmp_path):
        """App backed by a real in-memory SQLite store."""
        from memtomem.config import Mem2MemConfig
        from memtomem.server.component_factory import create_components, close_components

        db_path = str(tmp_path / "integ.db")
        mem_dir = tmp_path / "memories"
        mem_dir.mkdir()

        config = Mem2MemConfig()
        config.storage.sqlite_path = Path(db_path)
        config.indexing.memory_dirs = [mem_dir]
        config.embedding.dimension = 768

        import memtomem.config as _cfg

        _orig = _cfg.load_config_overrides
        _cfg.load_config_overrides = lambda c: None
        comp = await create_components(config)
        _cfg.load_config_overrides = _orig

        application = create_app(lifespan=None, mode="dev")
        application.state.storage = comp.storage
        application.state.config = config
        application.state.embedder = comp.embedder
        application.state.search_pipeline = comp.search_pipeline
        application.state.index_engine = comp.index_engine
        application.state.dedup_scanner = AsyncMock()
        application.state.project_root = tmp_path

        transport = ASGITransport(app=application)
        async with AsyncClient(transport=transport, base_url="http://test") as c:
            yield c, comp

        await close_components(comp)

    async def test_namespace_crud_lifecycle(self, real_client):
        """Create chunk → set meta → rename ns → verify → delete ns."""
        client, comp = real_client
        storage = comp.storage

        # Insert a chunk into "alpha" namespace directly
        chunk = _make_test_chunk(namespace="alpha")
        await storage.upsert_chunks([chunk])

        # 1) List namespaces — "alpha" should appear
        resp = await client.get("/api/namespaces")
        assert resp.status_code == 200
        ns_names = [ns["namespace"] for ns in resp.json()["namespaces"]]
        assert "alpha" in ns_names

        # 2) Set metadata on "alpha"
        resp = await client.patch(
            "/api/namespaces/alpha",
            json={"description": "Test ns", "color": "#ff0000"},
        )
        assert resp.status_code == 200
        assert resp.json()["description"] == "Test ns"

        # 3) Rename "alpha" → "beta"
        resp = await client.post(
            "/api/namespaces/alpha/rename",
            json={"new_name": "beta"},
        )
        assert resp.status_code == 200
        assert resp.json()["namespace"] == "beta"
        assert resp.json()["chunk_count"] == 1

        # 4) Old name is gone
        resp = await client.get("/api/namespaces/alpha")
        assert resp.status_code == 404

        # 5) Delete "beta" — removes chunk
        resp = await client.delete("/api/namespaces/beta")
        assert resp.status_code == 200
        assert resp.json()["deleted"] == 1

        # 6) Verify empty
        resp = await client.get("/api/namespaces")
        assert resp.status_code == 200
        ns_names = [ns["namespace"] for ns in resp.json()["namespaces"]]
        assert "beta" not in ns_names
