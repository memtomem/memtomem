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

        # Exact-case "Update plan.md" keeps exact */plan.md first and includes Update plan.md
        res_cap = _resolve_cited_sources(("plan.md",), sources, "Update plan.md", "Update")
        assert res_cap.sources_by_cited == {
            "plan.md": [
                "/r/src/plan.md",
                "/r/My Notes/plan.md",
                "/r/Other Notes/plan.md",
                "/r/archive/Update plan.md",
            ]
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
            db.execute("UPDATE chunks SET source_file = ?", (win_stored,))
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
                        chunk_type=ChunkType.MARKDOWN_SECTION,
                    ),
                    _make_chunk(
                        tmp_path / "prose_only.md",
                        "회의록에서 일정만 정리한다",
                        chunk_type=ChunkType.MARKDOWN_SECTION,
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
