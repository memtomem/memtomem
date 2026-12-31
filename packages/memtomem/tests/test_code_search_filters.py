"""Code search filters (`chunk_type`, `language`), indexed >4096 dense fallback, and formatters."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.config import StorageConfig
from memtomem.models import (
    CODE_CHUNK_TYPES,
    Chunk,
    ChunkMetadata,
    ChunkType,
    InvalidFilterSyntaxError,
    NamespaceFilter,
    SearchResult,
)
from memtomem.search.pipeline import _matches_metadata
from memtomem.server.formatters import (
    _format_compact_result,
    _format_recall_structured,
    _format_structured_results,
    _format_verbose_result,
)
from memtomem.storage import sqlite_backend as _sb
from memtomem.storage.base import (
    SearchMetadataFilter,
    parse_chunk_type_filter,
    parse_language_filter,
)
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD
from memtomem.storage.sqlite_backend import SqliteBackend


class TestFilterParsersAndPythonRecheck:
    def test_chunk_type_aliases_and_ssot_parity(self) -> None:
        assert parse_chunk_type_filter(None) == ()
        assert parse_chunk_type_filter(" , ") == ()
        assert parse_chunk_type_filter("class") == ("python_class", "code_class")
        assert parse_chunk_type_filter("function") == (
            "python_function",
            "js_function",
            "code_function",
        )
        code_set = set(parse_chunk_type_filter("code"))
        doc_set = set(parse_chunk_type_filter("doc"))
        assert code_set == {ct.value for ct in CODE_CHUNK_TYPES}
        assert code_set.isdisjoint(doc_set)
        assert code_set | doc_set == {ct.value for ct in ChunkType}
        with pytest.raises(InvalidFilterSyntaxError, match="not a recognized chunk type"):
            parse_chunk_type_filter("not_a_chunk_type")
        with pytest.raises(InvalidFilterSyntaxError, match="NUL"):
            parse_chunk_type_filter("code\x00")

    def test_language_aliases_and_validation(self) -> None:
        assert parse_language_filter(None) == ()
        assert parse_language_filter(" .py , ts , C++ , c# , rs ") == (
            "python",
            "typescript",
            "cpp",
            "csharp",
            "rust",
        )
        assert parse_language_filter(".h") == ("c", "cpp")
        assert parse_language_filter("h") == ("c", "cpp")
        code_langs = parse_language_filter("code")
        assert {"python", "typescript", "javascript", "rust", "go"} <= set(code_langs)
        with pytest.raises(InvalidFilterSyntaxError, match="NUL"):
            parse_language_filter("python\x00")
        with pytest.raises(InvalidFilterSyntaxError, match="not a supported code extension"):
            parse_language_filter(".md")
        with pytest.raises(InvalidFilterSyntaxError, match="not a recognized language"):
            parse_language_filter("pyhton")
        for natural_lang in ("korean", "ko", "english", "en", "japanese", "ja", "chinese", "zh"):
            with pytest.raises(InvalidFilterSyntaxError, match="Prose natural language"):
                parse_language_filter(natural_lang)

    def test_matches_metadata_rechecks_languages_case_insensitively(self) -> None:
        py_res = SearchResult(
            chunk=Chunk(
                content="def f(): pass",
                metadata=ChunkMetadata(
                    source_file=Path("/tmp/f.py"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    language="Python",
                ),
            ),
            score=0.9,
            rank=1,
            source="bm25",
        )
        rs_filter = SearchMetadataFilter(languages=("rust",))
        py_filter = SearchMetadataFilter(languages=("python",))
        assert not _matches_metadata(py_res, rs_filter)
        assert _matches_metadata(py_res, py_filter)


class _SqlSpyConn:
    """Wraps a SQLite reader connection to record fallback probe and exact-L2 queries."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.probe_calls = 0
        self.exact_l2_calls = 0

    def execute(self, sql: str, params=None):
        if "SELECT COUNT(*) FROM (" in sql and "FROM chunks c" in sql:
            self.probe_calls += 1
        if "vec_distance_L2(" in sql:
            self.exact_l2_calls += 1
        return self._inner.execute(sql) if params is None else self._inner.execute(sql, params)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


class TestSkewedDenseStoreExactFallback:
    @pytest.mark.asyncio
    async def test_sqlite_indexes_and_cross_join_query_plan_avoid_vec0_full_scan(
        self, tmp_path: Path
    ) -> None:
        storage = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "plan.db"), dimension=4)
        await storage.initialize()
        try:
            db = storage._get_db()
            index_names = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='chunks'"
                ).fetchall()
            }
            assert "idx_chunks_chunk_type" in index_names
            assert "idx_chunks_language" in index_names

            from memtomem.storage.sqlite_scope import scope_context_sql
            from memtomem.storage.sqlite_visibility import VISIBLE_SOURCE_C

            scope_frag, scope_params = scope_context_sql(None, None, column_alias="c.")
            scope_guard = f"AND (CASE WHEN ({scope_frag}) THEN 1 ELSE 0 END = 1)"

            lang_plan = [
                row[-1]
                for row in db.execute(
                    f"""EXPLAIN QUERY PLAN
                    SELECT c.id, vec_distance_L2(v.embedding, ?) AS distance
                    FROM chunks c
                    CROSS JOIN chunks_vec v ON v.rowid = c.rowid
                    WHERE {VISIBLE_SOURCE_C} {scope_guard}
                      AND (c.language COLLATE NOCASE IN (SELECT value FROM json_each(?)))
                    ORDER BY distance
                    LIMIT 5""",
                    [b"\x00" * 16, *scope_params, '["rust"]'],
                ).fetchall()
            ]
            # ``c`` must drive via ``idx_chunks_language`` (not ``idx_chunks_scope``),
            # and ``v`` must use sqlite-vec's ``2!`` rowid point-lookup plan (not ``:1`` full scan).
            c_idx = next(i for i, d in enumerate(lang_plan) if "idx_chunks_language" in d)
            v_idx = next(i for i, d in enumerate(lang_plan) if "SCAN v VIRTUAL TABLE" in d)
            assert c_idx < v_idx, lang_plan
            assert ":2!" in lang_plan[v_idx], lang_plan

            type_plan = [
                row[-1]
                for row in db.execute(
                    f"""EXPLAIN QUERY PLAN
                    SELECT c.id, vec_distance_L2(v.embedding, ?) AS distance
                    FROM chunks c
                    CROSS JOIN chunks_vec v ON v.rowid = c.rowid
                    WHERE {VISIBLE_SOURCE_C} {scope_guard}
                      AND (c.chunk_type IN (?))
                    ORDER BY distance
                    LIMIT 5""",
                    [b"\x00" * 16, *scope_params, "code_function"],
                ).fetchall()
            ]
            c_type_idx = next(i for i, d in enumerate(type_plan) if "idx_chunks_chunk_type" in d)
            v_type_idx = next(i for i, d in enumerate(type_plan) if "SCAN v VIRTUAL TABLE" in d)
            assert c_type_idx < v_type_idx, type_plan
            assert ":2!" in type_plan[v_type_idx], type_plan
        finally:
            await storage.close()

    @pytest.mark.asyncio
    async def test_exact_fallback_recovers_rare_language_and_skips_post_filter_or_broad_queries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "skew.db"), dimension=4)
        await storage.initialize()
        try:
            # Lower caps locally so we verify exact >cap behavior without writing 4,200 rows twice
            monkeypatch.setattr(_sb, "VEC_MAX_KNN_K", 60)
            monkeypatch.setattr(_sb, "EXACT_FALLBACK_MAX_CANDIDATES", 20)

            prose_batch = [
                Chunk(
                    content=f"prose {idx}",
                    metadata=ChunkMetadata(
                        source_file=tmp_path / "notes" / f"n_{idx:04d}.md",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                        language="en",
                    ),
                    embedding=[1.0, 0.0, 0.0, 0.0],
                )
                for idx in range(100)
            ]
            await storage.upsert_chunks(prose_batch)

            held_rust_src = tmp_path / "src" / "held_secret.rs"
            visible_tagged_src = tmp_path / "src" / "tagged_bridge.rs"
            visible_plain_src = tmp_path / "src" / "plain_bridge.rs"
            rust_chunks = [
                Chunk(
                    content="pub fn held_fn() {}",
                    metadata=ChunkMetadata(
                        source_file=held_rust_src,
                        chunk_type=ChunkType.CODE_FUNCTION,
                        language="rust",
                        tags=("target_tag",),
                    ),
                    embedding=[0.2, 0.98, 0.0, 0.0],
                ),
                Chunk(
                    content="pub fn plain_fn() {}",
                    metadata=ChunkMetadata(
                        source_file=visible_plain_src,
                        chunk_type=ChunkType.CODE_FUNCTION,
                        language="rust",
                    ),
                    embedding=[0.18, 0.98, 0.0, 0.0],
                ),
                Chunk(
                    content="pub fn tagged_fn() {}",
                    metadata=ChunkMetadata(
                        source_file=visible_tagged_src,
                        chunk_type=ChunkType.CODE_FUNCTION,
                        language="rust",
                        tags=("target_tag",),
                    ),
                    embedding=[0.15, 0.98, 0.0, 0.0],
                ),
            ]
            await storage.upsert_chunks(rust_chunks)
            await storage.hold_source(held_rust_src, REDACTION_BLOCKED_HOLD)

            spy = _SqlSpyConn(storage._read_pool[0])
            monkeypatch.setattr(storage, "_read_pool", [spy])

            query_vec = [0.99, 0.05, 0.0, 0.0]
            mf_rust = SearchMetadataFilter(languages=("rust",))

            # 1) escalate=True recovers visible Rust chunks outside KNN cap and excludes held source
            hits = await storage.dense_search(query_vec, top_k=5, metadata_filter=mf_rust)
            hit_sources = [h.chunk.metadata.source_file for h in hits]
            assert held_rust_src not in hit_sources
            assert set(hit_sources) == {visible_plain_src, visible_tagged_src}
            assert spy.probe_calls == 1
            assert spy.exact_l2_calls == 1

            # 2) Combined with Python post-filter tags_any
            spy.probe_calls = spy.exact_l2_calls = 0
            mf_rust_tagged = SearchMetadataFilter(languages=("rust",), tags_any=("target_tag",))
            tagged_hits = await storage.dense_search(
                query_vec, top_k=1, metadata_filter=mf_rust_tagged
            )
            assert [h.chunk.metadata.source_file for h in tagged_hits] == [visible_tagged_src]
            assert spy.probe_calls == 1
            assert spy.exact_l2_calls == 1

            # 3) tag_filter-only, source_filter-only, and namespace+tag_filter NEVER trigger probe
            spy.probe_calls = spy.exact_l2_calls = 0
            await storage.dense_search(
                query_vec,
                top_k=5,
                metadata_filter=SearchMetadataFilter(tags_any=("target_tag",)),
            )
            await storage.dense_search(query_vec, top_k=5, source_filter="*.rs")
            await storage.dense_search(
                query_vec,
                top_k=5,
                namespace_filter=NamespaceFilter(namespaces=("default",)),
                metadata_filter=SearchMetadataFilter(tags_any=("target_tag",)),
            )
            assert spy.probe_calls == 0
            assert spy.exact_l2_calls == 0

            # 4) Broad metadata filter (> EXACT_FALLBACK_MAX_CANDIDATES=20) probes chunks once and skips L2
            spy.probe_calls = spy.exact_l2_calls = 0
            broad_hits = await storage.dense_search(
                query_vec,
                top_k=80,
                metadata_filter=SearchMetadataFilter(languages=("en",)),
            )
            assert len(broad_hits) == 60  # bounded by VEC_MAX_KNN_K=60
            assert spy.probe_calls == 1
            assert spy.exact_l2_calls == 0

            # 5) escalate=False does NOT run the exact fallback
            spy.probe_calls = spy.exact_l2_calls = 0
            no_esc = await storage.dense_search(
                query_vec, top_k=5, metadata_filter=mf_rust, escalate=False
            )
            assert no_esc == []
            assert spy.probe_calls == 0
            assert spy.exact_l2_calls == 0
        finally:
            await storage.close()


class TestMcpCliValidationAndFormatters:
    @pytest.mark.asyncio
    async def test_mem_search_and_mem_ask_reject_invalid_chunk_type_before_app_init(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.server.tools import ask as ask_mod
        from memtomem.server.tools import search as search_mod

        boom = AsyncMock(side_effect=AssertionError("app should not initialize"))
        monkeypatch.setattr(search_mod, "_get_app_initialized", boom)
        monkeypatch.setattr(ask_mod, "_get_app_initialized", boom)

        err_search = await search_mod.mem_search(
            query="hello", chunk_type="bogus_type", ctx=SimpleNamespace()
        )
        err_ask = await ask_mod.mem_ask(
            question="hello?", chunk_type="bogus_type", ctx=SimpleNamespace()
        )
        assert err_search.startswith("Error: chunk_type 'bogus_type'")
        assert err_ask.startswith("Error: chunk_type 'bogus_type'")
        boom.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_positional_filter_and_mcp_tool_signatures_remain_backward_compatible(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime
        from memtomem.config import IndexingConfig, SearchConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.search.pipeline import SearchPipeline
        from memtomem.server.tools import ask as ask_mod
        from memtomem.server.tools import search as search_mod

        start_dt = datetime(2026, 1, 1, tzinfo=UTC)
        end_dt = datetime(2026, 12, 31, tzinfo=UTC)
        pos_filter = SearchMetadataFilter(("/a.py",), ("python_function",), start_dt, end_dt)
        assert pos_filter.source_exact == ("/a.py",)
        assert pos_filter.chunk_types == ("python_function",)
        assert pos_filter.created_from == start_dt
        assert pos_filter.created_before == end_dt
        assert pos_filter.tags_any == ()
        assert pos_filter.languages == ()

        pos_filter_5 = SearchMetadataFilter(
            ("/a.py",), ("python_function",), start_dt, end_dt, ("ops",)
        )
        assert pos_filter_5.tags_any == ("ops",)
        assert pos_filter_5.languages == ()

        backend = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "pos_compat.db"), dimension=0)
        await backend.initialize()
        try:
            prose_in_code_ns = Chunk(
                content="retry policy prose note stored under namespace code",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "notes" / "retry.md",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    namespace="code",
                    language="en",
                ),
            )
            prose_in_default_ns = Chunk(
                content="retry policy prose note stored under default namespace",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "notes" / "default_retry.md",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    namespace="default",
                    language="en",
                ),
            )
            await backend.upsert_chunks([prose_in_code_ns, prose_in_default_ns])
            # Positional SearchMetadataFilter compiles cleanly in SQLite BM25 search
            sql_hits = await backend.bm25_search(
                "retry",
                top_k=5,
                metadata_filter=SearchMetadataFilter((), (), start_dt, None),
            )
            assert len(sql_hits) >= 1

            pipe = SearchPipeline(backend, NoopEmbedder(), SearchConfig(enable_dense=False))
            try:
                fake_app = SimpleNamespace(
                    search_pipeline=pipe,
                    storage=backend,
                    current_namespace="default",
                    webhook_manager=None,
                    dim_mismatch_announced=True,
                    config=SimpleNamespace(
                        indexing=IndexingConfig(memory_dirs=[str(tmp_path)]),
                        search=SearchConfig(enable_dense=False),
                    ),
                )
                monkeypatch.setattr(
                    search_mod, "_get_app_initialized", AsyncMock(return_value=fake_app)
                )
                monkeypatch.setattr(
                    ask_mod, "_get_app_initialized", AsyncMock(return_value=fake_app)
                )
                monkeypatch.setattr(
                    search_mod, "_announce_dim_mismatch_once", AsyncMock(return_value=None)
                )
                monkeypatch.setattr(
                    ask_mod, "_announce_dim_mismatch_once", AsyncMock(return_value=None)
                )
                monkeypatch.setattr(
                    search_mod, "_resolve_project_context_root", lambda *_a, **_k: None
                )
                monkeypatch.setattr(
                    ask_mod, "_resolve_project_context_root", lambda *_a, **_k: None
                )

                # Positional 5th arg to mem_search is ``namespace="code"`` (NOT ``chunk_type``):
                # the Markdown prose note in namespace "code" must be returned, and default excluded.
                out_search = await search_mod.mem_search("retry", 10, None, None, "code")
                assert "retry.md" in out_search
                assert "default_retry.md" not in out_search

                # Positional 6th and 7th args to mem_ask remain ``as_of`` and ``scope``.
                out_ask = await ask_mod.mem_ask(
                    "retry?", 5, "code", None, None, "2026-06-01", "user"
                )
                assert "retry.md" in out_ask
                assert "default_retry.md" not in out_ask
            finally:
                await pipe.close()
        finally:
            await backend.close()

    def test_cli_mm_search_rejects_invalid_chunk_type_cleanly(self) -> None:
        runner = CliRunner()
        res = runner.invoke(cli, ["search", "hello", "--chunk-type", "bogus_type"])
        assert res.exit_code != 0
        assert "invalid --chunk-type value 'bogus_type'" in res.output

    def test_compact_verbose_and_structured_formatters_preserve_stm_and_narrow_prose_shapes(
        self,
    ) -> None:
        stm_header_re = re.compile(
            r"^\[(?P<rank>\d+)\]\s+(?P<score>\d+\.\d+)\s+\|"
            r"(?:\s+\[(?P<ns>[^\]]+)\])?\s+(?P<source>\S+)(?:\s+>\s+(?P<rest>.+))?$"
        )

        code_chunk = Chunk(
            id=uuid4(),
            content="def run_adaptive_knn():\n    return []",
            metadata=ChunkMetadata(
                source_file=Path("/repo/src/search/pipeline.py"),
                heading_hierarchy=("pipeline", "run_adaptive_knn"),
                chunk_type=ChunkType.PYTHON_FUNCTION,
                start_line=12,
                end_line=19,
                language="python",
            ),
        )
        code_res = SearchResult(chunk=code_chunk, score=0.9123, rank=1, source="fused")

        compact_line = _format_compact_result(code_res).splitlines()[0]
        m = stm_header_re.match(compact_line)
        assert m is not None, compact_line
        assert m.group("source") == "pipeline.py"
        assert compact_line.endswith("(L12-19)")

        verbose_line = _format_verbose_result(code_res).splitlines()[0]
        assert "| L12-19" in verbose_line

        for bad_start, bad_end in (("12", "19"), (True, 19), (None, 19), (12, "19")):
            bad_res = replace(
                code_res,
                chunk=replace(
                    code_chunk,
                    metadata=replace(
                        code_chunk.metadata,
                        start_line=bad_start,  # type: ignore[arg-type]
                        end_line=bad_end,  # type: ignore[arg-type]
                    ),
                ),
            )
            bad_compact = _format_compact_result(bad_res).splitlines()[0]
            bad_verbose = _format_verbose_result(bad_res).splitlines()[0]
            if bad_start == 12:
                assert bad_compact.endswith("(L12)")
                assert "| L12" in bad_verbose
            else:
                assert "(L" not in bad_compact
                assert "| L" not in bad_verbose

        s_code = json.loads(_format_structured_results([code_res]))["results"][0]
        r_code = json.loads(_format_recall_structured([code_chunk]))["results"][0]
        assert s_code["chunk_type"] == "python_function"
        assert s_code["language"] == "python"
        assert r_code["chunk_type"] == "python_function"
        assert r_code["language"] == "python"

        for non_code_type in (
            ChunkType.MARKDOWN_SECTION,
            ChunkType.RAW_TEXT,
            ChunkType.RST_SECTION,
            ChunkType.PROCEDURE,
        ):
            for lang_code in ("en", "ko"):
                prose_chunk = replace(
                    code_chunk,
                    content="한국어 설계 메모 본문" if lang_code == "ko" else code_chunk.content,
                    metadata=replace(
                        code_chunk.metadata,
                        source_file=Path("/repo/docs/guide.rst"),
                        chunk_type=non_code_type,
                        language=lang_code,
                    ),
                )
                prose_res = SearchResult(chunk=prose_chunk, score=0.8, rank=1, source="bm25")
                s_prose = json.loads(_format_structured_results([prose_res]))["results"][0]
                r_prose = json.loads(_format_recall_structured([prose_chunk]))["results"][0]
                assert "chunk_type" not in s_prose
                assert "language" not in s_prose
                assert "chunk_type" not in r_prose
                assert "language" not in r_prose

    @pytest.mark.asyncio
    async def test_bounded_vs_unbounded_short_symbol_chunk_type_filtering(
        self, tmp_path: Path
    ) -> None:
        tokenizers = pytest.importorskip("tokenizers")
        from memtomem.config import IndexingConfig, SearchConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.indexing.engine import IndexEngine
        from memtomem.search.pipeline import SearchPipeline

        mixed_src = (
            "import os\n\n"
            "LIMIT = 8\n\n"
            "def alpha() -> int:\n"
            "    return LIMIT\n\n"
            "class K:\n"
            "    value = 1\n\n"
            "def beta() -> int:\n"
            "    return alpha()\n"
        )
        py_file = tmp_path / "m.py"
        py_file.write_text(mixed_src, encoding="utf-8")

        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tok = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={ch: idx for idx, ch in enumerate(alphabet)},
                merges=[],
            )
        )
        tok.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tok.json"
        tok.save(str(tok_path))

        # 1) Default unbounded path preserves distinct function/class/code_block types
        unbounded_db = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "unbounded.db"), dimension=0
        )
        await unbounded_db.initialize()
        # 2) Bounded path packs short spans across top-level boundaries into code_block
        bounded_db = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "bounded.db"), dimension=0)
        await bounded_db.initialize()
        try:
            noop = NoopEmbedder()
            u_engine = IndexEngine(
                unbounded_db,
                noop,
                IndexingConfig(memory_dirs=[str(tmp_path)]),
            )
            b_engine = IndexEngine(
                bounded_db,
                noop,
                IndexingConfig(
                    memory_dirs=[str(tmp_path)],
                    hard_max_chunk_tokens=384,
                    chunk_tokenizer_path=str(tok_path),
                    chunk_context_tokens=96,
                    chunk_model_tokens=512,
                    max_chunk_tokens=384,
                    target_chunk_tokens=320,
                    min_chunk_tokens=96,
                ),
            )
            assert not (await u_engine.index_file(py_file, path_scope="explicit")).errors
            assert not (await b_engine.index_file(py_file, path_scope="explicit")).errors

            u_pipe = SearchPipeline(unbounded_db, noop, SearchConfig(enable_dense=False))
            b_pipe = SearchPipeline(bounded_db, noop, SearchConfig(enable_dense=False))
            try:
                u_fns, _ = await u_pipe.search(
                    "alpha",
                    chunk_types=list(parse_chunk_type_filter("function")),
                    record=False,
                )
                assert len(u_fns) >= 1

                b_fns, _ = await b_pipe.search(
                    "alpha",
                    chunk_types=list(parse_chunk_type_filter("function")),
                    record=False,
                )
                assert b_fns == []

                b_code, _ = await b_pipe.search(
                    "alpha",
                    chunk_types=list(parse_chunk_type_filter("code")),
                    record=False,
                )
                assert len(b_code) == 1
                assert b_code[0].chunk.metadata.chunk_type == ChunkType.CODE_BLOCK
            finally:
                await u_pipe.close()
                await b_pipe.close()
        finally:
            await unbounded_db.close()
            await bounded_db.close()

    @pytest.mark.asyncio
    async def test_pipeline_legacy_bm25_signature_and_new_ranking_cache_keys(
        self, tmp_path: Path
    ) -> None:
        from memtomem.config import (
            DecayConfig,
            EntityBoostConfig,
            SearchConfig,
            SessionSummaryConfig,
        )
        from memtomem.models import ScopeFilter
        from memtomem.search.pipeline import SearchPipeline

        active_chunk = Chunk(
            content="alpha valid handler implementation",
            metadata=ChunkMetadata(
                source_file=tmp_path / "src" / "active.py",
                chunk_type=ChunkType.PYTHON_FUNCTION,
                language="python",
            ),
        )
        expired_chunk = Chunk(
            content="alpha expired handler implementation",
            metadata=ChunkMetadata(
                source_file=tmp_path / "src" / "expired.py",
                chunk_type=ChunkType.PYTHON_FUNCTION,
                language="python",
                valid_to_unix=100,
            ),
        )
        excluded_dir = tmp_path / "excluded"
        excluded_chunk = Chunk(
            content="alpha excluded handler implementation",
            metadata=ChunkMetadata(
                source_file=excluded_dir / "secret.py",
                chunk_type=ChunkType.PYTHON_FUNCTION,
                language="python",
            ),
        )
        dense_only_chunk = Chunk(
            content="alpha dense partner note",
            metadata=ChunkMetadata(
                source_file=tmp_path / "notes" / "dense.md",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            ),
        )

        class _FakeFixedEmbedder:
            dimension = 4

            async def embed_query(self, text: str) -> list[float]:
                return [0.25, 0.25, 0.25, 0.25]

            async def close(self) -> None:
                return None

        class _LegacySignatureAdapter:
            """Implements the pre-upgrade ``bm25_search`` signature (no ``as_of_unix`` or ``exclude_source_roots``)."""

            embedding_mismatch = None

            async def bm25_search(
                self,
                query: str,
                top_k: int = 20,
                namespace_filter: NamespaceFilter | None = None,
                scope_filter: ScopeFilter | None = None,
                project_context_root: Path | None = None,
                metadata_filter: SearchMetadataFilter | None = None,
                source_filter: str | None = None,
                *,
                probe_namespace: bool = False,
                deadline: float | None = None,
            ) -> list[SearchResult]:
                if namespace_filter is not None and namespace_filter.pattern == "archive:session:*":
                    return []
                return [
                    SearchResult(chunk=expired_chunk, score=5.0, rank=1, source="bm25"),
                    SearchResult(chunk=excluded_chunk, score=4.0, rank=2, source="bm25"),
                    SearchResult(chunk=active_chunk, score=3.0, rank=3, source="bm25"),
                ][:top_k]

            async def dense_search(
                self,
                embedding: list[float],
                top_k: int = 20,
                namespace_filter: NamespaceFilter | None = None,
                scope_filter: ScopeFilter | None = None,
                project_context_root: Path | None = None,
                metadata_filter: SearchMetadataFilter | None = None,
                source_filter: str | None = None,
                *,
                exhaustive: bool = False,
                escalate: bool = True,
                path_visibility: bool = False,
                deadline: float | None = None,
                probe_identity: object | None = None,
            ) -> list[SearchResult]:
                return [SearchResult(chunk=dense_only_chunk, score=0.9, rank=1, source="dense")]

            async def count_chunks_by_ns_prefix_detail(
                self, prefixes: list[str], *, boundary: object = None
            ) -> tuple[int, dict[str, int]]:
                return 0, {}

            async def get_access_counts(self, chunk_ids: list[object]) -> dict[object, int]:
                return {}

            async def get_importance_scores(self, chunk_ids: list[object]) -> dict[object, float]:
                return {}

            async def close(self) -> None:
                return None

        decay_cfg = DecayConfig(enabled=True, half_life_days=30.0, exempt_code_chunks=False)
        eb_cfg = EntityBoostConfig(
            enabled=False,
            symbol_boost_enabled=False,
            symbol_max_boost=1.35,
        )
        pipe = SearchPipeline(
            _LegacySignatureAdapter(),  # type: ignore[arg-type]
            _FakeFixedEmbedder(),  # type: ignore[arg-type]
            SearchConfig(enable_bm25=True, enable_dense=True),
            decay_config=decay_cfg,
            entity_boost_config=eb_cfg,
            session_summary_config=SessionSummaryConfig(expansion_lookup_top_k=3),
        )
        try:
            results, stats = await pipe.search(
                "alpha",
                top_k=5,
                as_of_unix=1_000_000,
                exclude_source_roots=(excluded_dir,),
                record=False,
            )
            assert stats.bm25_error is None
            assert stats.dense_error is None
            returned_ids = [r.chunk.id for r in results]
            assert active_chunk.id in returned_ids
            assert dense_only_chunk.id in returned_ids
            assert expired_chunk.id not in returned_ids
            assert excluded_chunk.id not in returned_ids

            # A question with keyword search alone asks for ``any_word``, which
            # the earlier signature does not take either.
            bm25_only = SearchPipeline(
                _LegacySignatureAdapter(),  # type: ignore[arg-type]
                _FakeFixedEmbedder(),  # type: ignore[arg-type]
                SearchConfig(enable_bm25=True, enable_dense=False),
                session_summary_config=SessionSummaryConfig(expansion_lookup_top_k=3),
            )
            try:
                question_results, question_stats = await bm25_only.search(
                    "What is alpha?", top_k=5, as_of_unix=1_000_000, record=False
                )
            finally:
                await bm25_only.close()
            assert question_stats.bm25_error is None
            assert active_chunk.id in [r.chunk.id for r in question_results]

            # Cache key reflects exempt_code_chunks, symbol_boost_enabled, and symbol_max_boost
            k_base = pipe._cache_key("alpha", 5, None, None, None)
            decay_cfg.exempt_code_chunks = True
            k_exempt = pipe._cache_key("alpha", 5, None, None, None)
            assert k_exempt != k_base

            eb_cfg.symbol_boost_enabled = True
            k_sym_on = pipe._cache_key("alpha", 5, None, None, None)
            assert k_sym_on not in {k_base, k_exempt}

            eb_cfg.symbol_max_boost = 1.8
            k_sym_18 = pipe._cache_key("alpha", 5, None, None, None)
            assert k_sym_18 not in {k_base, k_exempt, k_sym_on}

            eb_cfg.enabled = True
            eb_cfg.min_confidence = 0.0
            k_eb_conf_0 = pipe._cache_key("alpha", 5, None, None, None)
            eb_cfg.min_confidence = 0.6
            k_eb_conf_6 = pipe._cache_key("alpha", 5, None, None, None)
            assert k_eb_conf_6 != k_eb_conf_0
            assert len({k_base, k_exempt, k_sym_on, k_sym_18, k_eb_conf_0, k_eb_conf_6}) == 6
        finally:
            await pipe.close()
