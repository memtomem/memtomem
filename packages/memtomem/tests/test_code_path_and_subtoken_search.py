"""Tests for cited-path BM25 retrieval, 1:1 interleaving, and camelCase FTS subtokens."""

from __future__ import annotations

import sqlite3
import sys
import time
import types
from pathlib import Path

import pytest

from memtomem.chunking.code_languages import ALL_CODE_EXTENSIONS
from memtomem.config import Mem2MemConfig, SearchConfig, SessionSummaryConfig, StorageConfig
from memtomem.models import Chunk, ChunkMetadata, ChunkType, NamespaceFilter
from memtomem.quality.state import current_fingerprints
from memtomem.search.pipeline import SearchPipeline
from memtomem.storage import fts_tokenizer, sqlite_schema
from memtomem.storage.fts_tokenizer import (
    _SUBTOKEN_SENTINEL,
    extract_camel_subtokens,
    tokenize_for_fts,
)
from memtomem.storage.read_only import open_store_read_only
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import (
    MAX_QUERY_CITED_PATHS,
    MAX_QUERY_CITED_PINS,
    QUERY_CITATION_EXTENSIONS,
    cited_path_matches_source,
    cited_source_stem_key,
    find_spaced_cited_matches,
    fts_source_text,
    matched_spaced_cited_path,
    parse_query_citations,
)
from memtomem.storage.sqlite_meta import MetaManager
from memtomem.storage.sqlite_search_ops import (
    _combine_cited_legs,
    _merge_cited_queues,
    _rescore_monotonic,
    _resolve_cited_sources,
)
from memtomem.tools import code_refs


def _make_chunk(
    source: str | Path,
    content: str,
    *,
    start_line: int = 1,
    end_line: int = 5,
    heading_hierarchy: tuple[str, ...] = (),
    retrieval_context: str = "",
    chunk_type: ChunkType = ChunkType.CODE_BLOCK,
    language: str = "en",
    scope: str = "user",
    project_root: Path | None = None,
) -> Chunk:
    return Chunk(
        content=content,
        metadata=ChunkMetadata(
            source_file=Path(source),
            start_line=start_line,
            end_line=end_line,
            heading_hierarchy=heading_hierarchy,
            retrieval_context=retrieval_context,
            chunk_type=chunk_type,
            language=language,
            scope=scope,
            project_root=project_root,
        ),
    )


class TestParseQueryCitationsAndSegmentMatching:
    def test_extracts_bare_line_symbol_posix_and_windows_citations(self) -> None:
        assert parse_query_citations("pipeline.py") == (("pipeline.py",), "", (), (), "")
        assert parse_query_citations("pipeline.py:1700") == (
            ("pipeline.py",),
            "",
            (("pipeline.py", 1700, 1700),),
            (),
            "pipeline.py",
        )
        assert parse_query_citations("search/pipeline.py#L10-L20") == (
            ("search/pipeline.py",),
            "",
            (("search/pipeline.py", 10, 20),),
            (),
            "search/pipeline.py",
        )
        assert parse_query_citations("a.py:10 b.py:20-25") == (
            ("a.py", "b.py"),
            "",
            (("a.py", 10, 10), ("b.py", 20, 25)),
            (),
            "a.py b.py",
        )
        assert parse_query_citations("code_refs.py::CodeVerifier.verify") == (
            ("code_refs.py",),
            "",
            (),
            (("code_refs.py", ("CodeVerifier", "verify")),),
            "code_refs.py CodeVerifier verify",
        )
        assert parse_query_citations("code_refs.py::CodeVerifier를 고쳐줘") == (
            ("code_refs.py",),
            "고쳐줘",
            (),
            (("code_refs.py", ("CodeVerifier",)),),
            "code_refs.py CodeVerifier 고쳐줘",
        )
        assert parse_query_citations("pipeline.py를 고쳐줘") == (
            ("pipeline.py",),
            "고쳐줘",
            (),
            (),
            "pipeline.py 고쳐줘",
        )
        assert parse_query_citations("pipeline.py를") == (
            ("pipeline.py",),
            "",
            (),
            (),
            "pipeline.py",
        )
        assert parse_query_citations("pipeline.py\u1105\u1173\u11af 고쳐줘") == (
            ("pipeline.py",),
            "고쳐줘",
            (),
            (),
            "pipeline.py 고쳐줘",
        )
        assert parse_query_citations("pipeline.py버그") == (
            ("pipeline.py",),
            "버그",
            (),
            (),
            "pipeline.py 버그",
        )
        assert parse_query_citations("a.py,b.py") == (
            ("a.py", "b.py"),
            "",
            (),
            (),
            "a.py b.py",
        )
        assert parse_query_citations(r"fix `src\search\pipeline.py`, please") == (
            ("src/search/pipeline.py",),
            "fix please",
            (),
            (),
            "fix src/search/pipeline.py please",
        )
        assert parse_query_citations("./src/web/routes/[id]/page.tsx:42") == (
            ("src/web/routes/[id]/page.tsx",),
            "",
            (("src/web/routes/[id]/page.tsx", 42, 42),),
            (),
            "src/web/routes/[id]/page.tsx",
        )
        assert parse_query_citations("app/[id].tsx src/pages/[slug].tsx") == (
            ("app/[id].tsx", "src/pages/[slug].tsx"),
            "",
            (),
            (),
            "",
        )
        assert parse_query_citations("check @src/search/pipeline.py:10:5") == (
            ("src/search/pipeline.py",),
            "check",
            (("src/search/pipeline.py", 10, 10),),
            (),
            "check src/search/pipeline.py",
        )
        assert parse_query_citations("open ~/work/search/pipeline.py") == (
            ("work/search/pipeline.py",),
            "open",
            (),
            (),
            "open work/search/pipeline.py",
        )
        assert parse_query_citations("inspect **pipeline.py** and file:src/app.py:8") == (
            ("pipeline.py", "src/app.py"),
            "inspect and",
            (("src/app.py", 8, 8),),
            (),
            "inspect pipeline.py and src/app.py",
        )
        many = " ".join(f"frame_{idx:02d}.py:{idx + 1}" for idx in range(25))
        parsed_many = parse_query_citations(f"traceback in {many}")
        assert len(parsed_many.paths) == MAX_QUERY_CITED_PATHS
        assert parsed_many.remaining_query == "traceback in"

    def test_adversarial_plus_runs_parse_in_linear_time(self) -> None:
        adversarial = ("+" * 200 + "/") * 160
        t0 = time.perf_counter()
        parsed = parse_query_citations(adversarial)
        elapsed_s = time.perf_counter() - t0
        assert parsed.paths == ()
        assert elapsed_s < 0.25, f"adversarial + input took {elapsed_s:.3f}s"

    @pytest.mark.parametrize(
        "query",
        [
            "plans sky ChunkerRegistry",
            "0.8.0 app.config",
            '"ChunkerRegistry.get"',
            '"bar.Chunker"',
            "https://example.com/docs/index.html",
            "../secret/config.py",
            r"..\secret\config.py",
            "user@sub.domain.rs",
        ],
    )
    def test_ignores_non_citations_urls_traversals_and_emails(self, query: str) -> None:
        parsed = parse_query_citations(query)
        assert parsed.paths == ()
        assert parsed.remaining_query == query
        assert parsed.line_ranges == ()

    def test_query_citation_extensions_stay_aligned_with_code_refs_and_chunkers(self) -> None:
        code_ext_set = {ext.lstrip(".") for ext in ALL_CODE_EXTENSIONS}
        assert QUERY_CITATION_EXTENSIONS == (code_refs._FILE_EXTENSIONS | code_ext_set)

    def test_cited_path_matches_source_respects_cross_platform_segment_boundaries(self) -> None:
        assert cited_path_matches_source("search/pipeline.py", "/repo/src/search/pipeline.py")
        assert cited_path_matches_source("search/pipeline.py", r"C:\repo\src\search\pipeline.py")
        assert cited_path_matches_source(
            "search/pipeline.py", r"\\server\share\src\search\pipeline.py"
        )
        assert not cited_path_matches_source("search/pipeline.py", "/repo/src/research/pipeline.py")
        assert cited_path_matches_source("pipeline.py", "/repo/src/search/pipeline.py")
        assert not cited_path_matches_source("pipeline.py", "/repo/src/my_pipeline.py")
        assert not cited_path_matches_source("readme.md", "/repo/README.md", casefold=False)
        assert cited_path_matches_source("readme.md", "/repo/README.md", casefold=True)
        assert cited_path_matches_source(
            "scope/pkg/index.ts", "/repo/node_modules/@scope/pkg/index.ts"
        )

    def test_matched_spaced_cited_path_preserves_segment_boundaries(self) -> None:
        assert (
            matched_spaced_cited_path(
                "Notes/plan.md", "/Users/me/My Notes/plan.md", "My Notes/plan.md"
            )
            == "My Notes/plan.md"
        )
        assert (
            matched_spaced_cited_path(
                "Notes/plan.md", "/Users/me/Other Notes/plan.md", "My Notes/plan.md"
            )
            is None
        )
        assert (
            matched_spaced_cited_path(
                "notes/plan.md",
                "/Users/me/내 드라이브/notes/plan.md",
                "내 드라이브/notes/plan.md를",
            )
            == "내 드라이브/notes/plan.md"
        )
        assert (
            matched_spaced_cited_path(
                "plan.md", "/Users/me/My Notes/my plan.md", "open My Notes/my plan.md"
            )
            == "My Notes/my plan.md"
        )
        assert (
            matched_spaced_cited_path(
                "plan.md", "/Users/me/Other Notes/my plan.md", "open My Notes/my plan.md"
            )
            is None
        )
        assert (
            matched_spaced_cited_path(
                "search/pipeline.py",
                "/Users/My Name/src/research/pipeline.py",
                "search/pipeline.py",
            )
            is None
        )
        assert (
            matched_spaced_cited_path(
                "notes/plan.md",
                "/Users/me/My Notes/plan.md",
                "my notes/plan.md",
                casefold=True,
            )
            == "My Notes/plan.md"
        )


class TestBm25PathFallbackIsolation:
    @pytest.mark.asyncio
    async def test_bm25_path_fallback_false_bypasses_cited_path_matching(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "no_fallback.db"),
            dimension=0,
            fts_tokenizer="unicode61",
            bm25_path_fallback=False,
        )
        await backend.initialize()
        try:
            await backend.upsert_chunks(
                [
                    _make_chunk(
                        tmp_path / "bookkeeping" / "search" / "pipeline.py",
                        "opaque payload without filename terms",
                    )
                ]
            )
            assert await backend.bm25_search("search/pipeline.py", top_k=5) == []
            assert await backend.bm25_search("fix search/pipeline.py", top_k=5) == []
            assert await backend.bm25_search("pipeline.py:2", top_k=5) == []
        finally:
            await backend.close()


class TestCitedPathPreLimitAndInterleaving:
    @pytest.mark.asyncio
    async def test_interleaves_many_citing_notes_and_large_code_file(self, tmp_path: Path) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "interleave.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            # 15 citing notes (> top_k=10)
            for idx in range(15):
                chunks.append(
                    _make_chunk(
                        tmp_path / "notes" / f"incident_{idx:02d}.md",
                        f"Incident note {idx} reviewing `search/pipeline.py` latency.",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    )
                )
            # 20 chunks in the target file (> top_k=10); chunks 9..12 contain filler words
            for idx in range(20):
                start = idx * 10 + 1
                filler = " # the bug in stage\n" if 9 <= idx <= 12 else "\n"
                chunks.append(
                    _make_chunk(
                        tmp_path / "src" / "search" / "pipeline.py",
                        f"def stage_{idx:02d}(items):{filler}    return items\n",
                        start_line=start,
                        end_line=start + 8,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            # Segment-boundary distractor sharing suffix substring "search/pipeline.py"
            chunks.append(
                _make_chunk(
                    tmp_path / "src" / "research" / "pipeline.py",
                    "def run_experiment():\n    return 42\n",
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                )
            )
            await backend.upsert_chunks(chunks)

            # 1:1 interleaving on subpath query
            hits = await backend.bm25_search("search/pipeline.py", top_k=10)
            assert len(hits) == 10
            sources = [h.chunk.metadata.source_file.as_posix() for h in hits]
            assert not any(s.endswith("research/pipeline.py") for s in sources)
            code_hits = [s for s in sources if s.endswith("src/search/pipeline.py")]
            note_hits = [s for s in sources if "/notes/" in s]
            assert len(code_hits) == 5
            assert len(note_hits) == 5
            scores = [h.score for h in hits]
            assert all(s > 0 for s in scores)
            assert scores == sorted(scores, reverse=True)

            # Windows backslash + out-of-file intent verb still puts target file at rank 1
            win_hits = await backend.bm25_search(r"fix src\search\pipeline.py", top_k=6)
            assert win_hits
            assert (
                win_hits[0].chunk.metadata.source_file.as_posix().endswith("src/search/pipeline.py")
            )

            # Line-coordinate citation prioritizes the chunk covering line 135 both bare and
            # when remaining filler words ("the bug in") match other chunks in the same file.
            for line_query in (
                "src/search/pipeline.py:135",
                "the bug in src/search/pipeline.py:135",
            ):
                line_hits = await backend.bm25_search(line_query, top_k=4)
                assert line_hits, line_query
                top_meta = line_hits[0].chunk.metadata
                assert top_meta.source_file.as_posix().endswith("src/search/pipeline.py")
                assert top_meta.start_line <= 135 <= top_meta.end_line, (line_query, top_meta)

            # Non-existent cited file ("Node.js tutorial") skips cited-file queries outright
            seen_sql: list[str] = []
            conns = [backend._get_db(), *backend._read_pool]
            for conn in conns:
                conn.set_trace_callback(seen_sql.append)
            try:
                await backend.bm25_search("Node.js tutorial", top_k=5)
            finally:
                for conn in conns:
                    conn.set_trace_callback(None)
            assert not any("c.source_file IN (" in stmt for stmt in seen_sql)
            assert not any("memtomem_cited_path_match" in stmt for stmt in seen_sql)

            # Read-only store connection works identically
            async with open_store_read_only(
                StorageConfig(sqlite_path=tmp_path / "interleave.db")
            ) as ro_store:
                ro_hits = await ro_store.bm25_search("search/pipeline.py", top_k=6)
                assert len(ro_hits) == 6
                assert any(
                    h.chunk.metadata.source_file.as_posix().endswith("src/search/pipeline.py")
                    for h in ro_hits
                )
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_multi_file_line_citations_keep_each_line_paired_with_its_own_file(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "multi_lines.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            for fname in ("a.py", "b.py"):
                for idx in range(6):
                    start = idx * 10 + 1
                    chunks.append(
                        _make_chunk(
                            tmp_path / fname,
                            f"def {fname[0]}_fn_{idx}():\n    return {idx}\n",
                            start_line=start,
                            end_line=start + 8,
                            chunk_type=ChunkType.PYTHON_FUNCTION,
                        )
                    )
            await backend.upsert_chunks(chunks)

            hits = await backend.bm25_search("a.py:15 b.py:45", top_k=4)
            assert len(hits) >= 2
            first_two = {
                h.chunk.metadata.source_file.name: (
                    h.chunk.metadata.start_line,
                    h.chunk.metadata.end_line,
                )
                for h in hits[:2]
            }
            assert set(first_two) == {"a.py", "b.py"}
            assert first_two["a.py"][0] <= 15 <= first_two["a.py"][1]
            assert first_two["b.py"][0] <= 45 <= first_two["b.py"][1]
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_multi_file_query_with_filler_words_preserves_all_cited_files_and_fills_slots(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "multi_filler.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            await backend.upsert_chunks(
                [
                    _make_chunk(
                        tmp_path / "a.py",
                        "def compute_alpha():\n    return 1\n",
                        start_line=1,
                        end_line=2,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    ),
                    _make_chunk(
                        tmp_path / "b.py",
                        "def check_budget():\n    # review the budget cap\n    return 2\n",
                        start_line=1,
                        end_line=3,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    ),
                    _make_chunk(
                        tmp_path / "b.py",
                        "def export_metrics():\n    return 3\n",
                        start_line=10,
                        end_line=12,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    ),
                ]
            )

            for q in (
                "a.py b.py",
                "compare the budget in a.py and b.py",
                "a.py and the b.py",
            ):
                hits = await backend.bm25_search(q, top_k=10)
                assert len(hits) == 3, q
                names = [h.chunk.metadata.source_file.name for h in hits]
                assert set(names[:2]) == {"a.py", "b.py"}, (q, names)
                assert sorted(names) == ["a.py", "b.py", "b.py"], q
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_caseless_fallback_and_code_docstring_citing_other_path(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "caseless_and_citing.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            await backend.upsert_chunks(
                [
                    _make_chunk(
                        tmp_path / "README.md",
                        "Top-level project overview and quickstart.",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "onboarding.md",
                        "Read readme.md before running migrations.",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "src" / "search" / "pipeline.py",
                        "def run_search():\n    return []\n",
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    ),
                    _make_chunk(
                        tmp_path / "src" / "audit" / "citing_module.py",
                        '"""Audit helper comparing results against search/pipeline.py."""\n',
                        chunk_type=ChunkType.CODE_BLOCK,
                    ),
                    _make_chunk(
                        tmp_path / "src" / "research" / "pipeline.py",
                        '"""Non-citing path distractor under research/."""\n',
                        chunk_type=ChunkType.CODE_BLOCK,
                    ),
                ]
            )

            # Caseless fallback: querying lowercase "readme.md" finds uppercase README.md + note
            readme_hits = await backend.bm25_search("readme.md", top_k=5)
            readme_names = [h.chunk.metadata.source_file.name for h in readme_hits]
            assert "README.md" in readme_names
            assert "onboarding.md" in readme_names

            # Another code file whose docstring explicitly cites search/pipeline.py is returned
            # via the content leg alongside src/search/pipeline.py, while non-citing
            # src/research/pipeline.py is still excluded on segment boundaries.
            pipe_hits = await backend.bm25_search("search/pipeline.py", top_k=5)
            pipe_rels = [h.chunk.metadata.source_file.as_posix() for h in pipe_hits]
            assert any(p.endswith("src/search/pipeline.py") for p in pipe_rels)
            assert any(p.endswith("src/audit/citing_module.py") for p in pipe_rels)
            assert not any(p.endswith("src/research/pipeline.py") for p in pipe_rels)
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_out_of_scope_files_do_not_shadow_caseless_fallback_or_batch_slots(
        self, tmp_path: Path
    ) -> None:
        proj_a = tmp_path / "proj_a"
        proj_b = tmp_path / "proj_b"
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "cross_project.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = [
                _make_chunk(
                    proj_a / "README.md",
                    "Project A overview document.",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    scope="project_local",
                    project_root=proj_a,
                ),
                _make_chunk(
                    proj_a / "notes" / "guide.md",
                    "Check readme.md for setup steps.",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    scope="project_local",
                    project_root=proj_a,
                ),
                # Project B has an exact-case lowercase readme.md that is invisible to Project A
                _make_chunk(
                    proj_b / "readme.md",
                    "Project B private readme.",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    scope="project_local",
                    project_root=proj_b,
                ),
                _make_chunk(
                    proj_a / "src" / "index.py",
                    "def entry_a():\n    return 'A'\n",
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    scope="project_local",
                    project_root=proj_a,
                ),
            ]
            # 12-chunk main.py in Project A + 450 invisible index.py files in Project B
            for idx in range(12):
                chunks.append(
                    _make_chunk(
                        proj_a / "src" / "main.py",
                        f"def main_step_{idx}():\n    return {idx}\n",
                        start_line=idx * 5 + 1,
                        end_line=idx * 5 + 4,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                        scope="project_local",
                        project_root=proj_a,
                    )
                )
            for idx in range(450):
                chunks.append(
                    _make_chunk(
                        proj_b / f"pkg_{idx:03d}" / "index.py",
                        f"def hidden_{idx}():\n    return {idx}\n",
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                        scope="project_local",
                        project_root=proj_b,
                    )
                )
            await backend.upsert_chunks(chunks)

            # Project B's exact-case readme.md must not suppress caseless README.md in Project A
            readme_hits = await backend.bm25_search(
                "readme.md", top_k=5, project_context_root=proj_a
            )
            readme_paths = [h.chunk.metadata.source_file for h in readme_hits]
            assert (proj_a / "README.md").resolve() in {p.resolve() for p in readme_paths}
            assert (proj_a / "notes" / "guide.md").resolve() in {p.resolve() for p in readme_paths}
            assert all(proj_b.resolve() not in p.resolve().parents for p in readme_paths)

            # Project B's 450 index.py files must not starve Project A's index.py on main.py index.py
            multi_hits = await backend.bm25_search(
                "main.py index.py", top_k=10, project_context_root=proj_a
            )
            multi_names = [h.chunk.metadata.source_file.name for h in multi_hits]
            assert "index.py" in multi_names
            assert "main.py" in multi_names
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_wide_line_range_on_first_file_does_not_starve_second_cited_file(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "wide_range.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            for idx in range(30):
                start = idx * 10 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "a.py",
                        f"def a_fn_{idx:02d}():\n    return {idx}\n",
                        start_line=start,
                        end_line=start + 8,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            for idx in range(5):
                start = idx * 10 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "b.py",
                        f"def b_fn_{idx:02d}():\n    return {idx}\n",
                        start_line=start,
                        end_line=start + 8,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            await backend.upsert_chunks(chunks)

            # Wide range a.py:1-300 alongside b.py:25
            both_lined = await backend.bm25_search("a.py:1-300 b.py:25", top_k=10)
            assert len(both_lined) == 10
            assert both_lined[0].chunk.metadata.source_file.name == "a.py"
            assert both_lined[1].chunk.metadata.source_file.name == "b.py"
            assert (
                both_lined[1].chunk.metadata.start_line
                <= 25
                <= both_lined[1].chunk.metadata.end_line
            )

            # Wide range a.py:1-300 alongside unlined b.py
            unlined_second = await backend.bm25_search("a.py:1-300 b.py", top_k=10)
            assert len(unlined_second) == 10
            names = [h.chunk.metadata.source_file.name for h in unlined_second]
            assert names.count("a.py") == 5
            assert names.count("b.py") == 5
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_stack_trace_bounds_fts_statements_and_mixed_scope_line_pins_keep_priority(
        self, tmp_path: Path
    ) -> None:
        proj = tmp_path / "proj"
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "stack_and_scope.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            # 6 user-scope pipeline.py files + 1 project_local pipeline.py file
            for idx in range(6):
                chunks.append(
                    _make_chunk(
                        tmp_path / f"user_dir_{idx}" / "pipeline.py",
                        f"def user_fn_{idx}():\n    return {idx}\n",
                        start_line=1,
                        end_line=4,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                        scope="user",
                    )
                )
            chunks.append(
                _make_chunk(
                    proj / "src" / "pipeline.py",
                    "def project_fn():\n    return 'local'\n",
                    start_line=1,
                    end_line=4,
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    scope="project_local",
                    project_root=proj,
                )
            )
            # 25 distinct stack-trace files + multi-file symbol FTS chunks of different lengths
            for idx in range(25):
                chunks.append(
                    _make_chunk(
                        proj / "frames" / f"frame_{idx:02d}.py",
                        f"def handle_frame_{idx:02d}(err):\n    raise RuntimeError(err)\n",
                        start_line=1,
                        end_line=4,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                        scope="project_local",
                        project_root=proj,
                    )
                )
            padding = " ".join(f"pad{k}" for k in range(80))
            chunks.append(
                _make_chunk(
                    proj / "a.py",
                    f"class Foo:\n    '''{padding}'''\n    pass\n",
                    chunk_type=ChunkType.PYTHON_CLASS,
                    scope="project_local",
                    project_root=proj,
                )
            )
            chunks.append(
                _make_chunk(
                    proj / "b.py",
                    "class Bar:\n    pass\n",
                    chunk_type=ChunkType.PYTHON_CLASS,
                    scope="project_local",
                    project_root=proj,
                )
            )
            await backend.upsert_chunks(chunks)

            # 1) Line-pinned lookup preserves project_local > user scope priority
            pin_hits = await backend.bm25_search(
                "pipeline.py:2", top_k=3, project_context_root=proj
            )
            assert len(pin_hits) == 3
            assert pin_hits[0].chunk.metadata.scope == "project_local"
            assert (
                pin_hits[0].chunk.metadata.source_file.resolve()
                == (proj / "src" / "pipeline.py").resolve()
            )

            # 2) 25-file stack trace runs remaining-term FTS over the union once (<= 5 MATCH total)
            for stack_q, expected_len in (
                (
                    "RuntimeError value missing in "
                    + " ".join(f"frame_{idx:02d}.py" for idx in range(25)),
                    20,
                ),
                (
                    "unseen_traceback_symbol absent_term "
                    + " ".join(f"frame_{idx:02d}.py" for idx in range(25)),
                    MAX_QUERY_CITED_PATHS,
                ),
            ):
                seen_sql: list[str] = []
                conns = [backend._get_db(), *backend._read_pool]
                for conn in conns:
                    conn.set_trace_callback(seen_sql.append)
                try:
                    stack_hits = await backend.bm25_search(
                        stack_q, top_k=20, project_context_root=proj
                    )
                finally:
                    for conn in conns:
                        conn.set_trace_callback(None)
                assert len(stack_hits) == expected_len
                fts_match_count = sum("chunks_fts MATCH" in stmt for stmt in seen_sql)
                assert fts_match_count <= 5, (stack_q, fts_match_count)

            # 3) Multi-queue pure-FTS round-robin merge emits strictly descending scores
            sym_hits = await backend.bm25_search(
                "a.py::Foo b.py::Bar", top_k=4, project_context_root=proj
            )
            assert len(sym_hits) == 2
            sym_scores = [h.score for h in sym_hits]
            assert sym_scores[0] > sym_scores[1] > 0
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_paired_symbols_korean_particles_line_citing_notes_and_dynamic_routes(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "round5_cases.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = [
                # a.py has one chunk containing BOTH Foo and Bar (AND match on Foo + Bar)
                _make_chunk(
                    tmp_path / "a.py",
                    "class Foo:\n    # links to Bar and alpha_term beta_term\n    pass\n",
                    start_line=1,
                    end_line=4,
                    chunk_type=ChunkType.PYTHON_CLASS,
                ),
            ]
            # b.py has 30 early chunks, then class Bar + beta_term at chunk #31 (line 400)
            for idx in range(30):
                start = idx * 10 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "b.py",
                        f"def helper_{idx:02d}():\n    return {idx}\n",
                        start_line=start,
                        end_line=start + 4,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            chunks.append(
                _make_chunk(
                    tmp_path / "b.py",
                    "class Bar:\n    '''late chunk with beta_term'''\n    pass\n",
                    start_line=400,
                    end_line=405,
                    chunk_type=ChunkType.PYTHON_CLASS,
                )
            )
            # code_refs.py has 30 early chunks, then class CodeVerifier at line 400
            for idx in range(30):
                start = idx * 10 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "code_refs.py",
                        f"def ref_step_{idx:02d}():\n    return {idx}\n",
                        start_line=start,
                        end_line=start + 4,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            chunks.append(
                _make_chunk(
                    tmp_path / "code_refs.py",
                    "class CodeVerifier:\n    pass\n",
                    start_line=400,
                    end_line=404,
                    chunk_type=ChunkType.PYTHON_CLASS,
                )
            )
            # pipeline.py + note citing bare pipeline.py without line coordinates
            chunks.append(
                _make_chunk(
                    tmp_path / "search" / "pipeline.py",
                    "def execute_pipeline():\n    return True\n",
                    start_line=1695,
                    end_line=1705,
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                )
            )
            chunks.append(
                _make_chunk(
                    tmp_path / "notes" / "triage.md",
                    "Incident triage note referencing search/pipeline.py and pipeline.py.",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                )
            )
            # Next.js dynamic route leaf filename
            chunks.append(
                _make_chunk(
                    tmp_path / "src" / "app" / "[id].tsx",
                    "export default function ItemPage() { return null; }\n",
                    chunk_type=ChunkType.JS_FUNCTION,
                )
            )
            await backend.upsert_chunks(chunks)

            # 1) a.py::Foo b.py::Bar finds b.py's line-400 class Bar chunk despite a.py having Foo+Bar
            sym_pair_hits = await backend.bm25_search("a.py::Foo b.py::Bar", top_k=10)
            b_bar_hits = [
                h
                for h in sym_pair_hits
                if h.chunk.metadata.source_file.name == "b.py"
                and h.chunk.metadata.start_line == 400
            ]
            assert b_bar_hits, [
                (h.chunk.metadata.source_file.name, h.chunk.metadata.start_line)
                for h in sym_pair_hits
            ]

            # 2) Unpaired remaining-query union AND -> unmatched-file OR fallback
            or_fallback_hits = await backend.bm25_search("alpha_term beta_term a.py b.py", top_k=10)
            assert any(
                h.chunk.metadata.source_file.name == "b.py" and h.chunk.metadata.start_line == 400
                for h in or_fallback_hits
            )

            # 3) Korean postposition attached to ::Symbol ("code_refs.py::CodeVerifier를 고쳐줘")
            ko_sym_hits = await backend.bm25_search("code_refs.py::CodeVerifier를 고쳐줘", top_k=10)
            assert ko_sym_hits
            assert ko_sym_hits[0].chunk.metadata.source_file.name == "code_refs.py"
            assert ko_sym_hits[0].chunk.metadata.start_line == 400

            # 4) :line and #L queries still surface notes citing the bare file path without coordinates
            for coord_q in ("pipeline.py:1700", "search/pipeline.py#L1698-L1702"):
                coord_hits = await backend.bm25_search(coord_q, top_k=6)
                coord_names = [h.chunk.metadata.source_file.name for h in coord_hits]
                assert "pipeline.py" in coord_names, (coord_q, coord_names)
                assert "triage.md" in coord_names, (coord_q, coord_names)

            # 5) Dynamic route leaf filename app/[id].tsx
            route_hits = await backend.bm25_search("app/[id].tsx", top_k=5)
            assert len(route_hits) == 1
            assert route_hits[0].chunk.metadata.source_file.name == "[id].tsx"
        finally:
            await backend.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tokenizer", ["unicode61", "kiwipiepy"])
    async def test_unindexed_coordinate_monotonic_scores_korean_particles_and_spaced_paths(
        self, tmp_path: Path, tokenizer: str
    ) -> None:
        if tokenizer == "kiwipiepy":
            pytest.importorskip("kiwipiepy")
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / f"round6_{tokenizer}.db"),
            dimension=0,
            fts_tokenizer=tokenizer,
        )
        await backend.initialize()
        try:
            filler = " ".join(f"context_word_{i}" for i in range(120))
            await backend.upsert_chunks(
                [
                    # Unindexed gone.py:10 cited in one long note, bare gone.py in two short notes
                    _make_chunk(
                        tmp_path / "notes" / "long.md",
                        f"Exact coordinate reference to gone.py:10 in detail. {filler}",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "s1.md",
                        "Short note mentioning gone.py",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "s2.md",
                        "Another short note for gone.py",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    # pipeline.py + note n.md citing bare pipeline.py + distractors with 고쳐줘
                    _make_chunk(
                        tmp_path / "src" / "pipeline.py",
                        "def run_pipeline():\n    return 42\n",
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "n.md",
                        "Architecture memo referencing pipeline.py directly.",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "distract1.md",
                        "다른 모듈 버그 고쳐줘 메모",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "distract2.md",
                        "설정 오류 고쳐줘 기록",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    # Comma-glued files + citing note
                    _make_chunk(
                        tmp_path / "src" / "a.py",
                        "def alpha():\n    return 1\n",
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    ),
                    _make_chunk(
                        tmp_path / "src" / "b.py",
                        "def beta():\n    return 2\n",
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "ab_note.md",
                        "Comparison between a.py and b.py behavior.",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    # Single-file multi-query FTS merge (::Symbol + remaining term)
                    _make_chunk(
                        tmp_path / "src" / "single_mix.py",
                        "class RareSym:\n    '''" + filler + "'''\n    pass\n",
                        start_line=1,
                        end_line=6,
                        chunk_type=ChunkType.PYTHON_CLASS,
                    ),
                    _make_chunk(
                        tmp_path / "src" / "single_mix.py",
                        "def target_kw():\n    return 'target_kw'\n",
                        start_line=20,
                        end_line=24,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    ),
                    # Spaced directory and filename paths
                    _make_chunk(
                        tmp_path / "My Notes" / "plan.md",
                        "First line\n",
                        start_line=1,
                        end_line=4,
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "My Notes" / "plan.md",
                        "Pinned spaced section\n",
                        start_line=10,
                        end_line=15,
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "Other Notes" / "plan.md",
                        "Wrong directory plan\n",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "내 드라이브" / "notes" / "plan.md",
                        "한국어 공백 폴더 계획서\n",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "My Notes" / "my plan.md",
                        "Spaced leaf filename plan\n",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "Other Notes" / "my plan.md",
                        "Wrong dir spaced leaf filename\n",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "my_daily.md",
                        "My daily checklist without any path mention",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                ]
            )

            # 1) Unindexed gone.py:10 ranks exact coordinate note #1 with strictly descending scores
            gone_hits = await backend.bm25_search("gone.py:10", top_k=5)
            assert [h.chunk.metadata.source_file.name for h in gone_hits[:3]] == [
                "long.md",
                "s1.md",
                "s2.md",
            ]
            gone_scores = [h.score for h in gone_hits]
            assert gone_scores == sorted(gone_scores, reverse=True)
            assert gone_scores[0] > gone_scores[1] > gone_scores[2] > 0

            # Single-file ::Symbol + remaining keyword merge also has monotonic descending scores
            mix_hits = await backend.bm25_search("single_mix.py::RareSym target_kw", top_k=2)
            assert len(mix_hits) == 2
            assert mix_hits[0].chunk.metadata.start_line == 1
            assert mix_hits[0].score > mix_hits[1].score > 0

            # 2) Korean postpositions directly attached to path still retrieve both file and citing note
            for ko_q in (
                "pipeline.py 고쳐줘",
                "pipeline.py를 고쳐줘",
                "pipeline.py를",
                "pipeline.py에서 고쳐줘",
            ):
                ko_hits = await backend.bm25_search(ko_q, top_k=4)
                ko_names = [h.chunk.metadata.source_file.name for h in ko_hits]
                assert "pipeline.py" in ko_names, (tokenizer, ko_q, ko_names)
                assert "n.md" in ko_names, (tokenizer, ko_q, ko_names)
                ko_scores = [h.score for h in ko_hits]
                assert ko_scores == sorted(ko_scores, reverse=True), (tokenizer, ko_q, ko_scores)

            # Comma-glued paths surface both files and citing note
            comma_hits = await backend.bm25_search("a.py,b.py", top_k=5)
            comma_names = {h.chunk.metadata.source_file.name for h in comma_hits}
            assert {"a.py", "b.py", "ab_note.md"} <= comma_names

            # 3) Spaced directory and filename paths match segment-accurately without "My*" noise
            spaced_hits = await backend.bm25_search("My Notes/plan.md", top_k=5)
            assert {str(h.chunk.metadata.source_file) for h in spaced_hits} == {
                str(tmp_path / "My Notes" / "plan.md")
            }

            spaced_pin = await backend.bm25_search("My Notes/plan.md:12", top_k=5)
            assert spaced_pin[0].chunk.metadata.source_file == tmp_path / "My Notes" / "plan.md"
            assert spaced_pin[0].chunk.metadata.start_line == 10

            ko_spaced = await backend.bm25_search("내 드라이브/notes/plan.md를", top_k=5)
            assert [h.chunk.metadata.source_file for h in ko_spaced] == [
                tmp_path / "내 드라이브" / "notes" / "plan.md"
            ]

            leaf_spaced = await backend.bm25_search("open My Notes/my plan.md", top_k=5)
            assert any(
                h.chunk.metadata.source_file == tmp_path / "My Notes" / "my plan.md"
                for h in leaf_spaced
            )
            assert all(
                h.chunk.metadata.source_file != tmp_path / "Other Notes" / "my plan.md"
                for h in leaf_spaced
            )
        finally:
            await backend.close()

    def test_extracted_cited_source_and_queue_helpers(self) -> None:
        sources = [
            "/r/src/plan.md",
            "/r/archive/Update plan.md",
            "/r/My Notes/plan.md",
            "/r/Other Notes/plan.md",
            "/r/vendor/node.js",
        ]
        # Verb + bare filename never hides exact */plan.md behind "Update plan.md"
        res_verb = _resolve_cited_sources(("plan.md",), sources, "update plan.md", "update")
        assert res_verb.sources_by_cited == {
            "plan.md": ["/r/src/plan.md", "/r/My Notes/plan.md", "/r/Other Notes/plan.md"]
        }
        assert not res_verb.clear_remaining_query
        assert res_verb.caseless_bare_cited == frozenset()

        # Exact-case "Update plan.md" keeps exact */plan.md first under its own key and
        # isolates resolved spaced filename "Update plan.md" under a separate effective key
        res_cap = _resolve_cited_sources(("plan.md",), sources, "Update plan.md", "Update")
        assert res_cap.sources_by_cited == {
            "plan.md": [
                "/r/src/plan.md",
                "/r/My Notes/plan.md",
                "/r/Other Notes/plan.md",
            ],
            "Update plan.md": ["/r/archive/Update plan.md"],
        }
        assert not res_cap.clear_remaining_query

        # Slash-bearing spaced directory resolves My Notes/plan.md as its own effective key
        res_dir = _resolve_cited_sources(("Notes/plan.md",), sources, "My Notes/plan.md", "My")
        assert res_dir.sources_by_cited == {"My Notes/plan.md": ["/r/My Notes/plan.md"]}
        assert res_dir.clear_remaining_query

        # Technology name "Node.js" matching only caseless "node.js" flags caseless_bare_cited
        res_tech = _resolve_cited_sources(
            ("Node.js",), sources, "Node.js memory leak", "memory leak"
        )
        assert res_tech.sources_by_cited == {"Node.js": ["/r/vendor/node.js"]}
        assert res_tech.caseless_bare_cited == frozenset({"Node.js"})

        # Round-robin queue merge + monotonic rescoring + content_first leg combination
        q_a = [("a1", -0.2), ("a2", -0.1)]
        q_b = [("b1", -4.5), ("b2", -4.0)]
        merged_q = _merge_cited_queues([(1, 1, q_b), (0, 0, q_a)], id_pos=0, limit=3)
        assert [r[0] for r in merged_q] == ["a1", "b1", "a2"]
        rescored = _rescore_monotonic(merged_q)
        scores = [abs(r[-1]) for r in rescored]
        assert scores[0] > scores[1] > scores[2] > 0

        content_first = _combine_cited_legs(
            [("node_chunk", 0.0)],
            [("leak_note_1", -3.2), ("leak_note_2", -2.1)],
            id_pos=0,
            limit=5,
            content_first=True,
        )
        assert [r[0] for r in content_first] == ["leak_note_1", "leak_note_2", "node_chunk"]
        cf_scores = [abs(r[-1]) for r in content_first]
        assert cf_scores[0] > cf_scores[1] > cf_scores[2] > 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tokenizer", ["unicode61", "kiwipiepy"])
    async def test_verb_plus_filename_preserves_exact_file_and_tech_names_rank_prose_first(
        self, tmp_path: Path, tokenizer: str
    ) -> None:
        if tokenizer == "kiwipiepy":
            pytest.importorskip("kiwipiepy")
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / f"round7_{tokenizer}.db"),
            dimension=0,
            fts_tokenizer=tokenizer,
        )
        await backend.initialize()
        try:
            await backend.upsert_chunks(
                [
                    _make_chunk(
                        tmp_path / "src" / "plan.md",
                        "Roadmap milestone details\n",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "archive" / "Update plan.md",
                        "Archived spaced filename note\n",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "status.md",
                        "Please update deployment checklist today\n",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "vendor" / "polyfills" / "node.js",
                        "module.exports = function shimBuffer() { return 0; };\n",
                        chunk_type=ChunkType.JS_FUNCTION,
                    ),
                    _make_chunk(
                        tmp_path / "notes" / "leak.md",
                        "Investigating Node.js memory leak in worker pool.\n",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                ]
            )

            for q in ("update plan.md", "please update plan.md"):
                hits = await backend.bm25_search(q, top_k=10)
                hit_paths = [h.chunk.metadata.source_file for h in hits]
                assert tmp_path / "src" / "plan.md" in hit_paths, (tokenizer, q, hit_paths)
                assert hits[0].chunk.metadata.source_file == tmp_path / "src" / "plan.md"
                # Content OR pass is not suppressed by the spaced filename
                assert tmp_path / "notes" / "status.md" in hit_paths, (tokenizer, q, hit_paths)

            cap_hits = await backend.bm25_search("Update plan.md", top_k=10)
            cap_paths = {h.chunk.metadata.source_file for h in cap_hits}
            assert tmp_path / "src" / "plan.md" in cap_paths
            assert tmp_path / "archive" / "Update plan.md" in cap_paths

            # "Node.js memory leak" ranks the prose note ahead of caseless path-only node.js
            tech_hits = await backend.bm25_search("Node.js memory leak", top_k=5)
            assert tech_hits[0].chunk.metadata.source_file == tmp_path / "notes" / "leak.md"
            tech_scores = [h.score for h in tech_hits]
            assert tech_scores == sorted(tech_scores, reverse=True)
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_skewed_multi_file_union_saturation_bounded_fragments_and_repeated_pins(
        self, tmp_path: Path
    ) -> None:
        # Parser bounds repeated single-file line ranges and symbols to MAX_QUERY_CITED_PINS
        many_lines_q = " ".join(f"a.py:{1000 + i}" for i in range(50))
        parsed_lines = parse_query_citations(many_lines_q)
        assert parsed_lines.paths == ("a.py",)
        assert len(parsed_lines.line_ranges) == MAX_QUERY_CITED_PINS
        assert parsed_lines.remaining_query == ""
        assert parsed_lines.content_query == "a.py"

        many_syms_q = " ".join(f"a.py::MissingSym{i}" for i in range(50))
        parsed_syms = parse_query_citations(many_syms_q)
        assert parsed_syms.paths == ("a.py",)
        assert len(parsed_syms.symbols) == MAX_QUERY_CITED_PINS
        assert parsed_syms.remaining_query == ""

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "codex_findings.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            # 1) Skewed multi-file union saturation: a.py has 1,100 higher-ranked "needle needle"
            #    chunks (> 1,024 union_fts_limit); b.py has 20 early unrelated chunks + 1 late
            #    "needle" chunk at line 500.
            for idx in range(1_100):
                start = idx * 4 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "a.py",
                        f"def a_fn_{idx}():\n    return 'needle needle {idx}'\n",
                        start_line=start,
                        end_line=start + 2,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            for idx in range(20):
                start = idx * 10 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "b.py",
                        f"def b_early_{idx}():\n    return {idx}\n",
                        start_line=start,
                        end_line=start + 4,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            chunks.append(
                _make_chunk(
                    tmp_path / "b.py",
                    "def b_target():\n    return 'needle'\n",
                    start_line=500,
                    end_line=504,
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                )
            )

            # 2) Bounded chunking fragments: 25 fragments of src/pipeline.py carrying
            #    "File: pipeline.py" in retrieval_context, plus a lower-ranked external note.
            for idx in range(25):
                start = idx * 10 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "src" / "pipeline.py",
                        f"def stage_{idx}():\n    return {idx}\n",
                        start_line=start,
                        end_line=start + 5,
                        retrieval_context=f"File: pipeline.py\nFragment {idx + 1}/25",
                        chunk_type=ChunkType.CODE_BLOCK,
                    )
                )
            long_pad = " ".join(f"postmortem_context_{i}" for i in range(150))
            chunks.append(
                _make_chunk(
                    tmp_path / "notes" / "incident.md",
                    f"Incident note citing pipeline.py after outage. {long_pad}",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                )
            )
            await backend.upsert_chunks(chunks)

            # Codex Major 1: b.py's line-500 needle chunk is not starved by a.py's 1,100 matches
            skew_hits = await backend.bm25_search("needle a.py b.py", top_k=5)
            assert any(
                h.chunk.metadata.source_file == tmp_path / "b.py"
                and h.chunk.metadata.start_line == 500
                for h in skew_hits
            ), [(h.chunk.metadata.source_file.name, h.chunk.metadata.start_line) for h in skew_hits]

            # Codex Major 2: bounded "File: pipeline.py" fragments do not crowd out incident.md
            bounded_hits = await backend.bm25_search("pipeline.py", top_k=6)
            bounded_sources = [h.chunk.metadata.source_file for h in bounded_hits]
            assert tmp_path / "src" / "pipeline.py" in bounded_sources
            assert tmp_path / "notes" / "incident.md" in bounded_sources

            # Codex Major 4: 50 repeated missing pins on one file execute bounded SQL statements
            for pin_q in (many_lines_q, many_syms_q):
                seen_sql: list[str] = []
                conns = [backend._get_db(), *backend._read_pool]
                for conn in conns:
                    conn.set_trace_callback(seen_sql.append)
                try:
                    pin_hits = await backend.bm25_search(pin_q, top_k=5)
                finally:
                    for conn in conns:
                        conn.set_trace_callback(None)
                assert pin_hits
                select_count = sum(stmt.lstrip().upper().startswith("SELECT") for stmt in seen_sql)
                fts_match_count = sum("chunks_fts MATCH" in stmt for stmt in seen_sql)
                assert select_count <= 9, (pin_q[:30], select_count, seen_sql)
                assert fts_match_count <= 5, (pin_q[:30], fts_match_count, seen_sql)

            # Out-of-order multi-line pin on one file preserves citation order
            ordered_pins = await backend.bm25_search("b.py:501 b.py:2", top_k=4)
            assert ordered_pins[0].chunk.metadata.start_line == 500
            assert ordered_pins[1].chunk.metadata.start_line == 1
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_caseless_bare_file_with_many_citing_notes_and_session_rescue_score_gate(
        self, tmp_path: Path
    ) -> None:
        # Unit check: _rescore_monotonic never inflates small FTS scores or trailing weak rows
        tiny_rows = [("s1", -1e-6), ("s2", -8e-7)]
        tiny_rescored = _rescore_monotonic(tiny_rows)
        assert [abs(r[-1]) for r in tiny_rescored] == pytest.approx([1e-6, 8e-7])

        mixed_rows = [("strong", -2.5), ("weak", -1e-6)]
        mixed_rescored = _rescore_monotonic(mixed_rows)
        assert abs(mixed_rescored[0][-1]) == pytest.approx(2.5)
        assert abs(mixed_rescored[1][-1]) == pytest.approx(1e-6)

        pure_pin_rows = [("pin1", 0.0), ("pin2", 0.0)]
        pin_rescored = _rescore_monotonic(pure_pin_rows)
        assert 0 < abs(pin_rescored[1][-1]) < abs(pin_rescored[0][-1]) < 0.3

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "round8.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            # 1) README.md + 8 notes citing "see readme.md first" + node.js + 8 leak notes
            chunks: list[Chunk] = [
                _make_chunk(
                    tmp_path / "README.md",
                    "# Project Overview\nSee readme.md for quickstart details.\n",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                ),
                _make_chunk(
                    tmp_path / "vendor" / "polyfills" / "node.js",
                    "module.exports = function shim() { return 0; };\n",
                    chunk_type=ChunkType.JS_FUNCTION,
                ),
            ]
            for idx in range(8):
                chunks.append(
                    _make_chunk(
                        tmp_path / "notes" / f"cite_readme_{idx}.md",
                        f"Onboarding note {idx}: see readme.md first before setup.",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    )
                )
                chunks.append(
                    _make_chunk(
                        tmp_path / "notes" / f"node_leak_{idx}.md",
                        f"Incident {idx}: debugging Node.js memory leak in worker pool.",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    )
                )
            await backend.upsert_chunks(chunks)

            # Bare caseless "readme.md" ranks README.md #1 across top_k=3, 5, 8 (matching "README.md")
            for k in (3, 5, 8):
                lower_hits = await backend.bm25_search("readme.md", top_k=k)
                assert len(lower_hits) == k
                assert lower_hits[0].chunk.metadata.source_file == tmp_path / "README.md", k
            upper_hits = await backend.bm25_search("README.md", top_k=5)
            assert upper_hits[0].chunk.metadata.source_file == tmp_path / "README.md"

            # "Node.js memory leak" with 8 leak notes at top_k=5 ranks prose #1..#4 and keeps node.js at #5
            tech_hits = await backend.bm25_search("Node.js memory leak", top_k=5)
            assert len(tech_hits) == 5
            assert all(
                h.chunk.metadata.source_file.name.startswith("node_leak_") for h in tech_hits[:4]
            )
            assert (
                tech_hits[4].chunk.metadata.source_file
                == tmp_path / "vendor" / "polyfills" / "node.js"
            )
        finally:
            await backend.close()

        # 2) Isolated 4-row store reproducing FTS5's 1e-6 clamped IDF on archive:session:* summaries
        rescue_backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "round8_rescue.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await rescue_backend.initialize()
        try:
            target_chunk = _make_chunk(
                tmp_path / "src" / "target_mod.py",
                "def rescued_target():\n    return 10\n",
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            s1 = Chunk(
                content="Session 1 summary mentioning gone.py:10 in detail with extra words",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "sessions" / "s1" / "summary.md",
                    namespace="archive:session:s1",
                ),
            )
            s2 = Chunk(
                content="Session 2 summary mentioning gone.py:10",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "sessions" / "s2" / "summary.md",
                    namespace="archive:session:s2",
                ),
            )
            s3 = Chunk(
                content="Session 3 summary mentioning gone.py",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "sessions" / "s3" / "summary.md",
                    namespace="archive:session:s3",
                ),
            )
            await rescue_backend.upsert_chunks([target_chunk, s1, s2, s3])
            for summary_chunk in (s1, s2, s3):
                await rescue_backend.add_chunk_link(
                    summary_chunk.id, target_chunk.id, "summarizes", "default"
                )

            archive_ns = NamespaceFilter(pattern="archive:session:*")
            bare_sum = await rescue_backend.bm25_search(
                "gone.py", top_k=5, namespace_filter=archive_ns
            )
            coord_sum = await rescue_backend.bm25_search(
                "gone.py:10", top_k=5, namespace_filter=archive_ns
            )
            assert len(bare_sum) == 3 and all(r.score < 0.3 for r in bare_sum)
            assert len(coord_sum) == 3 and all(r.score < 0.3 for r in coord_sum)
            assert coord_sum[0].score > coord_sum[1].score > coord_sum[2].score > 0

            class _NoopEmbedder:
                dimension = 0
                model_name = "none"

                async def embed_query(self, query: str) -> list[float]:
                    return []

            pipeline = SearchPipeline(
                storage=rescue_backend,
                embedder=_NoopEmbedder(),  # type: ignore[arg-type]
                config=SearchConfig(enable_bm25=True, enable_dense=False),
                session_summary_config=SessionSummaryConfig(),  # default threshold 0.3
            )
            assert await pipeline._session_summary_boost_sources("gone.py") == set()
            assert await pipeline._session_summary_boost_sources("gone.py:10") == set()
            assert await pipeline._session_summary_boost_sources("summary.md:1") == set()

            # Control check: with threshold=0.0, the same summarizes links DO resolve target_mod.py
            zero_gate_pipeline = SearchPipeline(
                storage=rescue_backend,
                embedder=_NoopEmbedder(),  # type: ignore[arg-type]
                config=SearchConfig(enable_bm25=True, enable_dense=False),
                session_summary_config=SessionSummaryConfig(expansion_score_threshold=0.0),
            )
            assert await zero_gate_pipeline._session_summary_boost_sources("gone.py:10") != set()
        finally:
            await rescue_backend.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tokenizer", ["unicode61", "kiwipiepy"])
    async def test_multi_range_same_file_pins_and_exact_symbol_over_short_prefix_siblings(
        self, tmp_path: Path, tokenizer: str
    ) -> None:
        if tokenizer == "kiwipiepy":
            pytest.importorskip("kiwipiepy")
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / f"round9_{tokenizer}.db"),
            dimension=0,
            fts_tokenizer=tokenizer,
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            # 1) 100-chunk a.py (lines 1..5, 11..15, ..., 991..995)
            for idx in range(100):
                start = idx * 10 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "a.py",
                        f"def chunk_fn_{idx:03d}():\n    return {idx}\n",
                        start_line=start,
                        end_line=start + 4,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )

            # 2) store.py with a 27-line def get and 10 short def get_<x> siblings + def put
            long_get_body = "\n".join(
                ["def get(self, key: str, default=None):"]
                + [f"    step_{i} = key.strip()" for i in range(24)]
                + ["    return step_0 if key else default", ""]
            )
            chunks.append(
                _make_chunk(
                    tmp_path / "store.py",
                    long_get_body,
                    start_line=1,
                    end_line=27,
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                )
            )
            siblings = (
                "alpha",
                "beta",
                "gamma",
                "delta",
                "epsilon",
                "zeta",
                "eta",
                "theta",
                "iota",
                "kappa",
            )
            for idx, suffix in enumerate(siblings):
                s_ln = 30 + idx * 5
                chunks.append(
                    _make_chunk(
                        tmp_path / "store.py",
                        f"def get_{suffix}(self):\n    return '{suffix}'\n",
                        start_line=s_ln,
                        end_line=s_ln + 2,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            chunks.append(
                _make_chunk(
                    tmp_path / "store.py",
                    "def put(self, key: str, val: str):\n    return (key, val)\n",
                    start_line=200,
                    end_line=203,
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                )
            )
            await backend.upsert_chunks(chunks)

            # Round 9 Major 1: wide range on same file never starves narrow pin in either order
            first_pin_hits = await backend.bm25_search("a.py:905 a.py:1-900", top_k=5)
            assert [h.chunk.metadata.start_line for h in first_pin_hits] == [901, 1, 11, 21, 31]

            second_pin_hits = await backend.bm25_search("a.py:1-900 a.py:905", top_k=5)
            assert [h.chunk.metadata.start_line for h in second_pin_hits] == [1, 901, 11, 21, 31]

            solo_pin_hits = await backend.bm25_search("a.py:905", top_k=5)
            assert solo_pin_hits[0].chunk.metadata.start_line == 901

            # Round 9 Major 2: store.py::get ranks 27-line def get #1 ahead of 10 short get_<x>
            for k in (5, 10):
                get_hits = await backend.bm25_search("store.py::get", top_k=k)
                assert len(get_hits) == k
                assert get_hits[0].chunk.metadata.start_line == 1, (tokenizer, k)
                assert "def get(" in get_hits[0].chunk.content
                scores = [h.score for h in get_hits]
                assert scores == sorted(scores, reverse=True)
                assert all(scores[i] > scores[i + 1] > 0 for i in range(len(scores) - 1))

            # Multiple ::Symbol pins on the same file merge round-robin without starving second sym
            multi_sym_hits = await backend.bm25_search("store.py::get store.py::put", top_k=4)
            assert [h.chunk.metadata.start_line for h in multi_sym_hits[:2]] == [1, 200]

            # Prefix fallback still works when no exact identifier matches
            prefix_sym_hits = await backend.bm25_search("store.py::get_alp", top_k=3)
            assert "def get_alpha(" in prefix_sym_hits[0].chunk.content
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_mixed_synthetic_raw_score_gate_line_sym_round_robin_partial_saturation_and_spaced_pairs(
        self, tmp_path: Path
    ) -> None:
        # Unit check: _rescore_monotonic preserves raw_score=0.0 on synthetic rows lifted by suffix_max
        rescored_mix = _rescore_monotonic([("pin", 0.0), ("note", -2.5)])
        assert abs(float(rescored_mix[0][-1])) == pytest.approx(2.5)
        assert getattr(rescored_mix[0][-1], "raw_score") == 0.0
        assert getattr(rescored_mix[1][-1], "raw_score") == pytest.approx(2.5)

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "round10_codex.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            # 1) Partial saturation: a.py has 1,023 triple-needle chunks; b.py has 20 early
            #    unrelated chunks + 1 double-needle chunk (enters first 1,024) + 2 single-needle
            #    chunks past 1,024, plus class Target at line 9500.
            for idx in range(1_023):
                start = idx * 8 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "a.py",
                        f"def a_fn_{idx}():\n    return 'needle needle needle {idx}'\n",
                        start_line=start,
                        end_line=start + 3,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            chunks.append(
                _make_chunk(
                    tmp_path / "a.py",
                    "class Target:\n    pass\n",
                    start_line=9500,
                    end_line=9503,
                    chunk_type=ChunkType.PYTHON_CLASS,
                )
            )
            for idx in range(20):
                start = idx * 10 + 1
                chunks.append(
                    _make_chunk(
                        tmp_path / "b.py",
                        f"def b_unrelated_{idx}():\n    return {idx}\n",
                        start_line=start,
                        end_line=start + 3,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )
            chunks.append(
                _make_chunk(
                    tmp_path / "b.py",
                    "def b_mid():\n    return 'needle needle'\n",
                    start_line=400,
                    end_line=403,
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                )
            )
            for s_ln in (500, 510):
                chunks.append(
                    _make_chunk(
                        tmp_path / "b.py",
                        f"def b_tail_{s_ln}():\n    return 'needle'\n",
                        start_line=s_ln,
                        end_line=s_ln + 3,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                    )
                )

            # 2) Two distinct spaced paths sharing suffix "Notes/plan.md" with distinct line pins
            for folder in ("My Notes", "Other Notes"):
                for s_ln in (10, 90):
                    chunks.append(
                        _make_chunk(
                            tmp_path / folder / "plan.md",
                            f"{folder} section at line {s_ln}\n",
                            start_line=s_ln,
                            end_line=s_ln + 4,
                            chunk_type=ChunkType.MARKDOWN_SECTION,
                        )
                    )

            # 3) Mixed synthetic pin (summary.md:2, raw_score=0.0) + strong FTS summary hit
            unrelated_target = _make_chunk(
                tmp_path / "src" / "unrelated_target.py",
                "def unrelated():\n    return False\n",
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            genuine_target = _make_chunk(
                tmp_path / "src" / "genuine_target.py",
                "def genuine():\n    return True\n",
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            s_pin = Chunk(
                content="Routine session summary with no matching keywords at all.",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "sessions" / "s_pin" / "summary.md",
                    start_line=1,
                    end_line=5,
                    namespace="archive:session:s_pin",
                ),
            )
            s_hit = Chunk(
                content="Postmortem referencing summary.md:2 and rare_outage_token.",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "sessions" / "s_hit" / "postmortem.md",
                    start_line=1,
                    end_line=5,
                    namespace="archive:session:s_hit",
                ),
            )
            chunks.extend([unrelated_target, genuine_target, s_pin, s_hit])
            await backend.upsert_chunks(chunks)
            await backend.add_chunk_link(s_pin.id, unrelated_target.id, "summarizes", "default")
            await backend.add_chunk_link(s_hit.id, genuine_target.id, "summarizes", "default")

            # Codex Major 2: wide line range + ::Symbol on same file merge round-robin
            line_then_sym = await backend.bm25_search("a.py:1-900 a.py::Target", top_k=5)
            assert [h.chunk.metadata.start_line for h in line_then_sym[:2]] == [1, 9500]

            sym_then_line = await backend.bm25_search("a.py::Target a.py:1-900", top_k=5)
            assert [h.chunk.metadata.start_line for h in sym_then_line[:2]] == [9500, 1]

            # Codex Major 3: partial saturation (1,023 a.py + 1 b.py in first 1,024) still retrieves
            # all 3 needle chunks of b.py rather than falling back to unrelated early chunks
            partial_hits = await backend.bm25_search("needle a.py b.py", top_k=6)
            b_lines = {
                h.chunk.metadata.start_line
                for h in partial_hits
                if h.chunk.metadata.source_file == tmp_path / "b.py"
            }
            assert b_lines == {400, 500, 510}, b_lines

            # Codex Major 4: distinct spaced paths sharing suffix "Notes/plan.md" keep own pins
            spaced_pair = await backend.bm25_search(
                "My Notes/plan.md:10 Other Notes/plan.md:90", top_k=2
            )
            assert [
                (h.chunk.metadata.source_file, h.chunk.metadata.start_line) for h in spaced_pair
            ] == [
                (tmp_path / "My Notes" / "plan.md", 10),
                (tmp_path / "Other Notes" / "plan.md", 90),
            ]

            # Codex Major 1: synthetic summary.md:2 pin lifted to high ordering score keeps raw_score=0.0
            # and does NOT promote unrelated_target.py through _session_summary_boost_sources
            archive_ns = NamespaceFilter(pattern="archive:session:*")
            sum_hits = await backend.bm25_search(
                "summary.md:2 rare_outage_token", top_k=5, namespace_filter=archive_ns
            )
            assert len(sum_hits) == 2
            pin_res = next(h for h in sum_hits if h.chunk.id == s_pin.id)
            hit_res = next(h for h in sum_hits if h.chunk.id == s_hit.id)
            assert pin_res.score > 0.3
            assert pin_res.raw_score == 0.0
            assert (hit_res.raw_score if hit_res.raw_score is not None else hit_res.score) >= 0.3

            class _NoopEmbedder:
                dimension = 0
                model_name = "none"

                async def embed_query(self, query: str) -> list[float]:
                    return []

            pipeline = SearchPipeline(
                storage=backend,
                embedder=_NoopEmbedder(),  # type: ignore[arg-type]
                config=SearchConfig(enable_bm25=True, enable_dense=False),
                session_summary_config=SessionSummaryConfig(),  # default threshold 0.3
            )
            rescued_sources = await pipeline._session_summary_boost_sources(
                "summary.md:2 rare_outage_token"
            )
            assert rescued_sources == {str(genuine_target.metadata.source_file)}
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_windows_stored_source_file_matches_posix_and_windows_queries(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "win_paths.db"
        backend = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunk = _make_chunk(
                tmp_path / "placeholder.py",
                "class CodeVerifier:\n    pass\n",
                chunk_type=ChunkType.PYTHON_CLASS,
            )
            await backend.upsert_chunks([chunk])
            win_stored = r"C:\Users\dev\repo\src\tools\code_refs.py"
            db = backend._get_db()
            db.execute(
                "UPDATE chunks SET source_file = ?, source_stem_cf = ?",
                (win_stored, cited_source_stem_key(win_stored)),
            )
            db.execute(
                "UPDATE chunks_fts SET source_file = ?",
                (fts_source_text(win_stored),),
            )
            db.commit()

            for q in (
                "tools/code_refs.py",
                r"src\tools\code_refs.py",
                "code_refs.py::CodeVerifier",
            ):
                results = await backend.bm25_search(q, top_k=5)
                assert len(results) == 1, q
                assert "CodeVerifier" in results[0].chunk.content
        finally:
            await backend.close()


class TestCamelSubtokenExtractionAndNegativePhrases:
    def test_extract_camel_subtokens_cases(self) -> None:
        assert extract_camel_subtokens("ChunkerRegistry") == ["chunker", "registry"]
        assert extract_camel_subtokens("HTMLVerifier") == ["html", "verifier"]
        assert extract_camel_subtokens("HTMLHeaderParser") == [
            "html",
            "header",
            "parser",
            "headerparser",
        ]
        assert extract_camel_subtokens("parseJSONConfig") == [
            "parse",
            "json",
            "config",
            "jsonconfig",
        ]
        assert extract_camel_subtokens("HTTP2Client") == ["http2", "client"]
        assert extract_camel_subtokens("getUserById") == [
            "get",
            "user",
            "by",
            "id",
            "userbyid",
            "byid",
        ]
        assert extract_camel_subtokens("useCSSInJS") == [
            "use",
            "css",
            "in",
            "js",
            "cssinjs",
            "injs",
        ]
        for ident, expected_sub in (
            ("getHttpClientByName", "client"),
            ("parseHtmlToPlainText", "plaintext"),
            ("createHttpRequestHandlerFactory", "handler"),
            ("loadXmlFromFilePath", "filepath"),
            ("xAxisYAxis", "axis"),
            ("getXAndY", "xandy"),
            ("convertPointXToY", "point"),
        ):
            assert expected_sub in extract_camel_subtokens(ident), ident
        long_cls = extract_camel_subtokens("TestCamelSubtokenExtractionAndNegativePhrases")
        for expected_part in ("test", "camel", "subtoken", "extraction", "negative", "phrases"):
            assert expected_part in long_cls
        assert "recall" not in long_cls
        assert "backend" in extract_camel_subtokens("TestALiveBackendAcrossARebuild")
        assert extract_camel_subtokens("parseURLs URLsConfig I18nProvider K8sCluster") == [
            "parse",
            "urls",
            "config",
            "i18n",
            "provider",
            "k8s",
            "cluster",
        ]
        assert extract_camel_subtokens("resolve_retry_budget CONSTANT_ONLY Plain") == []
        # Plural acronyms and numeronyms in ordinary prose emit zero false subtokens
        assert (
            extract_camel_subtokens("we track the LLMs and PRs and URLs and APIs and IDs and K8s")
            == []
        )
        # Base64, JWTs, long encoded blobs (>64 chars), and hex literals emit zero subtokens
        assert extract_camel_subtokens("aGVsbG8gd29ybGQhIHRoaXMgaXMgYmFzZTY0") == []
        assert extract_camel_subtokens("aGVsbG8gd29ybGQh" * 6) == []
        assert extract_camel_subtokens("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9") == []
        assert extract_camel_subtokens("0x1a2B3c4D5e6F dQw4w9WgXcQ") == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tokenizer", ["unicode61", "kiwipiepy"])
    async def test_subtoken_queries_match_without_false_phrase_hits(
        self, tmp_path: Path, tokenizer: str
    ) -> None:
        if tokenizer == "kiwipiepy":
            pytest.importorskip("kiwipiepy")
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / f"sub_{tokenizer}.db"),
            dimension=0,
            fts_tokenizer=tokenizer,
        )
        await backend.initialize()
        try:
            await backend.upsert_chunks(
                [
                    _make_chunk(
                        tmp_path / "registry.py",
                        "bar_tag = 1\npolicy_mode = 2\nclient_id = 3\n"
                        "class ChunkerRegistry:\n    pass\n"
                        "class RetryBudgetPolicy:\n    pass\n"
                        "class HTMLHeaderVerifier:\n    pass\n"
                        "def getUserById(uid):\n    return uid\n"
                        "def useCSSInJS():\n    return True\n"
                        "def getHttpClientByName(name):\n    return name\n"
                        "def xAxisYAxis():\n    return (0, 0)\n",
                    )
                ]
            )
            for positive in (
                "Registry",
                "Verifier",
                "HeaderVerifier",
                "BudgetPolicy",
                "User",
                "CSS",
                "Client",
                "Axis",
            ):
                hits = await backend.bm25_search(positive, top_k=5)
                assert len(hits) == 1, (tokenizer, positive)

            # Empty, whitespace-only, and PUA-sentinel-only queries return [] without FTS5 errors
            for blank_q in ("", "   ", "\ue000", "\ue000 \ue001"):
                assert await backend.bm25_search(blank_q, top_k=5) == [], (tokenizer, blank_q)

            if tokenizer == "unicode61":
                # Single-token punctuation phrases go through tokenize_for_fts as FTS5 phrases
                for negative_phrase in (
                    '"bar.Chunker"',
                    '"client.retry"',
                    '"policy/chunker"',
                    '"Verifier.HTML"',
                    '"chunker.registry"',
                ):
                    assert await backend.bm25_search(negative_phrase, top_k=5) == [], (
                        negative_phrase
                    )

            # Direct FTS5 multi-word phrase queries verify PUA separators prevent adjacency
            db = backend._get_db()
            for fts_phrase in (
                '{content} : ("bar chunker")',
                '{content} : ("verifier html")',
                '{content} : ("chunker registry")',
                '{content} : ("retry budget")',
            ):
                rows = db.execute(
                    "SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH ?",
                    (fts_phrase,),
                ).fetchall()
                assert rows == [], (tokenizer, fts_phrase)

            # Literal PUA sentinel chars in user input are sanitized and never match separators
            assert tokenize_for_fts("\ue000 \ue001", for_query=True, tokenizer=tokenizer) == ""

            # Plural acronyms in prose must not false-match 2-letter suffixes (ls, ms, rs, is)
            await backend.upsert_chunks(
                [
                    _make_chunk(
                        tmp_path / "acronyms.md",
                        "we track the LLMs and PRs and URLs and APIs",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    )
                ]
            )
            for false_sub in ("ls", "ms", "rs", "is"):
                assert await backend.bm25_search(false_sub, top_k=5) == [], (tokenizer, false_sub)
        finally:
            await backend.close()


class TestTokenizerIndependentResumableSubtokenMigration:
    @pytest.mark.asyncio
    async def test_kiwi_korean_db_migrates_cleanly_when_kiwi_is_unavailable_and_matches_rebuild(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Tok:
            def __init__(self, form: str) -> None:
                self.form = form

        class _StubKiwi:
            def tokenize(self, text: str) -> list[_Tok]:
                # Deterministic morphological stand-in splitting Korean suffix "-에서"
                out: list[_Tok] = []
                for word in text.split():
                    if word.endswith("에서") and len(word) > 2:
                        out.append(_Tok(word[:-2]))
                        out.append(_Tok("에서"))
                    else:
                        out.append(_Tok(word))
                return out

        kiwi_mod = types.ModuleType("kiwipiepy")
        kiwi_mod.Kiwi = _StubKiwi  # type: ignore[attr-defined]
        db_path = tmp_path / "korean_code.db"

        # Step 1: Index Korean + CamelCase under stub kiwipiepy, then simulate pre-2B FTS rows
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "kiwipiepy", kiwi_mod)
            patch.setattr(fts_tokenizer, "_kiwi_instance", None)
            patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

            backend = SqliteBackend(
                StorageConfig(sqlite_path=db_path),
                dimension=0,
                fts_tokenizer="kiwipiepy",
            )
            await backend.initialize()
            await backend.upsert_chunks(
                [
                    _make_chunk(
                        tmp_path / "note_ko.md",
                        "검색엔진에서 ChunkerRegistry와 HTMLHeaderParser를 점검한다",
                        heading_hierarchy=("아키텍처", "서브토큰"),
                        chunk_type=ChunkType.CODE_BLOCK,
                    ),
                    _make_chunk(
                        tmp_path / "prose_only.md",
                        "회의록에서 일정만 정리한다",
                        chunk_type=ChunkType.CODE_BLOCK,
                    ),
                ]
            )
            await backend.close()

        # Strip subtoken tails and delete marker to reproduce a pre-Phase-2B database
        with sqlite3.connect(db_path) as raw_db:
            fts_rows = raw_db.execute("SELECT rowid, content FROM chunks_fts").fetchall()
            for rowid, fts_text in fts_rows:
                pre_2b_head = fts_text.split(_SUBTOKEN_SENTINEL, 1)[0]
                raw_db.execute(
                    "UPDATE chunks_fts SET content = ? WHERE rowid = ?",
                    (pre_2b_head, rowid),
                )
            raw_db.execute(
                "DELETE FROM _memtomem_meta WHERE key = ?",
                (sqlite_schema._FTS_SUBTOKENS_KEY,),
            )
            raw_db.commit()

        # Step 2: Open first in a process where kiwipiepy is NOT installed AND tokenizer="unicode61"
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "kiwipiepy", None)
            patch.setattr(fts_tokenizer, "_kiwi_instance", None)
            patch.setattr(fts_tokenizer, "_kiwi_unavailable", True)

            migrated_backend = SqliteBackend(
                StorageConfig(sqlite_path=db_path),
                dimension=0,
                fts_tokenizer="unicode61",
            )
            await migrated_backend.initialize()
            try:
                db = migrated_backend._get_db()
                marker = db.execute(
                    "SELECT value FROM _memtomem_meta WHERE key = ?",
                    (sqlite_schema._FTS_SUBTOKENS_KEY,),
                ).fetchone()[0]
                assert marker == "done"

                # Korean morpheme split ("검색엔진" separated from "에서") in head is 100% intact!
                migrated_rows = db.execute(
                    "SELECT rowid, content, source_file FROM chunks_fts ORDER BY rowid"
                ).fetchall()
                assert "검색엔진 에서" in migrated_rows[0][1]
                # Subtokens are now searchable even before kiwipiepy returns
                assert len(await migrated_backend.bm25_search("Registry", top_k=5)) == 1
                assert len(await migrated_backend.bm25_search("HeaderParser", top_k=5)) == 1
            finally:
                await migrated_backend.close()

        # Step 3: Reopen under stub kiwipiepy and verify byte-for-byte identity with rebuild_fts()
        with monkeypatch.context() as patch:
            patch.setitem(sys.modules, "kiwipiepy", kiwi_mod)
            patch.setattr(fts_tokenizer, "_kiwi_instance", None)
            patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

            kiwi_backend = SqliteBackend(
                StorageConfig(sqlite_path=db_path),
                dimension=0,
                fts_tokenizer="kiwipiepy",
            )
            await kiwi_backend.initialize()
            try:
                cfg = Mem2MemConfig()
                cfg.storage.sqlite_path = db_path
                cfg.search.tokenizer = "kiwipiepy"
                fp_before, _ = current_fingerprints(kiwi_backend, cfg)
                before_rows = (
                    kiwi_backend._get_db()
                    .execute("SELECT rowid, content, source_file FROM chunks_fts ORDER BY rowid")
                    .fetchall()
                )

                assert await kiwi_backend.rebuild_fts() == 2

                after_rows = (
                    kiwi_backend._get_db()
                    .execute("SELECT rowid, content, source_file FROM chunks_fts ORDER BY rowid")
                    .fetchall()
                )
                fp_after, _ = current_fingerprints(kiwi_backend, cfg)
                assert before_rows == after_rows
                assert fp_before["index"] == fp_after["index"]
            finally:
                await kiwi_backend.close()

    @pytest.mark.asyncio
    async def test_resumes_from_saved_cursor_and_supports_caller_transaction(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "cursor_resume.db"
        backend = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        await backend.upsert_chunks(
            [
                _make_chunk(tmp_path / f"f{i}.py", f"class AlphaBeta{i}:\n    pass\n")
                for i in range(5)
            ]
        )
        await backend.close()

        with sqlite3.connect(db_path) as raw_db:
            rows = raw_db.execute("SELECT rowid, content FROM chunks_fts ORDER BY rowid").fetchall()
            second_rowid = rows[1][0]
            # Leave row 0 carrying a sentinel marker "KEEP_HEAD_0" and set cursor to row 1's rowid
            raw_db.execute(
                "UPDATE chunks_fts SET content = 'KEEP_HEAD_0' WHERE rowid = ?",
                (rows[0][0],),
            )
            for rowid, fts_text in rows[2:]:
                raw_db.execute(
                    "UPDATE chunks_fts SET content = ? WHERE rowid = ?",
                    (fts_text.split(_SUBTOKEN_SENTINEL, 1)[0], rowid),
                )
            raw_db.execute(
                "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
                (sqlite_schema._FTS_SUBTOKENS_KEY, f"cursor:{second_rowid}"),
            )
            raw_db.commit()

        monkeypatch.setattr(sqlite_schema, "_FTS_SUBTOKEN_BATCH", 2)
        reopened = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await reopened.initialize()
        try:
            db = reopened._get_db()
            after = db.execute("SELECT rowid, content FROM chunks_fts ORDER BY rowid").fetchall()
            # Row 0 (<= saved cursor) was skipped; rows 2..4 (> saved cursor) got subtoken tails
            assert after[0][1] == "KEEP_HEAD_0"
            for _, content in after[2:]:
                assert _SUBTOKEN_SENTINEL in content
            marker = db.execute(
                "SELECT value FROM _memtomem_meta WHERE key = ?",
                (sqlite_schema._FTS_SUBTOKENS_KEY,),
            ).fetchone()[0]
            assert marker == "done"

            # Verify inline branch when called inside an already-open caller transaction
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM _memtomem_meta WHERE key = ?",
                (sqlite_schema._FTS_SUBTOKENS_KEY,),
            )
            meta = MetaManager(lambda: db)
            rewritten = sqlite_schema._rewrite_fts_subtokens(db, meta)
            db.execute("COMMIT")
            assert rewritten == 1  # row 0 was brought up to desired subtoken form
            after_inline = db.execute(
                "SELECT content FROM chunks_fts WHERE rowid = ?",
                (after[0][0],),
            ).fetchone()[0]
            assert _SUBTOKEN_SENTINEL in after_inline
        finally:
            await reopened.close()

    def test_wal_migration_commits_bounded_cursor_batches(self, tmp_path: Path) -> None:
        db_path = tmp_path / "batched_migration.db"
        db = sqlite3.connect(db_path, timeout=10)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            meta = MetaManager(lambda: db)
            sqlite_schema.create_tables(db, meta, 0, "none", "none")

            # Seed 2,500 pre-Phase-2B rows directly (1/3 camelCase code, 2/3 Korean prose)
            total = 2_500
            chunk_rows = []
            fts_rows = []
            for i in range(1, total + 1):
                if i % 3 == 0:
                    body = f"class ChunkerRegistry{i}(HTMLHeaderParser):\n    pass\n"
                else:
                    body = f"한국어 아키텍처 노트 본문 {i} 검색 품질 및 인덱싱 점검 기록입니다."
                chunk_rows.append(
                    (
                        f"id-{i}",
                        body,
                        f"hash-{i}",
                        f"/repo/file_{i}.py",
                        "[]",
                        "code_block",
                        1,
                        2,
                        "python",
                        "[]",
                        "default",
                        "2026-01-01T00:00:00+00:00",
                        "2026-01-01T00:00:00+00:00",
                    )
                )
                fts_rows.append((i, body, f"file_{i}"))

            db.execute("BEGIN IMMEDIATE")
            db.executemany(
                """INSERT INTO chunks
                   (id, content, content_hash, source_file, heading_hierarchy,
                    chunk_type, start_line, end_line, language, tags,
                    namespace, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                chunk_rows,
            )
            db.executemany(
                "INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?,?,?)",
                fts_rows,
            )
            db.execute(
                "DELETE FROM _memtomem_meta WHERE key = ?",
                (sqlite_schema._FTS_SUBTOKENS_KEY,),
            )
            db.execute("COMMIT")

            begin_count = 0
            commit_count = 0
            in_batch = False
            updates_per_batch: list[int] = []
            current_updates = 0
            markers_written: list[str] = []

            def _trace(stmt: str) -> None:
                nonlocal begin_count, commit_count, in_batch, current_updates
                stripped = stmt.strip()
                upper = stripped.upper()
                if upper == "BEGIN IMMEDIATE":
                    begin_count += 1
                    in_batch = True
                    current_updates = 0
                elif upper == "COMMIT" and in_batch:
                    commit_count += 1
                    updates_per_batch.append(current_updates)
                    in_batch = False
                elif in_batch and upper.startswith("UPDATE CHUNKS_FTS SET CONTENT"):
                    current_updates += 1
                elif in_batch and "_MEMTOMEM_META" in upper and "VALUES" in upper:
                    markers_written.append(stripped)

            db.set_trace_callback(_trace)
            rewritten = sqlite_schema._rewrite_fts_subtokens(db, meta)
            db.set_trace_callback(None)

            # 2,500 rows / 1,000 batch size -> exactly 3 short-lock batches:
            # batch 1 (rows 1..1000, 333 code rows, cursor:1000),
            # batch 2 (rows 1001..2000, 333 code rows, cursor:2000),
            # batch 3 (rows 2001..2500, 167 code rows, done).
            assert rewritten == total // 3
            assert (begin_count, commit_count) == (3, 3)
            assert updates_per_batch == [333, 333, 167]
            assert len(markers_written) == 3
            assert "'cursor:1000'" in markers_written[0]
            assert "'cursor:2000'" in markers_written[1]
            assert "'done'" in markers_written[2]
        finally:
            db.close()

    @pytest.mark.asyncio
    async def test_migration_preserves_legacy_documents_containing_literal_sentinel(
        self, tmp_path: Path
    ) -> None:
        db_path = tmp_path / "literal_sentinel.db"
        backend = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        raw_plain = f"before_plain{_SUBTOKEN_SENTINEL}after_plain"
        raw_camel = f"ChunkerRegistry before_camel{_SUBTOKEN_SENTINEL}after_camel"
        raw_exact_collision = f"ChunkerRegistry{_SUBTOKEN_SENTINEL}chunker \ue000 registry"
        await backend.upsert_chunks(
            [
                _make_chunk(
                    tmp_path / "plain.md",
                    raw_plain,
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                ),
                _make_chunk(
                    tmp_path / "camel.py",
                    raw_camel,
                    chunk_type=ChunkType.CODE_BLOCK,
                ),
                _make_chunk(
                    tmp_path / "collision.py",
                    raw_exact_collision,
                    chunk_type=ChunkType.CODE_BLOCK,
                ),
            ]
        )
        await backend.close()

        # Simulate pre-migration database where chunks_fts stored raw unsanitized text verbatim
        with sqlite3.connect(db_path) as raw_db:
            for src_name, raw_text in (
                ("plain", raw_plain),
                ("camel", raw_camel),
                ("collision", raw_exact_collision),
            ):
                raw_db.execute(
                    "UPDATE chunks_fts SET content = ? WHERE source_file = ?",
                    (raw_text, src_name),
                )
            raw_db.execute(
                "DELETE FROM _memtomem_meta WHERE key = ?",
                (sqlite_schema._FTS_SUBTOKENS_KEY,),
            )
            raw_db.commit()

        migrated = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await migrated.initialize()
        try:
            # Post-sentinel words remain searchable after migration
            assert len(await migrated.bm25_search("after_plain", top_k=5)) == 1
            assert len(await migrated.bm25_search("after_camel", top_k=5)) == 1
            assert len(await migrated.bm25_search("Registry", top_k=5)) == 2

            migrated_rows = (
                migrated._get_db()
                .execute("SELECT rowid, content, source_file FROM chunks_fts ORDER BY rowid")
                .fetchall()
            )

            # Re-running migration after clearing marker is idempotent
            db = migrated._get_db()
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "DELETE FROM _memtomem_meta WHERE key = ?",
                (sqlite_schema._FTS_SUBTOKENS_KEY,),
            )
            assert sqlite_schema._rewrite_fts_subtokens(db, MetaManager(lambda: db)) == 0
            db.execute("COMMIT")

            # Matches fresh rebuild_fts() byte-for-byte
            assert await migrated.rebuild_fts() == 3
            rebuilt_rows = (
                migrated._get_db()
                .execute("SELECT rowid, content, source_file FROM chunks_fts ORDER BY rowid")
                .fetchall()
            )
            assert migrated_rows == rebuilt_rows
        finally:
            await migrated.close()

    @pytest.mark.asyncio
    async def test_symbol_citation_strips_borrowed_overlap_so_owner_beats_stronger_neighbor(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "overlap_sym.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            borrowed_header = "def target(item: int) -> int:"
            neighbor_own = (
                "def caller(x: int) -> int:\n"
                "    # Repeated target mentions give caller a stronger raw BM25 score:\n"
                "    # target target target target target\n"
                "    return target(x)\n"
            )
            neighbor_content = f"{neighbor_own}\n{borrowed_header}"
            neighbor_chunk = Chunk(
                content=neighbor_content,
                metadata=ChunkMetadata(
                    source_file=tmp_path / "src" / "worker.py",
                    heading_hierarchy=("worker", "caller"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=1,
                    end_line=6,
                    language="python",
                    overlap_before=0,
                    overlap_after=len(borrowed_header),
                ),
            )

            pad = "\n".join(f"    acc_{i} = item + {i}" for i in range(30))
            owner_own = f"def target(item: int) -> int:\n{pad}\n    return acc_0\n"
            borrowed_prefix = "    return target(x)"
            owner_content = f"{borrowed_prefix}\n{owner_own}"
            owner_chunk = Chunk(
                content=owner_content,
                metadata=ChunkMetadata(
                    source_file=tmp_path / "src" / "worker.py",
                    heading_hierarchy=("worker", "target"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=10,
                    end_line=42,
                    language="python",
                    overlap_before=len(borrowed_prefix),
                    overlap_after=0,
                ),
            )
            await backend.upsert_chunks([neighbor_chunk, owner_chunk])

            hits = await backend.bm25_search("worker.py::target", top_k=5)
            assert len(hits) == 2
            assert hits[0].chunk.id == owner_chunk.id
            assert hits[0].chunk.metadata.start_line == 10
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_single_line_range_pin_with_all_matching_rows_rescores_monotonically(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "line_pin_monotonic.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            src = tmp_path / "src" / "pipeline.py"
            weak_early = Chunk(
                content=(
                    "def prepare_stage(payload: dict) -> dict:\n"
                    "    # Single retry check in lengthy prologue.\n"
                    "    alpha = payload.get('a', 0)\n"
                    "    beta = payload.get('b', 0)\n"
                    "    return {'alpha': alpha, 'beta': beta}\n"
                ),
                metadata=ChunkMetadata(
                    source_file=src,
                    heading_hierarchy=("pipeline", "prepare_stage"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=1,
                    end_line=20,
                    language="python",
                ),
            )
            strong_later = Chunk(
                content=(
                    "def retry_dispatch() -> int:\n"
                    "    # retry retry retry retry retry\n"
                    "    return 1\n"
                ),
                metadata=ChunkMetadata(
                    source_file=src,
                    heading_hierarchy=("pipeline", "retry_dispatch"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=21,
                    end_line=40,
                    language="python",
                ),
            )
            await backend.upsert_chunks([weak_early, strong_later])

            # Confirm native unpinned BM25 ranks strong_later strictly higher than weak_early.
            unpinned = await backend.bm25_search("retry", top_k=5)
            assert [h.chunk.id for h in unpinned] == [strong_later.id, weak_early.id]
            strong_native = unpinned[0].score
            weak_native = unpinned[1].score
            assert strong_native > weak_native > 0.0

            # With a single line-range pin covering both matching chunks and zero external
            # content hits, source-line order overrides native BM25 order; output scores must
            # stay strictly monotonic while preserving pre-rescoring raw_score magnitudes.
            pinned = await backend.bm25_search("pipeline.py#L1-L100 retry", top_k=5)
            assert [h.chunk.id for h in pinned] == [weak_early.id, strong_later.id]
            assert pinned[0].score > pinned[1].score > 0.0
            assert pinned[0].raw_score == pytest.approx(weak_native)
            assert pinned[1].raw_score == pytest.approx(strong_native)
        finally:
            await backend.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fts_tokenizer", ["unicode61", "kiwipiepy"])
    async def test_unicode_casefold_citations_resolve_across_tokenizers(
        self, tmp_path: Path, fts_tokenizer: str
    ) -> None:
        if fts_tokenizer == "kiwipiepy":
            pytest.importorskip("kiwipiepy")
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / f"unicode_cite_{fts_tokenizer}.db"),
            dimension=0,
            fts_tokenizer=fts_tokenizer,
        )
        await backend.initialize()
        try:
            strasse_src = tmp_path / "src" / "Straße.py"
            upper_src = tmp_path / "src" / "KONFIGSTRASSE.py"
            kelvin_src = tmp_path / "src" / "\u212aelvin.py"

            c_strasse_early = Chunk(
                content="def init_route() -> None:\n    pass\n",
                metadata=ChunkMetadata(
                    source_file=strasse_src,
                    heading_hierarchy=("Straße", "init_route"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=1,
                    end_line=5,
                    language="python",
                ),
            )
            c_strasse_line10 = Chunk(
                content="def normalize_address() -> str:\n    return 'haupt'\n",
                metadata=ChunkMetadata(
                    source_file=strasse_src,
                    heading_hierarchy=("Straße", "normalize_address"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=8,
                    end_line=15,
                    language="python",
                ),
            )
            c_upper_line10 = Chunk(
                content="def load_konfig() -> int:\n    return 42\n",
                metadata=ChunkMetadata(
                    source_file=upper_src,
                    heading_hierarchy=("KONFIGSTRASSE", "load_konfig"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=8,
                    end_line=15,
                    language="python",
                ),
            )
            c_kelvin_line10 = Chunk(
                content="def to_celsius() -> float:\n    return 273.15\n",
                metadata=ChunkMetadata(
                    source_file=kelvin_src,
                    heading_hierarchy=("\u212aelvin", "to_celsius"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=8,
                    end_line=15,
                    language="python",
                ),
            )
            await backend.upsert_chunks(
                [c_strasse_early, c_strasse_line10, c_upper_line10, c_kelvin_line10]
            )

            # ASCII "STRASSE.py:10" must match stored "Straße.py" via Unicode casefold (ß -> ss).
            hits_eszet = await backend.bm25_search("STRASSE.py:10", top_k=5)
            assert hits_eszet
            assert hits_eszet[0].chunk.id == c_strasse_line10.id

            # Reverse direction: "konfigstraße.py:10" matches stored ASCII "KONFIGSTRASSE.py".
            hits_rev = await backend.bm25_search("konfigstraße.py:10", top_k=5)
            assert hits_rev
            assert hits_rev[0].chunk.id == c_upper_line10.id

            # Cross-ASCII Unicode casefold: "KELVIN.py:10" matches stored "\u212aelvin.py".
            hits_kelvin = await backend.bm25_search("KELVIN.py:10", top_k=5)
            assert hits_kelvin
            assert hits_kelvin[0].chunk.id == c_kelvin_line10.id

            # Out-of-scope non-ASCII source under another project root is excluded in SQL.
            other_proj_chunk = Chunk(
                content="def foreign_only() -> int:\n    return 99\n",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "other_proj" / "Straße.py",
                    heading_hierarchy=("Straße", "foreign_only"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=8,
                    end_line=15,
                    language="python",
                    scope="project_shared",
                    project_root=tmp_path / "other_proj",
                ),
            )
            await backend.upsert_chunks([other_proj_chunk])
            scoped_hits = await backend.bm25_search("STRASSE.py:10", top_k=5)
            assert all(h.chunk.id != other_proj_chunk.id for h in scoped_hits)
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_korean_parent_dir_stem_index_and_nfd_decomposed_citations(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import unicodedata as _ud
        from memtomem.storage import sqlite_helpers, sqlite_schema
        from memtomem.storage.sqlite_helpers import norm_path, parse_query_citations
        from memtomem.storage.sqlite_search_ops import _query_cited_candidate_sources

        # 1) Decomposed NFD citation grammar: combining acute accent (U+0301) in filename & range.
        nfd_query = "inspect " + _ud.normalize("NFD", "café.py") + ":10-12 for regressions"
        parsed = parse_query_citations(nfd_query)
        assert len(parsed.paths) == 1
        assert _ud.normalize("NFC", parsed.paths[0]) == "café.py"
        assert parsed.line_ranges == ((parsed.paths[0], 10, 12),)
        assert parsed.remaining_query == "inspect for regressions"

        # 2) Every file lives under a Korean parent directory so every source_file is non-ASCII.
        ko_root = tmp_path / "내 드라이브" / "프로젝트"
        ko_root.mkdir(parents=True)

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "ko_stem.db"),
            dimension=0,
        )
        await backend.initialize()
        try:
            distractors = [
                Chunk(
                    content=f"def distractor_{i}() -> int:\n    return {i}\n",
                    metadata=ChunkMetadata(
                        source_file=ko_root / f"module_{i:02d}.py",
                        heading_hierarchy=(f"module_{i:02d}", f"distractor_{i}"),
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                        start_line=1,
                        end_line=5,
                        language="python",
                    ),
                )
                for i in range(40)
            ]
            pipeline_chunk = Chunk(
                content="def run_pipeline() -> int:\n    return 1\n",
                metadata=ChunkMetadata(
                    source_file=ko_root / "src" / "pipeline.py",
                    heading_hierarchy=("pipeline", "run_pipeline"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=8,
                    end_line=14,
                    language="python",
                ),
            )
            cafe_nfc_path = ko_root / _ud.normalize("NFC", "café.py")
            cafe_chunk = Chunk(
                content="def brew_espresso() -> str:\n    return 'crema'\n",
                metadata=ChunkMetadata(
                    source_file=cafe_nfc_path,
                    heading_hierarchy=("café", "brew_espresso"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=8,
                    end_line=14,
                    language="python",
                ),
            )
            await backend.upsert_chunks([*distractors, pipeline_chunk, cafe_chunk])

            db = backend._get_db()
            # ASCII citation under Korean parent dir selects ONLY pipeline.py, never all 42 files!
            cands = _query_cited_candidate_sources(
                db,
                ["pipeline.py"],
                filter_clauses="",
                filter_params=[],
            )
            assert cands == [norm_path(ko_root / "src" / "pipeline.py")]

            plan_rows = db.execute(
                "EXPLAIN QUERY PLAN SELECT DISTINCT c.source_file FROM chunks c "
                "WHERE c.source_stem_cf IN (?)",
                ("pipeline",),
            ).fetchall()
            assert any("idx_chunks_source_stem_cf" in str(r) for r in plan_rows)

            # Simulate Linux (FOLDS_UNICODE_FORMS=False) and query with NFD "cafe\u0301.py:10".
            monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", False)
            nfd_hits = await backend.bm25_search(_ud.normalize("NFD", "café.py") + ":10", top_k=5)
            assert nfd_hits
            assert nfd_hits[0].chunk.id == cafe_chunk.id

            # Verify startup backfill populates NULL source_stem_cf rows cleanly.
            db.execute("UPDATE chunks SET source_stem_cf = NULL")
            db.commit()
            assert sqlite_schema._backfill_source_stem_cf(db) > 0
            null_count = db.execute(
                "SELECT COUNT(*) FROM chunks WHERE source_stem_cf IS NULL"
            ).fetchone()[0]
            assert null_count == 0
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_repeated_pins_do_not_starve_sibling_file_and_standalone_caseless_interleaves(
        self, tmp_path: Path
    ) -> None:
        import re as _re
        from memtomem.storage import sqlite_helpers
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 1) Runtime-version-matched _UNICODE_COMBINING_MARKS table: exhaustive
        #    codepoint equality against unicodedata.category(chr(cp)).startswith("M")
        #    holds unconditionally on every supported interpreter (fast-pathed on
        #    Unicode 15.1.0 and cached dynamically on unmatched Unicode versions).
        mark_rx = _re.compile(f"[{sqlite_helpers._UNICODE_COMBINING_MARKS}]")
        generated = sqlite_helpers._generate_unicode_combining_mark_ranges()
        assert sqlite_helpers._UNICODE_COMBINING_MARKS == generated
        assert (
            sqlite_helpers._resolve_unicode_combining_marks("15.1.0")
            == sqlite_helpers._UNICODE_15_1_COMBINING_MARKS
        )
        sqlite_helpers._resolve_unicode_combining_marks.cache_clear()
        fallback_1 = sqlite_helpers._resolve_unicode_combining_marks("99.0.0-test")
        fallback_2 = sqlite_helpers._resolve_unicode_combining_marks("99.0.0-test")
        assert fallback_1 == generated
        assert fallback_2 == generated
        assert sqlite_helpers._resolve_unicode_combining_marks.cache_info().hits >= 1
        for sample_mark in ("\u0300", "\u0301", "\u0308", "\u064b", "\u093e", "\u3099", "\ufe0f"):
            assert mark_rx.fullmatch(sample_mark) is not None, repr(sample_mark)
        for sample_non_mark in ("a", "Z", "0", "_", "-", "/", ".", "가"):
            assert mark_rx.fullmatch(sample_non_mark) is None, repr(sample_non_mark)

        # Multi-word spaced directories sharing a trailing word ("Team") and identical pin (:10)
        # retain distinct occurrences even after >16 distinct prefixes on the first spaced path.
        multi_spaced_q = "Alpha Team Notes/plan.md:10 Beta Team Notes/plan.md:10"
        cites_ms, occs_ms = parse_query_citation_occurrences(multi_spaced_q)
        assert cites_ms.paths == ("Notes/plan.md",)
        assert len(occs_ms) == 2
        assert [o.line_range for o in occs_ms] == [(10, 10), (10, 10)]

        # Above the 32-occurrence limit (45 distinct prefixes on Alpha Team Notes/plan.md:10),
        # Beta Team Notes/plan.md:10 is still preserved in BOTH parsed occurrences and resolved
        # sources/pins — even when preceded by an unpinned Beta citation or 4-word noise prefixes.
        flooded_spaced_q = (
            " ".join(f"word{i} Alpha Team Notes/plan.md:10" for i in range(45))
            + " Beta Team Notes/plan.md:10"
        )
        _, occs_flood = parse_query_citation_occurrences(flooded_spaced_q)
        assert any(
            "Beta Team Notes/plan.md" in o.window and o.line_range == (10, 10) for o in occs_flood
        )
        assert len(occs_flood) < 30
        res_flood = _resolve_cited_sources(
            ("Notes/plan.md",),
            ["/r/Alpha Team Notes/plan.md", "/r/Beta Team Notes/plan.md"],
            flooded_spaced_q,
            "",
            occurrences=occs_flood,
        )
        assert list(res_flood.sources_by_cited) == [
            "Alpha Team Notes/plan.md",
            "Beta Team Notes/plan.md",
        ]
        assert res_flood.pins_by_cited["Alpha Team Notes/plan.md"] == [(0, "line", (10, 10))]
        assert res_flood.pins_by_cited["Beta Team Notes/plan.md"] == [(1, "line", (10, 10))]

        unpinned_then_pinned_spaced_q = (
            "Beta Team Notes/plan.md "
            + " ".join(f"word{i} Alpha Team Notes/plan.md:10" for i in range(45))
            + " Beta Team Notes/plan.md:10"
        )
        _, occs_utp = parse_query_citation_occurrences(unpinned_then_pinned_spaced_q)
        assert any(
            "Beta Team Notes/plan.md:10" in o.window and o.line_range == (10, 10) for o in occs_utp
        )

        deep_noise_spaced_q = (
            " ".join(f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md:10" for i in range(45))
            + " Beta Team Notes/plan.md:10"
        )
        cites_dn, occs_dn = parse_query_citation_occurrences(deep_noise_spaced_q)
        res_dn = _resolve_cited_sources(
            cites_dn.paths,
            ["/r/Alpha Team Notes/plan.md", "/r/Beta Team Notes/plan.md"],
            deep_noise_spaced_q,
            cites_dn.remaining_query,
            occurrences=occs_dn,
        )
        assert "Beta Team Notes/plan.md" in res_dn.sources_by_cited
        assert res_dn.pins_by_cited["Beta Team Notes/plan.md"] == [(0, "line", (10, 10))]

        # Rescued spaced suffix collects ALL distinct pins in query arrival order
        # before applying the global allocation cap.
        deep_noise_multi_pin_q = (
            " ".join(f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md:10" for i in range(45))
            + " Beta Team Notes/plan.md:10 Beta Team Notes/plan.md:90"
        )
        cites_dn_mp, occs_dn_mp = parse_query_citation_occurrences(deep_noise_multi_pin_q)
        res_dn_mp = _resolve_cited_sources(
            cites_dn_mp.paths,
            ["/r/Alpha Team Notes/plan.md", "/r/Beta Team Notes/plan.md"],
            deep_noise_multi_pin_q,
            cites_dn_mp.remaining_query,
            occurrences=occs_dn_mp,
        )
        assert res_dn_mp.pins_by_cited["Beta Team Notes/plan.md"] == [
            (0, "line", (10, 10)),
            (1, "line", (90, 90)),
        ]

        # Conflicting slash directory prefixes ("Other/Beta Team Notes/plan.md:90") and
        # "../" traversals never match or attach pins to "/r/Beta Team Notes/plan.md".
        conflict_slash_q = (
            " ".join(f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md:10" for i in range(45))
            + " Other/Beta Team Notes/plan.md:90 ../Beta Team Notes/plan.md:70"
            + " Beta Team Notes/plan.md:10"
        )
        cites_cs, occs_cs = parse_query_citation_occurrences(conflict_slash_q)
        res_cs = _resolve_cited_sources(
            cites_cs.paths,
            ["/r/Beta Team Notes/plan.md"],
            conflict_slash_q,
            cites_cs.remaining_query,
            occurrences=occs_cs,
        )
        assert res_cs.sources_by_cited == {
            "Beta Team Notes/plan.md": ["/r/Beta Team Notes/plan.md"]
        }
        assert res_cs.pins_by_cited["Beta Team Notes/plan.md"] == [(0, "line", (10, 10))]

        conflict_only_q = (
            " ".join(f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md:10" for i in range(45))
            + " Other/Beta Team Notes/plan.md:90 ../Beta Team Notes/plan.md:70"
        )
        cites_co, occs_co = parse_query_citation_occurrences(conflict_only_q)
        res_co = _resolve_cited_sources(
            cites_co.paths,
            ["/r/Beta Team Notes/plan.md"],
            conflict_only_q,
            cites_co.remaining_query,
            occurrences=occs_co,
        )
        assert "Beta Team Notes/plan.md" not in res_co.sources_by_cited
        assert res_co.pins_by_cited == {}

        # Conflicting longer spaced prefix ("Extra Beta Team Notes/plan.md:90") claims its
        # span so "/r2/Beta Team Notes/plan.md" receives only ":10", not ":90".
        conflict_spaced_q = (
            " ".join(f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md:10" for i in range(45))
            + " Extra Beta Team Notes/plan.md:90 Beta Team Notes/plan.md:10"
        )
        cites_csp, occs_csp = parse_query_citation_occurrences(conflict_spaced_q)
        res_csp = _resolve_cited_sources(
            cites_csp.paths,
            ["/r1/Extra Beta Team Notes/plan.md", "/r2/Beta Team Notes/plan.md"],
            conflict_spaced_q,
            cites_csp.remaining_query,
            occurrences=occs_csp,
        )
        assert [rng for _, _, rng in res_csp.pins_by_cited["Extra Beta Team Notes/plan.md"]] == [
            (90, 90)
        ]
        assert [rng for _, _, rng in res_csp.pins_by_cited["Beta Team Notes/plan.md"]] == [(10, 10)]

        # Unicode casefold length change ("ß" <-> "SS") preserves exact symbol tail offsets.
        unicode_matches = find_spaced_cited_matches(
            "Notes/plan.md",
            "/r/STRASSE Notes/plan.md",
            "Straße Notes/plan.md::MyHandler",
            casefold=True,
        )
        assert len(unicode_matches) == 1
        assert unicode_matches[0].sym_parts == ("MyHandler",)

        # Distinct 5+ word spaced prefixes sharing the last 4 words preserve both citations.
        long_prefix_two_file_q = (
            "Alpha One Two Three Four Notes/plan.md:10 Beta One Two Three Four Notes/plan.md:10"
        )
        cites_lp, occs_lp = parse_query_citation_occurrences(long_prefix_two_file_q)
        assert len(occs_lp) == 2
        res_lp = _resolve_cited_sources(
            cites_lp.paths,
            [
                "/r/Alpha One Two Three Four Notes/plan.md",
                "/r/Beta One Two Three Four Notes/plan.md",
            ],
            long_prefix_two_file_q,
            cites_lp.remaining_query,
            occurrences=occs_lp,
        )
        assert list(res_lp.sources_by_cited) == [
            "Alpha One Two Three Four Notes/plan.md",
            "Beta One Two Three Four Notes/plan.md",
        ]
        assert res_lp.pins_by_cited["Alpha One Two Three Four Notes/plan.md"] == [
            (0, "line", (10, 10))
        ]
        assert res_lp.pins_by_cited["Beta One Two Three Four Notes/plan.md"] == [
            (1, "line", (10, 10))
        ]
        assert res_lp.clear_remaining_query

        # Repeated spaced citations after 16 distinct prefixes bound retained matches
        # to <= MAX_QUERY_CITED_PINS + 1 and scale linearly via ordered interval traversal.
        noise_16 = " ".join(f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md" for i in range(16))
        repeated_rescue_q = (
            noise_16
            + (" Beta Team Notes/plan.md:10" * 2000)
            + " Beta Team Notes/plan.md:90"
            + " Beta Team Notes/plan.md"
        )
        bounded_matches = find_spaced_cited_matches(
            "Notes/plan.md",
            "/r/Beta Team Notes/plan.md",
            repeated_rescue_q,
        )
        assert len(bounded_matches) == 3  # :10, :90, and unpinned (not 2,002)
        assert len(bounded_matches) <= MAX_QUERY_CITED_PINS + 1

        from memtomem.storage import sqlite_search_ops as _sso

        orig_scan = _sso.scan_spaced_suffix_matches
        scan_call_count = 0
        max_retained_seen = 0

        def _spy_scan(*args, **kwargs):
            nonlocal scan_call_count, max_retained_seen
            scan_call_count += 1
            res_tuple = orig_scan(*args, **kwargs)
            max_retained_seen = max(max_retained_seen, len(res_tuple[0]))
            return res_tuple

        _sso.scan_spaced_suffix_matches = _spy_scan  # type: ignore[assignment]
        try:
            small_rep_q = (
                noise_16
                + (" Beta Team Notes/plan.md:10" * 200)
                + " Beta Team Notes/plan.md:90"
                + " Beta Team Notes/plan.md"
            )
            cites_sm, occs_sm = parse_query_citation_occurrences(small_rep_q)
            scan_call_count = 0
            _resolve_cited_sources(
                cites_sm.paths,
                [
                    "/r1/Extra Beta Team Notes/plan.md",
                    "/r2/Beta Team Notes/plan.md",
                    "/r3/Extra/Beta Team Notes/plan.md",
                ],
                small_rep_q,
                cites_sm.remaining_query,
                occurrences=occs_sm,
            )
            calls_rep_200 = scan_call_count

            cites_rep, occs_rep = parse_query_citation_occurrences(repeated_rescue_q)
            scan_call_count = 0
            max_retained_seen = 0
            res_rep = _resolve_cited_sources(
                cites_rep.paths,
                [
                    "/r1/Extra Beta Team Notes/plan.md",
                    "/r2/Beta Team Notes/plan.md",
                    "/r3/Extra/Beta Team Notes/plan.md",
                ],
                repeated_rescue_q,
                cites_rep.remaining_query,
                occurrences=occs_rep,
            )
            assert scan_call_count == calls_rep_200
            assert max_retained_seen <= MAX_QUERY_CITED_PINS + 1
            assert res_rep.sources_by_cited == {
                "Beta Team Notes/plan.md": [
                    "/r2/Beta Team Notes/plan.md",
                    "/r3/Extra/Beta Team Notes/plan.md",
                ]
            }
            assert res_rep.pins_by_cited["Beta Team Notes/plan.md"] == [
                (0, "line", (10, 10)),
                (1, "line", (90, 90)),
            ]

            noise_16_pinned = " ".join(
                f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md:10" for i in range(16)
            )
            small_claimed_q = noise_16_pinned + (" Extra Beta Team Notes/plan.md:10" * 200)
            cites_sc, occs_sc = parse_query_citation_occurrences(small_claimed_q)
            scan_call_count = 0
            _resolve_cited_sources(
                cites_sc.paths,
                ["/r1/Extra Beta Team Notes/plan.md", "/r2/Beta Team Notes/plan.md"],
                small_claimed_q,
                cites_sc.remaining_query,
                occurrences=occs_sc,
            )
            calls_claimed_200 = scan_call_count

            repeated_claimed_q = noise_16_pinned + (" Extra Beta Team Notes/plan.md:10" * 2000)
            cites_rc, occs_rc = parse_query_citation_occurrences(repeated_claimed_q)
            scan_call_count = 0
            max_retained_seen = 0
            res_rc = _resolve_cited_sources(
                cites_rc.paths,
                ["/r1/Extra Beta Team Notes/plan.md", "/r2/Beta Team Notes/plan.md"],
                repeated_claimed_q,
                cites_rc.remaining_query,
                occurrences=occs_rc,
            )
            assert scan_call_count == calls_claimed_200
            assert max_retained_seen <= MAX_QUERY_CITED_PINS + 1
            assert res_rc.sources_by_cited == {
                "Extra Beta Team Notes/plan.md": ["/r1/Extra Beta Team Notes/plan.md"]
            }
            assert res_rc.pins_by_cited == {
                "Extra Beta Team Notes/plan.md": [(0, "line", (10, 10))]
            }
        finally:
            _sso.scan_spaced_suffix_matches = orig_scan  # type: ignore[assignment]

        # Nested spaced directories ("src/My Notes/plan.md", r"src\My Notes\plan.md") split
        # path separators identically on both sides so clear_remaining_query becomes True,
        # while topical words ("check src/My Notes/plan.md") keep clear_remaining_query False.
        for nested_spaced_q in ("src/My Notes/plan.md", r"src\My Notes\plan.md"):
            cites_ns, occs_ns = parse_query_citation_occurrences(nested_spaced_q)
            res_ns = _resolve_cited_sources(
                cites_ns.paths,
                ["/repo/src/My Notes/plan.md"],
                nested_spaced_q,
                cites_ns.remaining_query,
                occurrences=occs_ns,
            )
            assert res_ns.sources_by_cited == {
                "src/My Notes/plan.md": ["/repo/src/My Notes/plan.md"]
            }
            assert res_ns.clear_remaining_query, nested_spaced_q

        cites_ns_top, occs_ns_top = parse_query_citation_occurrences("check src/My Notes/plan.md")
        res_ns_top = _resolve_cited_sources(
            cites_ns_top.paths,
            ["/repo/src/My Notes/plan.md"],
            "check src/My Notes/plan.md",
            cites_ns_top.remaining_query,
            occurrences=occs_ns_top,
        )
        assert not res_ns_top.clear_remaining_query

        # Coexisting bare plan.md + Alpha plan.md + Beta plan.md isolate pins per file!
        coexist_q = "Alpha plan.md:10 Beta plan.md:90"
        cites_cx, occs_cx = parse_query_citation_occurrences(coexist_q)
        res_cx = _resolve_cited_sources(
            cites_cx.paths,
            ["/r/plan.md", "/r/Alpha plan.md", "/r/Beta plan.md"],
            coexist_q,
            cites_cx.remaining_query,
            occurrences=occs_cx,
        )
        assert res_cx.sources_by_cited["Alpha plan.md"] == ["/r/Alpha plan.md"]
        assert res_cx.sources_by_cited["Beta plan.md"] == ["/r/Beta plan.md"]
        assert res_cx.sources_by_cited["plan.md"] == ["/r/plan.md"]
        assert res_cx.pins_by_cited["Alpha plan.md"] == [(0, "line", (10, 10))]
        assert res_cx.pins_by_cited["Beta plan.md"] == [(1, "line", (90, 90))]
        assert "plan.md" not in res_cx.pins_by_cited

        # Overlapping spaced suffixes ("Alpha Team Notes/plan.md" vs "Team Notes/plan.md" and
        # "Big Alpha plan.md" vs "Alpha plan.md"): explicit pins attach strictly to the longest
        # matching suffix while shorter overlapping suffixes stay unpinned fallbacks.
        overlap_dir_q = "Alpha Team Notes/plan.md:10 Team Notes/plan.md:90"
        cites_od, occs_od = parse_query_citation_occurrences(overlap_dir_q)
        res_od = _resolve_cited_sources(
            cites_od.paths,
            ["/r/Alpha Team Notes/plan.md", "/r/Team Notes/plan.md"],
            overlap_dir_q,
            cites_od.remaining_query,
            occurrences=occs_od,
        )
        assert res_od.pins_by_cited["Alpha Team Notes/plan.md"] == [(0, "line", (10, 10))]
        assert res_od.pins_by_cited["Team Notes/plan.md"] == [(1, "line", (90, 90))]

        single_overlap_q = "Alpha Team Notes/plan.md:10"
        cites_so, occs_so = parse_query_citation_occurrences(single_overlap_q)
        res_so = _resolve_cited_sources(
            cites_so.paths,
            ["/r/Alpha Team Notes/plan.md", "/r/Team Notes/plan.md"],
            single_overlap_q,
            cites_so.remaining_query,
            occurrences=occs_so,
        )
        assert list(res_so.sources_by_cited) == [
            "Alpha Team Notes/plan.md",
            "Team Notes/plan.md",
        ]
        assert res_so.pins_by_cited["Alpha Team Notes/plan.md"] == [(0, "line", (10, 10))]
        assert "Team Notes/plan.md" not in res_so.pins_by_cited

        overlap_leaf_q = "Big Alpha plan.md:10 Alpha plan.md:90"
        cites_ol, occs_ol = parse_query_citation_occurrences(overlap_leaf_q)
        res_ol = _resolve_cited_sources(
            cites_ol.paths,
            ["/r/plan.md", "/r/Alpha plan.md", "/r/Big Alpha plan.md"],
            overlap_leaf_q,
            cites_ol.remaining_query,
            occurrences=occs_ol,
        )
        assert res_ol.pins_by_cited["Big Alpha plan.md"] == [(0, "line", (10, 10))]
        assert res_ol.pins_by_cited["Alpha plan.md"] == [(1, "line", (90, 90))]
        assert "plan.md" not in res_ol.pins_by_cited

        # Prefix-and-pin pairs ("Alpha plan.md:10 Beta plan.md:20 Beta plan.md:10") keep both
        # Beta pins even when ":10" was already seen for Alpha and even after >32 Alpha floods!
        shared_pin_pair_q = "Alpha plan.md:10 Beta plan.md:20 Beta plan.md:10"
        cites_sp, occs_sp = parse_query_citation_occurrences(shared_pin_pair_q)
        assert len(occs_sp) == 3
        res_sp = _resolve_cited_sources(
            cites_sp.paths,
            ["/r/Alpha plan.md", "/r/Beta plan.md"],
            shared_pin_pair_q,
            cites_sp.remaining_query,
            occurrences=occs_sp,
        )
        assert res_sp.pins_by_cited["Alpha plan.md"] == [(0, "line", (10, 10))]
        assert [rng for _, _, rng in res_sp.pins_by_cited["Beta plan.md"]] == [
            (20, 20),
            (10, 10),
        ]

        flooded_shared_pin_q = (
            " ".join(f"word{i} Alpha plan.md:10" for i in range(45))
            + " Beta plan.md:20 Beta plan.md:10"
        )
        cites_fsp, occs_fsp = parse_query_citation_occurrences(flooded_shared_pin_q)
        res_fsp = _resolve_cited_sources(
            cites_fsp.paths,
            ["/r/Alpha plan.md", "/r/Beta plan.md"],
            flooded_shared_pin_q,
            cites_fsp.remaining_query,
            occurrences=occs_fsp,
        )
        assert [rng for _, _, rng in res_fsp.pins_by_cited["Beta plan.md"]] == [
            (20, 20),
            (10, 10),
        ]

        # Longer caseless spaced match ("ALPHA plan.md:90" -> "/r/Alpha plan.md") outranks
        # shorter exact bare "/r/plan.md" (which stays an unpinned fallback), while exact case
        # wins among equally specific spaced matches!
        caseless_longer_q = "ALPHA plan.md:90"
        cites_cl, occs_cl = parse_query_citation_occurrences(caseless_longer_q)
        res_cl = _resolve_cited_sources(
            cites_cl.paths,
            ["/r/plan.md", "/r/Alpha plan.md"],
            caseless_longer_q,
            cites_cl.remaining_query,
            occurrences=occs_cl,
        )
        assert res_cl.sources_by_cited["Alpha plan.md"] == ["/r/Alpha plan.md"]
        assert res_cl.sources_by_cited["plan.md"] == ["/r/plan.md"]
        assert res_cl.pins_by_cited["Alpha plan.md"] == [(0, "line", (90, 90))]
        assert "plan.md" not in res_cl.pins_by_cited
        assert res_cl.clear_remaining_query

        equal_spec_q = "Alpha plan.md:90"
        cites_eq, occs_eq = parse_query_citation_occurrences(equal_spec_q)
        res_eq = _resolve_cited_sources(
            cites_eq.paths,
            ["/r/plan.md", "/r/dir1/Alpha plan.md", "/r/dir2/ALPHA plan.md"],
            equal_spec_q,
            cites_eq.remaining_query,
            occurrences=occs_eq,
        )
        assert res_eq.sources_by_cited["Alpha plan.md"] == ["/r/dir1/Alpha plan.md"]
        assert res_eq.pins_by_cited["Alpha plan.md"] == [(0, "line", (90, 90))]
        assert "ALPHA plan.md" in res_eq.sources_by_cited
        assert "ALPHA plan.md" not in res_eq.pins_by_cited
        assert "plan.md" not in res_eq.pins_by_cited

        # Multi-suffix rescue preserves citation order across multiple flooded paths and
        # deterministic tie-breaking across equally long rescued suffixes.
        multi_rescue_q = (
            " ".join(f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/first.md:10" for i in range(20))
            + " Gamma Team Notes/first.md:10 Alpha Team Notes/first.md:20 "
            + " ".join(f"m1_{i} m2_{i} m3_{i} m4_{i} Notes/second.md:10" for i in range(20))
            + " Delta Team Notes/second.md:30"
        )
        cites_mr, occs_mr = parse_query_citation_occurrences(multi_rescue_q)
        res_mr = _resolve_cited_sources(
            cites_mr.paths,
            [
                "/r/Alpha Team Notes/first.md",
                "/r/Gamma Team Notes/first.md",
                "/r/Delta Team Notes/second.md",
            ],
            multi_rescue_q,
            cites_mr.remaining_query,
            occurrences=occs_mr,
        )
        assert list(res_mr.sources_by_cited) == [
            "Gamma Team Notes/first.md",
            "Alpha Team Notes/first.md",
            "Delta Team Notes/second.md",
        ]
        assert [rng for _, _, rng in res_mr.pins_by_cited["Gamma Team Notes/first.md"]] == [
            (10, 10)
        ]
        assert [rng for _, _, rng in res_mr.pins_by_cited["Alpha Team Notes/first.md"]] == [
            (20, 20)
        ]
        assert [rng for _, _, rng in res_mr.pins_by_cited["Delta Team Notes/second.md"]] == [
            (30, 30)
        ]

        # 2) Repeated duplicate pins ("a.py:1" x 32) and distinct-word duplicates ("wN a.py:1" x 40)
        #    never evict a sibling file ("b.py:10") or its line pin, while hundreds of distinct pins
        #    or prefixes on one filename stay strictly O(1)-bounded in parsing, resolution, and
        #    symbol-ladder construction.
        dup_query = " ".join(["a.py:1"] * 32 + ["b.py:10"])
        cites_dup, occs_dup = parse_query_citation_occurrences(dup_query)
        assert cites_dup.paths == ("a.py", "b.py")
        assert cites_dup.line_ranges == (("a.py", 1, 1), ("b.py", 10, 10))
        assert [o.path for o in occs_dup] == ["a.py", "b.py"]
        assert occs_dup[1].line_range == (10, 10)

        varied_dup_query = " ".join([f"word{i} a.py:1" for i in range(45)] + ["b.py:10"])
        cites_var, occs_var = parse_query_citation_occurrences(varied_dup_query)
        assert cites_var.paths == ("a.py", "b.py")
        assert len(occs_var) <= sqlite_helpers.MAX_QUERY_CITED_PATHS + (
            sqlite_helpers.MAX_QUERY_CITED_OCCURRENCES
        )
        assert any(o.path == "b.py" and o.line_range == (10, 10) for o in occs_var)

        # Unpinned b.py followed by >32 distinct "wordN a.py:1" occurrences and then b.py:10
        # independently reserves b.py's first pinned occurrence!
        unpinned_first_pin_later_q = (
            "b.py " + " ".join(f"word{i} a.py:1" for i in range(45)) + " b.py:10"
        )
        cites_ufp, occs_ufp = parse_query_citation_occurrences(unpinned_first_pin_later_q)
        assert cites_ufp.paths == ("b.py", "a.py")
        assert ("b.py", 10, 10) in cites_ufp.line_ranges
        assert any(o.path == "b.py" and o.line_range == (10, 10) for o in occs_ufp)

        # Even when a.py lists 200 distinct pins, surviving occurrences stay bounded to <= 17,
        # total resolved pins never exceed MAX_QUERY_CITED_PINS (16), and b.py:10 gets a reserved pin.
        pin_sat_query = " ".join([f"a.py:{i}" for i in range(1, 201)] + ["b.py:10"])
        cites_sat, occs_sat = parse_query_citation_occurrences(pin_sat_query)
        assert cites_sat.paths == ("a.py", "b.py")
        assert len(occs_sat) == sqlite_helpers.MAX_QUERY_CITED_PINS + 1
        assert ("b.py", 10, 10) in cites_sat.line_ranges
        res_sat = _resolve_cited_sources(
            cites_sat.paths,
            ["/r/src/a.py", "/r/src/b.py"],
            pin_sat_query,
            cites_sat.remaining_query,
            occurrences=occs_sat,
        )
        total_resolved_pins = sum(len(v) for v in res_sat.pins_by_cited.values())
        assert total_resolved_pins == sqlite_helpers.MAX_QUERY_CITED_PINS
        assert [rng for _, _, rng in res_sat.pins_by_cited["b.py"]] == [(10, 10)]

        # 3) End-to-end BM25 retrieval fairness + standalone vs topical Node.js caseless contract.
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "fair_pins.db"),
            dimension=0,
        )
        await backend.initialize()
        try:
            a_l1 = _make_chunk(
                tmp_path / "src" / "a.py",
                "def a_first():\n    return 1\n",
                start_line=1,
                end_line=4,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            a_l50 = _make_chunk(
                tmp_path / "src" / "a.py",
                "def a_later():\n    return 50\n",
                start_line=48,
                end_line=52,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            b_l1 = _make_chunk(
                tmp_path / "src" / "b.py",
                "def b_early():\n    return 2\n",
                start_line=1,
                end_line=4,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            b_l10 = _make_chunk(
                tmp_path / "src" / "b.py",
                "def b_pinned():\n    return 10\n",
                start_line=9,
                end_line=13,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            node_file = _make_chunk(
                tmp_path / "vendor" / "node.js",
                "module.exports = function shim() { return 0; };\n",
                chunk_type=ChunkType.JS_FUNCTION,
            )
            node_note = _make_chunk(
                tmp_path / "notes" / "runtime.md",
                "Node.js event loop tuning and memory leak diagnosis.\n",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            alpha_plan_l10 = _make_chunk(
                tmp_path / "Alpha Team Notes" / "plan.md",
                "Alpha team Q4 plan milestone.\n",
                start_line=9,
                end_line=12,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            alpha_plan_l90 = _make_chunk(
                tmp_path / "Alpha Team Notes" / "plan.md",
                "Alpha team wrong line 90.\n",
                start_line=88,
                end_line=92,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            team_plan_l10 = _make_chunk(
                tmp_path / "Team Notes" / "plan.md",
                "Shorter team wrong line 10.\n",
                start_line=9,
                end_line=12,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            team_plan_l90 = _make_chunk(
                tmp_path / "Team Notes" / "plan.md",
                "Shorter team target line 90.\n",
                start_line=88,
                end_line=92,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            beta_plan_l10 = _make_chunk(
                tmp_path / "Beta Team Notes" / "plan.md",
                "Beta team Q4 plan milestone.\n",
                start_line=9,
                end_line=12,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks(
                [
                    a_l1,
                    a_l50,
                    b_l1,
                    b_l10,
                    node_file,
                    node_note,
                    alpha_plan_l10,
                    alpha_plan_l90,
                    team_plan_l10,
                    team_plan_l90,
                    beta_plan_l10,
                ]
            )

            spaced_pair_hits = await backend.bm25_search(multi_spaced_q, top_k=4)
            assert [h.chunk.id for h in spaced_pair_hits[:2]] == [
                alpha_plan_l10.id,
                beta_plan_l10.id,
            ]

            overlap_dir_hits = await backend.bm25_search(overlap_dir_q, top_k=2)
            assert [h.chunk.id for h in overlap_dir_hits] == [
                alpha_plan_l10.id,
                team_plan_l90.id,
            ]

            flooded_hits = await backend.bm25_search(flooded_spaced_q, top_k=4)
            assert [h.chunk.id for h in flooded_hits[:2]] == [
                alpha_plan_l10.id,
                beta_plan_l10.id,
            ]

            # End-to-end BM25 pin isolation when bare plan.md (line 90), Alpha plan.md (lines 10 & 90),
            # Big Alpha plan.md (lines 10 & 90), and Beta plan.md (lines 10 & 90) all coexist!
            bare_plan_l90 = _make_chunk(
                tmp_path / "plan.md",
                "Bare plan wrong line 90.\n",
                start_line=88,
                end_line=92,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            alpha_leaf_l10 = _make_chunk(
                tmp_path / "Alpha plan.md",
                "Alpha leaf target line 10.\n",
                start_line=9,
                end_line=12,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            alpha_leaf_l90 = _make_chunk(
                tmp_path / "Alpha plan.md",
                "Alpha leaf target line 90.\n",
                start_line=88,
                end_line=92,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            big_alpha_leaf_l10 = _make_chunk(
                tmp_path / "Big Alpha plan.md",
                "Big Alpha leaf target line 10.\n",
                start_line=9,
                end_line=12,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            big_alpha_leaf_l90 = _make_chunk(
                tmp_path / "Big Alpha plan.md",
                "Big Alpha leaf wrong line 90.\n",
                start_line=88,
                end_line=92,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            beta_leaf_l10 = _make_chunk(
                tmp_path / "Beta plan.md",
                "Beta leaf wrong line 10.\n",
                start_line=9,
                end_line=12,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            beta_leaf_l90 = _make_chunk(
                tmp_path / "Beta plan.md",
                "Beta leaf target line 90.\n",
                start_line=88,
                end_line=92,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks(
                [
                    bare_plan_l90,
                    alpha_leaf_l10,
                    alpha_leaf_l90,
                    big_alpha_leaf_l10,
                    big_alpha_leaf_l90,
                    beta_leaf_l10,
                    beta_leaf_l90,
                ]
            )
            coexist_hits = await backend.bm25_search("Alpha plan.md:10 Beta plan.md:90", top_k=2)
            assert [h.chunk.id for h in coexist_hits] == [
                alpha_leaf_l10.id,
                beta_leaf_l90.id,
            ]

            overlap_leaf_hits = await backend.bm25_search(overlap_leaf_q, top_k=2)
            assert [h.chunk.id for h in overlap_leaf_hits] == [
                big_alpha_leaf_l10.id,
                alpha_leaf_l90.id,
            ]

            # End-to-end BM25: "ALPHA plan.md:90" hits "/Alpha plan.md" line 90 ahead of
            # bare "/plan.md" line 90, and "Alpha plan.md:10 Beta plan.md:90 Beta plan.md:10"
            # retrieves both Beta pins (:90 and :10) ahead of Beta's unpinned line 1 chunk!
            beta_leaf_l1 = _make_chunk(
                tmp_path / "Beta plan.md",
                "Beta leaf unpinned line 1.\n",
                start_line=1,
                end_line=4,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks([beta_leaf_l1])

            caseless_longer_hits = await backend.bm25_search("ALPHA plan.md:90", top_k=2)
            assert caseless_longer_hits[0].chunk.id == alpha_leaf_l90.id

            shared_beta_pins_hits = await backend.bm25_search(
                "Alpha plan.md:10 Beta plan.md:90 Beta plan.md:10", top_k=5
            )
            assert [h.chunk.id for h in shared_beta_pins_hits[:2]] == [
                alpha_leaf_l10.id,
                beta_leaf_l90.id,
            ]
            beta_returned = [
                h.chunk.id
                for h in shared_beta_pins_hits
                if h.chunk.metadata.source_file == tmp_path / "Beta plan.md"
            ]
            assert beta_returned == [beta_leaf_l90.id, beta_leaf_l10.id]

            fair_hits = await backend.bm25_search(dup_query, top_k=4)
            assert [h.chunk.id for h in fair_hits[:2]] == [a_l1.id, b_l10.id]

            sat_hits = await backend.bm25_search(pin_sat_query, top_k=4)
            assert [h.chunk.id for h in sat_hits[:2]] == [a_l1.id, b_l10.id]

            ufp_hits = await backend.bm25_search(unpinned_first_pin_later_q, top_k=4)
            assert [h.chunk.id for h in ufp_hits[:2]] == [b_l10.id, a_l1.id]

            # Nested spaced directory BM25 query clears "src/My" so an unrelated note mentioning
            # "src" does not hijack slot #2 ahead of a second cited file via content OR fallback.
            nested_spaced_chunk = _make_chunk(
                tmp_path / "src" / "My Notes" / "plan.md",
                "Nested spaced directory milestone.\n",
                start_line=1,
                end_line=4,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            src_noise_note = _make_chunk(
                tmp_path / "notes" / "unrelated_src.md",
                "General src folder layout note.\n",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks([nested_spaced_chunk, src_noise_note])
            nested_pinned_hits = await backend.bm25_search(
                "src/My Notes/plan.md:1 b.py:10", top_k=2
            )
            assert [h.chunk.id for h in nested_pinned_hits] == [
                nested_spaced_chunk.id,
                b_l10.id,
            ]
            nested_unpinned_hits = await backend.bm25_search("src/My Notes/plan.md b.py", top_k=2)
            assert [h.chunk.id for h in nested_unpinned_hits] == [
                nested_spaced_chunk.id,
                b_l1.id,
            ]

            # Direct SearchPipeline.search language normalization uses SQLite-compatible
            # ASCII NOCASE (preserving non-ASCII case distinctions such as "Éclair" vs "éclair").
            from memtomem.search.pipeline import SearchPipeline

            eclair_upper_chunk = _make_chunk(
                tmp_path / "notes" / "eclair_upper.txt",
                "pastry glazing recipe unique_eclair_token\n",
                language="Éclair",
                chunk_type=ChunkType.RAW_TEXT,
            )
            py_lang_chunk = _make_chunk(
                tmp_path / "src" / "lang_check.py",
                "def unique_eclair_token():\n    return 1\n",
                language="python",
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            await backend.upsert_chunks([eclair_upper_chunk, py_lang_chunk])
            cfg = Mem2MemConfig()
            cfg.search.enable_dense = False
            pipeline = SearchPipeline(storage=backend, embedder=None, config=cfg.search)

            res_exact_non_ascii, _ = await pipeline.search(
                "unique_eclair_token", top_k=5, languages=["Éclair"], record=False
            )
            assert [r.chunk.id for r in res_exact_non_ascii] == [eclair_upper_chunk.id]

            res_diff_non_ascii, _ = await pipeline.search(
                "unique_eclair_token", top_k=5, languages=["éclair"], record=False
            )
            assert res_diff_non_ascii == []

            res_ascii_upper, _ = await pipeline.search(
                "unique_eclair_token", top_k=5, languages=["PYTHON"], record=False
            )
            assert [r.chunk.id for r in res_ascii_upper] == [py_lang_chunk.id]

            # Symbol ladders are constructed strictly for accepted pins (<= MAX_QUERY_CITED_PINS),
            # and skipped completely when cited files do not match any visible source.
            from memtomem.storage import sqlite_search_ops as _sso

            orig_fts_bodies = _sso._fts_bodies
            fts_calls: list[str] = []

            def _spy_fts_bodies(text: str, *, tokenizer: str) -> list[str]:
                fts_calls.append(text)
                return orig_fts_bodies(text, tokenizer=tokenizer)

            _sso._fts_bodies = _spy_fts_bodies  # type: ignore[assignment]
            try:
                unmatched_sym_q = " ".join(f"nonexistent.py::GhostSym{i}" for i in range(120))
                fts_calls.clear()
                await backend.bm25_search(unmatched_sym_q, top_k=4)
                assert not any(c.startswith("GhostSym") for c in fts_calls)

                flooded_sym_q = (
                    " ".join(f"word{i} a.py::MissingSym{i}" for i in range(120)) + " b.py::b_pinned"
                )
                fts_calls.clear()
                sym_hits = await backend.bm25_search(flooded_sym_q, top_k=4)
                sym_ladder_calls = [
                    c for c in fts_calls if c.startswith("MissingSym") or c == "b_pinned"
                ]
                assert len(sym_ladder_calls) == sqlite_helpers.MAX_QUERY_CITED_PINS
                assert "b_pinned" in sym_ladder_calls
                assert sym_hits[0].chunk.id == b_l10.id
            finally:
                _sso._fts_bodies = orig_fts_bodies  # type: ignore[assignment]

            # Standalone "Node.js" keeps 1:1 file/note interleaving (#1 file, #2 citing note),
            # while topical "Node.js memory leak" ranks the full-query prose note #1.
            standalone_hits = await backend.bm25_search("Node.js", top_k=4)
            assert [h.chunk.id for h in standalone_hits[:2]] == [node_file.id, node_note.id]

            topical_hits = await backend.bm25_search("Node.js memory leak", top_k=4)
            assert [h.chunk.id for h in topical_hits[:2]] == [node_note.id, node_file.id]
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_unmatched_citation_does_not_leak_legacy_source_stem_fallback(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "no_stem_leak.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            # fts_source_text(".../missing.py.md") == "missing.py", while its body
            # mentions neither "missing" nor "py".
            double_ext = _make_chunk(
                tmp_path / "notes" / "missing.py.md",
                "Architecture migration checklist",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            stem_only = _make_chunk(
                tmp_path / "notes" / "octopus.md",
                "Marine biology reference",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks([double_ext, stem_only])

            assert fts_source_text(str(double_ext.metadata.source_file)) == "missing.py"
            assert await backend.bm25_search("missing.py", top_k=5) == []
            assert await backend.bm25_search("missing.py:12", top_k=5) == []
            assert await backend.bm25_search("missing.py::SomeClass", top_k=5) == []
            assert await backend.bm25_search("missing.py unknownword", top_k=5) == []
            # Unmatched citation is stripped before stem fallback: ``missing.py.md`` still
            # does not leak, while the remaining plain word ``octopus`` preserves stem match.
            mixed_stem = await backend.bm25_search("missing.py octopus", top_k=5)
            assert [r.chunk.id for r in mixed_stem] == [stem_only.id]

            # Dotted abbreviations (a.m., p.m., D.C., U.S.C.) and tech names (Node.js, vue.js)
            # preserve filename-stem fallback on ordinary prose queries.
            standup = _make_chunk(
                tmp_path / "notes" / "standup.md",
                "Daily team sync agenda",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            budget = _make_chunk(
                tmp_path / "notes" / "budget.md",
                "Quarterly infrastructure allocation",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            onboarding = _make_chunk(
                tmp_path / "notes" / "onboarding.md",
                "First-week checklist for new engineers",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks([standup, budget, onboarding])
            assert parse_query_citations("standup 9 a.m.").paths == ()
            assert parse_query_citations("Washington D.C. budget").paths == ()
            assert parse_query_citations("18 U.S.C. 1001").paths == ()
            assert parse_query_citations("fix x.c.").paths == ("x.c",)
            assert parse_query_citations("review a.h.").paths == ("a.h",)
            assert [r.chunk.id for r in await backend.bm25_search("standup 9 a.m.", top_k=5)] == [
                standup.id
            ]
            assert [
                r.chunk.id for r in await backend.bm25_search("Washington D.C. budget", top_k=5)
            ] == [budget.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("Node.js onboarding", top_k=5)
            ] == [onboarding.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("onboarding vue.js", top_k=5)
            ] == [onboarding.id]

            # Short single-letter filenames followed by sentence punctuation still resolve,
            # and storing x/node.js alongside onboarding.md preserves onboarding.md in top_k.
            xc_chunk = _make_chunk(
                tmp_path / "src" / "x.c",
                "int compute_offset(void) { return 0; }",
                chunk_type=ChunkType.CODE_FUNCTION,
            )
            ah_chunk = _make_chunk(
                tmp_path / "include" / "a.h",
                "#define HEADER_GUARD 1",
                chunk_type=ChunkType.CODE_BLOCK,
            )
            nodejs_chunk = _make_chunk(
                tmp_path / "x" / "node.js",
                "module.exports = function shim() {};",
                chunk_type=ChunkType.JS_FUNCTION,
            )
            await backend.upsert_chunks([xc_chunk, ah_chunk, nodejs_chunk])

            assert [r.chunk.id for r in await backend.bm25_search("fix x.c.", top_k=5)] == [
                xc_chunk.id
            ]
            assert [r.chunk.id for r in await backend.bm25_search("review a.h.", top_k=5)] == [
                ah_chunk.id
            ]
            # Caseless bare-filename "Node.js onboarding" ranks stem-matched onboarding.md #1
            assert [
                r.chunk.id for r in await backend.bm25_search("Node.js onboarding", top_k=5)
            ] == [onboarding.id, nodejs_chunk.id]
            # Explicit exact-case / subpath citations interleave cited file + stem-matched note
            assert [
                r.chunk.id for r in await backend.bm25_search("node.js onboarding", top_k=5)
            ] == [nodejs_chunk.id, onboarding.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("x/node.js onboarding", top_k=5)
            ] == [nodejs_chunk.id, onboarding.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("vue.js onboarding", top_k=5)
            ] == [onboarding.id]

            # Once a tier-1 citation resolves, stem fallback requires whole-word stem matches
            # so "fix x/node.js" / "where x/node.js" do not pull in fixture.md / whereabouts.md.
            fixture_note = _make_chunk(
                tmp_path / "notes" / "fixture.md",
                "Test harness setup details",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            whereabouts_note = _make_chunk(
                tmp_path / "notes" / "whereabouts.md",
                "Asset inventory tracking sheet",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks([fixture_note, whereabouts_note])
            assert [r.chunk.id for r in await backend.bm25_search("fix x/node.js", top_k=5)] == [
                nodejs_chunk.id
            ]
            assert [r.chunk.id for r in await backend.bm25_search("where x/node.js", top_k=5)] == [
                nodejs_chunk.id
            ]
            assert [r.chunk.id for r in await backend.bm25_search("fix x/node.js:1", top_k=5)] == [
                nodejs_chunk.id
            ]
            # Tier-2 caseless bare citations also require whole-word stem matches so
            # "fix Node.js" / "where Node.js" never rank fixture.md / whereabouts.md above node.js.
            assert [r.chunk.id for r in await backend.bm25_search("fix Node.js", top_k=5)] == [
                nodejs_chunk.id
            ]
            assert [r.chunk.id for r in await backend.bm25_search("where Node.js", top_k=5)] == [
                nodejs_chunk.id
            ]
            assert [
                r.chunk.id for r in await backend.bm25_search("fix Node.js onboarding", top_k=5)
            ] == [onboarding.id, nodejs_chunk.id]
            # Unresolved citations also use whole-word stem matching and drop
            # standalone intent/function words so neither prefix stems (fixture.md)
            # nor hyphenated stems (fix-log.md, how-to-deploy.md) leak into results.
            fix_log_note = _make_chunk(
                tmp_path / "notes" / "fix-log.md",
                "Incident chronology entries",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            how_to_deploy_note = _make_chunk(
                tmp_path / "notes" / "how-to-deploy.md",
                "Staging release checklist",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            pipeline_py = _make_chunk(
                tmp_path / "search" / "pipeline.py",
                "def execute_pipeline() -> None:\n    return None\n",
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            await backend.upsert_chunks([fix_log_note, how_to_deploy_note, pipeline_py])
            assert await backend.bm25_search("fix missing.py", top_k=5) == []
            assert await backend.bm25_search("where missing.py", top_k=5) == []
            assert await backend.bm25_search("how does missing.py work", top_k=5) == []
            assert [
                r.chunk.id for r in await backend.bm25_search("fix search/pipeline.py", top_k=5)
            ] == [pipeline_py.id]
            assert [
                r.chunk.id
                for r in await backend.bm25_search(
                    "how does search/pipeline.py work",
                    top_k=5,
                )
            ] == [pipeline_py.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("fix Node.js onboarding", top_k=5)
            ] == [onboarding.id, nodejs_chunk.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("missing.py fix-log", top_k=5)
            ] == [fix_log_note.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("missing.py octopus", top_k=5)
            ] == [stem_only.id]

            # Lowercase "b.c." and "d.c." remain valid C filename citations while
            # uppercase "D.C." and "B.C." stay filtered out as prose abbreviations.
            dc_chunk = _make_chunk(
                tmp_path / "src" / "d.c",
                "int dispatch_table(void) { return 4; }",
                chunk_type=ChunkType.CODE_FUNCTION,
            )
            bc_chunk = _make_chunk(
                tmp_path / "src" / "b.c",
                "int buffer_clear(void) { return 0; }",
                chunk_type=ChunkType.CODE_FUNCTION,
            )
            await backend.upsert_chunks([dc_chunk, bc_chunk])
            assert parse_query_citations("review d.c.").paths == ("d.c",)
            assert parse_query_citations("fix b.c.").paths == ("b.c",)
            assert parse_query_citations("Washington D.C. budget").paths == ()
            assert parse_query_citations("500 B.C. archive").paths == ()
            assert [r.chunk.id for r in await backend.bm25_search("review d.c.", top_k=5)] == [
                dc_chunk.id
            ]
            assert [r.chunk.id for r in await backend.bm25_search("fix b.c.", top_k=5)] == [
                bc_chunk.id
            ]
            assert [
                r.chunk.id for r in await backend.bm25_search("Washington D.C. budget", top_k=5)
            ] == [budget.id]

            # Pinned citations (:line, #L, ::Symbol) still run whole-word stem fallback
            # for unmatched remaining terms so onboarding.md is preserved alongside x/node.js.
            assert [
                r.chunk.id for r in await backend.bm25_search("x/node.js:1 onboarding", top_k=5)
            ] == [nodejs_chunk.id, onboarding.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("x/node.js#L1 onboarding", top_k=5)
            ] == [nodejs_chunk.id, onboarding.id]
            assert [
                r.chunk.id for r in await backend.bm25_search("x/node.js::shim onboarding", top_k=5)
            ] == [nodejs_chunk.id, onboarding.id]

            # Non-citation queries retain legacy {source_file} stem fallback, and
            # citing the real double-extension filename matches cleanly.
            non_cited = await backend.bm25_search("octopus", top_k=5)
            assert [r.chunk.id for r in non_cited] == [stem_only.id]

            real_double_ext = await backend.bm25_search("missing.py.md", top_k=5)
            assert [r.chunk.id for r in real_double_ext] == [double_ext.id]
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_cited_path_resolution_honors_temporal_validity_current_and_as_of(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "temporal_cited.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            old_readme = Chunk(
                content="Legacy installation instructions",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "old" / "readme.md",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    start_line=1,
                    end_line=3,
                    valid_from_unix=1000,
                    valid_to_unix=2000,
                ),
            )
            current_readme = Chunk(
                content="Current installation guide",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "docs" / "README.md",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    start_line=1,
                    end_line=3,
                    valid_from_unix=3000,
                    valid_to_unix=None,
                ),
            )
            expired_citing = Chunk(
                content="See readme.md readme.md readme.md for deprecated setup",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "notes" / "expired_citing.md",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    start_line=1,
                    end_line=3,
                    valid_from_unix=1000,
                    valid_to_unix=2000,
                ),
            )
            active_citing = Chunk(
                content="See readme.md for current setup",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "notes" / "active_citing.md",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                    start_line=1,
                    end_line=3,
                    valid_from_unix=3000,
                    valid_to_unix=None,
                ),
            )
            svc_old = Chunk(
                content="def handle():\n    return 'v1'\n",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "src" / "service.py",
                    heading_hierarchy=("service", "handle"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=1,
                    end_line=15,
                    language="python",
                    valid_from_unix=1000,
                    valid_to_unix=2000,
                ),
            )
            svc_cur = Chunk(
                content="def handle():\n    return 'v2'\n",
                metadata=ChunkMetadata(
                    source_file=tmp_path / "src" / "service.py",
                    heading_hierarchy=("service", "handle"),
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=1,
                    end_line=15,
                    language="python",
                    valid_from_unix=3000,
                    valid_to_unix=None,
                ),
            )
            await backend.upsert_chunks(
                [old_readme, current_readme, expired_citing, active_citing, svc_old, svc_cur]
            )

            cfg = Mem2MemConfig()
            cfg.search.enable_dense = False
            pipeline = SearchPipeline(storage=backend, embedder=None, config=cfg.search)

            # Current search: expired exact-case /old/readme.md must NOT shadow
            # currently valid /docs/README.md, nor let expired_citing crowd out active_citing.
            cur_pipe_hits, _ = await pipeline.search("readme.md", top_k=2, record=False)
            assert [r.chunk.id for r in cur_pipe_hits] == [current_readme.id, active_citing.id]

            cur_bm25_hits = await backend.bm25_search("readme.md", top_k=2)
            assert [r.chunk.id for r in cur_bm25_hits] == [current_readme.id, active_citing.id]

            # Historical search at t=1500: /old/readme.md and expired_citing are valid,
            # while /docs/README.md (valid_from_unix=3000) is not yet valid.
            hist_pipe_hits, _ = await pipeline.search(
                "readme.md", top_k=2, as_of_unix=1500, record=False
            )
            assert [r.chunk.id for r in hist_pipe_hits] == [old_readme.id, expired_citing.id]

            # Before either generation existed (t=500): zero results, no stem fallback leak.
            pre_pipe_hits, _ = await pipeline.search(
                "readme.md", top_k=5, as_of_unix=500, record=False
            )
            assert pre_pipe_hits == []
            assert await backend.bm25_search("readme.md", top_k=5, as_of_unix=500) == []

            # Line and symbol pins honor temporal validity across current and historical instants.
            cur_line, _ = await pipeline.search("service.py:10", top_k=2, record=False)
            assert [r.chunk.id for r in cur_line] == [svc_cur.id]
            hist_line, _ = await pipeline.search(
                "service.py:10", top_k=2, as_of_unix=1500, record=False
            )
            assert [r.chunk.id for r in hist_line] == [svc_old.id]

            cur_sym, _ = await pipeline.search("service.py::handle", top_k=2, record=False)
            assert [r.chunk.id for r in cur_sym] == [svc_cur.id]
            hist_sym, _ = await pipeline.search(
                "service.py::handle", top_k=2, as_of_unix=1500, record=False
            )
            assert [r.chunk.id for r in hist_sym] == [svc_old.id]
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_cited_path_resolution_and_content_leg_honor_exclude_source_roots(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "excl_roots_cited.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            pinned_root = tmp_path / "memories" / "pinned"
            pinned_readme = _make_chunk(
                pinned_root / "general" / "readme.md",
                "Pinned setup block",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            allowed_readme = _make_chunk(
                tmp_path / "docs" / "README.md",
                "Repository README guide",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            pinned_citing_notes = [
                _make_chunk(
                    pinned_root / "notes" / f"pin_cite_{i}.md",
                    "See readme.md readme.md readme.md for pinned instructions",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                )
                for i in range(5)
            ]
            allowed_citing_note = _make_chunk(
                tmp_path / "notes" / "repo_cite.md",
                "See readme.md for repository setup",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks(
                [pinned_readme, allowed_readme, *pinned_citing_notes, allowed_citing_note]
            )

            cfg = Mem2MemConfig()
            cfg.search.enable_dense = False
            pipeline = SearchPipeline(storage=backend, embedder=None, config=cfg.search)

            # With exclude_source_roots=(pinned_root,), exact-case pinned/general/readme.md
            # must NOT shadow caseless docs/README.md, and pinned citing notes must NOT
            # starve repo_cite.md out of top_k=2 content interleaving.
            hits, _ = await pipeline.search(
                "readme.md",
                top_k=2,
                exclude_source_roots=(pinned_root,),
                record=False,
            )
            assert [r.chunk.id for r in hits] == [allowed_readme.id, allowed_citing_note.id]

            # Without exclude_source_roots, exact-case pinned_readme wins file slot #1.
            unfiltered_hits, _ = await pipeline.search("readme.md", top_k=2, record=False)
            assert unfiltered_hits[0].chunk.id == pinned_readme.id
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_spaced_rescue_collects_multiple_pins_and_rejects_conflicting_directory_prefixes(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "spaced_rescue_pins.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            beta_src = tmp_path / "Beta Team Notes" / "plan.md"
            beta_l1 = _make_chunk(
                beta_src,
                "Intro overview line 1",
                start_line=1,
                end_line=5,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            beta_l10 = _make_chunk(
                beta_src,
                "Milestone ten details",
                start_line=8,
                end_line=15,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            beta_l90 = _make_chunk(
                beta_src,
                "Milestone ninety details",
                start_line=85,
                end_line=95,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks([beta_l1, beta_l10, beta_l90])

            noise_prefix = " ".join(
                f"n1_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md:10" for i in range(45)
            )
            multi_pin_hits = await backend.bm25_search(
                f"{noise_prefix} Beta Team Notes/plan.md:10 Beta Team Notes/plan.md:90",
                top_k=3,
            )
            assert [h.chunk.id for h in multi_pin_hits] == [
                beta_l10.id,
                beta_l90.id,
                beta_l1.id,
            ]

            conflict_dir_hits = await backend.bm25_search(
                f"{noise_prefix} Other/Beta Team Notes/plan.md:90 Beta Team Notes/plan.md:10",
                top_k=3,
            )
            assert [h.chunk.id for h in conflict_dir_hits] == [
                beta_l10.id,
                beta_l1.id,
                beta_l90.id,
            ]

            alpha_long = _make_chunk(
                tmp_path / "Alpha One Two Three Four Notes" / "plan.md",
                "Alpha five-word directory milestone ten",
                start_line=8,
                end_line=15,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            beta_long = _make_chunk(
                tmp_path / "Beta One Two Three Four Notes" / "plan.md",
                "Beta five-word directory milestone ten",
                start_line=8,
                end_line=15,
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks([alpha_long, beta_long])
            long_prefix_hits = await backend.bm25_search(
                "Alpha One Two Three Four Notes/plan.md:10 "
                "Beta One Two Three Four Notes/plan.md:10",
                top_k=4,
            )
            assert [h.chunk.id for h in long_prefix_hits[:2]] == [
                alpha_long.id,
                beta_long.id,
            ]

            # Rescued spaced citation ("Beta Team Notes/plan.md:90") appearing BEFORE a
            # normally retained sibling citation ("b.py:20") preserves global query order
            # (including across "//" and NFD characters) so top_k=1 returns Beta line 90.
            b_src = tmp_path / "src" / "b.py"
            b_l1 = _make_chunk(
                b_src,
                "def b_head():\n    return 1\n",
                start_line=1,
                end_line=5,
                chunk_type=ChunkType.PYTHON_FUNCTION,
                language="python",
            )
            b_l20 = _make_chunk(
                b_src,
                "def b_target():\n    return 20\n",
                start_line=18,
                end_line=25,
                chunk_type=ChunkType.PYTHON_FUNCTION,
                language="python",
            )
            await backend.upsert_chunks([b_l1, b_l20])

            noise_20 = " ".join(
                f"cafe\u0301_{i} n2_{i} n3_{i} n4_{i} Notes/plan.md:10" for i in range(20)
            )
            beta_first_q = f"{noise_20} Beta Team Notes/plan.md:90 b.py:20"
            beta_first_top1 = await backend.bm25_search(beta_first_q, top_k=1)
            assert [h.chunk.id for h in beta_first_top1] == [beta_l90.id]
            beta_first_hits = await backend.bm25_search(beta_first_q, top_k=4)
            assert [
                h.chunk.id for h in beta_first_hits if h.chunk.id in {beta_l90.id, b_l20.id}
            ] == [beta_l90.id, b_l20.id]

            b_first_q = f"{noise_20} b.py:20 Beta Team Notes/plan.md:90"
            b_first_top1 = await backend.bm25_search(b_first_q, top_k=1)
            assert [h.chunk.id for h in b_first_top1] == [b_l20.id]
            b_first_hits = await backend.bm25_search(b_first_q, top_k=4)
            assert [h.chunk.id for h in b_first_hits if h.chunk.id in {beta_l90.id, b_l20.id}] == [
                b_l20.id,
                beta_l90.id,
            ]

            # Thousands of distinct repository paths sharing "My Notes/plan.md" group in O(1)
            # per source without quadratic list-membership degradation.
            from memtomem.storage import sqlite_search_ops as _sso_grp
            from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

            many_q = f"{noise_20} My Notes/plan.md:10"
            cites_many, occs_many = parse_query_citation_occurrences(many_q)

            orig_grp_scan = _sso_grp.scan_spaced_suffix_matches
            grp_scan_calls = 0

            def _count_grp_scan(*args, **kwargs):
                nonlocal grp_scan_calls
                grp_scan_calls += 1
                return orig_grp_scan(*args, **kwargs)

            _sso_grp.scan_spaced_suffix_matches = _count_grp_scan  # type: ignore[assignment]
            try:
                small_shared_srcs = [f"/repos/r_{i}/My Notes/plan.md" for i in range(250)] + [
                    f"/repos/f_{i}/MY NOTES/plan.md" for i in range(250)
                ]
                grp_scan_calls = 0
                _resolve_cited_sources(
                    cites_many.paths,
                    small_shared_srcs,
                    many_q,
                    cites_many.remaining_query,
                    occurrences=occs_many,
                )
                calls_for_500 = grp_scan_calls

                many_shared_srcs = [f"/repos/r_{i}/My Notes/plan.md" for i in range(2500)] + [
                    f"/repos/f_{i}/MY NOTES/plan.md" for i in range(2500)
                ]
                grp_scan_calls = 0
                res_many = _resolve_cited_sources(
                    cites_many.paths,
                    many_shared_srcs,
                    many_q,
                    cites_many.remaining_query,
                    occurrences=occs_many,
                )
                # Pre-grouped suffix index keeps scan count O(unique matching suffixes),
                # invariant between 500 and 5,000 sources.
                assert grp_scan_calls == calls_for_500
                assert grp_scan_calls <= 64
            finally:
                _sso_grp.scan_spaced_suffix_matches = orig_grp_scan  # type: ignore[assignment]
            assert len(res_many.sources_by_cited["My Notes/plan.md"]) == 2500
            assert len(res_many.sources_by_cited["MY NOTES/plan.md"]) == 2500
            assert res_many.pins_by_cited["My Notes/plan.md"] == [(0, "line", (10, 10))]
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_cited_content_leg_exclusion_refill_above_1024(self, tmp_path: Path) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "refill_above_1024.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            pinned_root = tmp_path / "memories" / "pinned"
            excluded_top = _make_chunk(
                pinned_root / "general" / "top_pinned.md",
                "See missing_target.py missing_target.py missing_target.py missing_target.py",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            eligible_notes = [
                _make_chunk(
                    tmp_path / "notes" / f"eligible_{i:04d}.md",
                    f"Reference to missing_target.py item {i}",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                )
                for i in range(1520)
            ]
            await backend.upsert_chunks([excluded_top, *eligible_notes])

            hits = await backend.bm25_search(
                "missing_target.py",
                top_k=1500,
                exclude_source_roots=(pinned_root,),
            )
            assert len(hits) == 1500
            assert all(r.chunk.id != excluded_top.id for r in hits)
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_korean_nfd_and_nfc_spaced_filename_competing_with_bare_filename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import unicodedata as _ud
        from memtomem.storage import sqlite_helpers as _sh
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # Force macOS Unicode form-folding semantics on every CI OS (including Linux).
        monkeypatch.setattr(_sh, "FOLDS_UNICODE_FORMS", True)

        nfc_spaced_name = _ud.normalize("NFC", "팀 plan.md")
        nfc_query = _ud.normalize("NFC", "팀 plan.md")
        nfd_query = _ud.normalize("NFD", "팀 plan.md")
        assert nfc_query != nfd_query

        stored_sources = [f"/repo/{nfc_spaced_name}", "/repo/docs/plan.md"]
        cites_nfc, occs_nfc = parse_query_citation_occurrences(nfc_query)
        res_nfc = _resolve_cited_sources(
            cites_nfc.paths,
            stored_sources,
            nfc_query,
            cites_nfc.remaining_query,
            occurrences=occs_nfc,
        )
        cites_nfd, occs_nfd = parse_query_citation_occurrences(nfd_query)
        res_nfd = _resolve_cited_sources(
            cites_nfd.paths,
            stored_sources,
            nfd_query,
            cites_nfd.remaining_query,
            occurrences=occs_nfd,
        )
        assert res_nfd == res_nfc
        assert nfc_spaced_name in res_nfd.sources_by_cited
        assert "plan.md" in res_nfd.sources_by_cited

        # Also verify rescue raw_end offset alignment under decomposed Hangul Jamo.
        nfd_overflow_q = (
            " ".join(
                f"{_ud.normalize('NFD', '항목')}_{i} a_{i} b_{i} c_{i} Notes/plan.md:10"
                for i in range(20)
            )
            + f" {_ud.normalize('NFD', '베타 팀 Notes/plan.md:90')} b.py:20"
        )
        cites_ov, occs_ov = parse_query_citation_occurrences(nfd_overflow_q)
        res_ov = _resolve_cited_sources(
            cites_ov.paths,
            [f"/repo/{_ud.normalize('NFC', '베타 팀 Notes/plan.md')}", "/repo/b.py"],
            nfd_overflow_q,
            cites_ov.remaining_query,
            occurrences=occs_ov,
        )
        assert list(res_ov.sources_by_cited) == [
            _ud.normalize("NFC", "베타 팀 Notes/plan.md"),
            "b.py",
        ]
        assert res_ov.pins_by_cited[_ud.normalize("NFC", "베타 팀 Notes/plan.md")] == [
            (0, "line", (90, 90))
        ]
        assert res_ov.pins_by_cited["b.py"] == [(1, "line", (20, 20))]

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "korean_nfd_spaced.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            spaced_chunk = _make_chunk(
                Path(f"{tmp_path}/{nfc_spaced_name}"),
                "Korean team plan document",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            bare_chunk = _make_chunk(
                tmp_path / "docs" / "plan.md",
                "General bare plan document",
                chunk_type=ChunkType.MARKDOWN_SECTION,
            )
            await backend.upsert_chunks([spaced_chunk, bare_chunk])

            hits_nfc = await backend.bm25_search(nfc_query, top_k=5)
            hits_nfd = await backend.bm25_search(nfd_query, top_k=5)
            assert [h.chunk.id for h in hits_nfd] == [h.chunk.id for h in hits_nfc]
            assert {h.chunk.id for h in hits_nfd} == {spaced_chunk.id, bare_chunk.id}
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_overflow_recovery_respects_citation_boundaries_for_adjacent_filenames(
        self, tmp_path: Path
    ) -> None:
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 16 distinct citations starting with "a.py b.py:10", while an unrelated
        # spaced file "/repo/a.py b.py" is also indexed. Recovery must respect the
        # parser's citation boundary after "a.py" so "/repo/a.py b.py" is never
        # synthesized, never steals ":10", and never displaces the 16th citation.
        tail_files = [f"c{i}.py" for i in range(3, 17)]
        adj_query = "a.py b.py:10 " + " ".join(tail_files)
        cites_adj, occs_adj = parse_query_citation_occurrences(adj_query)
        assert len(cites_adj.paths) == 16

        indexed_sources = [
            "/repo/a.py",
            "/repo/b.py",
            "/repo/a.py b.py",
            *(f"/repo/{name}" for name in tail_files),
        ]
        res_adj = _resolve_cited_sources(
            cites_adj.paths,
            indexed_sources,
            adj_query,
            cites_adj.remaining_query,
            occurrences=occs_adj,
        )
        assert "a.py b.py" not in res_adj.sources_by_cited
        assert list(res_adj.sources_by_cited) == ["a.py", "b.py", *tail_files]
        assert res_adj.pins_by_cited == {"b.py": [(0, "line", (10, 10))]}

        # Symbol tail on an earlier citation ("a.py::Alpha plan.md:10") also cannot
        # bleed across the citation boundary to synthesize "/repo/Alpha plan.md".
        sym_adj_query = "a.py::Alpha plan.md:10 " + " ".join(tail_files)
        cites_sa, occs_sa = parse_query_citation_occurrences(sym_adj_query)
        res_sa = _resolve_cited_sources(
            cites_sa.paths,
            [
                "/repo/a.py",
                "/repo/plan.md",
                "/repo/Alpha plan.md",
                *(f"/repo/{name}" for name in tail_files),
            ],
            sym_adj_query,
            cites_sa.remaining_query,
            occurrences=occs_sa,
        )
        assert "Alpha plan.md" not in res_sa.sources_by_cited
        assert list(res_sa.sources_by_cited) == ["a.py", "plan.md", *tail_files]
        assert res_sa.pins_by_cited == {
            "a.py": [(0, "sym", ("Alpha",))],
            "plan.md": [(1, "line", (10, 10))],
        }

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "adj_window_bounds.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            a_chunk = _make_chunk(tmp_path / "a.py", "def a_fn():\n    return 1\n")
            b_l1 = _make_chunk(
                tmp_path / "b.py", "def b_head():\n    return 1\n", start_line=1, end_line=5
            )
            b_l10 = _make_chunk(
                tmp_path / "b.py", "def b_ten():\n    return 10\n", start_line=8, end_line=15
            )
            fake_spaced_chunk = _make_chunk(
                tmp_path / "a.py b.py",
                "def fake_spaced():\n    return 999\n",
                start_line=8,
                end_line=15,
            )
            tail_chunks = [
                _make_chunk(tmp_path / name, f"def fn_{idx}():\n    return {idx}\n")
                for idx, name in enumerate(tail_files, start=3)
            ]
            await backend.upsert_chunks([a_chunk, b_l1, b_l10, fake_spaced_chunk, *tail_chunks])

            hits = await backend.bm25_search(adj_query, top_k=16)
            hit_ids = {h.chunk.id for h in hits}
            assert hits[0].chunk.id == b_l10.id
            assert fake_spaced_chunk.id not in hit_ids
            assert tail_chunks[-1].id in hit_ids
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_primary_slot_reserved_per_parsed_path_before_ambiguous_alternatives(
        self, tmp_path: Path
    ) -> None:
        from memtomem.storage.sqlite_helpers import (
            parse_query_citation_occurrences,
            prepare_windowed_spaced_query,
        )

        # 1) 16 distinct parsed paths where #1 ("Alpha plan.md") matches both
        # "/repo/plan.md" and "/repo/Alpha plan.md" (17 candidate targets) and #16
        # ("c14.py:90") carries a line pin. Pass 1 must reserve one primary slot per
        # parsed path so "Alpha plan.md" never evicts "c14.py" or drops ":90".
        mid_files = [f"c{i}.py" for i in range(14)]
        q16 = "Alpha plan.md " + " ".join(mid_files) + " c14.py:90"
        cites16, occs16 = parse_query_citation_occurrences(q16)
        assert len(cites16.paths) == 16

        base_sources = [
            "/repo/plan.md",
            "/repo/Alpha plan.md",
            *(f"/repo/{name}" for name in mid_files),
            "/repo/c14.py",
        ]
        res16 = _resolve_cited_sources(
            cites16.paths,
            base_sources,
            q16,
            cites16.remaining_query,
            occurrences=occs16,
        )
        assert list(res16.sources_by_cited) == ["plan.md", *mid_files, "c14.py"]
        assert res16.pins_by_cited == {"c14.py": [(0, "line", (90, 90))]}
        assert res16.clear_remaining_query is False

        # 2) With 15 parsed paths (16 total candidate targets), Pass 2 admits
        # "Alpha plan.md" in its natural query order right after "plan.md".
        q15 = "Alpha plan.md " + " ".join(mid_files)
        cites15, occs15 = parse_query_citation_occurrences(q15)
        assert len(cites15.paths) == 15
        res15 = _resolve_cited_sources(
            cites15.paths,
            base_sources,
            q15,
            cites15.remaining_query,
            occurrences=occs15,
        )
        assert list(res15.sources_by_cited) == ["plan.md", "Alpha plan.md", *mid_files]

        # 3) Slash-spaced "My Notes/plan.md" with "/repo/Notes/plan.md" bare fallback
        # + 15 distinct files ending in "c14.py:90": primary slash-spaced target and
        # "c14.py:90" are both preserved while secondary bare fallback is deferred.
        q_slash16 = "My Notes/plan.md " + " ".join(mid_files) + " c14.py:90"
        cites_s16, occs_s16 = parse_query_citation_occurrences(q_slash16)
        res_s16 = _resolve_cited_sources(
            cites_s16.paths,
            [
                "/repo/My Notes/plan.md",
                "/repo/Notes/plan.md",
                *(f"/repo/{name}" for name in mid_files),
                "/repo/c14.py",
            ],
            q_slash16,
            cites_s16.remaining_query,
            occurrences=occs_s16,
        )
        assert list(res_s16.sources_by_cited) == ["My Notes/plan.md", *mid_files, "c14.py"]
        assert res_s16.pins_by_cited == {"c14.py": [(0, "line", (90, 90))]}

        # 4) Two distinct spaced occurrences sharing parsed path "Notes/plan.md" +
        # 15 distinct files ending in "c14.py:90": "c14.py:90" still keeps its slot,
        # and clear_remaining_query stays False because "UniqueToken Notes/plan.md"
        # could not be admitted under the 16-target cap.
        q_two_spaced = (
            "My Notes/plan.md UniqueToken Notes/plan.md " + " ".join(mid_files) + " c14.py:90"
        )
        cites_ts, occs_ts = parse_query_citation_occurrences(q_two_spaced)
        res_ts = _resolve_cited_sources(
            cites_ts.paths,
            [
                "/repo/My Notes/plan.md",
                "/repo/UniqueToken Notes/plan.md",
                *(f"/repo/{name}" for name in mid_files),
                "/repo/c14.py",
            ],
            q_two_spaced,
            cites_ts.remaining_query,
            occurrences=occs_ts,
        )
        assert list(res_ts.sources_by_cited) == ["My Notes/plan.md", *mid_files, "c14.py"]
        assert res_ts.pins_by_cited == {"c14.py": [(0, "line", (90, 90))]}
        assert res_ts.clear_remaining_query is False

        # 5) Earlier unpinned "Alpha plan.md" + later pinned "Beta plan.md:80" +
        # 15 distinct files ending in "c14.py:90": Pass 1 picks the pinned primary
        # target "Beta plan.md" for parsed path "plan.md", preserving both pins.
        q_pin_rep = "Alpha plan.md Beta plan.md:80 " + " ".join(mid_files) + " c14.py:90"
        cites_pr, occs_pr = parse_query_citation_occurrences(q_pin_rep)
        res_pr = _resolve_cited_sources(
            cites_pr.paths,
            [*base_sources, "/repo/Beta plan.md"],
            q_pin_rep,
            cites_pr.remaining_query,
            occurrences=occs_pr,
        )
        assert list(res_pr.sources_by_cited) == ["Beta plan.md", *mid_files, "c14.py"]
        assert res_pr.pins_by_cited == {
            "Beta plan.md": [(0, "line", (80, 80))],
            "c14.py": [(1, "line", (90, 90))],
        }

        # 6) Shared citation validator keeps parse_query_citation_occurrences and
        # prepare_windowed_spaced_query boundaries strictly aligned across URLs,
        # file: prefixes, emphasis wrappers, invalid paths, and NFC/NFD postpositions.
        parity_q = (
            "https://example.com/fake.py ../secret.py dev@foo.py "
            "file:`a.py`를 **b.py:10** d.py:20\u1105\u1173\u11af *c.py::Sym*"
        )
        cites_p, occs_p = parse_query_citation_occurrences(parity_q)
        assert cites_p.paths == ("a.py", "b.py", "d.py", "c.py")
        prep_p, valid_ends_p = prepare_windowed_spaced_query(parity_q)
        assert set(valid_ends_p) == {"a.py", "b.py", "d.py", "c.py"}
        assert prep_p.norm_query.count("\x00") == 4
        assert [occ.query_pos for occ in occs_p] == [
            next(iter(valid_ends_p["a.py"])),
            next(iter(valid_ends_p["b.py"])),
            next(iter(valid_ends_p["d.py"])),
            next(iter(valid_ends_p["c.py"])),
        ]

        # End-to-end BM25 search on the 16-path boundary: c14.py:90 ranks #1.
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "primary_slot_16_boundary.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            plan_bare = _make_chunk(tmp_path / "plan.md", "# Bare Plan\noverview\n")
            plan_alpha = _make_chunk(tmp_path / "Alpha plan.md", "# Alpha Plan\ndetails\n")
            mid_chunks = [
                _make_chunk(tmp_path / name, f"def mid_{idx}():\n    return {idx}\n")
                for idx, name in enumerate(mid_files)
            ]
            c14_head = _make_chunk(
                tmp_path / "c14.py",
                "def c14_head():\n    return 1\n",
                start_line=1,
                end_line=5,
            )
            c14_l90 = _make_chunk(
                tmp_path / "c14.py",
                "def c14_target():\n    return 90\n",
                start_line=85,
                end_line=95,
            )
            await backend.upsert_chunks([plan_bare, plan_alpha, *mid_chunks, c14_head, c14_l90])

            hits16 = await backend.bm25_search(q16, top_k=16)
            assert hits16[0].chunk.id == c14_l90.id
            hit16_ids = {h.chunk.id for h in hits16}
            assert plan_bare.id in hit16_ids
            assert c14_l90.id in hit16_ids
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_delimiter_dedup_url_masking_and_exact_vs_folded_target_isolation(
        self, tmp_path: Path
    ) -> None:
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 1) Occurrence deduplication preserves delimiter-separated bare citations
        # alongside spaced filename citations in BOTH orders (backticks, bold/italic,
        # file:, @, ./, ~/, leading /, and double-space boundaries).
        both_indexed = ["/r/plan.md", "/r/My plan.md"]
        for wrapped_ref in (
            "My `plan.md:10`",
            "My **plan.md:10**",
            "My *plan.md:10*",
            "My file:plan.md:10",
            "My @plan.md:10",
            "My ./plan.md:10",
            "My ~/plan.md:10",
            "My /plan.md:10",
            "My  plan.md:10",
        ):
            for q_delim in (
                f"{wrapped_ref} My plan.md:10",
                f"My plan.md:10 {wrapped_ref}",
            ):
                c_d, occs_d = parse_query_citation_occurrences(q_delim)
                assert len(occs_d) == 2, q_delim
                res_d = _resolve_cited_sources(
                    c_d.paths,
                    both_indexed,
                    q_delim,
                    c_d.remaining_query,
                    occurrences=occs_d,
                )
                assert res_d.sources_by_cited["plan.md"] == ["/r/plan.md"], q_delim
                assert res_d.sources_by_cited["My plan.md"] == ["/r/My plan.md"], q_delim
                assert [rng for _, _, rng in res_d.pins_by_cited["plan.md"]] == [(10, 10)], q_delim
                assert [rng for _, _, rng in res_d.pins_by_cited["My plan.md"]] == [(10, 10)], (
                    q_delim
                )

        # Also survives after >= 16 distinct earlier noise prefixes on plan.md.
        noise16 = " ".join(f"Noise{i} plan.md" for i in range(16))
        for q_overflow_delim in (
            f"{noise16} My `plan.md:10` My plan.md:10",
            f"{noise16} My plan.md:10 My `plan.md:10`",
        ):
            c_od, occs_od = parse_query_citation_occurrences(q_overflow_delim)
            res_od = _resolve_cited_sources(
                c_od.paths,
                both_indexed,
                q_overflow_delim,
                c_od.remaining_query,
                occurrences=occs_od,
            )
            assert [rng for _, _, rng in res_od.pins_by_cited["plan.md"]] == [(10, 10)]
            assert [rng for _, _, rng in res_od.pins_by_cited["My plan.md"]] == [(10, 10)]

        # 2) Primary spaced matching masks URL text identically to citation parsing
        # and overflow recovery: "https://example.org/?q=My plan.md:90" never
        # assigns line 90 (or resolves) to "/r/My plan.md" from words inside a URL.
        url_q = "https://example.org/?q=My plan.md:90"
        c_url, occs_url = parse_query_citation_occurrences(url_q)
        assert c_url.paths == ("plan.md",)

        res_url_spaced_only = _resolve_cited_sources(
            c_url.paths,
            ["/r/My plan.md"],
            url_q,
            c_url.remaining_query,
            occurrences=occs_url,
        )
        assert res_url_spaced_only.sources_by_cited == {}
        assert res_url_spaced_only.pins_by_cited == {}

        res_url_both = _resolve_cited_sources(
            c_url.paths,
            both_indexed,
            url_q,
            c_url.remaining_query,
            occurrences=occs_url,
        )
        assert res_url_both.sources_by_cited == {"plan.md": ["/r/plan.md"]}
        assert res_url_both.pins_by_cited == {"plan.md": [(0, "line", (90, 90))]}

        # Direct call with occurrences=None also masks URLs in raw_query.
        res_url_no_occs = _resolve_cited_sources(
            c_url.paths,
            both_indexed,
            url_q,
            c_url.remaining_query,
            occurrences=None,
        )
        assert res_url_no_occs.sources_by_cited == {"plan.md": ["/r/plan.md"]}

        # 3) Exact and caseless target candidate groups stay strictly isolated
        # across occurrences in every order and casing ("My plan.md" vs "my plan.md").
        case_pair = ["/r/My plan.md", "/r/my plan.md"]
        for exact_cite, exact_src, other_src in (
            ("My plan.md:10", "/r/My plan.md", "/r/my plan.md"),
            ("my plan.md:10", "/r/my plan.md", "/r/My plan.md"),
        ):
            for q_case in (
                f"{exact_cite} MY plan.md:90",
                f"MY plan.md:90 {exact_cite}",
                f"{exact_cite} MY plan.md:90 " + " ".join(f"c{i}.py" for i in range(14)),
            ):
                c_cs, occs_cs = parse_query_citation_occurrences(q_case)
                res_cs = _resolve_cited_sources(
                    c_cs.paths,
                    [*case_pair, *(f"/r/c{i}.py" for i in range(14))],
                    q_case,
                    c_cs.remaining_query,
                    occurrences=occs_cs,
                )
                for key, srcs in res_cs.sources_by_cited.items():
                    key_ranges = [rng for _, _, rng in res_cs.pins_by_cited.get(key, ())]
                    if (10, 10) in key_ranges:
                        assert srcs == [exact_src], (q_case, key, srcs)
                        assert other_src not in srcs, (q_case, key, srcs)
                    if (90, 90) in key_ranges:
                        assert set(srcs) == set(case_pair), (q_case, key, srcs)

        # End-to-end BM25 verification for all three scenarios.
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "delim_url_case_isolation.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            bare_l1 = _make_chunk("/virtual/r/plan.md", "# Bare head\n", start_line=1, end_line=5)
            bare_l10 = _make_chunk(
                "/virtual/r/plan.md", "# Bare line 10\n", start_line=8, end_line=12
            )
            bare_l90 = _make_chunk(
                "/virtual/r/plan.md", "# Bare line 90\n", start_line=88, end_line=92
            )
            # Uppercase "/virtual/r/My plan.md" intentionally has NO line 10 chunk
            # (only lines 1..5 and 88..92), while lowercase "/virtual/r/my plan.md"
            # DOES have a decoy line 10 chunk (lines 8..12) and line 90 (88..92).
            upper_l1 = _make_chunk(
                "/virtual/r/My plan.md", "# Upper head\n", start_line=1, end_line=5
            )
            upper_l90 = _make_chunk(
                "/virtual/r/My plan.md", "# Upper line 90\n", start_line=88, end_line=92
            )
            lower_l1 = _make_chunk(
                "/virtual/r/my plan.md", "# Lower head\n", start_line=1, end_line=5
            )
            lower_l10_decoy = _make_chunk(
                "/virtual/r/my plan.md", "# Lower decoy line 10\n", start_line=8, end_line=12
            )
            lower_l90 = _make_chunk(
                "/virtual/r/my plan.md", "# Lower line 90\n", start_line=88, end_line=92
            )
            # One call per file, as the indexer does: on Windows the two
            # spellings are equal ``Path`` keys, and one call would store both
            # files under the first spelling.
            for of_one_file in (
                [bare_l1, bare_l10, bare_l90],
                [upper_l1, upper_l90],
                [lower_l1, lower_l10_decoy, lower_l90],
            ):
                await backend.upsert_chunks(of_one_file)

            # Major 3 E2E: "My plan.md:10 MY plan.md:90" must NEVER promote
            # lower_l10_decoy (from lowercase "/virtual/r/my plan.md") via the
            # exact "My plan.md:10" pin; tier-0 line-90 ranks #1 and decoy line-10
            # is absent from top-4 results.
            for q_e2e_case in ("My plan.md:10 MY plan.md:90", "MY plan.md:90 My plan.md:10"):
                hits_case = await backend.bm25_search(q_e2e_case, top_k=4)
                assert hits_case[0].chunk.id in {upper_l90.id, lower_l90.id}, q_e2e_case
                assert lower_l10_decoy.id not in {h.chunk.id for h in hits_case}, q_e2e_case

            # Major 2 E2E: URL query parameter "?q=My" before "plan.md:90" pins
            # bare "/virtual/r/plan.md" line 90, never "/virtual/r/My plan.md".
            hits_url = await backend.bm25_search("https://example.org/?q=My plan.md:90", top_k=3)
            assert hits_url[0].chunk.id == bare_l90.id
            assert {h.chunk.metadata.source_file.name for h in hits_url} == {"plan.md"}

            # Add upper_l10 with start_line=10 (> lower_l10_decoy's start_line=8 so
            # SQLite ORDER BY start_line would pick lower_l10_decoy if merged):
            # Major 3 still picks upper_l10 (never lower_l10_decoy), and Major 1
            # promotes both bare_l10 and upper_l10 in either delimiter order.
            upper_l10 = _make_chunk(
                "/virtual/r/My plan.md", "# Upper line 10\n", start_line=10, end_line=12
            )
            await backend.upsert_chunks([upper_l10])
            for q_e2e_case2 in ("My plan.md:10 MY plan.md:90", "MY plan.md:90 My plan.md:10"):
                hits_case2 = await backend.bm25_search(q_e2e_case2, top_k=4)
                top2_case2 = {hits_case2[0].chunk.id, hits_case2[1].chunk.id}
                assert upper_l10.id in top2_case2, q_e2e_case2
                assert lower_l10_decoy.id not in top2_case2, q_e2e_case2

            for q_e2e_delim in (
                "My `plan.md:10` My plan.md:10",
                "My plan.md:10 My `plan.md:10`",
            ):
                hits_delim = await backend.bm25_search(q_e2e_delim, top_k=4)
                delim_ids = [h.chunk.id for h in hits_delim]
                assert bare_l10.id in delim_ids[:3], q_e2e_delim
                assert upper_l10.id in delim_ids[:3], q_e2e_delim
        finally:
            await backend.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path_fallback", [True, False])
    async def test_ordinary_bm25_honors_as_of_and_exclude_roots_before_truncation_and_wrapped_spaced_prefix(
        self, tmp_path: Path, path_fallback: bool
    ) -> None:
        from dataclasses import replace as dc_replace

        from memtomem.config import SearchConfig, SessionSummaryConfig
        from memtomem.search.pipeline import SearchPipeline
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 1) Fully wrapped spaced filenames clear remaining query tokens so
        # citation wrappers never trigger unrelated OR content fallback hits.
        for wrapped_spaced in (
            "`My plan.md:10`",
            "``My plan.md:10``",
            "**My plan.md:10**",
            "*My plan.md:10*",
            '"My plan.md:10"',
            "'My plan.md:10'",
            "(My plan.md:10)",
            "[My plan.md:10]",
            "<My plan.md:10>",
            "@My plan.md:10",
            "(`My plan.md:10`)",
            "`My (2026) Notes/plan.md:10`",
        ):
            c_ws, occs_ws = parse_query_citation_occurrences(wrapped_spaced)
            res_ws = _resolve_cited_sources(
                c_ws.paths,
                ["/r/My plan.md", "/r/My (2026) Notes/plan.md"],
                wrapped_spaced,
                c_ws.remaining_query,
                occurrences=occs_ws,
            )
            assert res_ws.clear_remaining_query is True, wrapped_spaced

        for prose_plus_wrapped in (
            "fix `My plan.md:10`",
            "note:My plan.md:10",
            "user@host My plan.md:10",
        ):
            c_pw, occs_pw = parse_query_citation_occurrences(prose_plus_wrapped)
            res_pw = _resolve_cited_sources(
                c_pw.paths,
                ["/r/My plan.md"],
                prose_plus_wrapped,
                c_pw.remaining_query,
                occurrences=occs_pw,
            )
            assert res_pw.clear_remaining_query is False, prose_plus_wrapped

        # 2) Direct ordinary bm25_search (under both bm25_path_fallback=True and
        # bm25_path_fallback=False) enforces explicit as_of_unix and
        # exclude_source_roots BEFORE LIMIT truncation, and summary lookup
        # never consumes expired or excluded summary rows.
        excl_root = tmp_path / f"excluded_{path_fallback}"
        keep_root = tmp_path / f"eligible_{path_fallback}"
        excl_root.mkdir()
        keep_root.mkdir()

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / f"ord_bm25_filters_{path_fallback}.db"),
            dimension=0,
            fts_tokenizer="unicode61",
            bm25_path_fallback=path_fallback,
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            # 6 high-frequency expired chunks + 6 high-frequency excluded chunks
            # that would crowd out top_k=1 if filtered after LIMIT.
            for idx in range(6):
                exp_c = _make_chunk(
                    keep_root / f"expired_{idx}.md",
                    "budget budget budget budget forecast\n",
                )
                exp_c = dc_replace(
                    exp_c,
                    metadata=dc_replace(exp_c.metadata, valid_from_unix=500, valid_to_unix=1000),
                )
                chunks.append(exp_c)

                excl_c = _make_chunk(
                    excl_root / f"excluded_{idx}.md",
                    "budget budget budget budget forecast\n",
                )
                excl_c = dc_replace(
                    excl_c,
                    metadata=dc_replace(excl_c.metadata, valid_from_unix=1000, valid_to_unix=2000),
                )
                chunks.append(excl_c)

            eligible_c = _make_chunk(
                keep_root / "active_budget.md",
                "budget summary active forecast note\n",
            )
            eligible_c = dc_replace(
                eligible_c,
                metadata=dc_replace(eligible_c.metadata, valid_from_unix=1200, valid_to_unix=2000),
            )
            chunks.append(eligible_c)

            # Stem fallback check (when path_fallback=True): excluded stem never hides eligible stem.
            excl_stem = _make_chunk(excl_root / "uniquestemtarget.py", "def noop():\n    pass\n")
            keep_stem = _make_chunk(keep_root / "uniquestemtarget.py", "def active():\n    pass\n")
            chunks.extend([excl_stem, keep_stem])

            # Wrapped spaced filename E2E chunks (when path_fallback=True):
            spaced_l1 = _make_chunk(
                keep_root / "My plan.md", "# Header\n", start_line=1, end_line=4
            )
            spaced_l10 = _make_chunk(
                keep_root / "My plan.md", "# Target line 10\n", start_line=8, end_line=12
            )
            unrelated_my = _make_chunk(
                keep_root / "unrelated_topic.md",
                "My unrelated topic without citing any file at all\n",
            )
            chunks.extend([spaced_l1, spaced_l10, unrelated_my])

            # Session-summary archive rows: expired & excluded summaries outrank valid summary.
            bad_target_c = _make_chunk(keep_root / "wrong_target.py", "def wrong():\n    pass\n")
            good_target_c = _make_chunk(keep_root / "right_target.py", "def right():\n    pass\n")
            exp_sum = _make_chunk(keep_root / "sum_expired.md", "budget budget budget summary\n")
            exp_sum = dc_replace(
                exp_sum,
                metadata=dc_replace(
                    exp_sum.metadata,
                    namespace="archive:session:exp",
                    valid_to_unix=1000,
                ),
            )

            excl_sum = _make_chunk(excl_root / "sum_excluded.md", "budget budget budget summary\n")
            excl_sum = dc_replace(
                excl_sum,
                metadata=dc_replace(
                    excl_sum.metadata,
                    namespace="archive:session:excl",
                    valid_from_unix=1000,
                    valid_to_unix=2000,
                ),
            )

            good_sum = _make_chunk(keep_root / "sum_valid.md", "budget summary\n")
            good_sum = dc_replace(
                good_sum,
                metadata=dc_replace(
                    good_sum.metadata,
                    namespace="archive:session:good",
                    valid_from_unix=1200,
                    valid_to_unix=2000,
                ),
            )
            chunks.extend([bad_target_c, good_target_c, exp_sum, excl_sum, good_sum])
            await backend.upsert_chunks(chunks)
            await backend.add_chunk_link(exp_sum.id, bad_target_c.id, "summarizes", "default")
            await backend.add_chunk_link(excl_sum.id, bad_target_c.id, "summarizes", "default")
            await backend.add_chunk_link(good_sum.id, good_target_c.id, "summarizes", "default")

            # Ordinary query under both path_fallback=True and path_fallback=False:
            ord_hits = await backend.bm25_search(
                "forecast",
                top_k=1,
                as_of_unix=1500,
                exclude_source_roots=(excl_root,),
            )
            assert [h.chunk.id for h in ord_hits] == [eligible_c.id]

            # When path_fallback=False, even citation-shaped queries run through
            # the ordinary branch and must still honor as_of_unix + exclude_source_roots.
            if not path_fallback:
                no_fb_cite_hits = await backend.bm25_search(
                    "forecast active_budget.md",
                    top_k=1,
                    as_of_unix=1500,
                    exclude_source_roots=(excl_root,),
                )
                assert [h.chunk.id for h in no_fb_cite_hits] == [eligible_c.id]
            else:
                stem_hits = await backend.bm25_search(
                    "uniquestemtarget",
                    top_k=1,
                    exclude_source_roots=(excl_root,),
                )
                assert [h.chunk.id for h in stem_hits] == [keep_stem.id]

                wrapped_hits = await backend.bm25_search("`My plan.md:10`", top_k=5)
                assert wrapped_hits[0].chunk.id == spaced_l10.id
                assert unrelated_my.id not in {h.chunk.id for h in wrapped_hits}

            class _NoopEmbedder:
                dimension = 0
                model_name = "none"

                async def embed_query(self, query: str) -> list[float]:
                    return []

            pipeline = SearchPipeline(
                storage=backend,
                embedder=_NoopEmbedder(),  # type: ignore[arg-type]
                config=SearchConfig(enable_bm25=True, enable_dense=False),
                session_summary_config=SessionSummaryConfig(
                    expansion_lookup_top_k=1,
                    expansion_score_threshold=0.0,
                ),
            )
            boost_srcs = await pipeline._session_summary_boost_sources(
                "budget",
                as_of_unix=1500,
                exclude_source_roots=(excl_root,),
            )
            assert boost_srcs == {str(good_target_c.metadata.source_file)}
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_bare_path_line_and_symbol_pins_survive_prefix_saturation(
        self, tmp_path: Path
    ) -> None:
        from memtomem.storage import sqlite_helpers
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 1) After 16 distinct prefixes citing plan.md:10, a subsequent "see plan.md:90"
        # has an unseen prefix tail and ONLY bare "/r/plan.md" is indexed (so spaced
        # overflow recovery does not run). Both line pins must survive.
        q_line = " ".join(f"w{i} plan.md:10" for i in range(16)) + " see plan.md:90"
        c_ln, occs_ln = parse_query_citation_occurrences(q_line)
        assert c_ln.line_ranges == (("plan.md", 10, 10), ("plan.md", 90, 90))
        res_ln = _resolve_cited_sources(
            c_ln.paths,
            ["/r/plan.md"],
            q_line,
            c_ln.remaining_query,
            occurrences=occs_ln,
        )
        assert res_ln.sources_by_cited == {"plan.md": ["/r/plan.md"]}
        assert res_ln.pins_by_cited == {"plan.md": [(0, "line", (10, 10)), (1, "line", (90, 90))]}

        # Up to MAX_QUERY_CITED_PINS (16) distinct line pins survive even when
        # each arrives behind a brand-new prefix after 20 earlier prefixes.
        q_line_16 = (
            " ".join(f"w{i} plan.md:10" for i in range(20))
            + " "
            + " ".join(f"u{k} plan.md:{100 + k}" for k in range(15))
        )
        c_l16, occs_l16 = parse_query_citation_occurrences(q_line_16)
        res_l16 = _resolve_cited_sources(
            c_l16.paths,
            ["/r/plan.md"],
            q_line_16,
            c_l16.remaining_query,
            occurrences=occs_l16,
        )
        assert len(res_l16.pins_by_cited["plan.md"]) == sqlite_helpers.MAX_QUERY_CITED_PINS
        assert [rng for _, _, rng in res_l16.pins_by_cited["plan.md"]] == [
            (10, 10),
            *((100 + k, 100 + k) for k in range(15)),
        ]

        # 2) Same guarantee for symbol pins and mixed line + symbol pins with
        # only bare "/r/plan.py" indexed.
        q_sym = " ".join(f"w{i} plan.py::Alpha" for i in range(16)) + " see plan.py::Beta"
        c_sy, occs_sy = parse_query_citation_occurrences(q_sym)
        assert c_sy.symbols == (("plan.py", ("Alpha",)), ("plan.py", ("Beta",)))
        res_sy = _resolve_cited_sources(
            c_sy.paths,
            ["/r/plan.py"],
            q_sym,
            c_sy.remaining_query,
            occurrences=occs_sy,
        )
        assert res_sy.pins_by_cited == {"plan.py": [(0, "sym", ("Alpha",)), (1, "sym", ("Beta",))]}

        q_mixed = (
            " ".join(f"w{i} plan.py:10" for i in range(16)) + " see plan.py:90 call plan.py::Beta"
        )
        c_mx, occs_mx = parse_query_citation_occurrences(q_mixed)
        res_mx = _resolve_cited_sources(
            c_mx.paths,
            ["/r/plan.py"],
            q_mixed,
            c_mx.remaining_query,
            occurrences=occs_mx,
        )
        assert res_mx.pins_by_cited == {
            "plan.py": [
                (0, "line", (10, 10)),
                (1, "line", (90, 90)),
                (2, "sym", ("Beta",)),
            ]
        }

        # 3) End-to-end BM25 verification for both line and symbol pins on a bare file.
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "bare_pin_prefix_saturation.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            head_c = _make_chunk(
                "/virtual/r/plan.py",
                "def head_helper():\n    return 0\n",
                start_line=1,
                end_line=5,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            alpha_l10 = _make_chunk(
                "/virtual/r/plan.py",
                "def Alpha():\n    return 10\n",
                start_line=8,
                end_line=12,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            mid_c = _make_chunk(
                "/virtual/r/plan.py",
                "def middle_helper():\n    return 50\n",
                start_line=40,
                end_line=45,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            beta_l90 = _make_chunk(
                "/virtual/r/plan.py",
                "def Beta():\n    return 90\n",
                start_line=88,
                end_line=92,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            await backend.upsert_chunks([head_c, alpha_l10, mid_c, beta_l90])

            q_e2e_line = " ".join(f"w{i} plan.py:10" for i in range(16)) + " see plan.py:90"
            hits_ln = await backend.bm25_search(q_e2e_line, top_k=2)
            assert {h.chunk.id for h in hits_ln} == {alpha_l10.id, beta_l90.id}

            hits_sy = await backend.bm25_search(q_sym, top_k=2)
            assert {h.chunk.id for h in hits_sy} == {alpha_l10.id, beta_l90.id}
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_spaced_citation_left_continuation_boundaries_and_exact_pin_repeat_counts(
        self, tmp_path: Path
    ) -> None:
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 1) Exact duplicate repeat_count attribution tracks the complete occurrence
        # key (prefix, path, line_range, sym_parts), never charging a later pin's
        # duplicate to an earlier pin sharing the same (prefix, path).
        _c_rep, occs_rep = parse_query_citation_occurrences("plan.md:10 plan.md:20 plan.md:20")
        assert [(o.line_range, o.repeat_count) for o in occs_rep] == [
            ((10, 10), 1),
            ((20, 20), 2),
        ]

        c_sp_rep, occs_sp_rep = parse_query_citation_occurrences(
            "My plan.md:10 My plan.md:20 My plan.md:20"
        )
        assert [(o.line_range, o.repeat_count) for o in occs_sp_rep] == [
            ((10, 10), 1),
            ((20, 20), 2),
        ]
        res_sp_rep = _resolve_cited_sources(
            c_sp_rep.paths,
            ["/r/My plan.md"],
            "My plan.md:10 My plan.md:20 My plan.md:20",
            c_sp_rep.remaining_query,
            occurrences=occs_sp_rep,
        )
        assert res_sp_rep.clear_remaining_query is True

        _c_sym_rep, occs_sym_rep = parse_query_citation_occurrences(
            "plan.py::Alpha plan.py::Beta plan.py::Beta plan.py::Alpha"
        )
        assert [(o.sym_parts, o.repeat_count) for o in occs_sym_rep] == [
            (("Alpha",), 2),
            (("Beta",), 2),
        ]

        # 2) Filename-continuation characters before a spaced suffix never match a
        # shorter indexed spaced path in either normal or overflow resolution.
        only_beta = ["/r/Beta Team Notes/plan.md"]
        noise_overflow = " ".join(f"n{i} Notes/plan.md:10" for i in range(16))
        for invalid_cite in (
            ".Beta Team Notes/plan.md:90",
            "foo.Beta Team Notes/plan.md:90",
            "Other+Beta Team Notes/plan.md:90",
            "+Beta Team Notes/plan.md:90",
            "Other-Beta Team Notes/plan.md:90",
            "Other_Beta Team Notes/plan.md:90",
            "~Beta Team Notes/plan.md:90",
            "$Beta Team Notes/plan.md:90",
            "${VAR}Beta Team Notes/plan.md:90",
            "%Beta Team Notes/plan.md:90",
            "ptr->Beta Team Notes/plan.md:90",
            "user@Beta Team Notes/plan.md:90",
            "Mod::Beta Team Notes/plan.md:90",
            "*Beta Team Notes/plan.md:90",
            "foo*Beta Team Notes/plan.md:90*",
            "../Beta Team Notes/plan.md:90",
            "Other/Beta Team Notes/plan.md:90",
        ):
            # Normal resolution
            c_bad, occs_bad = parse_query_citation_occurrences(invalid_cite)
            res_bad = _resolve_cited_sources(
                c_bad.paths,
                only_beta,
                invalid_cite,
                c_bad.remaining_query,
                occurrences=occs_bad,
            )
            assert res_bad.sources_by_cited == {}, invalid_cite
            assert res_bad.pins_by_cited == {}, invalid_cite

            # Overflow resolution
            ov_q = f"{noise_overflow} {invalid_cite}"
            c_ov, occs_ov = parse_query_citation_occurrences(ov_q)
            res_ov = _resolve_cited_sources(
                c_ov.paths,
                only_beta,
                ov_q,
                c_ov.remaining_query,
                occurrences=occs_ov,
            )
            assert res_ov.sources_by_cited == {}, ov_q
            assert res_ov.pins_by_cited == {}, ov_q

        # Positive controls: valid path prefixes and wrappers DO resolve in both
        # normal and overflow resolution, and genuine indexed dot/+ directories
        # match at their own true left boundary.
        for valid_cite in (
            "Beta Team Notes/plan.md:90",
            "./Beta Team Notes/plan.md:90",
            "~/Beta Team Notes/plan.md:90",
            "/Beta Team Notes/plan.md:90",
            "C:/Beta Team Notes/plan.md:90",
            "file:Beta Team Notes/plan.md:90",
            "@Beta Team Notes/plan.md:90",
            "`Beta Team Notes/plan.md:90`",
            "**Beta Team Notes/plan.md:90**",
            "*Beta Team Notes/plan.md:90*",
        ):
            for q_ok in (valid_cite, f"{noise_overflow} {valid_cite}"):
                c_ok, occs_ok = parse_query_citation_occurrences(q_ok)
                res_ok = _resolve_cited_sources(
                    c_ok.paths,
                    only_beta,
                    q_ok,
                    c_ok.remaining_query,
                    occurrences=occs_ok,
                )
                assert res_ok.sources_by_cited == {
                    "Beta Team Notes/plan.md": ["/r/Beta Team Notes/plan.md"]
                }, q_ok
                assert res_ok.pins_by_cited == {
                    "Beta Team Notes/plan.md": [(0, "line", (90, 90))]
                }, q_ok

        for exact_special, indexed_special in (
            (".Beta Team Notes/plan.md:90", "/r/.Beta Team Notes/plan.md"),
            ("Other+Beta Team Notes/plan.md:90", "/r/Other+Beta Team Notes/plan.md"),
        ):
            c_sp, occs_sp = parse_query_citation_occurrences(exact_special)
            res_sp = _resolve_cited_sources(
                c_sp.paths,
                [indexed_special, "/r/Beta Team Notes/plan.md"],
                exact_special,
                c_sp.remaining_query,
                occurrences=occs_sp,
            )
            expected_key = indexed_special.removeprefix("/r/")
            assert res_sp.sources_by_cited[expected_key] == [indexed_special]
            assert res_sp.pins_by_cited == {expected_key: [(0, "line", (90, 90))]}

        # End-to-end BM25 check: neither ".Beta Team Notes/plan.md:90" nor
        # "Other+Beta Team Notes/plan.md:90" resolves to "/virtual/r/Beta Team Notes/plan.md".
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "left_continuation_boundary.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            beta_l90 = _make_chunk(
                "/virtual/r/Beta Team Notes/plan.md",
                "# Section ninety\nunique_marker_body\n",
                start_line=88,
                end_line=92,
            )
            await backend.upsert_chunks([beta_l90])

            for bad_e2e in (
                ".Beta Team Notes/plan.md:90",
                "Other+Beta Team Notes/plan.md:90",
                f"{noise_overflow} .Beta Team Notes/plan.md:90",
                f"{noise_overflow} Other+Beta Team Notes/plan.md:90",
            ):
                assert await backend.bm25_search(bad_e2e, top_k=5) == [], bad_e2e

            ok_hits = await backend.bm25_search("Beta Team Notes/plan.md:90", top_k=5)
            assert [h.chunk.id for h in ok_hits] == [beta_l90.id]
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_caseless_emphasized_hash_line_pins_single_cursor_exclusion_streaming_and_as_of_none_contract(
        self, tmp_path: Path
    ) -> None:
        from dataclasses import replace as dc_replace

        from memtomem.storage.sqlite_helpers import (
            parse_query_citation_occurrences,
            source_is_excluded,
        )
        from memtomem.storage.sqlite_search_ops import (
            _FTS_CONTENT_COLUMN,
            _fetch_fts_rows_with_exclusion_refill,
        )

        # 1) Case-mismatched Markdown-emphasized spaced citations with #L ranges
        # and ::Symbol suffixes (**MY FILE.py#L42**, *MY FILE.py#L10-L20*,
        # ***MY FILE.py::MyClass.run***) validate boundaries on norm_query after
        # offset mapping so uppercase #L is never lost to casefolding.
        noise16 = " ".join(f"n{i} File.py:1" for i in range(16))
        for q_emph_hash, expected_pin in (
            ("**MY FILE.py#L42**", (0, "line", (42, 42))),
            ("*MY FILE.py#L10-L20*", (0, "line", (10, 20))),
            ("***MY FILE.py::MyClass.run***", (0, "sym", ("MyClass", "run"))),
        ):
            for full_q in (q_emph_hash, f"{noise16} {q_emph_hash}"):
                c_eh, occs_eh = parse_query_citation_occurrences(full_q)
                res_eh = _resolve_cited_sources(
                    c_eh.paths,
                    ["/r/My File.py"],
                    full_q,
                    c_eh.remaining_query,
                    occurrences=occs_eh,
                )
                assert res_eh.sources_by_cited == {"My File.py": ["/r/My File.py"]}, full_q
                if full_q == q_emph_hash:
                    assert res_eh.pins_by_cited == {"My File.py": [expected_pin]}, full_q
                    assert res_eh.clear_remaining_query is True, full_q
                else:
                    pin_payloads = [
                        (kind, payload) for _, kind, payload in res_eh.pins_by_cited["My File.py"]
                    ]
                    assert (expected_pin[1], expected_pin[2]) in pin_payloads, full_q

        # 2) Exclusion refill streams ONE single ordered SQLite cursor across
        # multiple bounded fetchmany batches (query execution count == 1 even
        # across 160 distinct excluded files), and 3) direct bm25_search()
        # as_of_unix=None preserves raw validity round-trip on ordinary queries
        # while preventing expired file shadowing on cited queries.
        excl_root = tmp_path / "bulk_excluded"
        keep_root = tmp_path / "eligible_keep"
        excl_root.mkdir()
        keep_root.mkdir()

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "single_cursor_and_as_of.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            chunks: list[Chunk] = []
            # 160 distinct excluded files outranking 2 eligible files (> 2.5x default
            # batch size 64, and 20x explicit batch_size=8).
            for idx in range(160):
                chunks.append(
                    _make_chunk(
                        excl_root / f"excl_{idx:03d}.md",
                        "streamtoken streamtoken streamtoken streamtoken\n",
                    )
                )
            keep_a = _make_chunk(keep_root / "keep_a.md", "streamtoken streamtoken eligible\n")
            keep_b = _make_chunk(keep_root / "keep_b.md", "streamtoken eligible\n")
            target_py = _make_chunk(keep_root / "target.py", "def target_fn():\n    return 1\n")
            my_file_l1 = _make_chunk(
                keep_root / "My File.py",
                "def head():\n    return 1\n",
                start_line=1,
                end_line=5,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            my_file_l42 = _make_chunk(
                keep_root / "My File.py",
                "def target_42():\n    return 42\n",
                start_line=40,
                end_line=45,
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )

            # Temporal contract chunks:
            expired_raw = _make_chunk(
                keep_root / "raw_policy.md", "legacytemporalmarker raw roundtrip\n"
            )
            expired_raw = dc_replace(
                expired_raw,
                metadata=dc_replace(expired_raw.metadata, valid_from_unix=500, valid_to_unix=1000),
            )
            expired_guide = _make_chunk(keep_root / "old" / "guide.md", "Expired guide v1\n")
            expired_guide = dc_replace(
                expired_guide,
                metadata=dc_replace(
                    expired_guide.metadata, valid_from_unix=500, valid_to_unix=1000
                ),
            )
            active_guide = _make_chunk(keep_root / "docs" / "GUIDE.md", "Active guide v2\n")
            active_guide = dc_replace(
                active_guide,
                metadata=dc_replace(
                    active_guide.metadata, valid_from_unix=1500, valid_to_unix=None
                ),
            )
            chunks.extend(
                [
                    keep_a,
                    keep_b,
                    target_py,
                    my_file_l1,
                    my_file_l42,
                    expired_raw,
                    expired_guide,
                    active_guide,
                ]
            )
            await backend.upsert_chunks(chunks)

            # Major 1 E2E: **MY FILE.py#L42** ranks line-42 chunk #1.
            emph_hits = await backend.bm25_search("**MY FILE.py#L42**", top_k=2)
            assert emph_hits[0].chunk.id == my_file_l42.id

            # Major 2 unit + SQLite trace check across 20+ batches (batch_size=8):
            # chunks_fts MATCH executes ONCE, not once per refill batch.
            norm_excl = (excl_root.resolve(),)
            col_pos = getattr(backend, "_chunk_column_positions", {})
            src_pos = col_pos.get("source_file", 3)
            id_pos = col_pos.get("id", 0)
            async with backend._lease_read_db() as conn:
                executed_fts_sqls: list[str] = []
                conn.set_trace_callback(
                    lambda stmt: (
                        executed_fts_sqls.append(stmt) if "FROM chunks_fts" in stmt else None
                    )
                )
                try:
                    streamed_rows = _fetch_fts_rows_with_exclusion_refill(
                        conn,
                        column=_FTS_CONTENT_COLUMN,
                        body='"streamtoken"',
                        is_source_excluded=lambda s: source_is_excluded(s, norm_excl),
                        filter_clauses="",
                        tie_break="c.scope",
                        filter_params=[],
                        src_pos=src_pos,
                        top_k=2,
                        batch_size=8,
                    )
                finally:
                    conn.set_trace_callback(None)
            assert len(executed_fts_sqls) == 1
            assert [str(r[id_pos]) for r in streamed_rows] == [
                str(keep_a.id),
                str(keep_b.id),
            ]

            # Major 2 E2E on both ordinary and cited BM25 paths across 160 excluded files:
            e2e_fts_sqls: list[str] = []
            for rconn in backend._read_pool:
                rconn.set_trace_callback(
                    lambda stmt: e2e_fts_sqls.append(stmt) if "FROM chunks_fts" in stmt else None
                )
            try:
                ord_stream_hits = await backend.bm25_search(
                    "streamtoken",
                    top_k=2,
                    exclude_source_roots=(excl_root,),
                )
                assert [h.chunk.id for h in ord_stream_hits] == [keep_a.id, keep_b.id]
                assert len(e2e_fts_sqls) == 1

                e2e_fts_sqls.clear()
                cited_stream_hits = await backend.bm25_search(
                    "streamtoken target.py",
                    top_k=3,
                    exclude_source_roots=(excl_root,),
                )
                cited_ids = [h.chunk.id for h in cited_stream_hits]
                assert target_py.id in cited_ids
                assert keep_a.id in cited_ids
                # Exactly 3 constant FTS queries (1 content AND + 1 content OR
                # streaming all 160 excluded files in one cursor + 1 cited-file
                # FTS query), independent of excluded-file count.
                assert len(e2e_fts_sqls) == 3
            finally:
                for rconn in backend._read_pool:
                    rconn.set_trace_callback(None)

            # Minor 1: Direct bm25_search() temporal contract on both branches:
            # - Ordinary query with as_of_unix=None returns raw expired chunk intact;
            #   explicit as_of_unix=2000 filters it out.
            raw_ord = await backend.bm25_search("legacytemporalmarker", top_k=5)
            assert [h.chunk.id for h in raw_ord] == [expired_raw.id]
            assert raw_ord[0].chunk.metadata.valid_to_unix == 1000
            assert await backend.bm25_search("legacytemporalmarker", top_k=5, as_of_unix=2000) == []

            # - Cited query with as_of_unix=None resolves at wall-clock time so
            #   expired old/guide.md never shadows active docs/GUIDE.md, while
            #   explicit historical as_of_unix=1000 selects old/guide.md.
            now_cited = await backend.bm25_search("guide.md", top_k=5)
            assert [h.chunk.id for h in now_cited] == [active_guide.id]
            hist_cited = await backend.bm25_search("guide.md", top_k=5, as_of_unix=1000)
            assert [h.chunk.id for h in hist_cited] == [expired_guide.id]
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_spaced_prefix_residual_query_ranking_and_pinned_instant_cache_ttl(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import time as _time
        from dataclasses import replace as dc_replace

        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 1) Unit checks: matched spaced-prefix occurrences are stripped from
        # resolved.remaining_query while genuine prose, repeated terms, word
        # positions, and ambiguous bare_fallback prefixes remain intact.
        for raw_q, indexed, expected_rem, expected_clear in (
            ("My plan.md timeout", ["/r/My plan.md"], "timeout", False),
            ("My My plan.md timeout", ["/r/My plan.md"], "My timeout", False),
            ("My plan.md timeout plus My", ["/r/My plan.md"], "timeout plus My", False),
            (
                "Timeout in Timeout Notes/plan.md",
                ["/r/Timeout Notes/plan.md"],
                "Timeout in",
                False,
            ),
            ("My plan.md My plan.md timeout", ["/r/My plan.md"], "timeout", False),
            ("`My plan.md:10` timeout", ["/r/My plan.md"], "timeout", False),
            ("file:My plan.md:10 timeout", ["/r/My plan.md"], "timeout", False),
            ("C:/My plan.md:10 timeout", ["/r/My plan.md"], "timeout", False),
            (
                "Alpha plan.md timeout",
                ["/r/plan.md", "/r/Alpha plan.md"],
                "Alpha timeout",
                False,
            ),
            ("My plan.md", ["/r/My plan.md"], "", True),
        ):
            c_rq, occs_rq = parse_query_citation_occurrences(raw_q)
            res_rq = _resolve_cited_sources(
                c_rq.paths,
                indexed,
                raw_q,
                c_rq.remaining_query,
                occurrences=occs_rq,
            )
            assert res_rq.remaining_query == expected_rem, raw_q
            assert res_rq.clear_remaining_query is expected_clear, raw_q

        # 2) E2E BM25 ranking regression on "My plan.md timeout" and repeated
        # "My My plan.md timeout".
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "residual_ranking_and_cache.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            my_only_chunk = _make_chunk(
                "/virtual/r/My plan.md",
                "My My My My header overview\n",
                start_line=1,
                end_line=5,
            )
            timeout_chunk = _make_chunk(
                "/virtual/r/My plan.md",
                "Connection timeout retry policy\n",
                start_line=10,
                end_line=15,
            )
            unrelated_my_note = _make_chunk(
                "/virtual/r/my_diary.md",
                "My My My My personal diary\n",
                start_line=1,
                end_line=5,
            )
            timeout_note = _make_chunk(
                "/virtual/r/timeout_troubleshooting.md",
                "Investigating socket timeout spike\n",
                start_line=1,
                end_line=5,
            )
            expiring_chunk = _make_chunk(
                "/virtual/r/expiring.md",
                "ephemeraldeadlinecachetoken active window\n",
                start_line=1,
                end_line=4,
            )
            expiring_chunk = dc_replace(
                expiring_chunk,
                metadata=dc_replace(
                    expiring_chunk.metadata, valid_from_unix=900, valid_to_unix=1000
                ),
            )
            await backend.upsert_chunks(
                [
                    my_only_chunk,
                    timeout_chunk,
                    unrelated_my_note,
                    timeout_note,
                    expiring_chunk,
                ]
            )

            # "My plan.md timeout": "My" is stripped as the filename prefix, so
            # timeout_chunk ranks #1, timeout_note ranks #2, and unrelated_my_note
            # (containing only "My" x 4) never enters via OR fallback.
            hits_timeout = await backend.bm25_search("My plan.md timeout", top_k=4)
            assert hits_timeout[0].chunk.id == timeout_chunk.id
            assert hits_timeout[1].chunk.id == timeout_note.id
            assert unrelated_my_note.id not in {h.chunk.id for h in hits_timeout}

            # When "My" is genuinely repeated in prose ("My My plan.md timeout"),
            # a chunk containing BOTH "My" and "timeout" outranks timeout-only.
            both_my_and_timeout = _make_chunk(
                "/virtual/r/My plan.md",
                "My custom timeout configuration\n",
                start_line=20,
                end_line=25,
            )
            await backend.upsert_chunks([both_my_and_timeout])
            hits_repeated = await backend.bm25_search("My My plan.md timeout", top_k=4)
            assert hits_repeated[0].chunk.id == both_my_and_timeout.id

            # 3) Pipeline cache age is measured from the pinned pre-retrieval
            # search instant across a validity boundary (valid_to_unix=1000,
            # cache_ttl=5s): a slow search starting at t=1000.5 and finishing
            # at t=1003.5 must expire at 1005.5 (not 1008.5).
            clock = [1000.5]
            monkeypatch.setattr(_time, "time", lambda: clock[0])

            class _NoopEmbedder:
                dimension = 0
                model_name = "none"

                async def embed_query(self, query: str) -> list[float]:
                    return []

            orig_bm25 = backend.bm25_search
            advance_during_bm25 = [3.0]

            async def _slow_bm25(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
                res = await orig_bm25(*args, **kwargs)  # type: ignore[arg-type]
                clock[0] += advance_during_bm25[0]
                return res

            monkeypatch.setattr(backend, "bm25_search", _slow_bm25)

            pipeline = SearchPipeline(
                storage=backend,
                embedder=_NoopEmbedder(),  # type: ignore[arg-type]
                config=SearchConfig(enable_bm25=True, enable_dense=False, cache_ttl=5),
            )

            # Search 1 starts at 1000.5 (valid_to_unix=1000 still valid) and
            # finishes at 1003.5. Cache timestamp must be pinned to 1000.5.
            r1, s1 = await pipeline.search("ephemeraldeadlinecachetoken", top_k=5)
            assert [r.chunk.id for r in r1] == [expiring_chunk.id]
            assert s1.cache_hit is False
            cached_ts = next(iter(pipeline._search_cache.values()))[0]
            assert cached_ts == 1000.5

            # At t=1004.0 (3.5s after 1000.5 < 5s TTL): cache hit.
            clock[0] = 1004.0
            advance_during_bm25[0] = 0.0
            r2, s2 = await pipeline.search("ephemeraldeadlinecachetoken", top_k=5)
            assert s2.cache_hit is True
            assert [r.chunk.id for r in r2] == [expiring_chunk.id]

            # At t=1006.0 (5.5s after 1000.5 >= 5s TTL, even though only 2.5s
            # after post-retrieval 1003.5): cache entry has expired, storage is
            # re-queried at effective_as_of=1006, and expired chunk is gone.
            clock[0] = 1006.0
            r3, s3 = await pipeline.search("ephemeraldeadlinecachetoken", top_k=5)
            assert s3.cache_hit is False
            assert r3 == []

            # A search taking >= cache_ttl (6.0s >= 5s) does not populate cache at all.
            pipeline.invalidate_cache()
            clock[0] = 950.0
            advance_during_bm25[0] = 6.0
            r4, s4 = await pipeline.search("ephemeraldeadlinecachetoken", top_k=5)
            assert [r.chunk.id for r in r4] == [expiring_chunk.id]
            assert s4.cache_hit is False
            assert pipeline._search_cache == {}
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_duplicate_prefixed_spaced_citations_strip_all_raw_spans_from_residual_query(
        self, tmp_path: Path
    ) -> None:
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 1) Direct residual-query checks for repeated file:, Windows drive,
        # multi-slash, markdown-wrapped, pin-overflow, noise-overflow, and
        # mixed unpinned-ambiguous + repeated-pinned spaced citations.
        for raw_q, indexed, expected_rem, expected_clear in (
            (
                "file:My plan.md:10 file:My plan.md:10 timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "C:/My plan.md:10 C:/My plan.md:10 timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                r"C:\My plan.md:10 C:\My plan.md:10 timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                r"C://My plan.md:10 C:\\My plan.md:10 timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "file:My plan.md:10 C:/My plan.md:20 timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "FILE:My plan.md:10 file:My plan.md:10 timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "`file:My plan.md:10` `file:My plan.md:10` timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "**file:My plan.md:10** **file:My plan.md:10** timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "**C:/My plan.md:10** **C:/My plan.md:10** timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "[file:My plan.md:10, file:My plan.md:10, file:My plan.md:10] timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "file:My plan.md:10 file:My plan.md:10",
                ["/r/My plan.md"],
                "",
                True,
            ),
            (
                "C:/My plan.md:10 C:/My plan.md:10",
                ["/r/My plan.md"],
                "",
                True,
            ),
            (
                " ".join(f"file:My plan.md:{i}" for i in range(1, 21)) + " timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                " ".join(f"C:/My plan.md:{i}" for i in range(1, 21)) + " timeout",
                ["/r/My plan.md"],
                "timeout",
                False,
            ),
            (
                "My plan.md file:My plan.md:10 file:My plan.md:10 timeout",
                ["/r/plan.md", "/r/My plan.md"],
                "My timeout",
                False,
            ),
            (
                "My plan.md " + " ".join(f"file:My plan.md:{i}" for i in range(1, 19)) + " timeout",
                ["/r/plan.md", "/r/My plan.md"],
                "My timeout",
                False,
            ),
        ):
            c_dup, occs_dup = parse_query_citation_occurrences(raw_q)
            res_dup = _resolve_cited_sources(
                c_dup.paths,
                indexed,
                raw_q,
                c_dup.remaining_query,
                occurrences=occs_dup,
            )
            assert res_dup.remaining_query == expected_rem, raw_q
            assert res_dup.clear_remaining_query is expected_clear, raw_q

        # Overflow rescue path (16 distinct noise prefixes before repeated file:/C:/ citations)
        noise16 = " ".join(f"noise{i} plan.md:1" for i in range(16))
        expected_noise_words = " ".join(f"noise{i}" for i in range(16))
        for tail_q in (
            "file:My plan.md:10 file:My plan.md:10 timeout",
            "C:/My plan.md:10 C:/My plan.md:10 timeout",
        ):
            ov_q = f"{noise16} {tail_q}"
            c_ov, occs_ov = parse_query_citation_occurrences(ov_q)
            res_ov = _resolve_cited_sources(
                c_ov.paths,
                ["/r/My plan.md"],
                ov_q,
                c_ov.remaining_query,
                occurrences=occs_ov,
            )
            assert res_ov.remaining_query == f"{expected_noise_words} timeout", ov_q

        # 2) End-to-end BM25 ranking: repeated file:/C:/ spaced citations never
        # leak "file", "C", or "My" into remaining-term FTS or content-leg OR.
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "dup_prefixed_spaced_residual.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            pinned_l10 = _make_chunk(
                "/virtual/r/My plan.md",
                "Section ten introduction\n",
                start_line=10,
                end_line=14,
            )
            prefix_decoy_in_file = _make_chunk(
                "/virtual/r/My plan.md",
                "file file C C My My header notes\n",
                start_line=20,
                end_line=24,
            )
            timeout_in_file = _make_chunk(
                "/virtual/r/My plan.md",
                "Connection timeout backoff policy\n",
                start_line=30,
                end_line=34,
            )
            prefix_decoy_note = _make_chunk(
                "/virtual/r/unrelated_prefix_decoy.md",
                "file file C C My My unrelated scratchpad\n",
                start_line=1,
                end_line=5,
            )
            timeout_note = _make_chunk(
                "/virtual/r/timeout_runbook.md",
                "Investigating upstream timeout alerts\n",
                start_line=1,
                end_line=5,
            )
            await backend.upsert_chunks(
                [
                    pinned_l10,
                    prefix_decoy_in_file,
                    timeout_in_file,
                    prefix_decoy_note,
                    timeout_note,
                ]
            )

            for pinned_dup_q in (
                "file:My plan.md:10 file:My plan.md:10 timeout",
                "C:/My plan.md:10 C:/My plan.md:10 timeout",
            ):
                hits_p = await backend.bm25_search(pinned_dup_q, top_k=3)
                hit_ids_p = [h.chunk.id for h in hits_p]
                assert hit_ids_p[0] == pinned_l10.id, pinned_dup_q
                assert hit_ids_p[1] == timeout_note.id, pinned_dup_q
                assert hit_ids_p[2] == timeout_in_file.id, pinned_dup_q
                assert prefix_decoy_note.id not in hit_ids_p, pinned_dup_q

            for unpinned_dup_q in (
                "file:My plan.md file:My plan.md timeout",
                "C:/My plan.md C:/My plan.md timeout",
            ):
                hits_u = await backend.bm25_search(unpinned_dup_q, top_k=2)
                assert [h.chunk.id for h in hits_u] == [
                    timeout_in_file.id,
                    timeout_note.id,
                ], unpinned_dup_q
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_narrow_exclusion_broad_match_perf_unicode_version_parity_and_extracted_helpers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import unicodedata as _ud

        from memtomem.storage import sqlite_helpers
        from memtomem.storage.sqlite_helpers import (
            extract_spaced_query_words,
            parse_query_citation_occurrences,
            prepare_windowed_spaced_query,
        )
        from memtomem.storage.sqlite_search_ops import (
            _CitedGroupKeyAllocator,
            _DeferredBareFallback,
            _PendingCitedRegistration,
            _allocate_cited_targets_and_pins,
            _build_cited_source_caches,
            _rescue_overflow_spaced_occurrences,
        )

        # 1) Unicode combining-mark parity across initial parsing and spaced matching,
        #    both for live runtime combining marks and for a simulated newer Unicode
        #    version introducing a newly assigned "Mn" combining codepoint.
        for live_mark in ("\u0301", "\u0308", "\u064b", "\u3099"):
            marked_name = f"cafe{live_mark}_note.md"
            c_in, occs_in = parse_query_citation_occurrences(f"My {marked_name}:10")
            assert len(c_in.paths) == 1
            res_in = _resolve_cited_sources(
                c_in.paths,
                [f"/r/My {marked_name}"],
                f"My {marked_name}:10",
                c_in.remaining_query,
                occurrences=occs_in,
            )
            assert len(res_in.sources_by_cited) == 1
            assert res_in.clear_remaining_query is True

            # Leading combining mark attached to spaced prefix is a continuation char,
            # so neither initial parsing nor spaced matching treats it as a clean edge.
            bad_left_q = f"x{live_mark}My plan.md:10"
            c_bl, occs_bl = parse_query_citation_occurrences(bad_left_q)
            res_bl = _resolve_cited_sources(
                c_bl.paths,
                ["/r/My plan.md"],
                bad_left_q,
                c_bl.remaining_query,
                occurrences=occs_bl,
            )
            assert res_bl.sources_by_cited == {}

            # Combining mark immediately after extension splits/rejects both sides identically.
            bad_right_q = f"My plan.md{live_mark}"
            c_br, occs_br = parse_query_citation_occurrences(bad_right_q)
            assert c_br.paths == ()
            assert occs_br == ()

        # Simulate a future Unicode release assigning an unassigned codepoint (\u0378)
        # to category "Mn" and verify cached fallback + compiled regex parity.
        synthetic_mark = "\u0378"
        assert _ud.category(synthetic_mark) == "Cn"
        real_category = _ud.category

        def _future_category(ch: str) -> str:
            return "Mn" if ch == synthetic_mark else real_category(ch)

        monkeypatch.setattr(_ud, "category", _future_category)
        sqlite_helpers._resolve_unicode_combining_marks.cache_clear()
        future_marks = sqlite_helpers._resolve_unicode_combining_marks("99.9.0-synthetic")
        assert synthetic_mark in future_marks
        (
            fut_w,
            fut_w_re,
            fut_cite_re,
            fut_emph_re,
            fut_file_re,
            fut_ko_re,
            fut_tail_re,
        ) = sqlite_helpers._compile_citation_regexes(future_marks)
        monkeypatch.setattr(sqlite_helpers, "_UNICODE_COMBINING_MARKS", future_marks)
        monkeypatch.setattr(sqlite_helpers, "_W_MARK", fut_w)
        monkeypatch.setattr(sqlite_helpers, "_W_MARK_WORD_RE", fut_w_re)
        monkeypatch.setattr(sqlite_helpers, "_QUERY_CITATION_RE", fut_cite_re)
        monkeypatch.setattr(sqlite_helpers, "_QUERY_MD_EMPH_RE", fut_emph_re)
        monkeypatch.setattr(sqlite_helpers, "_QUERY_FILE_PREFIX_RE", fut_file_re)
        monkeypatch.setattr(sqlite_helpers, "_QUERY_KO_POSTPOSITION_RE", fut_ko_re)
        monkeypatch.setattr(sqlite_helpers, "_QUERY_RIGHT_PATH_TAIL_RE", fut_tail_re)

        # With version-matched fallback tables, synthetic_mark never splits filenames
        # during initial parsing and agrees with _is_citation_continuation_char.
        assert sqlite_helpers._is_citation_continuation_char(synthetic_mark) is True
        fut_q = f"Team a{synthetic_mark}b.py:12 timeout"
        c_fut, occs_fut = parse_query_citation_occurrences(fut_q)
        assert c_fut.paths == (f"a{synthetic_mark}b.py",)
        res_fut = _resolve_cited_sources(
            c_fut.paths,
            [f"/r/Team a{synthetic_mark}b.py"],
            fut_q,
            c_fut.remaining_query,
            occurrences=occs_fut,
        )
        assert res_fut.sources_by_cited == {
            f"Team a{synthetic_mark}b.py": [f"/r/Team a{synthetic_mark}b.py"]
        }
        assert res_fut.pins_by_cited == {f"Team a{synthetic_mark}b.py": [(0, "line", (12, 12))]}
        assert res_fut.remaining_query == "timeout"

        # Restore original category & regexes before subsequent checks.
        monkeypatch.undo()
        sqlite_helpers._resolve_unicode_combining_marks.cache_clear()

        # 2) Direct unit tests for extracted _resolve_cited_sources helpers:
        #    _CitedGroupKeyAllocator, _allocate_cited_targets_and_pins, and
        #    _rescue_overflow_spaced_occurrences.
        alloc = _CitedGroupKeyAllocator({"My plan.md"})
        k_exact = alloc.resolve("My plan.md", ["/r/My plan.md"], is_exact_group=True)
        k_folded = alloc.resolve(
            "my plan.md",
            ["/r/My plan.md", "/r/my plan.md"],
            is_exact_group=False,
            raw_by_src={"/r/My plan.md": "My plan.md", "/r/my plan.md": "my plan.md"},
        )
        assert k_exact == "My plan.md"
        assert k_folded != k_exact

        regs = [
            _PendingCitedRegistration(
                pos=10,
                seq=0,
                parsed_path="plan.md",
                is_secondary=False,
                eff_key="plan.md",
                resolved_srcs=["/r/plan.md"],
                is_caseless_bare=False,
                line_range=None,
                sym_parts=(),
            ),
            _PendingCitedRegistration(
                pos=10,
                seq=1,
                parsed_path="plan.md",
                is_secondary=True,
                eff_key="Alpha plan.md",
                resolved_srcs=["/r/Alpha plan.md"],
                is_caseless_bare=False,
                line_range=None,
                sym_parts=(),
            ),
            _PendingCitedRegistration(
                pos=30,
                seq=2,
                parsed_path="b.py",
                is_secondary=False,
                eff_key="b.py",
                resolved_srcs=["/r/b.py"],
                is_caseless_bare=False,
                line_range=(40, 45),
                sym_parts=(),
            ),
        ]
        fallbacks = [
            _DeferredBareFallback(
                pos=50,
                seq=3,
                parsed_path="c.py",
                fb_key="c.py",
                fb_srcs=["/r/c.py"],
                is_caseless=True,
            )
        ]
        # Under max_paths=2, Pass 1 reserves one primary slot per distinct parsed
        # path ("plan.md" and "b.py") so secondary "Alpha plan.md" cannot starve "b.py:40-45".
        alloc_cap2 = _allocate_cited_targets_and_pins(regs, fallbacks, max_paths=2, max_pins=2)
        assert list(alloc_cap2.sources_by_cited) == ["plan.md", "b.py"]
        assert alloc_cap2.pins_by_cited == {"b.py": [(0, "line", (40, 45))]}
        assert alloc_cap2.dropped_primary_target is False

        raw_rescue_q = "Beta Notes/plan.md:10 Beta Notes/plan.md:10"
        prep_r, valid_ends_r = prepare_windowed_spaced_query(raw_rescue_q, need_casefold=True)
        ex_c, fl_c, sp_c = _build_cited_source_caches(
            ["Notes/plan.md"],
            ["/r/Beta Notes/plan.md"],
            ["/r/Beta Notes/plan.md"],
            extract_spaced_query_words(raw_rescue_q),
        )
        rescue_out = _rescue_overflow_spaced_occurrences(
            ordered_input_paths=["Notes/plan.md"],
            exact_cache=ex_c,
            folded_cache=fl_c,
            spaced_groups_cache=sp_c,
            prepared_q=prep_r,
            valid_raw_ends_by_path=valid_ends_r,
            raw_query_len=len(raw_rescue_q),
            key_allocator=_CitedGroupKeyAllocator(set()),
        )
        assert len(rescue_out.registrations) == 1
        assert rescue_out.rescue_prefix_counts_by_key == {"Beta Notes/plan.md": 2}
        assert len(rescue_out.spaced_spans_by_key["Beta Notes/plan.md"]) == 2

        # 3) Broad-match exclusion performance & SQL projection regression test:
        #    1,200 multi-KB chunks matching "broadperfmarker" (~7.2 MB corpus).
        #    With exclude_source_roots enabled and top_k=1, the chunks_fts ranking
        #    query projects ONLY narrow (c.rowid, c.source_file, fts.rank) — never
        #    wide c.* — and hydrates c.* solely for the surviving top_k rowids.
        empty_excl = tmp_path / "empty_excluded_dir"
        heavy_excl = tmp_path / "heavy_excluded_dir"
        keep_dir = tmp_path / "broad_keep_dir"
        empty_excl.mkdir()
        heavy_excl.mkdir()
        keep_dir.mkdir()

        perf_backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "broad_exclusion_perf.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await perf_backend.initialize()
        try:
            filler = ("lorem ipsum payload line with filler words " * 20) + "\n"
            broad_chunks: list[Chunk] = []
            # 900 chunks under heavy_excl with 4 term occurrences (higher BM25 score)
            for idx in range(900):
                broad_chunks.append(
                    _make_chunk(
                        heavy_excl / f"ex_{idx:04d}.md",
                        f"broadperfmarker broadperfmarker broadperfmarker broadperfmarker\n{filler * 6}",
                    )
                )
            # 300 chunks under keep_dir, with winner_keep having 3 term occurrences
            winner_keep = _make_chunk(
                keep_dir / "winner.md",
                f"broadperfmarker broadperfmarker broadperfmarker\n{filler * 6}",
            )
            broad_chunks.append(winner_keep)
            for idx in range(299):
                broad_chunks.append(
                    _make_chunk(
                        keep_dir / f"keep_{idx:04d}.md",
                        f"broadperfmarker\n{filler * 6}",
                    )
                )
            await perf_backend.upsert_chunks(broad_chunks)

            traced_sqls: list[str] = []
            for rconn in perf_backend._read_pool:
                rconn.set_trace_callback(traced_sqls.append)
            try:
                # Case A: exclusions enabled (empty_excl excludes 0 of 1,200 matches), top_k=1.
                unfiltered_top1 = await perf_backend.bm25_search("broadperfmarker", top_k=1)
                traced_sqls.clear()
                excl_zero_top1 = await perf_backend.bm25_search(
                    "broadperfmarker",
                    top_k=1,
                    exclude_source_roots=(empty_excl,),
                )

                assert [h.chunk.id for h in excl_zero_top1] == [h.chunk.id for h in unfiltered_top1]
                assert excl_zero_top1[0].score == pytest.approx(unfiltered_top1[0].score)
                fts_stmts = [s for s in traced_sqls if "FROM chunks_fts" in s]
                hydrate_stmts = [s for s in traced_sqls if "WHERE c.rowid IN" in s]
                assert len(fts_stmts) == 1
                assert "SELECT c.rowid, c.id, c.source_file, fts.rank" in fts_stmts[0]
                assert "SELECT c.*" not in fts_stmts[0]
                assert len(hydrate_stmts) == 1
                # Only 1 surviving rowid hydrated (single bound placeholder, no comma)
                in_clause = hydrate_stmts[0].split("WHERE c.rowid IN (", 1)[1].split(")", 1)[0]
                assert "," not in in_clause

                # Case B: exclusions enabled across 900 higher-scoring excluded files, top_k=1.
                traced_sqls.clear()
                excl_heavy_top1 = await perf_backend.bm25_search(
                    "broadperfmarker",
                    top_k=1,
                    exclude_source_roots=(heavy_excl,),
                )
                assert [h.chunk.id for h in excl_heavy_top1] == [winner_keep.id]
                fts_stmts_b = [s for s in traced_sqls if "FROM chunks_fts" in s]
                hydrate_stmts_b = [s for s in traced_sqls if "WHERE c.rowid IN" in s]
                assert len(fts_stmts_b) == 1
                assert "SELECT c.rowid, c.id, c.source_file, fts.rank" in fts_stmts_b[0]
                assert "SELECT c.*" not in fts_stmts_b[0]
                assert len(hydrate_stmts_b) == 1
                in_clause_b = hydrate_stmts_b[0].split("WHERE c.rowid IN (", 1)[1].split(")", 1)[0]
                assert "," not in in_clause_b
            finally:
                for rconn in perf_backend._read_pool:
                    rconn.set_trace_callback(None)
        finally:
            await perf_backend.close()

    @pytest.mark.asyncio
    async def test_read_snapshot_prevents_concurrent_rowid_reuse_and_respects_existing_transactions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dataclasses import replace as dc_replace
        from uuid import uuid4

        from memtomem.storage import sqlite_search_ops as _sso
        from memtomem.storage.sqlite_helpers import source_is_excluded
        from memtomem.storage.sqlite_search_ops import (
            _FTS_CONTENT_COLUMN,
            _fetch_fts_rows_with_exclusion_refill,
        )

        db_file = tmp_path / "snapshot_rowid_reuse.db"
        excl_dir = tmp_path / "excluded_secret"
        keep_dir = tmp_path / "approved_keep"
        excl_dir.mkdir()
        keep_dir.mkdir()

        backend = SqliteBackend(
            StorageConfig(sqlite_path=db_file),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            approved = _make_chunk(
                keep_dir / "approved.md",
                "snapshotraceanchor approved public content\n",
            )
            approved = dc_replace(
                approved,
                metadata=dc_replace(
                    approved.metadata,
                    namespace="default",
                    valid_from_unix=1000,
                    valid_to_unix=5000,
                ),
            )
            await backend.upsert_chunks([approved])

            check_conn = sqlite3.connect(db_file)
            try:
                orig_row = check_conn.execute(
                    "SELECT rowid, * FROM chunks WHERE id = ?",
                    (str(approved.id),),
                ).fetchone()
                assert orig_row is not None
                orig_rowid = int(orig_row[0])
                col_names = [
                    desc[0]
                    for desc in check_conn.execute("SELECT * FROM chunks LIMIT 0").description
                ]
            finally:
                check_conn.close()

            def _replace_rowid_on_separate_writer(
                target_rowid: int,
                replacement_id: str,
                replacement_body: str,
            ) -> None:
                base_values = dict(zip(col_names, orig_row[1:], strict=True))
                base_values["id"] = replacement_id
                base_values["content"] = replacement_body
                base_values["content_hash"] = replacement_id
                base_values["source_file"] = str((excl_dir / "forbidden.md").resolve())
                base_values["namespace"] = "forbidden_ns"
                base_values["valid_from_unix"] = 10
                base_values["valid_to_unix"] = 50
                cols_sql = ", ".join(["rowid", *col_names])
                ph_sql = ", ".join(["?"] * (1 + len(col_names)))
                writer = sqlite3.connect(db_file)
                try:
                    writer.execute("DELETE FROM chunks WHERE rowid = ?", (target_rowid,))
                    writer.execute(
                        f"INSERT INTO chunks ({cols_sql}) VALUES ({ph_sql})",
                        [target_rowid, *(base_values[c] for c in col_names)],
                    )
                    writer.commit()
                    live = writer.execute(
                        "SELECT id, content FROM chunks WHERE rowid = ?",
                        (target_rowid,),
                    ).fetchone()
                    assert live == (replacement_id, replacement_body)
                finally:
                    writer.close()

            # 1) End-to-end bm25_search with exclusions enabled: concurrent delete +
            #    rowid reuse committed right after ranking cursor closes and before
            #    hydration runs still returns the consistent snapshot's approved chunk
            #    (never the replacement row that bypassed namespace/validity/exclusion).
            real_hydrate = _sso._hydrate_ranked_chunk_rows
            replaced_once = False
            evil_id_1 = str(uuid4())

            def _interleaved_hydrate(conn, surviving, *, id_pos=0):
                nonlocal replaced_once
                if not replaced_once:
                    replaced_once = True
                    _replace_rowid_on_separate_writer(
                        orig_rowid,
                        evil_id_1,
                        "FORBIDDEN_SECRET_CONTENT_1",
                    )
                return real_hydrate(conn, surviving, id_pos=id_pos)

            monkeypatch.setattr(_sso, "_hydrate_ranked_chunk_rows", _interleaved_hydrate)
            in_flight_hits = await backend.bm25_search(
                "snapshotraceanchor",
                top_k=5,
                namespace_filter=NamespaceFilter(pattern="default"),
                as_of_unix=2000,
                exclude_source_roots=(excl_dir,),
            )
            assert replaced_once is True
            assert [h.chunk.id for h in in_flight_hits] == [approved.id]
            assert in_flight_hits[0].chunk.content == approved.content
            assert "FORBIDDEN_SECRET_CONTENT_1" not in in_flight_hits[0].chunk.content

            # Subsequent search after snapshot exit sees the committed replacement and
            # filters it out via namespace/validity/exclusion predicates.
            after_hits = await backend.bm25_search(
                "snapshotraceanchor",
                top_k=5,
                namespace_filter=NamespaceFilter(pattern="default"),
                as_of_unix=2000,
                exclude_source_roots=(excl_dir,),
            )
            assert after_hits == []

            # 2) Direct _fetch_fts_rows_with_exclusion_refill call:
            #    - standalone call owns its own read_snapshot across concurrent replacement
            #    - call inside an existing caller transaction (conn.in_transaction == True)
            #      preserves that transaction without nested BEGIN or premature rollback,
            #      and (rowid, id) verification blocks even same-connection rowid reuse.
            approved_2 = _make_chunk(
                keep_dir / "approved_2.md",
                "snapshotdirectanchor second approved content\n",
            )
            await backend.upsert_chunks([approved_2])
            check_conn_2 = sqlite3.connect(db_file)
            try:
                rowid_2 = int(
                    check_conn_2.execute(
                        "SELECT rowid FROM chunks WHERE id = ?",
                        (str(approved_2.id),),
                    ).fetchone()[0]
                )
            finally:
                check_conn_2.close()

            norm_excl = (excl_dir.resolve(),)
            col_pos = getattr(backend, "_chunk_column_positions", {})
            id_pos = col_pos.get("id", 0)
            content_pos = col_pos.get("content", 1)
            src_pos = col_pos.get("source_file", 3)

            # Respect existing caller transaction without nested BEGIN or rollback:
            monkeypatch.setattr(_sso, "_hydrate_ranked_chunk_rows", real_hydrate)
            async with backend._lease_read_db() as leased_conn:
                assert leased_conn.in_transaction is False
                leased_conn.execute("BEGIN")
                try:
                    assert leased_conn.in_transaction is True
                    tx_rows = _fetch_fts_rows_with_exclusion_refill(
                        leased_conn,
                        column=_FTS_CONTENT_COLUMN,
                        body='"snapshotdirectanchor"',
                        is_source_excluded=lambda s: source_is_excluded(s, norm_excl),
                        filter_clauses="",
                        tie_break="c.scope",
                        filter_params=[],
                        id_pos=id_pos,
                        src_pos=src_pos,
                        top_k=5,
                    )
                    assert leased_conn.in_transaction is True
                    assert [str(r[id_pos]) for r in tx_rows] == [str(approved_2.id)]
                finally:
                    leased_conn.rollback()
                assert leased_conn.in_transaction is False

                # Standalone _fetch_fts_rows_with_exclusion_refill against concurrent writer:
                replaced_direct = False
                evil_id_2 = str(uuid4())

                def _interleaved_direct_hydrate(conn, surviving, *, id_pos=0):
                    nonlocal replaced_direct
                    if not replaced_direct:
                        replaced_direct = True
                        _replace_rowid_on_separate_writer(
                            rowid_2,
                            evil_id_2,
                            "FORBIDDEN_SECRET_CONTENT_2",
                        )
                    return real_hydrate(conn, surviving, id_pos=id_pos)

                monkeypatch.setattr(_sso, "_hydrate_ranked_chunk_rows", _interleaved_direct_hydrate)
                direct_rows = _fetch_fts_rows_with_exclusion_refill(
                    leased_conn,
                    column=_FTS_CONTENT_COLUMN,
                    body='"snapshotdirectanchor"',
                    is_source_excluded=lambda s: source_is_excluded(s, norm_excl),
                    filter_clauses="",
                    tie_break="c.scope",
                    filter_params=[],
                    id_pos=id_pos,
                    src_pos=src_pos,
                    top_k=5,
                )
                assert replaced_direct is True
                assert leased_conn.in_transaction is False
                assert [str(r[id_pos]) for r in direct_rows] == [str(approved_2.id)]
                assert str(direct_rows[0][content_pos]) == approved_2.content
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_file_slash_spaced_absolute_citations_resolve_competing_files_and_strip_prefix(
        self, tmp_path: Path
    ) -> None:
        from memtomem.storage.sqlite_helpers import parse_query_citation_occurrences

        # 1) Competing "/plan.md" vs "/My plan.md" (and "/r/plan.md" vs "/r/My plan.md"):
        #    "file:/My plan.md:10" (plus "./", "~/", "@", "C:/", backslash, repeated, and
        #    markdown-wrapped forms) never misreads "e:/" in "file:/" as a Windows drive
        #    letter, routes pin (10, 10) strictly to "My plan.md", and consumes the full
        #    "file:..." prefix from remaining_query.
        for indexed_pair in (["/plan.md", "/My plan.md"], ["/r/plan.md", "/r/My plan.md"]):
            expected_spaced_src = indexed_pair[1]
            expected_bare_src = indexed_pair[0]
            for raw_q in (
                "file:/My plan.md:10 timeout",
                "FILE:/My plan.md:10 timeout",
                r"file:\My plan.md:10 timeout",
                "file:/My plan.md:10 file:/My plan.md:10 timeout",
                "file:./My plan.md:10 timeout",
                "file:~/My plan.md:10 timeout",
                "file:@My plan.md:10 timeout",
                "file:C:/My plan.md:10 timeout",
                "**file:/My plan.md:10** timeout",
                "`file:/My plan.md:10` timeout",
            ):
                c_fs, occs_fs = parse_query_citation_occurrences(raw_q)
                res_fs = _resolve_cited_sources(
                    c_fs.paths,
                    indexed_pair,
                    raw_q,
                    c_fs.remaining_query,
                    occurrences=occs_fs,
                )
                assert res_fs.sources_by_cited["My plan.md"] == [expected_spaced_src], raw_q
                assert res_fs.sources_by_cited["plan.md"] == [expected_bare_src], raw_q
                assert res_fs.pins_by_cited == {"My plan.md": [(0, "line", (10, 10))]}, raw_q
                assert res_fs.remaining_query == "timeout", raw_q

            # Negative control: attached identifier before file:/ ("foofile:/My plan.md:10")
            # is still rejected as a spaced boundary.
            bad_fs_q = "foofile:/My plan.md:10 timeout"
            c_bad, occs_bad = parse_query_citation_occurrences(bad_fs_q)
            res_bad = _resolve_cited_sources(
                c_bad.paths,
                [expected_spaced_src],
                bad_fs_q,
                c_bad.remaining_query,
                occurrences=occs_bad,
            )
            assert res_bad.sources_by_cited == {}

        # 2) End-to-end BM25 competing-file ranking check for "file:/My plan.md:10 timeout":
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "file_slash_competing.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            bare_l10_decoy = _make_chunk(
                "/plan.md",
                "Bare plan line ten decoy\n",
                start_line=8,
                end_line=12,
            )
            spaced_l1 = _make_chunk(
                "/My plan.md",
                "file file My My header\n",
                start_line=1,
                end_line=5,
            )
            spaced_l10_target = _make_chunk(
                "/My plan.md",
                "Target spaced line ten section\n",
                start_line=9,
                end_line=14,
            )
            timeout_note = _make_chunk(
                "/notes/runbook.md",
                "Diagnosing connection timeout alerts\n",
                start_line=1,
                end_line=4,
            )
            await backend.upsert_chunks(
                [bare_l10_decoy, spaced_l1, spaced_l10_target, timeout_note]
            )

            for e2e_q in (
                "file:/My plan.md:10 timeout",
                "file:/My plan.md:10 file:/My plan.md:10 timeout",
            ):
                hits = await backend.bm25_search(e2e_q, top_k=3)
                assert hits[0].chunk.id == spaced_l10_target.id, e2e_q
                assert hits[1].chunk.id == timeout_note.id, e2e_q
                assert bare_l10_decoy.id != hits[0].chunk.id, e2e_q
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_multi_file_caseless_topical_citation_reserves_slot_per_cited_file(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "multi_caseless_topical.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            alpha = _make_chunk(
                tmp_path / "src" / "alpha.py",
                "def first_step() -> int:\n    return 1\n",
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            beta = _make_chunk(
                tmp_path / "src" / "beta.py",
                "def second_step() -> int:\n    return 2\n",
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            notes = [
                _make_chunk(
                    tmp_path / "notes" / f"mig_{idx}.md",
                    f"Database migration checklist phase {idx} migration guidance",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                )
                for idx in range(4)
            ]
            await backend.upsert_chunks([alpha, beta, *notes])

            hits = await backend.bm25_search("Alpha.py Beta.py migration", top_k=5)
            hit_ids = [r.chunk.id for r in hits]
            note_ids = {n.id for n in notes}
            assert len(hit_ids) == 5
            assert set(hit_ids[:3]).issubset(note_ids)
            assert hit_ids[3:] == [alpha.id, beta.id]
            scores = [r.score for r in hits]
            assert all(scores[i] > scores[i + 1] for i in range(len(scores) - 1))

            # When one cited file also appears in content_rows via OR matching,
            # its slot is not double-reserved and all top_k slots remain filled.
            gamma = _make_chunk(
                tmp_path / "src" / "gamma.py",
                "def gamma_entry() -> str:\n    return 'gamma gamma gamma'\n",
                chunk_type=ChunkType.PYTHON_FUNCTION,
            )
            await backend.upsert_chunks([gamma])
            hits_with_overlap = await backend.bm25_search("Gamma.py Beta.py migration", top_k=5)
            overlap_ids = [r.chunk.id for r in hits_with_overlap]
            assert len(overlap_ids) == 5
            assert gamma.id in overlap_ids
            assert beta.id in overlap_ids

            # Non-head chunk representation: when group A has multiple chunks [A1, A2, A3]
            # and content_rows already includes A3, group A's head A1 must NOT steal the
            # reserved slot belonging to unrepresented group B=[B1].
            from memtomem.storage.sqlite_search_ops import _combine_cited_legs

            unit_a1, unit_a2, unit_a3 = ("A1", -1.0), ("A2", -0.9), ("A3", -0.8)
            unit_b1 = ("B1", -0.95)
            unit_notes = [(f"N{idx}", -5.0 + idx * 0.5) for idx in range(4)]
            for lim in (2, 3, 4, 5):
                combined = _combine_cited_legs(
                    [unit_a1, unit_b1, unit_a2, unit_a3],
                    [unit_a3, *unit_notes],
                    id_pos=0,
                    limit=lim,
                    content_first=True,
                    reserved_file_groups=[[unit_a1, unit_a2, unit_a3], [unit_b1]],
                )
                combined_ids = [row[0] for row in combined]
                assert len(combined_ids) == lim
                assert "A3" in combined_ids
                assert "B1" in combined_ids

            # End-to-end reproduction: node.js has 3 chunks (its 3rd chunk mentions
            # "node js and vue js"), vue.js has 1 chunk, and 8 notes cite both.
            node_c1 = _make_chunk(
                tmp_path / "pkg" / "node.js",
                "function bootRuntime() { return 1; }",
                chunk_type=ChunkType.JS_FUNCTION,
                start_line=1,
                end_line=3,
            )
            node_c2 = _make_chunk(
                tmp_path / "pkg" / "node.js",
                "function drainQueue() { return 2; }",
                chunk_type=ChunkType.JS_FUNCTION,
                start_line=4,
                end_line=6,
            )
            node_c3 = _make_chunk(
                tmp_path / "pkg" / "node.js",
                "function bridgeAdapters() { return 'node js and vue js'; }",
                chunk_type=ChunkType.JS_FUNCTION,
                start_line=7,
                end_line=9,
            )
            vue_c1 = _make_chunk(
                tmp_path / "pkg" / "vue.js",
                "function mountComponent() { return 3; }",
                chunk_type=ChunkType.JS_FUNCTION,
            )
            leak_notes = [
                _make_chunk(
                    tmp_path / "notes" / f"leak_{idx}.md",
                    f"Investigating Node.js and Vue.js memory leak report {idx}",
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                )
                for idx in range(8)
            ]
            await backend.upsert_chunks([node_c1, node_c2, node_c3, vue_c1, *leak_notes])
            nv_hits = await backend.bm25_search("Node.js Vue.js leak", top_k=10)
            nv_ids = [r.chunk.id for r in nv_hits]
            assert len(nv_ids) == 10
            assert vue_c1.id in nv_ids
            assert any(cid in nv_ids for cid in (node_c1.id, node_c2.id, node_c3.id))
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_symbol_pin_finds_definition_past_2048_underscore_and_caller_siblings(
        self, tmp_path: Path
    ) -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "many_sym_siblings.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            store_path = tmp_path / "src" / "store.py"
            underscore_siblings = [
                _make_chunk(
                    store_path,
                    f"def get_item_{idx:04d}(): return {idx}\n",
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=idx * 2 + 1,
                    end_line=idx * 2 + 2,
                )
                for idx in range(2100)
            ]
            caller_siblings = [
                _make_chunk(
                    store_path,
                    f"def caller_{idx:04d}(s): return s.get({idx})\n",
                    chunk_type=ChunkType.PYTHON_FUNCTION,
                    start_line=5000 + idx * 2 + 1,
                    end_line=5000 + idx * 2 + 2,
                )
                for idx in range(2100)
            ]
            long_body = "\n".join(
                [
                    "def get(self, key: str, default: object = None) -> object:",
                    *[f"    step_{line_idx} = key.strip()" for line_idx in range(40)],
                    "    return default if not key else step_0",
                ]
            )
            def_get = _make_chunk(
                store_path,
                long_body,
                chunk_type=ChunkType.PYTHON_FUNCTION,
                start_line=20000,
                end_line=20045,
            )
            await backend.upsert_chunks([*underscore_siblings, *caller_siblings, def_get])

            sql_statements: list[str] = []
            read_conn = backend._get_db()
            read_conn.set_trace_callback(sql_statements.append)
            try:
                hits = await backend.bm25_search("store.py::get", top_k=5)
            finally:
                read_conn.set_trace_callback(None)

            assert len(hits) == 5
            assert hits[0].chunk.id == def_get.id
            scores = [r.score for r in hits]
            assert all(scores[i] > scores[i + 1] for i in range(len(scores) - 1))
            # Streaming fetchmany over a single sorted cursor runs at most 1 symbol
            # FTS query (plus content leg probe), never 16 re-executed OFFSET pages.
            fts_matches = [s for s in sql_statements if "chunks_fts MATCH" in s]
            assert len(fts_matches) <= 3
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_go_receiver_java_method_and_non_period_abbrevs_in_citations(
        self, tmp_path: Path
    ) -> None:
        # Known two-letter dotted abbreviations without a trailing period stay prose
        c_am = parse_query_citations("meet at 5 a.m tomorrow")
        assert c_am.paths == ()
        assert c_am.remaining_query == "meet at 5 a.m tomorrow"
        c_dc = parse_query_citations("Washington D.C, office")
        assert c_dc.paths == ()
        assert c_dc.remaining_query == "Washington D.C, office"
        # Lowercase C filenames still parse cleanly with or without trailing punctuation
        assert parse_query_citations("review d.c").paths == ("d.c",)
        assert parse_query_citations("fix b.c").paths == ("b.c",)

        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "go_java_sym.db"),
            dimension=0,
            fts_tokenizer="unicode61",
        )
        await backend.initialize()
        try:
            go_path = tmp_path / "pkg" / "server.go"
            go_callers = [
                _make_chunk(
                    go_path,
                    f"func dispatch_{idx}(s *Server) {{ s.Handle(); s.Handle(); s.Handle() }}\n",
                    chunk_type=ChunkType.CODE_FUNCTION,
                    start_line=idx * 2 + 1,
                    end_line=idx * 2 + 2,
                )
                for idx in range(5)
            ]
            go_def_body = "\n".join(
                [
                    "func (s *Server) Handle(w ResponseWriter, r *Request) {",
                    *[f"    step_{i} := r.Header" for i in range(25)],
                    "}",
                ]
            )
            go_def = Chunk(
                content=go_def_body,
                metadata=ChunkMetadata(
                    source_file=go_path,
                    heading_hierarchy=("server", "Handle"),
                    chunk_type=ChunkType.CODE_FUNCTION,
                    start_line=100,
                    end_line=130,
                    language="go",
                ),
            )
            go_raw_path = tmp_path / "raw" / "router.go"
            go_raw_caller = _make_chunk(
                go_raw_path,
                "func main() { r.ServeHTTP(); r.ServeHTTP(); r.ServeHTTP() }\n",
                chunk_type=ChunkType.CODE_BLOCK,
                start_line=1,
                end_line=2,
            )
            go_raw_def = _make_chunk(
                go_raw_path,
                "\n".join(
                    [
                        "func (r *Router) ServeHTTP(w ResponseWriter, req *Request) {",
                        *[f"    v_{i} := req.Method" for i in range(20)],
                        "}",
                    ]
                ),
                chunk_type=ChunkType.CODE_BLOCK,
                start_line=10,
                end_line=35,
            )

            java_path = tmp_path / "src" / "Server.java"
            java_callers = [
                _make_chunk(
                    java_path,
                    f"void run_{idx}(Server s) {{ s.handle(); s.handle(); s.handle(); }}\n",
                    chunk_type=ChunkType.CODE_FUNCTION,
                    start_line=idx * 2 + 1,
                    end_line=idx * 2 + 2,
                )
                for idx in range(5)
            ]
            java_def = _make_chunk(
                java_path,
                "\n".join(
                    [
                        "    @Override",
                        "    public synchronized void handle(Request req) {",
                        *[f"        int step_{i} = {i};" for i in range(25)],
                        "    }",
                    ]
                ),
                chunk_type=ChunkType.CODE_BLOCK,
                start_line=100,
                end_line=130,
            )
            await backend.upsert_chunks(
                [*go_callers, go_def, go_raw_caller, go_raw_def, *java_callers, java_def]
            )

            go_hits = await backend.bm25_search("server.go::Handle", top_k=5)
            assert go_hits[0].chunk.id == go_def.id

            go_raw_hits = await backend.bm25_search("router.go::ServeHTTP", top_k=5)
            assert go_raw_hits[0].chunk.id == go_raw_def.id

            java_hits = await backend.bm25_search("Server.java::handle", top_k=5)
            assert java_hits[0].chunk.id == java_def.id

            # Subdivided Python class with inter-method attributes, oversized split
            # Python function, and Java generic class with typed fields/methods and
            # closing-brace fragment all rank the actual declaration chunk #1.
            from memtomem.config import IndexingConfig
            from memtomem.embedding.noop import NoopEmbedder
            from memtomem.indexing.engine import IndexEngine

            mod_py = tmp_path / "pkg" / "mod.py"
            mod_py.parent.mkdir(parents=True, exist_ok=True)
            methods_src = []
            for m_idx in range(1, 6):
                body_lines = "\n".join(f"        val_{m_idx}_{k} = {k}" for k in range(18))
                methods_src.append(
                    f"    def step_{m_idx}(self) -> int:\n{body_lines}\n        return {m_idx}\n"
                )
                if m_idx < 5:
                    methods_src.append(f"    LIMIT{m_idx} = {m_idx}\n")
            mod_py.write_text(
                'class Engine:\n    """Core execution engine."""\n\n' + "\n".join(methods_src),
                encoding="utf-8",
            )
            big_py = tmp_path / "pkg" / "big.py"
            big_lines = [
                "def process(items: list[int]) -> int:",
                *[f"    acc_{k} = len(items) + {k}" for k in range(45)],
                "    return acc_0",
            ]
            big_py.write_text("\n".join(big_lines) + "\n", encoding="utf-8")

            sub_engine = IndexEngine(
                backend,
                NoopEmbedder(),
                IndexingConfig(
                    min_chunk_tokens=0,
                    target_chunk_tokens=60,
                    max_chunk_tokens=90,
                ),
            )
            assert not (await sub_engine.index_file(mod_py, path_scope="explicit")).errors
            assert not (await sub_engine.index_file(big_py, path_scope="explicit")).errors

            engine_hits = await backend.bm25_search("mod.py::Engine", top_k=4)
            assert len(engine_hits) >= 1
            assert engine_hits[0].chunk.content.lstrip().startswith("class Engine:")

            process_hits = await backend.bm25_search("big.py::process", top_k=3)
            assert len(process_hits) >= 2
            assert process_hits[0].chunk.content.lstrip().startswith("def process(")

            node_java = tmp_path / "src" / "Node.java"
            node_decl = Chunk(
                content="\n".join(
                    [
                        "public class Node<T> {",
                        *[f"    private int pad_{k} = {k};" for k in range(20)],
                    ]
                ),
                metadata=ChunkMetadata(
                    source_file=node_java,
                    heading_hierarchy=("Node", "Node"),
                    chunk_type=ChunkType.CODE_CLASS,
                    start_line=1,
                    end_line=21,
                    language="java",
                ),
            )
            node_field = Chunk(
                content="    private Node<T> next;",
                metadata=ChunkMetadata(
                    source_file=node_java,
                    heading_hierarchy=("Node", "Node"),
                    chunk_type=ChunkType.CODE_CLASS,
                    start_line=22,
                    end_line=22,
                    language="java",
                ),
            )
            node_method = Chunk(
                content="    public Node<T> prev() { return this.next; }",
                metadata=ChunkMetadata(
                    source_file=node_java,
                    heading_hierarchy=("Node", "Node", "prev"),
                    chunk_type=ChunkType.CODE_FUNCTION,
                    start_line=23,
                    end_line=23,
                    language="java",
                ),
            )
            node_close = Chunk(
                content="}",
                metadata=ChunkMetadata(
                    source_file=node_java,
                    heading_hierarchy=("Node", "Node"),
                    chunk_type=ChunkType.CODE_CLASS,
                    start_line=24,
                    end_line=24,
                    language="java",
                ),
            )
            await backend.upsert_chunks([node_decl, node_field, node_method, node_close])

            node_hits = await backend.bm25_search("Node.java::Node", top_k=4)
            assert node_hits[0].chunk.id == node_decl.id
        finally:
            await backend.close()


def test_citation_regexes_compile_on_first_use_under_another_unicode_version():
    """Importing ``sqlite_helpers`` under a non-15.1.0 Unicode version defers the
    codepoint scan and regex compilation until citation parsing actually runs.

    In a child process: reloading the module here would replace every object
    other modules imported from it, for every test that runs afterwards.
    """
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent(
        """
        import unicodedata
        from pathlib import Path

        unicodedata.unidata_version = "99.0.0-synthetic"
        from memtomem.storage import sqlite_helpers as sh

        scan_calls = 0
        orig_gen = sh._generate_unicode_combining_mark_ranges

        def counting_gen():
            global scan_calls
            scan_calls += 1
            return orig_gen()

        sh._generate_unicode_combining_mark_ranges = counting_gen
        assert sh._citation_regexes_ready is False
        assert sh.norm_path(Path("x.py").absolute()).endswith("x.py")
        assert scan_calls == 0, scan_calls
        assert sh.parse_query_citations("check src/a.py:10").paths == ("src/a.py",)
        assert scan_calls == 1, scan_calls
        assert sh._citation_regexes_ready is True
        print("lazy-ok")
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False, timeout=120
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "lazy-ok"


@pytest.mark.asyncio
async def test_cited_path_lookups_never_read_the_whole_scope(tmp_path: Path) -> None:
    """A cited path's lookups are driven from the stem and source indexes.

    Every filter carries ``scope = ?``. Left to itself the planner drove a
    lookup that names several stems or several files from the scope index, and
    read every row of the scope: 39 ms instead of 0.1 for six files on a store
    of 57,806 chunks.
    """
    backend = SqliteBackend(
        StorageConfig(sqlite_path=tmp_path / "plan.db"), dimension=0, fts_tokenizer="unicode61"
    )
    await backend.initialize()
    try:
        await backend.upsert_chunks(
            [
                _make_chunk(
                    tmp_path / f"copy{n}" / "src" / "policy.py",
                    f"def retry_policy_{n}_{part}():\n    return {n}",
                    start_line=part * 10 + 1,
                    end_line=part * 10 + 5,
                    chunk_type=ChunkType.CODE_FUNCTION,
                    language="python",
                )
                for n in range(6)
                for part in range(3)
            ]
        )
        conns = [backend._get_db(), *backend._read_pool]
        seen_sql: list[str] = []
        for conn in conns:
            conn.set_trace_callback(seen_sql.append)
        try:
            for query in (
                "src/policy.py",
                "src/policy.py:12",
                "src/policy.py retry",
                "src/policy.py src/limits.py",
            ):
                assert await backend.bm25_search(query, top_k=5), query
        finally:
            for conn in conns:
                conn.set_trace_callback(None)

        lookups = [
            stmt
            for stmt in seen_sql
            if "chunks_fts" not in stmt
            and ("c.source_stem_cf" in stmt or "c.source_file IN (" in stmt)
        ]
        db = backend._get_db()

        def chunk_searches(stmt: str) -> list[str]:
            plan = [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {stmt}")]
            return [step for step in plan if step.startswith(("SEARCH c ", "SCAN c"))]

        # Each statement shape, and the index every read of ``chunks`` in it uses.
        shapes = {
            "stem": [s for s in lookups if "c.source_stem_cf IN (" in s],
            "lines": [s for s in lookups if "json_each" in s and "_rng_ord" in s],
            "path": [s for s in lookups if "c.*, 0.0" in s],
        }
        assert all(shapes.values()), {name: len(found) for name, found in shapes.items()}
        assert sum(len(found) for found in shapes.values()) == len(lookups)
        expected = {
            "stem": ["idx_chunks_source_stem_cf (source_stem_cf=?)"],
            "lines": ["idx_chunks_source_start (source_file=?"],
            "path": ["idx_chunks_source (source_file=?)"],
        }
        for name, statements in shapes.items():
            for stmt in statements:
                searches = chunk_searches(stmt)
                assert len(searches) == len(expected[name]), (name, searches)
                for step, index in zip(searches, expected[name], strict=True):
                    assert f"USING INDEX {index}" in step, (name, step)
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_a_move_that_keeps_the_file_name_keeps_its_stem_key(tmp_path: Path) -> None:
    """Also on a store where a build from before schema version 4 left its trigger.

    The trigger cleared ``source_stem_cf`` when a file moved and the key stayed
    the same, which is every move that keeps the file name. Opening the store
    drops it, and the moved file is still found by its name.
    """
    import dataclasses
    import sqlite3

    config = StorageConfig(sqlite_path=tmp_path / "move.db")
    chunk = _make_chunk(
        tmp_path / "old" / "pipeline.py",
        "def run_pipeline():\n    return 1",
        chunk_type=ChunkType.CODE_FUNCTION,
        language="python",
    )
    backend = SqliteBackend(config, dimension=0, fts_tokenizer="unicode61")
    await backend.initialize()
    await backend.upsert_chunks([chunk])
    await backend.close()

    db = sqlite3.connect(config.sqlite_path)
    db.execute("""
        CREATE TRIGGER clear_source_stem_cf_on_source_update
        AFTER UPDATE OF source_file ON chunks
        WHEN NEW.source_file IS NOT OLD.source_file AND NEW.source_stem_cf IS OLD.source_stem_cf
        BEGIN
            UPDATE chunks SET source_stem_cf = NULL WHERE rowid = NEW.rowid;
        END
    """)
    db.commit()
    db.close()

    backend = SqliteBackend(config, dimension=0, fts_tokenizer="unicode61")
    await backend.initialize()
    try:
        moved = dataclasses.replace(
            chunk,
            metadata=dataclasses.replace(
                chunk.metadata, source_file=tmp_path / "new" / "pipeline.py"
            ),
        )
        await backend.upsert_chunks([moved])
        db = backend._get_db()
        triggers = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        }
        assert "clear_source_stem_cf_on_source_update" not in triggers
        (stored,) = db.execute("SELECT source_file, source_stem_cf FROM chunks").fetchall()
        assert Path(stored[0]).parent.name == "new"
        assert stored[1] == "pipeline"
        hits = await backend.bm25_search("pipeline.py", top_k=5)
        assert [hit.chunk.id for hit in hits] == [chunk.id]
    finally:
        await backend.close()


def test_every_statement_that_moves_a_chunk_also_writes_its_stem_key() -> None:
    """A moved file is found by its name only if ``source_stem_cf`` moved with it.

    Nothing derives the key from ``source_file`` inside the database, so each
    function whose SQL sets ``chunks.source_file`` has to set the key as well.
    """
    import ast
    import re

    src = Path(code_refs.__file__).resolve().parents[1]
    update = r"UPDATE\s+chunks\s+SET\b(?:(?!\bWHERE\b)[^;])*?\b"
    moves = re.compile(update + r"source_file\s*=", re.IGNORECASE | re.DOTALL)
    writes_key = re.compile(update + r"source_stem_cf\s*=", re.IGNORECASE | re.DOTALL)
    found: list[str] = []
    missing: list[str] = []
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            texts = [
                node.value
                for node in ast.walk(func)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            ]
            if not any(moves.search(text) for text in texts):
                continue
            where = f"{path.relative_to(src)}::{func.name}"
            found.append(where)
            if not any(writes_key.search(text) for text in texts):
                missing.append(where)
    assert len(found) >= 4, found
    assert missing == []


@pytest.mark.asyncio
async def test_only_code_chunks_get_name_parts_from_every_writer(tmp_path: Path) -> None:
    """Upsert, rebuild and the one-time pass write the same row for the same chunk.

    A note keeps its words as written: ``PostgreSQL`` in prose is one word, and
    its halves would match as terms of their own. A code chunk gets the parts
    of its names, so ``pipeline`` finds ``SearchPipeline``.
    """
    import sqlite3

    config = StorageConfig(sqlite_path=tmp_path / "parts.db")
    code = _make_chunk(
        tmp_path / "src" / "search.py",
        "class SearchPipeline:\n    pass",
        chunk_type=ChunkType.PYTHON_CLASS,
        language="python",
    )
    note = _make_chunk(
        tmp_path / "notes" / "db.md",
        "We moved the ledger to PostgreSQL and kept the ConfigMap.",
        chunk_type=ChunkType.MARKDOWN_SECTION,
    )

    def fts_rows(db: sqlite3.Connection) -> dict[str, str]:
        return dict(
            db.execute(
                "SELECT c.chunk_type, f.content FROM chunks_fts f JOIN chunks c ON c.rowid = f.rowid"
            )
        )

    backend = SqliteBackend(config, dimension=0, fts_tokenizer="unicode61")
    await backend.initialize()
    try:
        await backend.upsert_chunks([code, note])
        upserted = fts_rows(backend._get_db())
        assert "\ue000" in upserted["python_class"]
        assert "\ue000" not in upserted["markdown_section"]
        assert [r.chunk.id for r in await backend.bm25_search("pipeline", top_k=5)] == [code.id]
        assert await backend.bm25_search("sql", top_k=5) == []
        assert [r.chunk.id for r in await backend.bm25_search("PostgreSQL", top_k=5)] == [note.id]

        await backend.rebuild_fts()
        assert fts_rows(backend._get_db()) == upserted
    finally:
        await backend.close()

    # As a store from before the tail: plain rows and no marker.
    db = sqlite3.connect(config.sqlite_path)
    db.execute(
        "UPDATE chunks_fts SET content = (SELECT c.content FROM chunks c WHERE c.rowid = chunks_fts.rowid)"
    )
    db.execute("DELETE FROM _memtomem_meta WHERE key = 'fts_subtokens_v1'")
    db.commit()
    assert all("\ue000" not in text for text in fts_rows(db).values())
    db.close()

    backend = SqliteBackend(config, dimension=0, fts_tokenizer="unicode61")
    await backend.initialize()
    try:
        migrated = fts_rows(backend._get_db())
        assert migrated == upserted
        assert [r.chunk.id for r in await backend.bm25_search("pipeline", top_k=5)] == [code.id]
    finally:
        await backend.close()


async def _store_at_version_3(
    config: StorageConfig, chunk: Chunk, fts_content: str, *, marker: str | None
) -> None:
    """A store with *chunk* whose keyword row reads *fts_content*, stamped 3."""
    import sqlite3

    backend = SqliteBackend(config, dimension=0, fts_tokenizer="unicode61")
    await backend.initialize()
    await backend.upsert_chunks([chunk])
    await backend.close()
    db = sqlite3.connect(config.sqlite_path)
    db.execute("UPDATE chunks_fts SET content = ?", (fts_content,))
    db.execute("UPDATE _memtomem_meta SET value = '3' WHERE key = 'schema_version'")
    db.execute("DELETE FROM _memtomem_meta WHERE key = 'fts_subtokens_v1'")
    if marker is not None:
        db.execute("INSERT INTO _memtomem_meta VALUES ('fts_subtokens_v1', ?)", (marker,))
    db.commit()
    db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["done", "cursor:999", None])
async def test_moving_to_version_4_repairs_rows_behind_the_earlier_passes(
    tmp_path: Path, marker: str | None
) -> None:
    """The marker says the pass ran, not that no older writer came after it."""
    config = StorageConfig(sqlite_path=tmp_path / "code.db")
    code = _make_chunk(
        tmp_path / "http.py",
        "def fetchClient(): pass",
        chunk_type=ChunkType.PYTHON_FUNCTION,
        language="python",
    )
    await _store_at_version_3(config, code, code.content, marker=marker)
    backend = SqliteBackend(config, dimension=0, fts_tokenizer="unicode61")
    await backend.initialize()
    try:
        assert [r.chunk.id for r in await backend.bm25_search("Client", top_k=5)] == [code.id]
    finally:
        await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["done", None])
async def test_moving_to_version_4_takes_an_earlier_builds_tail_off_a_note(
    tmp_path: Path, marker: str | None
) -> None:
    config = StorageConfig(sqlite_path=tmp_path / "note.db")
    note = _make_chunk(
        tmp_path / "db.md", "We moved to PostgreSQL.", chunk_type=ChunkType.MARKDOWN_SECTION
    )
    tailed = f"{note.content}\n\ue000\ue001 postgre \ue000 sql"
    await _store_at_version_3(config, note, tailed, marker=marker)
    backend = SqliteBackend(config, dimension=0, fts_tokenizer="unicode61")
    await backend.initialize()
    try:
        assert await backend.bm25_search("sql", top_k=5) == []
        rows = backend._get_db().execute("SELECT content FROM chunks_fts").fetchall()
        assert rows == [(note.content,)]
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_a_row_written_between_the_passes_and_the_stamp_is_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older process writes after both passes finished and before the stamp moves."""
    import sqlite3

    from memtomem.storage import sqlite_schema

    config = StorageConfig(sqlite_path=tmp_path / "race.db")
    code = _make_chunk(
        tmp_path / "http.py",
        "def fetchClient(): pass",
        chunk_type=ChunkType.PYTHON_FUNCTION,
        language="python",
    )
    await _store_at_version_3(config, code, code.content, marker=None)
    real = sqlite_schema._rewrite_fts_subtokens
    wrote: list[int] = []

    def then_an_older_writer(db, meta):
        done = real(db, meta)
        if not wrote:
            db.commit()
            other = sqlite3.connect(config.sqlite_path)
            wrote.append(other.execute("UPDATE chunks SET source_stem_cf = NULL").rowcount)
            other.execute("UPDATE chunks_fts SET content = ?", (code.content,))
            other.commit()
            other.close()
        return done

    monkeypatch.setattr(sqlite_schema, "_rewrite_fts_subtokens", then_an_older_writer)
    backend = SqliteBackend(config, dimension=0, fts_tokenizer="unicode61")
    await backend.initialize()
    try:
        assert wrote == [1]
        assert [r.chunk.id for r in await backend.bm25_search("Client", top_k=5)] == [code.id]
        assert [r.chunk.id for r in await backend.bm25_search("http.py", top_k=5)] == [code.id]
    finally:
        await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after", "found"),
    [
        (ChunkType.MARKDOWN_SECTION, ChunkType.CODE_BLOCK, True),
        (ChunkType.CODE_BLOCK, ChunkType.MARKDOWN_SECTION, False),
    ],
)
async def test_a_chunk_that_only_changes_its_type_gets_the_row_of_its_new_type(
    tmp_path: Path, before: ChunkType, after: ChunkType, found: bool
) -> None:
    """An unchanged chunk is refreshed by ``update_chunk_line_ranges``, not upserted."""
    import dataclasses

    chunk = _make_chunk(tmp_path / "s.txt", "class SearchPipeline: pass", chunk_type=before)
    backend = SqliteBackend(
        StorageConfig(sqlite_path=tmp_path / "type.db"), dimension=0, fts_tokenizer="unicode61"
    )
    await backend.initialize()
    try:
        await backend.upsert_chunks([chunk])
        retyped = dataclasses.replace(
            chunk, metadata=dataclasses.replace(chunk.metadata, chunk_type=after)
        )
        assert await backend.update_chunk_line_ranges([retyped]) == 1
        assert bool(await backend.bm25_search("pipeline", top_k=5)) is found
        refreshed = backend._get_db().execute("SELECT content FROM chunks_fts").fetchall()
        await backend.rebuild_fts()
        assert backend._get_db().execute("SELECT content FROM chunks_fts").fetchall() == refreshed
    finally:
        await backend.close()
