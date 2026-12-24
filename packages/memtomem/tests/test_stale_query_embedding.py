"""A query is never ranked against vectors another model made (#4439).

A process that keeps running while another one resets the store to a new model
used to compare its old-model queries with the new vectors, silently when both
models share a dimension. Vector writes were already refused (#2620, #3294).
"""

from __future__ import annotations

import ast
import asyncio
import sqlite3
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlite_vec

import memtomem
from helpers import make_chunk
from memtomem.config import EmbeddingConfig, MMRConfig, SearchConfig, SessionSummaryConfig
from memtomem.config import StorageConfig
from memtomem.embedding.factory import create_embedder
from memtomem.embedding.identity import (
    EmbeddingIdentity,
    bind_embedding_identity,
    embedder_identity,
)
from memtomem.errors import (
    QueryEmbeddingDimensionError,
    SearchDeadlineExceeded,
    StaleQueryEmbeddingError,
)
from memtomem.models import NamespaceFilter
from memtomem.search.pipeline import SearchPipeline
from memtomem.services.search_service import dense_degraded_hint
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import serialize_f32

DIM = 8
OLD = EmbeddingIdentity("ollama", "model-old", DIM, "ollama:v1")
NEW = EmbeddingIdentity("ollama", "model-new", DIM, "ollama:v1")
OLD_VEC = [1.0] + [0.0] * (DIM - 1)
NEW_VEC = [0.0, 1.0] + [0.0] * (DIM - 2)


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
    """What another process's reset and forced re-index leave behind, in one commit."""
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


def _set_meta(db_path: Path, **rows: str | None) -> None:
    with sqlite3.connect(db_path) as db:
        for key, value in rows.items():
            db.execute("DELETE FROM _memtomem_meta WHERE key=?", (key,))
            if value is not None:
                db.execute("INSERT INTO _memtomem_meta VALUES (?,?)", (key, value))


@pytest.fixture
async def store(tmp_path):
    storage = _backend(tmp_path / "shared.db")
    await storage.initialize()
    await storage.upsert_chunks(
        [make_chunk(f"alpha note {n}", embedding=OLD_VEC, source=f"{n}.md") for n in range(2)]
    )
    try:
        yield tmp_path / "shared.db", storage
    finally:
        await storage.close()


class TestDenseSearchRefusal:
    async def test_a_matching_store_answers(self, store):
        _, storage = store
        assert len(await storage.dense_search(OLD_VEC, probe_identity=OLD)) == 2

    async def test_a_same_width_model_swap_is_refused(self, store):
        db_path, storage = store
        _peer_switches(db_path, NEW)

        with pytest.raises(StaleQueryEmbeddingError) as raised:
            await storage.dense_search(OLD_VEC, probe_identity=OLD)

        assert raised.value.public_message == str(raised.value)
        mismatch = raised.value.mismatch
        assert (mismatch["model_mismatch"], mismatch["dimension_mismatch"]) == (True, False)
        assert mismatch["stored"]["model"] == "model-new"
        assert mismatch["configured"]["model"] == "model-old"
        assert mismatch["changed_while_open"] is True

    async def test_a_vector_read_from_the_store_still_answers(self, store):
        """Dedup and similar-chunks probe with stored vectors, which stay comparable."""
        db_path, storage = store
        _peer_switches(db_path, NEW)
        assert len(await storage.dense_search(NEW_VEC)) == 2

    @pytest.mark.parametrize("reindex", [True, False])
    async def test_a_new_width_is_named_from_the_store(self, store, reindex):
        db_path, storage = store
        wide = EmbeddingIdentity("ollama", "model-old", 16, "ollama:v1")
        _peer_switches(db_path, wide, reindex=reindex)

        with pytest.raises(StaleQueryEmbeddingError) as raised:
            await storage.dense_search(OLD_VEC, probe_identity=OLD)

        assert raised.value.mismatch["stored"]["dimension"] == 16
        assert raised.value.mismatch["model_mismatch"] is False

    async def test_a_policy_only_change_is_refused(self, store):
        db_path, storage = store
        _set_meta(db_path, embedding_policy_fingerprint="ollama:v2")
        with pytest.raises(StaleQueryEmbeddingError) as raised:
            await storage.dense_search(OLD_VEC, probe_identity=OLD)
        assert raised.value.mismatch["policy_mismatch"] is True

    async def test_an_emptied_or_dropped_vector_table_is_refused(self, store):
        db_path, storage = store
        _peer_switches(db_path, NEW, reindex=False)
        with pytest.raises(StaleQueryEmbeddingError):
            await storage.dense_search(OLD_VEC, probe_identity=OLD)
        _peer_switches(db_path, EmbeddingIdentity("none", "", 0, "none:v1"))
        with pytest.raises(StaleQueryEmbeddingError):
            await storage.dense_search(OLD_VEC, probe_identity=OLD)

    async def test_nothing_sticks_so_a_switch_back_recovers(self, store):
        db_path, storage = store
        _peer_switches(db_path, NEW)
        with pytest.raises(StaleQueryEmbeddingError):
            await storage.dense_search(OLD_VEC, probe_identity=OLD)
        assert storage.embedding_mismatch is None

        _peer_switches(db_path, OLD)
        assert len(await storage.dense_search(OLD_VEC, probe_identity=OLD)) == 2

    async def test_the_probe_decides_not_the_backends_current_fields(self, store):
        """``revert_to_stored`` rewrites these fields while an old search may still run."""
        db_path, storage = store
        _peer_switches(db_path, NEW)
        storage._embedding_model = "model-new"
        with pytest.raises(StaleQueryEmbeddingError):
            await storage.dense_search(OLD_VEC, probe_identity=OLD)
        assert len(await storage.dense_search(NEW_VEC, probe_identity=NEW)) == 2

    async def test_a_mismatch_known_since_open_is_not_reported_as_a_change(self, store):
        db_path, _ = store
        late = _backend(db_path, NEW)
        await late.initialize()
        try:
            assert late.embedding_mismatch is not None
            with pytest.raises(StaleQueryEmbeddingError) as raised:
                await late.dense_search(NEW_VEC, probe_identity=NEW)
            assert raised.value.mismatch["changed_while_open"] is False
        finally:
            await late.close()

    @pytest.mark.parametrize(
        ("rows", "refused"),
        [
            ({"embedding_provider": None, "embedding_model": None}, False),
            ({"embedding_policy_fingerprint": None}, False),
            ({"embedding_dimension": None}, False),
            ({"embedding_model": None}, True),
            ({"embedding_provider": None}, True),
        ],
    )
    async def test_missing_rows_follow_the_open_time_rules(self, store, rows, refused):
        db_path, storage = store
        _set_meta(db_path, **rows)
        if refused:
            with pytest.raises(StaleQueryEmbeddingError):
                await storage.dense_search(OLD_VEC, probe_identity=OLD)
        else:
            assert len(await storage.dense_search(OLD_VEC, probe_identity=OLD)) == 2

    async def test_onnx_alias_spellings_are_one_model(self, store):
        db_path, storage = store
        policy = "onnx:v1"
        _set_meta(
            db_path,
            embedding_provider="onnx",
            embedding_model="BAAI/bge-m3",
            embedding_policy_fingerprint=policy,
        )
        probe = EmbeddingIdentity("onnx", "bge-m3", DIM, policy)
        assert len(await storage.dense_search(OLD_VEC, probe_identity=probe)) == 2


class _HookedConnection:
    """Runs *before* ahead of the n-th KNN statement; everything else passes through."""

    def __init__(self, conn, nth, before):
        self._conn, self._nth, self._before, self.matches = conn, nth, before, 0

    def execute(self, sql, *args):
        if "embedding MATCH" in sql:
            self.matches += 1
            if self.matches == self._nth:
                self._before()
        return self._conn.execute(sql, *args)


class TestRaces:
    def _hook(self, storage, nth, before) -> list[_HookedConnection]:
        real, seen = storage._run_read_in_thread, []

        async def run(db, fn):
            hooked = _HookedConnection(db, nth, before)
            seen.append(hooked)
            return await real(db, lambda _conn: fn(hooked))

        storage._run_read_in_thread = run
        return seen

    async def test_a_switch_just_before_the_knn_is_refused(self, store):
        """Every statement that precedes the KNN saw the old store."""
        db_path, storage = store
        seen = self._hook(storage, 1, lambda: _peer_switches(db_path, NEW))
        with pytest.raises(StaleQueryEmbeddingError):
            await storage.dense_search(OLD_VEC, probe_identity=OLD)
        assert seen[0].matches == 1

    async def test_a_switch_between_two_knn_attempts_is_refused(self, store):
        db_path, storage = store
        await storage.upsert_chunks(
            [make_chunk(f"near {n}", embedding=OLD_VEC, source=f"n{n}.md") for n in range(120)]
            + [make_chunk("far", embedding=NEW_VEC, source="far.md", namespace="far")]
        )
        seen = self._hook(storage, 2, lambda: _peer_switches(db_path, NEW))
        with pytest.raises(StaleQueryEmbeddingError):
            await storage.dense_search(
                OLD_VEC,
                top_k=1,
                namespace_filter=NamespaceFilter.parse("far"),
                probe_identity=OLD,
            )
        assert seen[0].matches >= 2


class TestFailurePrecedence:
    async def test_unverified_results_are_not_returned(self, store, monkeypatch):
        _, storage = store

        def broken(_db):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(storage, "_read_stamp_rows", broken)
        with pytest.raises(sqlite3.OperationalError, match="disk I/O"):
            await storage.dense_search(OLD_VEC, probe_identity=OLD)
        # The read's own failure wins when both fail.
        with pytest.raises(QueryEmbeddingDimensionError):
            await storage.dense_search([1.0], probe_identity=OLD)

    async def test_a_failure_in_a_matching_store_is_unchanged(self, store):
        _, storage = store
        with pytest.raises(QueryEmbeddingDimensionError):
            await storage.dense_search([1.0], probe_identity=OLD)

    @pytest.mark.parametrize("raised", [SearchDeadlineExceeded("late"), asyncio.CancelledError()])
    async def test_deadline_and_cancellation_pass_through(self, store, raised):
        db_path, storage = store
        _peer_switches(db_path, NEW)
        storage._run_read_in_thread = AsyncMock(side_effect=raised)
        with pytest.raises(type(raised)):
            await storage.dense_search(OLD_VEC, probe_identity=OLD)
        assert not storage._in_use_readers

    async def test_a_refusal_returns_its_connection(self, store):
        db_path, storage = store
        _peer_switches(db_path, NEW)
        for _ in range(len(storage._read_pool) + 2):
            with pytest.raises(StaleQueryEmbeddingError):
                await storage.dense_search(OLD_VEC, probe_identity=OLD)
        assert not storage._in_use_readers


class _Embedder:
    dimension = DIM

    def __init__(self, identity: EmbeddingIdentity = OLD) -> None:
        bind_embedding_identity(self, identity)
        self.pause: asyncio.Event | None = None
        self.entered = asyncio.Event()

    async def embed_query(self, _query):
        self.entered.set()
        if self.pause is not None:
            await self.pause.wait()
        return OLD_VEC

    async def embed_texts(self, texts, **_kwargs):
        return [OLD_VEC for _ in texts]


class TestPipeline:
    def _pipeline(self, storage, embedder=None, **config) -> SearchPipeline:
        return SearchPipeline(
            storage=storage,
            embedder=embedder or _Embedder(),
            config=SearchConfig(**config),
            mmr_config=MMRConfig(enabled=True),
            session_summary_config=SessionSummaryConfig(expansion_lookup_top_k=3),
        )

    async def test_a_stale_search_is_suppressed_and_says_so(self, store, monkeypatch):
        db_path, storage = store
        pipeline = self._pipeline(storage)
        monkeypatch.setattr(
            pipeline, "_session_summary_boost_sources", AsyncMock(return_value={"/tmp/0.md"})
        )
        dense, vectors = storage.dense_search, storage.get_embeddings_for_chunks
        storage.dense_search = AsyncMock(side_effect=dense)
        storage.get_embeddings_for_chunks = AsyncMock(side_effect=vectors)

        # Control: both later users of dense data run while the store matches.
        _, stats = await pipeline.search("alpha note", top_k=5)
        assert stats.dense_candidates == 2 and not stats.dense_suppressed_mismatch
        assert storage.dense_search.await_count == 2, "primary and rescue"
        assert storage.get_embeddings_for_chunks.await_count == 1, "MMR"

        _peer_switches(db_path, NEW)
        storage.dense_search.reset_mock()
        storage.get_embeddings_for_chunks.reset_mock()
        results, stats = await pipeline.search("alpha note now", top_k=5)

        assert stats.dense_suppressed_mismatch is True
        assert stats.mismatch_detail["stored"]["model"] == "model-new"
        assert stats.dense_error is None and stats.dense_candidates == 0
        assert len(results) == 2, "keyword hits are still returned"
        assert storage.dense_search.await_count == 1
        assert storage.get_embeddings_for_chunks.await_count == 0

        hint = dense_degraded_hint(stats.mismatch_detail)
        assert "restart this process" in hint and "model-new" in hint
        assert "reset" not in hint

    async def test_a_repeat_of_a_suppressed_query_recovers_with_the_store(self, store):
        db_path, storage = store
        pipeline = self._pipeline(storage)
        _peer_switches(db_path, NEW)
        _, stats = await pipeline.search("alpha", top_k=5)
        assert stats.dense_suppressed_mismatch is True
        _peer_switches(db_path, OLD)
        _, stats = await pipeline.search("alpha", top_k=5)
        assert stats.dense_suppressed_mismatch is False and stats.dense_candidates == 2

    async def test_dense_only_search_returns_nothing(self, store, monkeypatch):
        """With no leg left, the rescue lookup does not run either."""
        db_path, storage = store
        pipeline = self._pipeline(storage, enable_bm25=False)
        lookup = AsyncMock(return_value=set())
        monkeypatch.setattr(pipeline, "_session_summary_boost_sources", lookup)
        await pipeline.search("alpha before", top_k=5)
        assert lookup.await_count == 1

        _peer_switches(db_path, NEW)
        results, stats = await pipeline.search("alpha", top_k=5)
        assert results == [] and stats.dense_suppressed_mismatch is True
        assert lookup.await_count == 1

    async def test_a_revert_published_mid_search_does_not_vouch_for_the_old_query(self, store):
        """The revert makes the backend agree with the store; the query is still the old model's."""
        db_path, storage = store
        embedder = _Embedder()
        embedder.pause = asyncio.Event()
        search = asyncio.create_task(self._pipeline(storage, embedder).search("alpha", top_k=5))
        await embedder.entered.wait()
        _peer_switches(db_path, NEW)
        storage._embedding_model = "model-new"
        storage.clear_embedding_mismatch()
        embedder.pause.set()

        _, stats = await search
        assert stats.dense_suppressed_mismatch is True


class TestIdentityBinding:
    def test_the_factory_labels_what_it_builds(self):
        config = EmbeddingConfig(provider="ollama", model="model-old", dimension=DIM)
        embedder = create_embedder(config)
        config.model = "edited-later"
        assert embedder_identity(embedder) == OLD

    def test_a_mock_or_foreign_embedder_has_none(self):
        assert embedder_identity(AsyncMock()) is None
        assert embedder_identity(object()) is None

    def test_every_dense_search_call_says_where_its_vector_came_from(self):
        """Dedup alone probes only with stored vectors; every other caller embeds."""
        root = Path(memtomem.__file__).parent
        unlabelled = []
        for path in root.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "dense_search"
                    and "probe_identity" not in {k.arg for k in node.keywords}
                ):
                    unlabelled.append(path.relative_to(root).as_posix())
        assert unlabelled == ["search/dedup.py", "search/dedup.py"]


async def test_reading_the_stamp_is_cheap(store):
    """One indexed five-row read per search. The bound is loose: it catches a scan, not a drift."""
    _, storage = store
    async with storage._lease_read_db() as db:
        started = time.perf_counter()
        for _ in range(200):
            storage._stale_probe_error(db, OLD)
    assert (time.perf_counter() - started) / 200 < 0.005
