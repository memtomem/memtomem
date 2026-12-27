"""Tests for search pipeline stages (expansion, reranker, importance integration)."""

import asyncio
import contextlib

import pytest
from pathlib import Path
from uuid import uuid4
from memtomem.models import Chunk, ChunkMetadata, SearchResult


class TestMatchSourceFilter:
    """Pin: ``match_source_filter`` folds separators on both sides before
    comparing, so a POSIX-typed ``/tmp/keep/`` matches a Windows-stored
    ``\\tmp\\keep\\file.md`` (#720, sibling of #647).

    Without this pin a regression where someone removes the
    ``.replace("\\", "/")`` calls would still pass on POSIX (where
    backslashes never appear in native path strings) and only break on
    the Windows CI leg. Each row exercises a (filter shape, source
    shape) cross-product so both code branches (substring + glob) are
    covered with mixed separator inputs.
    """

    @pytest.mark.parametrize(
        "filter_str,source_path,expected",
        [
            # Substring branch — POSIX shape (identity on POSIX).
            ("/tmp/keep/", "/tmp/keep/policy.md", True),
            ("/tmp/other/", "/tmp/keep/policy.md", False),
            # Substring branch — POSIX filter, Windows-shape source.
            ("/tmp/keep/", "\\tmp\\keep\\policy.md", True),
            ("/tmp/other/", "\\tmp\\keep\\policy.md", False),
            # Substring branch — Windows filter, POSIX-shape source.
            ("\\tmp\\keep\\", "/tmp/keep/policy.md", True),
            # Substring branch — Windows-shape both sides.
            ("\\tmp\\keep\\", "\\tmp\\keep\\policy.md", True),
            # Glob branch — POSIX pattern, Windows-shape source.
            ("/tmp/*/policy.md", "\\tmp\\keep\\policy.md", True),
            ("/tmp/keep/*.txt", "\\tmp\\keep\\policy.md", False),
            # Glob branch — Windows pattern, POSIX-shape source.
            ("\\tmp\\*\\policy.md", "/tmp/keep/policy.md", True),
        ],
    )
    def test_separator_normalised_both_sides(self, filter_str, source_path, expected):
        from memtomem.search.pipeline import match_source_filter

        assert match_source_filter(filter_str, source_path) is expected


class TestMatchSourceFilterSubstring:
    """Pin: ``match_source_filter_substring`` folds separators on both
    sides before comparing — covers ``mem_decay`` /
    ``expire_chunks``, ``mem_auto_tag``, ``mem_export_chunks`` (#720).

    Substring-only contract: glob characters in the filter are treated
    as literals (no ``fnmatch`` fallback). The pin lets POSIX CI catch
    a future revert of the ``.replace("\\", "/")`` calls without
    depending on the Windows CI leg.
    """

    @pytest.mark.parametrize(
        "filter_str,source_path,expected",
        [
            # POSIX shape (identity on POSIX).
            ("/tmp/keep/", "/tmp/keep/policy.md", True),
            ("/tmp/other/", "/tmp/keep/policy.md", False),
            # POSIX filter, Windows-shape source — the #720 case.
            ("/tmp/keep/", "\\tmp\\keep\\policy.md", True),
            ("/tmp/other/", "\\tmp\\keep\\policy.md", False),
            # Windows filter, POSIX-shape source.
            ("\\tmp\\keep\\", "/tmp/keep/policy.md", True),
            # Windows-shape both sides.
            ("\\tmp\\keep\\", "\\tmp\\keep\\policy.md", True),
            # Glob characters in filter are literal — no fnmatch fallback.
            ("*.md", "\\tmp\\keep\\policy.md", False),
        ],
    )
    def test_separator_normalised_both_sides(self, filter_str, source_path, expected):
        from memtomem.search.pipeline import match_source_filter_substring

        assert match_source_filter_substring(filter_str, source_path) is expected


class TestMatchSourceFilterGlob:
    """Pin: ``match_source_filter_glob`` folds separators on both sides
    before ``fnmatch`` — covers ``mem_entity_scan`` (#720).

    Glob-only contract: substring filters that lack ``*?[`` characters
    only match exact filenames. The pin lets POSIX CI catch a future
    revert of the ``.replace("\\", "/")`` calls without depending on
    the Windows CI leg.
    """

    @pytest.mark.parametrize(
        "filter_str,source_path,expected",
        [
            # POSIX glob, Windows-shape source — the #720 case.
            ("/tmp/*/policy.md", "\\tmp\\keep\\policy.md", True),
            ("/tmp/keep/*.txt", "\\tmp\\keep\\policy.md", False),
            # Windows glob, POSIX-shape source.
            ("\\tmp\\*\\policy.md", "/tmp/keep/policy.md", True),
            # POSIX shape (identity on POSIX).
            ("/tmp/*/policy.md", "/tmp/keep/policy.md", True),
            # Substring-only filter — glob-only contract → no match.
            ("/tmp/keep", "\\tmp\\keep\\policy.md", False),
        ],
    )
    def test_separator_normalised_both_sides(self, filter_str, source_path, expected):
        from memtomem.search.pipeline import match_source_filter_glob

        assert match_source_filter_glob(filter_str, source_path) is expected


class TestPipelineQueryExpansion:
    """Test that query expansion modifies queries before retrieval."""

    @pytest.mark.asyncio
    async def test_tag_expansion_appends_terms(self):
        from memtomem.search.expansion import expand_query_tags

        class FakeStorage:
            async def get_tag_counts(self, *, project_context_root=None, **filters):
                return [("deployment", 10), ("kubernetes", 5), ("docker", 3)]

        result = await expand_query_tags("deploy containers", FakeStorage())
        # A fake that rejected a keyword would raise inside the helper, which then
        # returns the plain query; only the appended tag proves expansion ran.
        assert result == "deploy containers deployment"

    @pytest.mark.asyncio
    async def test_tag_expansion_no_match(self):
        from memtomem.search.expansion import expand_query_tags

        class FakeStorage:
            async def get_tag_counts(self, *, project_context_root=None, **filters):
                return [("python", 5)]

        result = await expand_query_tags("javascript frameworks", FakeStorage())
        assert result == "javascript frameworks"

    @pytest.mark.asyncio
    async def test_expansion_handles_error(self):
        from memtomem.search.expansion import expand_query_tags

        class BrokenStorage:
            async def get_tag_counts(self, *, project_context_root=None, **filters):
                raise RuntimeError("DB error")

        result = await expand_query_tags("test", BrokenStorage())
        assert result == "test"


class TestPipelineImportanceBoost:
    """Test importance boost re-ordering."""

    def _make_result(self, score, chunk_id=None):
        cid = chunk_id or uuid4()
        chunk = Chunk(
            content="test",
            metadata=ChunkMetadata(source_file=Path("/tmp/test.md")),
            id=cid,
            embedding=[],
        )
        return SearchResult(chunk=chunk, score=score, rank=1, source="test")

    def test_high_importance_reorders(self):
        from memtomem.search.importance import apply_importance_boost

        r1 = self._make_result(0.8)  # high score, no importance
        r2 = self._make_result(0.5)  # lower score, high importance
        scores = {str(r2.chunk.id): 1.0}

        boosted = apply_importance_boost([r1, r2], scores, max_boost=2.0)
        # r2 should be boosted: 0.5 * 2.0 = 1.0 > 0.8
        assert boosted[0].chunk.id == r2.chunk.id

    def test_zero_importance_no_change(self):
        from memtomem.search.importance import apply_importance_boost

        r1 = self._make_result(0.8)
        r2 = self._make_result(0.5)
        scores = {}  # no importance

        boosted = apply_importance_boost([r1, r2], scores)
        assert boosted[0].chunk.id == r1.chunk.id
        assert boosted[0].score == pytest.approx(0.8)


class TestBgTaskErrorCallback:
    """_bg_task_error_cb must log at warning when a fire-and-forget task raises."""

    @pytest.mark.asyncio
    async def test_callback_logs_warning_on_exception(self, caplog):
        import logging
        from memtomem.search.pipeline import _bg_task_error_cb

        async def _failing():
            raise RuntimeError("storage down")

        task = asyncio.create_task(_failing())
        task.add_done_callback(_bg_task_error_cb)

        with caplog.at_level(logging.WARNING, logger="memtomem.search.pipeline"):
            # Wait for the task to complete and the callback to fire.
            try:
                await task
            except RuntimeError:
                pass
            # The callback runs synchronously after the task finishes, but we
            # need a brief event-loop tick for it to execute.
            await asyncio.sleep(0)

        assert any("storage down" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_callback_silent_on_success(self, caplog):
        import logging
        from memtomem.search.pipeline import _bg_task_error_cb

        async def _ok():
            return 42

        task = asyncio.create_task(_ok())
        task.add_done_callback(_bg_task_error_cb)

        with caplog.at_level(logging.WARNING, logger="memtomem.search.pipeline"):
            await task
            await asyncio.sleep(0)

        assert not any("Background task" in r.message for r in caplog.records)


class TestImportanceCompute:
    """Test importance score edge cases."""

    def test_all_max(self):
        from memtomem.search.importance import compute_importance

        score = compute_importance(1000, 10, 50, 0.0)
        assert 0.8 <= score <= 1.0

    def test_all_zero_except_recency(self):
        from memtomem.search.importance import compute_importance

        score = compute_importance(0, 0, 0, 0.0)
        # recency factor = exp(0) = 1.0, weight = 0.2
        assert score == pytest.approx(0.2, abs=0.05)

    def test_very_old(self):
        from memtomem.search.importance import compute_importance

        score_new = compute_importance(10, 3, 2, 0.0)
        score_old = compute_importance(10, 3, 2, 1000.0)
        assert score_new > score_old


class TestRerankCandidatePool:
    """Regression for #307: RerankConfig.top_k must widen the rerank pool.

    Before the fix, ``SearchPipeline`` passed ``top_k`` (the response size) as
    the fusion cap, so the reranker could only reorder within the already-
    trimmed top-K and could not rescue relevant chunks RRF ranked just
    outside it.
    """

    @staticmethod
    def _make_result(
        content: str,
        rank: int,
        score: float | None = None,
        source_file: Path | None = None,
    ) -> SearchResult:
        chunk = Chunk(
            content=content,
            metadata=ChunkMetadata(source_file=source_file or Path(f"/tmp/{content}.md")),
            id=uuid4(),
            embedding=[],
        )
        return SearchResult(
            chunk=chunk,
            score=1.0 / rank if score is None else score,
            rank=rank,
            source="fused",
        )

    def _make_pipeline(
        self,
        bm25_results: list[SearchResult],
        *,
        reranker: object | None,
        rerank_config: object | None,
    ):
        from unittest.mock import AsyncMock

        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        storage = AsyncMock()
        storage.bm25_search = AsyncMock(return_value=bm25_results)
        storage.dense_search = AsyncMock(return_value=[])
        storage.increment_access = AsyncMock()
        storage.save_query_history = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_embeddings_for_chunks = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)

        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(return_value=[0.1] * 8)

        return SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=True, enable_dense=False),
            reranker=reranker,
            rerank_config=rerank_config,
        )

    @staticmethod
    def _probe_reranker(received: list[int], target_chunk_id=None):
        class _Probe:
            async def rerank(self, query, results, top_k):
                received.append(len(results))
                if target_chunk_id is None:
                    return results[:top_k]
                scored = [
                    SearchResult(
                        chunk=r.chunk,
                        score=1.0 if r.chunk.id == target_chunk_id else 0.01,
                        rank=r.rank,
                        source="reranked",
                    )
                    for r in results
                ]
                scored.sort(key=lambda r: r.score, reverse=True)
                return scored[:top_k]

        return _Probe()

    @pytest.mark.asyncio
    async def test_reranker_receives_widened_pool_rescuing_outranked_chunk(self):
        """RRF ranks the relevant chunk at position 15; the default
        ``oversample=2.0`` + ``min_pool=20`` must let the cross-encoder see
        it and surface it into the response."""
        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        relevant = fused_input[14]

        received_pool_size: list[int] = []
        pipeline = self._make_pipeline(
            fused_input,
            reranker=self._probe_reranker(received_pool_size, relevant.chunk.id),
            rerank_config=RerankConfig(enabled=True),
        )

        results, _ = await pipeline.search("anything", top_k=10)

        # Default pool = max(20, min(200, 2.0*10)) = 20.
        assert received_pool_size == [20]
        assert results[0].chunk.id == relevant.chunk.id
        assert len(results) == 10

    @pytest.mark.asyncio
    async def test_pool_collapses_to_top_k_when_rerank_disabled(self):
        """No reranker + no rerank_config → single-retriever pool stays at top_k."""
        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]

        pipeline = self._make_pipeline(fused_input, reranker=None, rerank_config=None)
        results, _ = await pipeline.search("anything", top_k=10)
        assert len(results) == 10

    @pytest.mark.asyncio
    async def test_excluded_roots_are_removed_before_top_k_truncation(self, tmp_path):
        pinned_root = tmp_path / "memories" / "pinned"

        def result(content: str, rank: int, source: Path) -> SearchResult:
            return SearchResult(
                chunk=Chunk(
                    content=content,
                    metadata=ChunkMetadata(source_file=source),
                    id=uuid4(),
                    embedding=[],
                ),
                score=1.0 / rank,
                rank=rank,
                source="bm25",
            )

        pinned = [
            result(f"pin{i}", i + 1, pinned_root / "agents" / "other" / f"{i}.md") for i in range(2)
        ]
        normal = [result(f"normal{i}", i + 3, tmp_path / "memories" / f"{i}.md") for i in range(2)]

        pipeline = self._make_pipeline([*pinned, *normal], reranker=None, rerank_config=None)
        results, _ = await pipeline.search("anything", top_k=2, exclude_source_roots=(pinned_root,))

        assert [result.chunk.content for result in results] == ["normal0", "normal1"]

    @pytest.mark.asyncio
    async def test_filter_only_search_excludes_roots(self, tmp_path):
        pinned_root = tmp_path / "memories" / "pinned"
        pinned = self._make_result(
            "pinned", rank=1, source_file=pinned_root / "general" / "policy.md"
        ).chunk
        normal = self._make_result(
            "normal", rank=2, source_file=tmp_path / "memories" / "normal.md"
        ).chunk

        pipeline = self._make_pipeline([], reranker=None, rerank_config=None)
        pipeline._storage.recall_chunks.return_value = [pinned, normal]

        results, _ = await pipeline.search(
            "",
            top_k=2,
            tag_filter="policy",
            exclude_source_roots=(pinned_root,),
        )

        assert [result.chunk.content for result in results] == ["normal"]

    @pytest.mark.asyncio
    async def test_excluded_roots_are_reapplied_after_context_expansion(self, tmp_path):
        from unittest.mock import AsyncMock

        pinned_root = tmp_path / "memories" / "pinned"
        normal = self._make_result(
            "normal", rank=1, source_file=tmp_path / "memories" / "normal.md"
        )
        pinned_neighbor = self._make_result(
            "pinned-neighbor",
            rank=2,
            source_file=pinned_root / "general" / "policy.md",
        )

        pipeline = self._make_pipeline([normal], reranker=None, rerank_config=None)
        pipeline._expand_context = AsyncMock(return_value=[normal, pinned_neighbor])

        results, _ = await pipeline.search(
            "anything",
            top_k=2,
            context_window=1,
            exclude_source_roots=(pinned_root,),
        )

        assert [result.chunk.content for result in results] == ["normal"]

    def test_exclusion_uses_path_boundaries_and_participates_in_cache_key(self, tmp_path):
        from memtomem.search.pipeline import _source_is_excluded

        root = (tmp_path / "pinned").resolve()
        assert _source_is_excluded(root / "general" / "policy.md", (root,)) is True
        assert _source_is_excluded(tmp_path / "pinned-other" / "policy.md", (root,)) is False

        pipeline = self._make_pipeline([], reranker=None, rerank_config=None)
        without = pipeline._cache_key("q", 10, None, None, None)
        with_root = pipeline._cache_key("q", 10, None, None, None, exclude_source_roots=(root,))
        assert without != with_root

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "top_k,oversample,min_pool,max_pool,expected_pool",
        [
            (10, 2.0, 20, 200, 20),  # default knobs at default top_k → 20
            (5, 2.0, 20, 200, 20),  # tiny request → floored at min_pool
            (20, 2.0, 20, 200, 40),  # scales with request (was stuck at 20 pre-fix)
            (50, 2.0, 20, 200, 100),  # scales with request
            (150, 2.0, 20, 200, 200),  # capped at max_pool
            (10, 1.5, 20, 200, 20),  # 1.5× * 10 = 15, floored to 20
            (40, 1.5, 20, 200, 60),  # 1.5× at mid-size
            (10, 2.0, 1, 200, 20),  # min_pool=1 → 2×10 wins
            (10, 2.0, 50, 200, 50),  # elevated floor wins
            (250, 2.0, 20, 200, 250),  # request above max_pool → pool = top_k
            (500, 2.0, 20, 200, 500),  # request above max_pool → pool = top_k
            (100, 0.5, 20, 200, 100),  # oversample < 1 never shrinks below top_k
        ],
    )
    async def test_pool_size_scaling_table(
        self, top_k, oversample, min_pool, max_pool, expected_pool
    ):
        """Pool formula: ``max(top_k, min_pool, min(max_pool, int(oversample*top_k)))``."""
        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(600)]
        received: list[int] = []
        pipeline = self._make_pipeline(
            fused_input,
            reranker=self._probe_reranker(received),
            rerank_config=RerankConfig(
                enabled=True,
                oversample=oversample,
                min_pool=min_pool,
                max_pool=max_pool,
            ),
        )

        await pipeline.search("q", top_k=top_k)
        assert received == [expected_pool]

    def test_cache_key_changes_when_pool_knobs_change(self):
        """Enabling rerank or changing any of oversample/min_pool/max_pool
        must bust the cache."""
        from memtomem.config import RerankConfig

        class DummyReranker:
            async def rerank(self, query, results, top_k):
                return results[:top_k]

        base = self._make_pipeline([], reranker=None, rerank_config=None)
        key_off = base._cache_key("q", 10, None, None, None)

        def _key_for(**kwargs):
            pipe = self._make_pipeline(
                [],
                reranker=DummyReranker(),
                rerank_config=RerankConfig(enabled=True, **kwargs),
            )
            return pipe._cache_key("q", 10, None, None, None)

        key_default = _key_for()
        key_oversample = _key_for(oversample=3.0)
        key_min = _key_for(min_pool=30)
        key_max = _key_for(max_pool=100)

        assert len({key_off, key_default, key_oversample, key_min, key_max}) == 5

    def test_cache_key_distinguishes_per_call_rrf_weights(self):
        pipeline = self._make_pipeline([], reranker=None, rerank_config=None)

        bm25_only = pipeline._cache_key(
            "same query",
            10,
            None,
            None,
            None,
            effective_rrf_weights=[1.0, 0.0],
        )
        dense_only = pipeline._cache_key(
            "same query",
            10,
            None,
            None,
            None,
            effective_rrf_weights=[0.0, 1.0],
        )

        assert bm25_only != dense_only

    def test_cache_key_tells_a_namespace_string_from_a_list(self):
        # The string ``"['a,b']"`` parses as the comma list ``("['a'", "b']")``;
        # the list ``["a,b"]`` is the one literal name ``a,b`` (#3280). The
        # same key would serve one's results for the other.
        pipeline = self._make_pipeline([], reranker=None, rerank_config=None)

        as_string = pipeline._cache_key("q", 10, None, None, "['a,b']")
        as_list = pipeline._cache_key("q", 10, None, None, ["a,b"])

        assert as_string != as_list

    def test_legacy_top_k_migrates_to_min_pool_with_deprecation(self):
        """``{rerank.top_k: 30}`` in legacy configs must warn and forward to min_pool."""
        import warnings

        from memtomem.config import RerankConfig

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cfg = RerankConfig(enabled=True, top_k=30)

        assert cfg.min_pool == 30
        assert any(
            issubclass(w.category, DeprecationWarning) and "rerank.top_k" in str(w.message)
            for w in caught
        )

    def test_legacy_top_k_ignored_when_min_pool_also_set(self):
        import warnings

        from memtomem.config import RerankConfig

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            cfg = RerankConfig(enabled=True, top_k=99, min_pool=30)

        assert cfg.min_pool == 30
        assert any(
            issubclass(w.category, DeprecationWarning) and "ignored" in str(w.message)
            for w in caught
        )

    def test_max_pool_must_be_at_least_min_pool(self):
        from memtomem.config import RerankConfig

        with pytest.raises(ValueError, match="max_pool.*must be >= .*min_pool"):
            RerankConfig(enabled=True, min_pool=50, max_pool=10)

    def test_oversample_must_be_positive(self):
        from memtomem.config import RerankConfig

        with pytest.raises(ValueError, match="oversample"):
            RerankConfig(enabled=True, oversample=0.0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("top_k", [10, 250])
    async def test_rerank_failure_falls_back_to_top_k_not_rerank_pool(self, top_k):
        """If the reranker raises, the caller must still get ``top_k`` items —
        not the wider ``rerank_pool`` that fusion produced upstream, and not
        fewer when ``top_k`` exceeds ``max_pool``.

        Regression guard: PR #308 widened fusion to rerank_pool but the
        ``except`` branch left ``fused`` at that wider size, leaking pool
        size as response size.
        """
        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(300)]

        calls: list[int] = []

        class BrokenReranker:
            async def rerank(self, query, results, top_k):
                calls.append(len(results))
                raise RuntimeError("model unavailable")

        pipeline = self._make_pipeline(
            fused_input,
            reranker=BrokenReranker(),
            rerank_config=RerankConfig(enabled=True),
        )

        results, _ = await pipeline.search("anything", top_k=top_k)
        assert calls, "the reranker must actually have been invoked"
        assert len(results) == top_k

    @pytest.mark.asyncio
    @pytest.mark.parametrize("top_k", [10, 250])
    async def test_rerank_timeout_falls_back_to_top_k(self, top_k):
        """A hung reranker (wedged ONNX session, stuck connection) must not
        hang the whole search: rerank_cfg.timeout_s is the only wall-clock
        bound on that await, and on expiry the caller still gets top_k in
        the fused order."""
        import asyncio

        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(300)]
        started = asyncio.Event()

        class HungReranker:
            async def rerank(self, query, results, top_k):
                started.set()
                await asyncio.sleep(3600)

        pipeline = self._make_pipeline(
            fused_input,
            reranker=HungReranker(),
            rerank_config=RerankConfig(enabled=True, timeout_s=0.05),
        )

        results, _ = await pipeline.search("anything", top_k=top_k)
        assert started.is_set(), "the reranker must actually have been invoked"
        assert len(results) == top_k

    def test_rerank_timeout_must_be_positive(self):
        from memtomem.config import RerankConfig

        with pytest.raises(ValueError, match="timeout_s must be positive"):
            RerankConfig(timeout_s=0)
        with pytest.raises(ValueError, match="timeout_s must be positive"):
            RerankConfig(timeout_s=-1.0)

    def test_pool_knobs_registered_as_mutable(self):
        """Runtime mutation via `mm config set` / Web UI PATCH must accept
        oversample/min_pool/max_pool (provider/model still need restart)."""
        from memtomem.config import FIELD_CONSTRAINTS, MUTABLE_FIELDS

        assert MUTABLE_FIELDS["rerank"] == {"enabled", "oversample", "min_pool", "max_pool"}
        assert FIELD_CONSTRAINTS["rerank.oversample"]["type"] is float
        assert FIELD_CONSTRAINTS["rerank.min_pool"]["type"] is int
        assert FIELD_CONSTRAINTS["rerank.max_pool"]["type"] is int
        assert FIELD_CONSTRAINTS["rerank.enabled"]["type"] is bool


class TestRerankedResponseNotCappedByPool:
    """A reranked search returns as many results as an unreranked one.

    Real pipeline over a real BM25-only store: with a pool sized at
    ``min(max_pool, …)`` a request above ``rerank.max_pool`` came back at
    ``max_pool`` results (200/200/200 for 200/250/500), with nothing saying so.
    """

    MATCHES = 300

    @pytest.mark.asyncio
    async def test_reranked_count_matches_unreranked_above_max_pool(self, bm25_only_components):
        from memtomem.config import RerankConfig

        comp, mem_dir = bm25_only_components
        await comp.storage.upsert_chunks(
            [
                Chunk(
                    content=f"zephyrine ledger entry number {i}",
                    metadata=ChunkMetadata(source_file=mem_dir / f"note{i}.md"),
                    embedding=[0.0] * 1024,
                )
                for i in range(self.MATCHES)
            ]
        )

        received: list[int] = []

        class IdentityReranker:
            async def rerank(self, query, results, top_k):
                received.append(len(results))
                return results[:top_k]

        pipeline = comp.search_pipeline
        pipeline._reranker = IdentityReranker()
        pipeline._rerank_config = RerankConfig(enabled=True)
        assert pipeline._rerank_config.max_pool == 200

        for top_k, expected in ((200, 200), (250, 250), (500, self.MATCHES)):
            received.clear()
            reranked, stats = await pipeline.search("zephyrine", top_k=top_k, record=False)
            assert stats.rerank_applied is True
            # The reranker ran, and on a pool no smaller than the request
            # (bounded by the matches that exist).
            assert received == [min(top_k, self.MATCHES)]
            plain, _ = await pipeline.search("zephyrine", top_k=top_k, rerank=False, record=False)
            assert len(reranked) == expected
            assert len(reranked) == len(plain)


class TestPerCallRerankBypass:
    """#1766: ``search(rerank=False)`` must skip Stage 3b AND collapse the
    candidate-pool oversample to ``top_k``; ``None`` follows server config;
    ``True`` cannot force-enable and must not error when no reranker is wired.
    """

    _make_result = staticmethod(TestRerankCandidatePool._make_result)
    _make_pipeline = TestRerankCandidatePool._make_pipeline
    _probe_reranker = staticmethod(TestRerankCandidatePool._probe_reranker)

    @pytest.mark.asyncio
    async def test_rerank_false_skips_reranker_and_collapses_pool(self):
        """With rerank bypassed, the chunk RRF ranked at 15 must NOT be
        rescued (proves the pool collapsed, not just that Stage 3b was
        skipped) and the probe must never run."""
        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        relevant = fused_input[14]

        received_pool_size: list[int] = []
        pipeline = self._make_pipeline(
            fused_input,
            reranker=self._probe_reranker(received_pool_size, relevant.chunk.id),
            rerank_config=RerankConfig(enabled=True),
        )

        results, stats = await pipeline.search("anything", top_k=10, rerank=False)

        assert received_pool_size == []
        assert len(results) == 10
        assert relevant.chunk.id not in {r.chunk.id for r in results}
        assert stats.rerank_applied is False

    @pytest.mark.asyncio
    async def test_rerank_none_follows_server_config(self):
        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        relevant = fused_input[14]

        received_pool_size: list[int] = []
        pipeline = self._make_pipeline(
            fused_input,
            reranker=self._probe_reranker(received_pool_size, relevant.chunk.id),
            rerank_config=RerankConfig(enabled=True),
        )

        results, stats = await pipeline.search("anything", top_k=10, rerank=None)

        assert received_pool_size == [20]
        assert results[0].chunk.id == relevant.chunk.id
        assert stats.rerank_applied is True

    @pytest.mark.asyncio
    async def test_rerank_true_is_noop_when_server_disabled(self):
        """Explicit True with no reranker wired follows config (documented
        no-op) instead of erroring."""
        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]

        pipeline = self._make_pipeline(fused_input, reranker=None, rerank_config=None)
        results, stats = await pipeline.search("anything", top_k=10, rerank=True)
        assert len(results) == 10
        assert stats.rerank_applied is False

    def test_cache_key_bypass_shares_the_off_slot(self):
        """A bypassed call is byte-identical to a server-off call with the
        same args, so both deliberately share the "off" cache slot — while
        rerank-on and bypassed calls must never alias."""
        from memtomem.config import RerankConfig

        received: list[int] = []
        enabled = self._make_pipeline(
            [],
            reranker=self._probe_reranker(received),
            rerank_config=RerankConfig(enabled=True),
        )
        disabled = self._make_pipeline([], reranker=None, rerank_config=None)

        args = ("query", 10, None, None, None)
        assert enabled._cache_key(*args, apply_rerank=False) == disabled._cache_key(*args)
        assert enabled._cache_key(*args, apply_rerank=True) != enabled._cache_key(
            *args, apply_rerank=False
        )

    @pytest.mark.asyncio
    async def test_bypassed_call_does_not_alias_reranked_cache_entry(self):
        """A reranked result cached within the TTL must not be served to a
        rerank=False call with otherwise-identical args."""
        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        relevant = fused_input[14]

        received_pool_size: list[int] = []
        pipeline = self._make_pipeline(
            fused_input,
            reranker=self._probe_reranker(received_pool_size, relevant.chunk.id),
            rerank_config=RerankConfig(enabled=True),
        )

        reranked, _ = await pipeline.search("anything", top_k=10)
        assert reranked[0].chunk.id == relevant.chunk.id

        bypassed, _ = await pipeline.search("anything", top_k=10, rerank=False)

        assert received_pool_size == [20]  # probe ran once, for the first call only
        assert bypassed[0].chunk.id != relevant.chunk.id

    @pytest.mark.asyncio
    async def test_hot_reload_mid_search_uses_consistent_snapshot(self):
        """Hot reload swaps ``_reranker``/``_rerank_config`` while a search is
        awaiting; the decision snapshot taken at entry must keep all
        rerank-dependent sites consistent (no exception, reranked result)."""
        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        relevant = fused_input[14]

        received_pool_size: list[int] = []
        pipeline = self._make_pipeline(
            fused_input,
            reranker=self._probe_reranker(received_pool_size, relevant.chunk.id),
            rerank_config=RerankConfig(enabled=True),
        )

        async def flip_then_return(*args, **kwargs):
            pipeline._reranker = None
            pipeline._rerank_config = None
            return fused_input

        pipeline._storage.bm25_search.side_effect = flip_then_return

        results, _ = await pipeline.search("anything", top_k=10)

        assert received_pool_size == [20]
        assert results[0].chunk.id == relevant.chunk.id


class TestScoreScale:
    """#1767: ``RetrievalStats.score_scale`` must name the scale the returned
    scores are actually on — derived from the results, not the rerank
    decision, so silent reranker fallbacks keep the label truthful.
    """

    _make_result = staticmethod(TestRerankCandidatePool._make_result)
    _probe_reranker = staticmethod(TestRerankCandidatePool._probe_reranker)

    def _make_pipeline(
        self,
        bm25_results: list[SearchResult],
        dense_results: list[SearchResult] | None = None,
        *,
        enable_dense: bool = False,
        reranker: object | None = None,
        rerank_config: object | None = None,
    ):
        from unittest.mock import AsyncMock

        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        storage = AsyncMock()
        storage.bm25_search = AsyncMock(return_value=bm25_results)
        storage.dense_search = AsyncMock(return_value=dense_results or [])
        storage.increment_access = AsyncMock()
        storage.save_query_history = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_embeddings_for_chunks = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)

        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(return_value=[0.1] * 8)

        return SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=True, enable_dense=enable_dense),
            reranker=reranker,
            rerank_config=rerank_config,
        )

    @pytest.mark.asyncio
    async def test_hybrid_fusion_is_rrf(self):
        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(5)]
        pipeline = self._make_pipeline(results_in, results_in, enable_dense=True)

        _, stats = await pipeline.search("anything", top_k=5)

        assert stats.score_scale == "rrf"
        assert stats.reranker_model is None

    @pytest.mark.asyncio
    async def test_bm25_passthrough_is_bm25(self):
        """Single-retriever passthrough skips RRF and keeps raw retriever
        scores — it must NOT be labeled "rrf"."""
        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(5)]
        pipeline = self._make_pipeline(results_in)

        _, stats = await pipeline.search("anything", top_k=5)

        assert stats.score_scale == "bm25"

    @pytest.mark.asyncio
    async def test_dense_passthrough_is_dense(self):
        from unittest.mock import AsyncMock

        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(5)]
        storage = AsyncMock()
        storage.dense_search = AsyncMock(return_value=results_in)
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_embeddings_for_chunks = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)
        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(return_value=[0.1] * 8)
        pipeline = SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=False, enable_dense=True),
        )

        _, stats = await pipeline.search("anything", top_k=5)

        assert stats.score_scale == "dense"

    @pytest.mark.asyncio
    async def test_embedding_mismatch_forces_bm25_only(self):
        results_in = [self._make_result("chunk0", rank=1)]
        pipeline = self._make_pipeline(results_in, results_in, enable_dense=True)
        pipeline._storage.embedding_mismatch = {
            "policy_mismatch": True,
            "dimension_mismatch": False,
            "model_mismatch": False,
        }

        _, stats = await pipeline.search("anything", top_k=5)

        assert stats.score_scale == "bm25"
        pipeline._storage.dense_search.assert_not_awaited()
        pipeline._embedder.embed_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_successful_rerank_is_rerank_with_model(self):
        from memtomem.config import RerankConfig

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        received: list[int] = []
        pipeline = self._make_pipeline(
            results_in,
            reranker=self._probe_reranker(received, results_in[0].chunk.id),
            rerank_config=RerankConfig(enabled=True, model="test-reranker-v1"),
        )

        _, stats = await pipeline.search("anything", top_k=10)

        assert received == [20]
        assert stats.score_scale == "rerank"
        assert stats.reranker_model == "test-reranker-v1"

    @pytest.mark.asyncio
    async def test_rerank_exception_fallback_keeps_base_scale(self):
        """Stage 3b catches reranker exceptions and keeps the fused order —
        the scale label must stay on the base scale, not claim "rerank"."""
        from memtomem.config import RerankConfig

        class _Exploding:
            async def rerank(self, query, results, top_k):
                raise RuntimeError("model gone")

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        pipeline = self._make_pipeline(
            results_in,
            reranker=_Exploding(),
            rerank_config=RerankConfig(enabled=True, model="test-reranker-v1"),
        )

        results, stats = await pipeline.search("anything", top_k=10)

        assert len(results) == 10
        assert stats.rerank_applied is True  # the decision flag alone would lie
        assert stats.score_scale == "bm25"
        assert stats.reranker_model is None

    @pytest.mark.asyncio
    async def test_provider_silent_fallback_keeps_base_scale(self):
        """Both shipped rerankers swallow their own errors and return the
        input unchanged (no "reranked" re-stamp) — the label must not
        promote to "rerank" on a normally-returning no-op."""
        from memtomem.config import RerankConfig

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        received: list[int] = []
        pipeline = self._make_pipeline(
            results_in,
            # target_chunk_id=None → probe returns its input untouched,
            # mimicking the providers' internal error fallback.
            reranker=self._probe_reranker(received),
            rerank_config=RerankConfig(enabled=True, model="test-reranker-v1"),
        )

        _, stats = await pipeline.search("anything", top_k=10)

        assert received == [20]
        assert stats.score_scale == "bm25"
        assert stats.reranker_model is None

    @pytest.mark.asyncio
    async def test_per_call_bypass_keeps_base_scale(self):
        from memtomem.config import RerankConfig

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        received: list[int] = []
        pipeline = self._make_pipeline(
            results_in,
            reranker=self._probe_reranker(received, results_in[0].chunk.id),
            rerank_config=RerankConfig(enabled=True),
        )

        _, stats = await pipeline.search("anything", top_k=10, rerank=False)

        assert received == []
        assert stats.score_scale == "bm25"

    @pytest.mark.asyncio
    async def test_filter_only_path_is_none_scale(self):
        """The #750 enumeration path has no relevance scale — labeled
        "none" so consumers know there is no magnitude to gate. With
        modifiers off (the default) the scores are the 1.0 seed."""
        from unittest.mock import AsyncMock

        chunk = Chunk(
            content="a",
            metadata=ChunkMetadata(source_file=Path("/tmp/a.md"), tags=("redis",)),
            id=uuid4(),
            embedding=[],
        )
        pipeline = self._make_pipeline([])
        pipeline._storage.recall_chunks = AsyncMock(return_value=[chunk])

        results, stats = await pipeline.search(query="", tag_filter="redis", top_k=5)

        assert [r.score for r in results] == [1.0]
        assert stats.score_scale == "none"

    @pytest.mark.asyncio
    async def test_filter_only_stays_none_scale_under_modifiers(self):
        """ "none" means *no relevance scale*, not *constant value*: with
        decay enabled the filter-only scores vary (recency ordering), and
        the label must still be "none" — there is a scale of sorts, but
        not one that carries relevance magnitude."""
        from datetime import datetime, timedelta, timezone
        from unittest.mock import AsyncMock

        from memtomem.config import DecayConfig
        from memtomem.search.pipeline import SearchPipeline

        old = Chunk(
            content="old note",
            metadata=ChunkMetadata(source_file=Path("/tmp/old.md"), tags=("redis",)),
            id=uuid4(),
            embedding=[],
            updated_at=datetime.now(timezone.utc) - timedelta(days=60),
        )
        base = self._make_pipeline([])
        pipeline = SearchPipeline(
            storage=base._storage,
            embedder=base._embedder,
            config=base._config,
            decay_config=DecayConfig(enabled=True, half_life_days=30.0),
        )
        pipeline._storage.recall_chunks = AsyncMock(return_value=[old])

        results, stats = await pipeline.search(query="", tag_filter="redis", top_k=5)

        assert results[0].score < 1.0  # decay transformed the 1.0 seed
        assert stats.score_scale == "none"

    @pytest.mark.asyncio
    async def test_cache_hit_preserves_scale(self):
        """Stats ride the TTL cache alongside results, so a cache hit must
        report the same scale without re-running the reranker."""
        from memtomem.config import RerankConfig

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        received: list[int] = []
        pipeline = self._make_pipeline(
            results_in,
            reranker=self._probe_reranker(received, results_in[0].chunk.id),
            rerank_config=RerankConfig(enabled=True, model="test-reranker-v1"),
        )

        _, first = await pipeline.search("anything", top_k=10)
        _, second = await pipeline.search("anything", top_k=10)

        assert received == [20]  # reranker ran once — second call was cached
        assert first.score_scale == "rerank"
        assert second.score_scale == "rerank"
        assert second.reranker_model == "test-reranker-v1"


class TestZeroWeightExcludesLeg:
    """#2092: a zero RRF weight disables its leg — retrieval skipped, no
    candidates, and the passthrough branch/`score_scale` follow the
    surviving leg."""

    _make_result = staticmethod(TestRerankCandidatePool._make_result)
    _make_pipeline = TestScoreScale._make_pipeline

    @pytest.mark.asyncio
    async def test_zero_bm25_weight_runs_dense_only(self):
        bm25_in = [self._make_result(f"b{i}", rank=i + 1) for i in range(5)]
        dense_in = [self._make_result(f"d{i}", rank=i + 1) for i in range(2)]
        pipeline = self._make_pipeline(bm25_in, dense_in, enable_dense=True)

        results, stats = await pipeline.search("anything", top_k=5, rrf_weights=[0.0, 1.0])

        pipeline._storage.bm25_search.assert_not_awaited()
        assert stats.score_scale == "dense"
        assert {r.chunk.content for r in results} == {"d0", "d1"}

    @pytest.mark.asyncio
    async def test_zero_dense_weight_runs_bm25_only(self):
        bm25_in = [self._make_result(f"b{i}", rank=i + 1) for i in range(3)]
        dense_in = [self._make_result(f"d{i}", rank=i + 1) for i in range(3)]
        pipeline = self._make_pipeline(bm25_in, dense_in, enable_dense=True)

        results, stats = await pipeline.search("anything", top_k=5, rrf_weights=[1.0, 0.0])

        pipeline._storage.dense_search.assert_not_awaited()
        pipeline._embedder.embed_query.assert_not_awaited()
        assert stats.score_scale == "bm25"
        assert {r.chunk.content for r in results} == {"b0", "b1", "b2"}

    @pytest.mark.asyncio
    async def test_zero_weight_on_the_only_enabled_leg_yields_nothing(self):
        """bm25-only config + zero bm25 weight: the passthrough branch must
        not return raw BM25 rows the caller weighted to zero."""
        bm25_in = [self._make_result(f"b{i}", rank=i + 1) for i in range(3)]
        pipeline = self._make_pipeline(bm25_in)

        results, stats = await pipeline.search("anything", top_k=5, rrf_weights=[0.0, 1.0])

        pipeline._storage.bm25_search.assert_not_awaited()
        assert results == []

    @pytest.mark.asyncio
    async def test_an_explicit_empty_list_means_default_weights_not_config(self):
        """``rrf_weights=[]`` normalizes to the 1.0 defaults instead of
        silently re-reading server config (the old falsy-``or``), and the
        persisted observation profile records the normalized pair that
        actually ranked — not the raw ``[]``."""
        bm25_in = [self._make_result("b0", rank=1)]
        dense_in = [self._make_result("d0", rank=1)]
        from unittest.mock import AsyncMock

        pipeline = self._make_pipeline(bm25_in, dense_in, enable_dense=True)
        pipeline._config.rrf_weights = [0.0, 1.0]
        # Instance-attached so the capability probe counts it as support.
        pipeline._storage.save_search_observation = AsyncMock(return_value="run-1")
        pipeline._embedder.dimension = 8
        pipeline._embedder.model_name = "test-model"

        _, stats = await pipeline.search("anything", top_k=5, rrf_weights=[])

        pipeline._storage.bm25_search.assert_awaited_once()
        assert stats.score_scale == "rrf"
        # The observation write runs off the response path (#2183).
        await pipeline.flush_observation(stats.query_run_id)
        observation = pipeline._storage.save_search_observation.call_args.kwargs["observation"]
        assert observation["profile"]["rrf_weights"] == [1.0, 1.0]

    @pytest.mark.asyncio
    async def test_invalid_config_weights_fall_back_to_neutral_with_one_warning(self, caplog):
        """#2094 backstop: config values that bypassed the validated
        surfaces (direct attribute mutation, ``model_construct``) never
        break search — the pipeline warns once per instance and ranks
        with ``[1.0, 1.0]``."""
        import logging

        bm25_in = [self._make_result("b0", rank=1)]
        dense_in = [self._make_result("d0", rank=1)]
        pipeline = self._make_pipeline(bm25_in, dense_in, enable_dense=True)
        # No validate_assignment on SearchConfig — this bypasses the
        # field validator, exactly the hole the backstop covers.
        pipeline._config.rrf_weights = [float("nan"), 1.0]

        with caplog.at_level(logging.WARNING):
            results, stats = await pipeline.search("anything", top_k=5)
            _, _ = await pipeline.search("another", top_k=5)

        assert stats.score_scale == "rrf"
        assert {r.chunk.content for r in results} == {"b0", "d0"}
        warnings = [r for r in caplog.records if "rrf_weights" in r.getMessage()]
        assert len(warnings) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "malformed",
        [
            ["bad", 1.0],
            [True, False],
            None,
            "1.0,1.0",
            [10**400, 1.0],
        ],
    )
    async def test_malformed_config_weights_never_crash_search(self, malformed):
        """The backstop is fully defensive: wrong container, non-numeric or
        boolean items, and ints too large for float must degrade to the
        neutral pair, not raise mid-search."""
        bm25_in = [self._make_result("b0", rank=1)]
        dense_in = [self._make_result("d0", rank=1)]
        pipeline = self._make_pipeline(bm25_in, dense_in, enable_dense=True)
        pipeline._config.rrf_weights = malformed

        results, stats = await pipeline.search("anything", top_k=5)

        assert stats.score_scale == "rrf"
        assert {r.chunk.content for r in results} == {"b0", "d0"}

    @pytest.mark.asyncio
    async def test_all_zero_config_weights_fall_back_to_neutral(self):
        bm25_in = [self._make_result("b0", rank=1)]
        dense_in = [self._make_result("d0", rank=1)]
        pipeline = self._make_pipeline(bm25_in, dense_in, enable_dense=True)
        pipeline._config.rrf_weights = [0.0, 0.0]

        results, stats = await pipeline.search("anything", top_k=5)

        pipeline._storage.bm25_search.assert_awaited_once()
        pipeline._storage.dense_search.assert_awaited_once()
        assert stats.score_scale == "rrf"
        assert {r.chunk.content for r in results} == {"b0", "d0"}

    @pytest.mark.asyncio
    async def test_zero_dense_weight_is_not_reported_as_mismatch_suppression(self):
        """A caller who weighted dense to zero got the search they asked
        for; pairing that with a stored-embedding mismatch must not mark
        the run degraded (quality replay would exclude a healthy case)."""
        bm25_in = [self._make_result("b0", rank=1)]
        pipeline = self._make_pipeline(bm25_in, [], enable_dense=True)
        pipeline._storage.embedding_mismatch = {"policy_mismatch": True}

        _, stats = await pipeline.search("anything", top_k=5, rrf_weights=[1.0, 0.0])
        assert stats.dense_suppressed_mismatch is False

        _, stats = await pipeline.search("another", top_k=5, rrf_weights=[1.0, 1.0])
        assert stats.dense_suppressed_mismatch is True

    @pytest.mark.asyncio
    async def test_config_weights_gate_legs_when_no_request_weights(self):
        bm25_in = [self._make_result("b0", rank=1)]
        dense_in = [self._make_result("d0", rank=1)]
        pipeline = self._make_pipeline(bm25_in, dense_in, enable_dense=True)
        pipeline._config.rrf_weights = [0.0, 1.0]

        results, stats = await pipeline.search("anything", top_k=5)

        pipeline._storage.bm25_search.assert_not_awaited()
        assert stats.score_scale == "dense"
        assert {r.chunk.content for r in results} == {"d0"}


class TestCacheFollowsRuntimeDegradation:
    """#2620: the storage can enter embedding-mismatch degraded mode while a
    result cache is warm. An entry is served only while dense suppression is
    what it was when the entry was stored."""

    _make_result = staticmethod(TestRerankCandidatePool._make_result)
    _make_pipeline = TestScoreScale._make_pipeline

    def _pipeline(self):
        bm25_in = [self._make_result("b0", rank=1)]
        dense_in = [self._make_result("d0", rank=1)]
        pipeline = self._make_pipeline(bm25_in, dense_in, enable_dense=True)
        pipeline._storage.embedding_mismatch = None
        return pipeline

    @pytest.mark.asyncio
    async def test_entering_and_leaving_degraded_mode_misses_the_cache(self):
        pipeline = self._pipeline()
        dense = pipeline._storage.dense_search

        _, stats = await pipeline.search("q", top_k=5)
        assert (stats.cache_hit, stats.dense_suppressed_mismatch) == (False, False)
        _, stats = await pipeline.search("q", top_k=5)
        assert stats.cache_hit is True
        assert dense.await_count == 1

        pipeline._storage.embedding_mismatch = {"policy_mismatch": True}
        results, stats = await pipeline.search("q", top_k=5)
        assert (stats.cache_hit, stats.dense_suppressed_mismatch) == (False, True)
        assert {r.chunk.content for r in results} == {"b0"}
        _, stats = await pipeline.search("q", top_k=5)
        assert (stats.cache_hit, stats.dense_suppressed_mismatch) == (True, True)
        assert dense.await_count == 1

        pipeline._storage.embedding_mismatch = None
        results, stats = await pipeline.search("q", top_k=5)
        assert (stats.cache_hit, stats.dense_suppressed_mismatch) == (False, False)
        assert {r.chunk.content for r in results} == {"b0", "d0"}
        assert dense.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("weights,enable_dense", [([1.0, 0.0], True), (None, False)])
    async def test_no_dense_leg_keeps_its_cache_entry(self, weights, enable_dense):
        """Without a dense leg nothing is suppressed, so the entry stays valid."""
        pipeline = self._pipeline()
        pipeline._config.enable_dense = enable_dense

        await pipeline.search("q", top_k=5, rrf_weights=weights)
        pipeline._storage.embedding_mismatch = {"policy_mismatch": True}
        _, stats = await pipeline.search("q", top_k=5, rrf_weights=weights)

        assert (stats.cache_hit, stats.dense_suppressed_mismatch) == (True, False)


class CloseAwareFakeReranker:
    """Counts rerank/close calls and refuses to rerank after close (#1777).

    The raise-after-close makes "the in-flight search still used a live
    instance" observable: if a swap closed the leased generation early, the
    search would hit the AssertionError instead of returning the fake's
    distinctive reversed ordering.
    """

    def __init__(self) -> None:
        self.rerank_calls = 0
        self.close_calls = 0

    async def rerank(self, query, results, top_k):
        if self.close_calls:
            raise AssertionError("rerank() called after close()")
        self.rerank_calls += 1
        return list(reversed(results))[:top_k]

    async def close(self) -> None:
        self.close_calls += 1


class TestRerankerSwapLeasing:
    """#1777: ``swap_reranker`` must not close a generation an in-flight
    search still leases; the close is deferred to the last lease release.
    Zero-lease swaps keep the pre-#1777 synchronous-close contract for a
    close that finishes within ``_RETIRED_RERANKER_CLOSE_WAIT_S`` (#3102).
    """

    _make_result = staticmethod(TestRerankCandidatePool._make_result)
    _make_pipeline = TestRerankCandidatePool._make_pipeline

    def _blocked_pipeline(self, fused_input, reranker):
        """Pipeline whose bm25 leg blocks on an event, plus the release event."""
        from memtomem.config import RerankConfig

        pipeline = self._make_pipeline(
            fused_input,
            reranker=reranker,
            rerank_config=RerankConfig(enabled=True),
        )
        release = asyncio.Event()

        async def blocked_bm25(*args, **kwargs):
            await release.wait()
            return fused_input

        pipeline._storage.bm25_search.side_effect = blocked_bm25
        return pipeline, release

    @pytest.mark.asyncio
    async def test_swap_mid_search_defers_close_until_lease_released(self):
        """The headline #1777 scenario: search blocked in retrieval, hot
        reload swaps the reranker — the old instance must survive until the
        search finishes Stage 3b with it, then close exactly once."""
        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        old = CloseAwareFakeReranker()
        pipeline, release = self._blocked_pipeline(fused_input, old)

        search_task = asyncio.create_task(pipeline.search("anything", top_k=10))
        await asyncio.sleep(0)  # let the search reach the blocked await

        await pipeline.swap_reranker(None, None)
        assert old.close_calls == 0  # leased: close must be deferred

        release.set()
        results, stats = await search_task

        # The old instance ran Stage 3b successfully (reversed ordering).
        assert old.rerank_calls == 1
        assert stats.rerank_applied is True
        assert [r.chunk.id for r in results] == [r.chunk.id for r in reversed(fused_input)][:10]

        if pipeline._bg_tasks:
            await asyncio.gather(*pipeline._bg_tasks)
        assert old.close_calls == 1

    @pytest.mark.asyncio
    async def test_swap_with_no_inflight_search_closes_synchronously(self):
        """Zero leases → a close that finishes within the bound (#3102) is
        done before swap_reranker returns (the contract the web swap tests
        depend on)."""
        old = CloseAwareFakeReranker()
        pipeline, _ = self._blocked_pipeline([], old)

        await pipeline.swap_reranker(None, None)

        assert old.close_calls == 1
        assert pipeline._reranker is None
        assert pipeline.rerank_active is False

    @pytest.mark.asyncio
    async def test_double_swap_while_leased(self):
        """Generations are independent: with A leased, A→B→C closes B
        inline (never leased), defers A to its release, and never closes C."""
        from memtomem.config import RerankConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        a = CloseAwareFakeReranker()
        b = CloseAwareFakeReranker()
        c = CloseAwareFakeReranker()
        pipeline, release = self._blocked_pipeline(fused_input, a)

        search_task = asyncio.create_task(pipeline.search("anything", top_k=10))
        await asyncio.sleep(0)

        cfg = RerankConfig(enabled=True)
        await pipeline.swap_reranker(b, cfg)
        await pipeline.swap_reranker(c, cfg)

        assert b.close_calls == 1  # never leased → closed inline on B→C
        assert a.close_calls == 0  # still leased by the blocked search

        release.set()
        await search_task
        if pipeline._bg_tasks:
            await asyncio.gather(*pipeline._bg_tasks)

        assert a.close_calls == 1
        assert c.close_calls == 0
        assert pipeline._reranker is c

    @pytest.mark.asyncio
    async def test_lease_released_on_search_exception(self):
        """An exception escaping search() must still release the lease, so a
        later swap closes the old generation synchronously."""
        from memtomem.config import AccessConfig

        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        old = CloseAwareFakeReranker()
        pipeline, release = self._blocked_pipeline(fused_input, old)
        release.set()
        pipeline._access_config = AccessConfig(enabled=True)
        pipeline._storage.get_access_counts.side_effect = RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            await pipeline.search("anything", top_k=10)

        await pipeline.swap_reranker(None, None)
        assert old.close_calls == 1

    @pytest.mark.asyncio
    async def test_lease_released_on_cache_hit(self):
        """The cache-hit early return releases its lease too."""
        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        old = CloseAwareFakeReranker()
        pipeline, release = self._blocked_pipeline(fused_input, old)
        release.set()

        await pipeline.search("anything", top_k=10)  # warm the cache
        await pipeline.search("anything", top_k=10)  # cache-hit early return
        assert old.rerank_calls == 1

        await pipeline.swap_reranker(None, None)
        assert old.close_calls == 1

    @pytest.mark.asyncio
    async def test_close_drains_retired_leased_entry_exactly_once(self):
        """pipeline.close() drains retired-but-leased generations; the lease
        released afterwards must not schedule a second close."""
        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(20)]
        old = CloseAwareFakeReranker()
        pipeline, release = self._blocked_pipeline(fused_input, old)

        search_task = asyncio.create_task(pipeline.search("anything", top_k=10))
        await asyncio.sleep(0)

        await pipeline.swap_reranker(None, None)
        await pipeline.close()
        assert old.close_calls == 1

        release.set()
        with contextlib.suppress(AssertionError):
            # Stage 3b on the drained instance may trip the fake's
            # rerank-after-close tripwire; this test only pins close-once.
            await search_task
        if pipeline._bg_tasks:
            await asyncio.gather(*pipeline._bg_tasks)
        assert old.close_calls == 1


class TestRetiredRerankerCloseWaitBound:
    """#3102: a zero-lease swap waits for the retired reranker's close only
    up to ``_RETIRED_RERANKER_CLOSE_WAIT_S``. A close that joins an inference
    abandoned by a rerank timeout can take as long as that inference — with
    no bound if it is wedged — and the Web PATCH and ``mem_config`` callers
    hold a config lock while they wait. The close itself still completes, in the tracked task that
    ``pipeline.close()`` drains.
    """

    _make_pipeline = TestRerankCandidatePool._make_pipeline

    @pytest.fixture
    def short_bound(self, monkeypatch):
        import memtomem.search.pipeline as pipeline_module

        # raising=False: on a base without the constant the test still reaches
        # the outer wait_for and fails there, on the bug, not on setattr.
        monkeypatch.setattr(pipeline_module, "_RETIRED_RERANKER_CLOSE_WAIT_S", 0.05, raising=False)

    @pytest.mark.asyncio
    async def test_swap_returns_while_the_retired_close_is_still_running(self, short_bound, caplog):
        import logging

        gate = asyncio.Event()

        class WedgedClose:
            close_calls = 0

            async def close(self) -> None:
                self.close_calls += 1
                await gate.wait()

        from memtomem.config import RerankConfig

        old = WedgedClose()
        pipeline = self._make_pipeline([], reranker=old, rerank_config=RerankConfig(enabled=True))
        assert pipeline.rerank_active is True
        drain = None
        try:
            with caplog.at_level(logging.WARNING, logger="memtomem.search.pipeline"):
                await asyncio.wait_for(pipeline.swap_reranker(None, None), timeout=2)

            assert pipeline._reranker is None
            assert pipeline.rerank_active is False
            warnings = [
                r
                for r in caplog.records
                if r.name == "memtomem.search.pipeline" and r.levelno == logging.WARNING
            ]
            assert len(warnings) == 1
            assert "WedgedClose" in warnings[0].getMessage()
            assert old.close_calls == 1
            (close_task,) = pipeline._bg_tasks
            assert not close_task.done()

            drain = asyncio.create_task(pipeline.close())
            await asyncio.sleep(0.05)
            assert not drain.done()  # the shutdown drain still waits for the close
        finally:
            gate.set()
            await asyncio.wait_for(pipeline.close(), timeout=2)
            if drain is not None:
                await drain
        assert close_task.done() and not close_task.cancelled()
        assert old.close_calls == 1

    @pytest.mark.asyncio
    async def test_local_reranker_with_abandoned_inference_does_not_hold_the_swap(
        self, short_bound
    ):
        """The issue's path, with the real LocalReranker and no model load:
        a rerank timeout abandons a running inference, then a swap retires it."""
        import threading

        from memtomem.config import RerankConfig
        from memtomem.search.reranker.local import LocalReranker

        started = threading.Event()
        release = threading.Event()

        class _BlockingModel:
            def predict(self, pairs):
                started.set()
                release.wait(10)
                return [0.5] * len(pairs)

        reranker = LocalReranker(RerankConfig(enabled=True, provider="local"))
        reranker._model = _BlockingModel()
        candidates = [TestRerankCandidatePool._make_result("a", rank=1)]
        pipeline = self._make_pipeline(
            [], reranker=reranker, rerank_config=RerankConfig(enabled=True)
        )
        drain = None
        try:
            rerank = asyncio.ensure_future(reranker.rerank("q", candidates, top_k=5))
            assert await asyncio.to_thread(started.wait, 5)
            rerank.cancel()  # what the pipeline's wait_for timeout does
            with pytest.raises(asyncio.CancelledError):
                await rerank
            abandoned = reranker._abandoned
            assert abandoned is not None and not abandoned.done()

            await asyncio.wait_for(pipeline.swap_reranker(None, None), timeout=2)

            assert pipeline._reranker is None
            assert not abandoned.done()
            (close_task,) = pipeline._bg_tasks
            assert not close_task.done()  # still joining the abandoned inference
            drain = asyncio.create_task(pipeline.close())
            await asyncio.sleep(0.05)
            assert not drain.done()
        finally:
            release.set()
            await asyncio.wait_for(pipeline.close(), timeout=5)
            if drain is not None:
                await drain
        assert close_task.done() and not close_task.cancelled()
        assert abandoned.done()
        assert reranker._closed is True
        with pytest.raises(RuntimeError):
            reranker._infer_executor.submit(lambda: None)

    @pytest.mark.asyncio
    async def test_cancelled_swap_caller_does_not_cancel_the_close(self):
        # The default bound, not short_bound: the swap must still be waiting
        # when it is cancelled.
        gate = asyncio.Event()

        class SlowClose:
            closed = False

            async def close(self) -> None:
                await gate.wait()
                self.closed = True

        old = SlowClose()
        pipeline = self._make_pipeline([], reranker=old, rerank_config=None)
        try:
            swap = asyncio.create_task(pipeline.swap_reranker(None, None))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            (close_task,) = pipeline._bg_tasks
            assert swap.cancel()
            with pytest.raises(asyncio.CancelledError):
                await swap
            assert pipeline._reranker is None
            assert not close_task.cancelled()
        finally:
            gate.set()
            await asyncio.wait_for(pipeline.close(), timeout=2)
        assert close_task.done() and not close_task.cancelled()
        assert old.closed is True


class TestComponentGenerationLease:
    """#2180: a ranked search holds its component generation, so the
    ``revert_to_stored`` swap cannot close the embedder under it."""

    _make_result = staticmethod(TestRerankCandidatePool._make_result)
    _make_pipeline = TestRerankCandidatePool._make_pipeline

    def _pipeline_with_generation(self, fused_input):
        from memtomem.generation import ComponentGeneration

        generation = ComponentGeneration()
        pipeline = self._make_pipeline(fused_input, reranker=None, rerank_config=None)
        pipeline._generation = generation
        release = asyncio.Event()

        async def blocked_bm25(*args, **kwargs):
            await release.wait()
            return fused_input

        pipeline._storage.bm25_search.side_effect = blocked_bm25
        return pipeline, generation, release

    @pytest.mark.asyncio
    async def test_ranked_search_holds_the_generation_for_its_whole_body(self):
        """The lease has to cover the dense leg's ``embed_query`` await, which
        is where a mid-search embedder close would land."""
        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(5)]
        pipeline, generation, release = self._pipeline_with_generation(fused_input)

        search_task = asyncio.create_task(pipeline.search("anything", top_k=5))
        await asyncio.sleep(0)

        assert generation.leases == 1
        release.set()
        await search_task
        assert generation.leases == 0

    @pytest.mark.asyncio
    async def test_search_exception_releases_the_generation(self):
        """Release is in a ``finally``: a failed search must not pin the
        retired generation until the process exits."""
        pipeline, generation, _ = self._pipeline_with_generation([])

        def _boom(*args, **kwargs):
            # Raise from inside the leased body — the retrieval legs swallow
            # their own failures, so an escaping error has to come from a
            # stage that does not.
            raise RuntimeError("cache key failure")

        pipeline._cache_key = _boom

        with pytest.raises(RuntimeError):
            await pipeline.search("anything", top_k=5)

        assert generation.leases == 0

    @pytest.mark.asyncio
    async def test_retired_generation_closes_on_the_last_search(self):
        """End to end at pipeline level: retire mid-search, and the close runs
        only once the search that leased it returns."""
        fused_input = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(5)]
        pipeline, generation, release = self._pipeline_with_generation(fused_input)
        closed: list[str] = []

        async def _close() -> None:
            closed.append("generation")

        search_task = asyncio.create_task(pipeline.search("anything", top_k=5))
        await asyncio.sleep(0)

        assert generation.retire(_close) is None
        assert closed == []

        release.set()
        await search_task
        await asyncio.sleep(0)
        assert closed == ["generation"]

    @pytest.mark.asyncio
    async def test_close_runs_once_for_concurrent_callers(self):
        """A retired pipeline can be reached by both the deferred generation
        close and the shutdown drain; the reranker close is not repeat-safe."""
        reranker = CloseAwareFakeReranker()
        pipeline, _ = TestRerankerSwapLeasing()._blocked_pipeline([], reranker)

        await asyncio.gather(pipeline.close(), pipeline.close())
        await pipeline.close()

        assert reranker.close_calls == 1

    @pytest.mark.asyncio
    async def test_a_cancelled_close_still_completes_for_the_next_caller(self):
        """A flag set before the teardown finishes would let the second caller
        return while the reranker is still open — the first close was
        cancelled partway. Callers share one task instead, so the cancelled
        caller walks away and the next one awaits the same teardown."""
        reranker = CloseAwareFakeReranker()
        pipeline, _ = TestRerankerSwapLeasing()._blocked_pipeline([], reranker)
        gate = asyncio.Event()
        real_close = reranker.close

        async def _gated_close():
            await gate.wait()
            await real_close()

        reranker.close = _gated_close

        first = asyncio.create_task(pipeline.close())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert reranker.close_calls == 0

        gate.set()
        await pipeline.close()
        assert reranker.close_calls == 1


class TestFilterOnlySearch:
    """Empty-query path (#750): tag/source filter is the primary selector.

    Tag-pill click on a fresh session lands here — ``q`` is empty but
    ``tag_filter`` is set, and the user expects "show me all memos with
    this tag" rather than the pre-#750 no-op. The pipeline must skip
    BM25/dense/rerank (they need a query) and enumerate via
    ``recall_chunks`` so the filter can take over as the primary selector.
    """

    @staticmethod
    def _make_chunk(
        name: str,
        tags: tuple[str, ...] = (),
        valid_from_unix: int | None = None,
        valid_to_unix: int | None = None,
    ) -> Chunk:
        return Chunk(
            content=name,
            metadata=ChunkMetadata(
                source_file=Path(f"/tmp/{name}.md"),
                tags=tags,
                valid_from_unix=valid_from_unix,
                valid_to_unix=valid_to_unix,
            ),
            id=uuid4(),
            embedding=[],
        )

    def _make_pipeline(self, recall_return: list[Chunk]):
        from unittest.mock import AsyncMock

        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        storage = AsyncMock()
        storage.recall_chunks = AsyncMock(return_value=recall_return)
        # bm25/dense should never be reached on the empty-q path — set
        # them to raise so a regression that drops the early-return
        # branch fails loudly instead of silently returning [].
        storage.bm25_search = AsyncMock(side_effect=AssertionError("bm25 must not run"))
        storage.dense_search = AsyncMock(side_effect=AssertionError("dense must not run"))
        storage.increment_access = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)

        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(side_effect=AssertionError("embed_query must not run"))

        return storage, SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=True, enable_dense=True),
        )

    @pytest.mark.asyncio
    async def test_empty_query_with_tag_filter_uses_recall(self):
        """``q="" + tag_filter`` enumerates via ``recall_chunks`` and
        forwards the tag through — not via BM25 with an empty query."""
        chunks = [
            self._make_chunk("a", tags=("redis",)),
            self._make_chunk("b", tags=("redis",)),
        ]
        storage, pipeline = self._make_pipeline(chunks)

        results, stats = await pipeline.search(query="", tag_filter="redis", top_k=5)

        storage.recall_chunks.assert_awaited_once()
        kwargs = storage.recall_chunks.await_args.kwargs
        assert kwargs["tag_filter"] == "redis"
        assert kwargs["source_filter"] is None
        assert len(results) == 2
        assert stats.fused_total == 2
        assert stats.final_total == 2
        assert all(r.source == "recall" for r in results)

    @pytest.mark.asyncio
    async def test_empty_query_with_source_filter_uses_recall(self):
        """Source-only path mirrors tag-only — same enumeration branch."""
        chunks = [self._make_chunk("notes")]
        storage, pipeline = self._make_pipeline(chunks)

        results, _ = await pipeline.search(query="  ", source_filter="notes.md", top_k=5)

        storage.recall_chunks.assert_awaited_once()
        kwargs = storage.recall_chunks.await_args.kwargs
        assert kwargs["source_filter"] == "notes.md"
        assert kwargs["tag_filter"] is None
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_empty_query_no_filters_returns_empty(self):
        """No keyword *and* no filter → return empty fast, do not enumerate."""
        storage, pipeline = self._make_pipeline([])

        results, stats = await pipeline.search(query="", top_k=5)

        storage.recall_chunks.assert_not_awaited()
        assert results == []
        assert stats.final_total == 0

    @pytest.mark.asyncio
    async def test_empty_query_trims_to_top_k(self):
        """Filter-only path honours ``top_k`` after the post-filter sort."""
        chunks = [self._make_chunk(f"c{i}", tags=("redis",)) for i in range(15)]
        _, pipeline = self._make_pipeline(chunks)

        results, _ = await pipeline.search(query="", tag_filter="redis", top_k=5)

        assert len(results) == 5

    @pytest.mark.asyncio
    async def test_validity_filter_drops_expired_on_filter_only(self):
        """Validity stage prunes expired chunks on the filter-only path
        too — without this guard a tag-only click on a fresh session
        could surface chunks whose ``valid_to`` has already passed,
        which the keyword path always filters out. Regression pin for
        the post-filter parity claim in the docstring."""
        live = self._make_chunk("live", tags=("redis",))
        expired = self._make_chunk(
            "expired",
            tags=("redis",),
            valid_to_unix=1_000_000_000,  # 2001 — long expired by any ``as_of``
        )
        _, pipeline = self._make_pipeline([live, expired])

        results, _ = await pipeline.search(query="", tag_filter="redis", top_k=10)

        ids = {r.chunk.id for r in results}
        assert live.id in ids
        assert expired.id not in ids

    @pytest.mark.asyncio
    async def test_decay_re_ranks_fresh_above_ancient(self):
        """The post-filter sort isn't just trim-then-truncate — decay
        actually re-scores so the freshest chunk lands first. Pins the
        "rank reflects recency × access × importance" contract: with
        decay enabled, a brand-new chunk must outrank a 10-year-old one
        even though both enter at score=1.0.
        """
        from datetime import datetime, timedelta, timezone
        from memtomem.config import DecayConfig

        from unittest.mock import AsyncMock
        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        now = datetime.now(timezone.utc)
        fresh = self._make_chunk("fresh", tags=("redis",))
        fresh.created_at = now
        fresh.updated_at = now
        ancient = self._make_chunk("ancient", tags=("redis",))
        ancient.created_at = now - timedelta(days=365 * 10)
        ancient.updated_at = now - timedelta(days=365 * 10)

        # Storage returns ancient first (mimicking ``ORDER BY created_at
        # DESC LIMIT`` returning a recency-ordered slice that happens to
        # not be in score order). The post-stages must re-rank.
        storage = AsyncMock()
        storage.recall_chunks = AsyncMock(return_value=[ancient, fresh])
        storage.bm25_search = AsyncMock(side_effect=AssertionError("bm25 must not run"))
        storage.dense_search = AsyncMock(side_effect=AssertionError("dense must not run"))
        storage.increment_access = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)

        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(side_effect=AssertionError("embed_query must not run"))

        pipeline = SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=True, enable_dense=True),
            decay_config=DecayConfig(enabled=True, half_life_days=30.0),
        )

        results, _ = await pipeline.search(query="", tag_filter="redis", top_k=10)

        assert [r.chunk.id for r in results] == [fresh.id, ancient.id]
        assert results[0].score > results[1].score


class TestPipelineEntityBoost:
    """Stage 7b: query entities matched against stored ``chunk_entities``."""

    _make_result = staticmethod(TestRerankCandidatePool._make_result)

    def _make_pipeline(self, results_in, *, entity_boost_config=None, matches=None):
        from unittest.mock import AsyncMock

        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        storage = AsyncMock()
        storage.bm25_search = AsyncMock(return_value=results_in)
        storage.dense_search = AsyncMock(return_value=[])
        storage.increment_access = AsyncMock()
        storage.save_query_history = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_embeddings_for_chunks = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.get_matching_entities = AsyncMock(return_value=matches or {})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)

        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(return_value=[0.1] * 8)

        return SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=True, enable_dense=False),
            entity_boost_config=entity_boost_config,
        )

    @pytest.mark.asyncio
    async def test_boost_reorders_on_entity_match(self):
        from memtomem.config import EntityBoostConfig

        top = self._make_result("chunk0", rank=1, score=0.50)
        lower = self._make_result("chunk1", rank=2, score=0.40)
        pipeline = self._make_pipeline(
            [top, lower],
            entity_boost_config=EntityBoostConfig(enabled=True, max_boost=2.0),
            matches={str(lower.chunk.id): {("technology", "sqlite")}},
        )

        results, _ = await pipeline.search("sqlite migration", top_k=5)

        assert results[0].chunk.id == lower.chunk.id
        assert results[0].score == pytest.approx(0.80)
        # The unmatched chunk keeps its score — the boost never penalizes.
        assert results[1].score == pytest.approx(0.50)

    @pytest.mark.asyncio
    async def test_disabled_never_touches_storage(self):
        from memtomem.config import EntityBoostConfig

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(3)]
        pipeline = self._make_pipeline(
            results_in, entity_boost_config=EntityBoostConfig(enabled=False)
        )

        await pipeline.search("sqlite migration", top_k=5)

        pipeline._storage.get_matching_entities.assert_not_called()

    @pytest.mark.asyncio
    async def test_unwired_config_is_inert(self):
        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(3)]
        pipeline = self._make_pipeline(results_in)  # entity_boost_config=None

        await pipeline.search("sqlite migration", top_k=5)

        pipeline._storage.get_matching_entities.assert_not_called()

    @pytest.mark.asyncio
    async def test_query_without_entities_skips_storage(self):
        """No query entities → no signal → no wasted storage round-trip."""
        from memtomem.config import EntityBoostConfig

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(3)]
        pipeline = self._make_pipeline(
            results_in, entity_boost_config=EntityBoostConfig(enabled=True)
        )

        await pipeline.search("what did we conclude about that", top_k=5)

        pipeline._storage.get_matching_entities.assert_not_called()

    @pytest.mark.asyncio
    async def test_filter_only_path_skips_the_stage(self):
        """The empty-query path matches no query entities by construction."""
        from unittest.mock import AsyncMock

        from memtomem.config import EntityBoostConfig

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(3)]
        pipeline = self._make_pipeline(
            results_in, entity_boost_config=EntityBoostConfig(enabled=True)
        )
        pipeline._storage.recall_chunks = AsyncMock(return_value=[r.chunk for r in results_in])

        results, _ = await pipeline.search("", top_k=5, tag_filter="notes")

        # Pin that this really took the filter-only branch, so the assertion
        # below is about that path rather than an empty result set.
        pipeline._storage.recall_chunks.assert_awaited()
        pipeline._storage.bm25_search.assert_not_called()
        assert len(results) == 3
        pipeline._storage.get_matching_entities.assert_not_called()

    @pytest.mark.asyncio
    async def test_min_confidence_is_forwarded(self):
        from memtomem.config import EntityBoostConfig

        results_in = [self._make_result(f"chunk{i}", rank=i + 1) for i in range(3)]
        pipeline = self._make_pipeline(
            results_in,
            entity_boost_config=EntityBoostConfig(enabled=True, min_confidence=0.6),
        )

        await pipeline.search("sqlite migration", top_k=5)

        _, kwargs = pipeline._storage.get_matching_entities.call_args
        assert kwargs["min_confidence"] == pytest.approx(0.6)

    @pytest.mark.asyncio
    async def test_symbol_boost_runs_without_entity_table_lookup(self):
        from pathlib import Path

        from memtomem.config import EntityBoostConfig
        from memtomem.models import Chunk, ChunkMetadata, ChunkType, SearchResult

        prose = SearchResult(
            chunk=Chunk(
                content="Note mentioning apply_score_decay in prose.",
                metadata=ChunkMetadata(
                    source_file=Path("/notes/todo.md"),
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                ),
            ),
            score=0.50,
            rank=1,
            source="bm25",
        )
        code = SearchResult(
            chunk=Chunk(
                content="def apply_score_decay(results):\n    return results\n",
                metadata=ChunkMetadata(
                    source_file=Path("/repo/decay.py"),
                    heading_hierarchy=("decay", "apply_score_decay"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                ),
            ),
            score=0.40,
            rank=2,
            source="bm25",
        )
        pipeline = self._make_pipeline(
            [prose, code],
            entity_boost_config=EntityBoostConfig(
                enabled=False,
                symbol_boost_enabled=True,
                symbol_max_boost=1.5,
            ),
        )

        results, _ = await pipeline.search("how does apply_score_decay work", top_k=5)

        pipeline._storage.get_matching_entities.assert_not_called()
        assert results[0].chunk.id == code.chunk.id
        assert results[0].score == pytest.approx(0.40 * 1.5)
        assert results[1].score == pytest.approx(0.50)

    @pytest.mark.asyncio
    async def test_decay_exempt_code_chunks_applies_on_keyword_and_filter_only_paths(self):
        from datetime import datetime, timedelta, timezone
        from pathlib import Path
        from unittest.mock import AsyncMock

        from memtomem.config import DecayConfig, SearchConfig
        from memtomem.models import Chunk, ChunkMetadata, ChunkType, SearchResult
        from memtomem.search.pipeline import SearchPipeline

        now = datetime.now(timezone.utc)
        old = now - timedelta(days=120)
        prose_chunk = Chunk(
            content="Old prose note about retry_policy.",
            metadata=ChunkMetadata(
                source_file=Path("/notes/old.md"),
                chunk_type=ChunkType.MARKDOWN_SECTION,
                tags=("ops",),
            ),
            created_at=old,
            updated_at=old,
        )
        code_chunk = Chunk(
            content="def retry_policy():\n    return 3\n",
            metadata=ChunkMetadata(
                source_file=Path("/repo/retry.py"),
                chunk_type=ChunkType.PYTHON_FUNCTION,
                tags=("ops",),
            ),
            created_at=old,
            updated_at=old,
        )

        storage = AsyncMock()
        storage.bm25_search = AsyncMock(
            return_value=[
                SearchResult(chunk=prose_chunk, score=0.80, rank=1, source="bm25"),
                SearchResult(chunk=code_chunk, score=0.40, rank=2, source="bm25"),
            ]
        )
        storage.dense_search = AsyncMock(return_value=[])
        storage.recall_chunks = AsyncMock(return_value=[prose_chunk, code_chunk])
        storage.increment_access = AsyncMock()
        storage.save_query_history = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_embeddings_for_chunks = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)

        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(return_value=[0.1] * 8)

        pipeline = SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=True, enable_dense=False),
            decay_config=DecayConfig(enabled=True, half_life_days=30.0, exempt_code_chunks=True),
        )

        kw_results, _ = await pipeline.search("retry_policy", top_k=5)
        assert [r.chunk.id for r in kw_results] == [code_chunk.id, prose_chunk.id]

        filter_results, _ = await pipeline.search("", tag_filter="ops", top_k=5)
        assert [r.chunk.id for r in filter_results] == [code_chunk.id, prose_chunk.id]
        assert filter_results[0].score == pytest.approx(1.0)


class TestMmrAfterBoosts:
    """MMR is the last ranking stage: no boost re-sorts its diversified order.

    Fixture: A=1.0, B=0.9, C=0.8 from a dense-only search (fixture scores reach
    the ranking stages unfused), A and B near-duplicates (identical vectors), C
    orthogonal, lambda 0.7. MMR keeps A, then prefers C (0.7*0.8 = 0.56) over B
    (0.7*0.9 - 0.3*1.0 = 0.33): ``[A, C, B]``. A boost that ran after MMR sorted
    by score again and returned ``[A, B, C]``.
    """

    _make_result = staticmethod(TestRerankCandidatePool._make_result)

    def _make_pipeline(
        self,
        *,
        access_config=None,
        importance_config=None,
        entity_boost_config=None,
    ):
        from unittest.mock import AsyncMock

        from memtomem.config import MMRConfig, SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        a = self._make_result("a", rank=1, score=1.0)
        b = self._make_result("b", rank=2, score=0.9)
        c = self._make_result("c", rank=3, score=0.8)
        self.ids = {"a": a.chunk.id, "b": b.chunk.id, "c": c.chunk.id}

        storage = AsyncMock()
        storage.bm25_search = AsyncMock(return_value=[])
        storage.dense_search = AsyncMock(return_value=[a, b, c])
        storage.increment_access = AsyncMock()
        storage.save_query_history = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.get_matching_entities = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)
        storage.get_embeddings_for_chunks = AsyncMock(
            return_value={
                str(a.chunk.id): [1.0, 0.0],
                str(b.chunk.id): [1.0, 0.0],
                str(c.chunk.id): [0.0, 1.0],
            }
        )

        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(return_value=[1.0, 0.0])

        return SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=False, enable_dense=True),
            mmr_config=MMRConfig(enabled=True, lambda_param=0.7),
            access_config=access_config,
            importance_config=importance_config,
            entity_boost_config=entity_boost_config,
        )

    def _order(self, results):
        names = {cid: name for name, cid in self.ids.items()}
        return [names[r.chunk.id] for r in results]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("boost", ["access", "importance", "entity"])
    async def test_uniform_boost_keeps_mmr_order(self, boost):
        from memtomem.config import AccessConfig, EntityBoostConfig, ImportanceConfig

        if boost == "access":
            pipeline = self._make_pipeline(access_config=AccessConfig(enabled=True))
            getter = pipeline._storage.get_access_counts
            expected_top = 1.0
        elif boost == "importance":
            pipeline = self._make_pipeline(importance_config=ImportanceConfig(enabled=True))
            getter = pipeline._storage.get_importance_scores
            expected_top = 1.0
        else:
            pipeline = self._make_pipeline(entity_boost_config=EntityBoostConfig(enabled=True))
            # Every chunk carries the query's one entity: a uniform 1.5x factor.
            pipeline._storage.get_matching_entities.return_value = {
                str(cid): {("technology", "sqlite")} for cid in self.ids.values()
            }
            getter = pipeline._storage.get_matching_entities
            expected_top = 1.5

        results, _ = await pipeline.search("sqlite migration", top_k=3)

        getter.assert_awaited()
        assert self._order(results) == ["a", "c", "b"]
        # The boost stage ran: its factor is in the returned score.
        assert results[0].score == pytest.approx(expected_top)

    @pytest.mark.asyncio
    async def test_mmr_diversifies_over_boosted_scores(self):
        """B's 1.5x importance boost makes it the most relevant (1.35), so MMR
        starts from B. A is B's duplicate (0.7*(1.0/1.35) - 0.3 = 0.22) and loses
        to C (0.7*(0.8/1.35) = 0.41): ``[B, C, A]``. Diversifying before the
        boost picked ``[A, C, B]``, which the boost re-sorted to ``[B, A, C]``.
        """
        from memtomem.config import ImportanceConfig

        pipeline = self._make_pipeline(importance_config=ImportanceConfig(enabled=True))
        pipeline._storage.get_importance_scores.return_value = {str(self.ids["b"]): 1.0}

        results, _ = await pipeline.search("sqlite migration", top_k=3)

        assert self._order(results) == ["b", "c", "a"]
        assert results[0].score == pytest.approx(1.35)


def _pipeline_chunk(content: str, source: str, tags: tuple[str, ...] = ()) -> Chunk:
    return Chunk(
        content=content,
        metadata=ChunkMetadata(source_file=Path(f"/tmp/{source}"), tags=tags),
        id=uuid4(),
        embedding=[],
    )


class TestTagFilterThreading:
    """#2191: ``tag_filter`` reaches the retrievers instead of trimming the
    ranked pool after the cap."""

    _make_result = staticmethod(TestRerankCandidatePool._make_result)
    _make_pipeline = TestScoreScale._make_pipeline

    @staticmethod
    def _tagged(result: SearchResult, *tags: str) -> SearchResult:
        import dataclasses

        result.chunk.metadata = dataclasses.replace(result.chunk.metadata, tags=tags)
        return result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("enable_dense", "apply_rerank"),
        [(False, False), (True, False), (True, True)],
        ids=["bm25-only", "hybrid", "hybrid-reranked"],
    )
    async def test_both_legs_receive_the_parsed_tags(self, enable_dense, apply_rerank):
        """Each retriever gets ``tags_any`` — how it honors the field is its
        own business (SQL for BM25, post-KNN Python for dense), but neither
        may be handed a silently tags-free filter."""
        reranker = rerank_config = None
        if apply_rerank:
            from memtomem.config import RerankConfig

            reranker = TestRerankCandidatePool._probe_reranker([])
            rerank_config = RerankConfig(enabled=True)

        hits = [self._tagged(self._make_result(f"c{i}", rank=i + 1), "alpha") for i in range(3)]
        pipeline = self._make_pipeline(
            hits,
            hits if enable_dense else None,
            enable_dense=enable_dense,
            reranker=reranker,
            rerank_config=rerank_config,
        )

        await pipeline.search("anything", top_k=5, tag_filter=" beta , alpha ,alpha")

        bm25_filter = pipeline._storage.bm25_search.await_args.kwargs["metadata_filter"]
        assert bm25_filter.tags_any == ("alpha", "beta"), "sorted + de-duplicated"
        if enable_dense:
            dense_filter = pipeline._storage.dense_search.await_args.kwargs["metadata_filter"]
            assert dense_filter.tags_any == ("alpha", "beta")

    @pytest.mark.asyncio
    async def test_a_tagged_hit_outside_the_old_pool_now_survives(self):
        """The headline regression, from the pipeline's side.

        Retrieval returns only the tagged row because the filter ran in
        storage. The old post-rerank filter could not have produced this:
        it only ever removed rows from a pool already capped at ``top_k``.
        """
        tagged = self._tagged(self._make_result("needle", rank=1), "needle")
        pipeline = self._make_pipeline([tagged])

        results, stats = await pipeline.search("shared", top_k=3, tag_filter="needle")

        assert [r.chunk.content for r in results] == ["needle"]
        assert stats.fused_total == 1

    @pytest.mark.asyncio
    async def test_an_untagged_hit_from_a_retriever_is_not_re_filtered(self):
        """The pipeline no longer second-guesses the retrievers.

        A row that came back from storage is by definition tag-eligible;
        re-filtering here would just be the old post-cap stage under a new
        name, and would hide a retriever that ignored the field.
        """
        pipeline = self._make_pipeline([self._make_result("untagged", rank=1)])

        results, _ = await pipeline.search("shared", top_k=3, tag_filter="needle")

        assert [r.chunk.content for r in results] == ["untagged"]

    @pytest.mark.asyncio
    async def test_a_comma_only_tag_filter_is_a_no_op(self):
        hits = [self._make_result("c0", rank=1)]
        pipeline = self._make_pipeline(hits)

        results, _ = await pipeline.search("anything", top_k=5, tag_filter=" , ")

        assert pipeline._storage.bm25_search.await_args.kwargs.get("metadata_filter") is None
        assert [r.chunk.content for r in results] == ["c0"]

    @pytest.mark.asyncio
    async def test_a_tag_only_search_is_not_recorded_as_a_metadata_filter(self):
        """The retrieval filter is not the request filter (#2191 review).

        Rebinding one onto the other would make every tag-only query claim
        ``has_metadata_filter``, and quality runs read that flag to decide
        whether an observation is replayable.
        """
        from unittest.mock import AsyncMock

        pipeline = self._make_pipeline([self._make_result("c0", rank=1)])
        pipeline._storage.save_search_observation = AsyncMock(return_value="run-1")
        pipeline._embedder.dimension = 8
        pipeline._embedder.model_name = "test-model"

        _, stats = await pipeline.search("anything", top_k=5, tag_filter="alpha")

        # The observation write runs off the response path (#2183).
        await pipeline.flush_observation(stats.query_run_id)
        observation = pipeline._storage.save_search_observation.call_args.kwargs["observation"]
        assert observation["filters"]["has_tag_filter"] is True
        assert observation["filters"]["has_metadata_filter"] is False

    @pytest.mark.asyncio
    async def test_the_rescue_leg_carries_the_tags_into_both_of_its_legs(self):
        """The rescue BM25 leg replaces ``source_exact``; ``tags_any`` must
        survive that replace rather than being dropped on the floor."""
        from unittest.mock import AsyncMock

        from memtomem.config import SearchConfig, SessionSummaryConfig
        from memtomem.search.pipeline import SearchPipeline

        boost_source = Path("/tmp/boosted.md")
        rescue_hit = self._tagged(
            self._make_result("rescued", rank=1, source_file=boost_source), "alpha"
        )
        storage = AsyncMock()
        storage.bm25_search = AsyncMock(return_value=[rescue_hit])
        storage.dense_search = AsyncMock(return_value=[rescue_hit])
        storage.increment_access = AsyncMock()
        storage.save_query_history = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_embeddings_for_chunks = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)
        embedder = AsyncMock()
        embedder.embed_query = AsyncMock(return_value=[0.1] * 8)
        pipeline = SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=True, enable_dense=True),
            reranker=None,
            session_summary_config=SessionSummaryConfig(
                expansion_lookup_top_k=3, expansion_score_threshold=0.3
            ),
        )
        pipeline._session_summary_boost_sources = AsyncMock(return_value={str(boost_source)})

        await pipeline.search("anything", top_k=5, tag_filter="alpha")

        rescue_bm25 = storage.bm25_search.await_args_list[-1].kwargs["metadata_filter"]
        assert rescue_bm25.tags_any == ("alpha",)
        assert rescue_bm25.source_exact  # the leg still pins the boost sources
        rescue_dense = storage.dense_search.await_args_list[-1].kwargs["metadata_filter"]
        assert rescue_dense.tags_any == ("alpha",)

    @pytest.mark.asyncio
    async def test_a_rare_tag_survives_a_crowded_pool_against_real_storage(self, storage):
        """#2191 end to end, on real SQLite and BM25 — the mocked tests above
        cannot show this, because the bug was in which rows retrieval was
        allowed to return.

        The tagged chunk is a weak keyword match under a pile of strong ones
        and ``top_k`` is smaller than that pile, so the old post-cap filter
        emptied the result set.
        """
        from unittest.mock import AsyncMock

        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        for i in range(8):
            await storage.upsert_chunks(
                [_pipeline_chunk(f"caching caching caching tradeoffs {i}", f"decoy{i}.md")]
            )
        rare = _pipeline_chunk("caching, briefly", "rare.md", tags=("needle",))
        await storage.upsert_chunks([rare])

        embedder = AsyncMock()
        embedder.dimension = 8
        embedder.model_name = "test-model"
        pipeline = SearchPipeline(
            storage=storage,
            embedder=embedder,
            config=SearchConfig(enable_bm25=True, enable_dense=False),
            reranker=None,
        )

        results, _ = await pipeline.search("caching", top_k=3, tag_filter="needle")

        assert [r.chunk.id for r in results] == [rare.id], (
            "the tagged chunk ranked outside the candidate cap and was lost"
        )
