"""Tests for opt-in Markdown code-fence enrichment (IndexingConfig.enrich_markdown_code_fences)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memtomem.chunking.markdown import (
    MarkdownChunker,
    build_markdown_fence_retrieval_context,
)
from memtomem.config import IndexingConfig
from memtomem.indexing.engine import _merge_short_chunks
from memtomem.models import ChunkType, SearchResult
from memtomem.server.formatters import _format_recall_structured, _format_structured_results


class TestMarkdownFenceEnrichmentUnit:
    def test_default_disabled_emits_empty_retrieval_context(self):
        md = (
            "# Architecture\n\n"
            "## Retry Policy\n\n"
            "Use exponential backoff:\n\n"
            "```py\n"
            "def retry_with_backoff(max_attempts: int) -> None:\n"
            "    pass\n"
            "```\n"
        )
        chunker = MarkdownChunker(IndexingConfig())
        chunks = chunker.chunk_file(Path("/notes/retry.md"), md)
        assert len(chunks) == 1
        assert chunks[0].metadata.retrieval_context == ""
        assert chunks[0].retrieval_content.startswith("# Architecture > ## Retry Policy\n\n")

    def test_enabled_preserves_breadcrumb_on_first_line_and_normalizes_languages(self):
        md = (
            "# Architecture\n\n"
            "## Retry Policy\n\n"
            "Use exponential backoff:\n\n"
            '```py title="client.py"\n'
            "class RetryTransport:\n"
            "    def retry_with_backoff(self, maxRetries: int) -> None:\n"
            "        pass\n"
            "```\n\n"
            "```postgresql\n"
            "CREATE TABLE IF NOT EXISTS retry_events (event_id TEXT);\n"
            "```\n"
        )
        cfg = IndexingConfig(enrich_markdown_code_fences=True)
        chunks = MarkdownChunker(cfg).chunk_file(Path("/notes/retry.md"), md)
        assert len(chunks) == 1
        chunk = chunks[0]
        ctx_lines = chunk.metadata.retrieval_context.splitlines()
        assert ctx_lines[0] == "# Architecture > ## Retry Policy"
        assert "Code fences: python, sql" in ctx_lines[1]
        assert "Symbols: RetryTransport, retry_with_backoff, retry_events" in ctx_lines[1]
        assert "Identifiers: maxRetries" in ctx_lines[1]
        assert chunk.retrieval_content.startswith(
            "# Architecture > ## Retry Policy\nCode fences: python, sql | Symbols:"
        )
        assert chunk.metadata.chunk_type == ChunkType.MARKDOWN_SECTION

    def test_prose_only_sections_stay_unenriched_when_enabled(self):
        md = (
            "# Notes\n\n"
            "## Summary\n\n"
            "Pure prose paragraph without any fenced code blocks.\n\n"
            "## Snippet\n\n"
            "```ts\n"
            "export interface QueryOptions {\n"
            "    maxResults: number;\n"
            "}\n"
            "```\n"
        )
        cfg = IndexingConfig(enrich_markdown_code_fences=True)
        chunks = MarkdownChunker(cfg).chunk_file(Path("/notes/mixed.md"), md)
        assert len(chunks) == 2
        assert chunks[0].metadata.retrieval_context == ""
        assert chunks[1].metadata.retrieval_context.startswith("# Notes > ## Snippet\n")
        assert "Code fences: typescript" in chunks[1].metadata.retrieval_context
        assert "QueryOptions" in chunks[1].metadata.retrieval_context

    def test_sql_schema_qualified_and_concurrently_declarations_extract_leaf_symbols(self):
        from memtomem.search.entity_boost import apply_symbol_boost

        md = (
            "# Schema\n\n"
            "```postgresql\n"
            "CREATE TABLE public.user_accounts (id BIGINT);\n"
            "CREATE UNIQUE INDEX CONCURRENTLY idx_user_email ON public.user_accounts (id);\n"
            "```\n"
        )
        cfg = IndexingConfig(enrich_markdown_code_fences=True)
        (chunk,) = MarkdownChunker(cfg).chunk_file(Path("/notes/schema.md"), md)
        assert "Symbols: user_accounts, idx_user_email" in chunk.metadata.retrieval_context
        assert "public" not in chunk.metadata.retrieval_context
        assert "CONCURRENTLY" not in chunk.metadata.retrieval_context

        # Unenriched SQL fence also gives full definition weight (1.0 -> 1.4x) to leaf names.
        (raw_chunk,) = MarkdownChunker(IndexingConfig()).chunk_file(Path("/notes/schema.md"), md)
        scored = apply_symbol_boost(
            [SearchResult(chunk=raw_chunk, score=0.5, rank=1, source="bm25")],
            ["idx_user_email"],
            max_boost=1.4,
        )
        assert scored[0].score == pytest.approx(0.5 * 1.4)

    def test_large_fence_enrichment_stops_at_budget_in_linear_time(self):
        import time

        big_fence = (
            "```py\n"
            + "\n".join(f"item_var_{i} = call_fn_{i % 500}()" for i in range(6000))
            + "\n```\n"
        )
        t0 = time.perf_counter()
        ctx = build_markdown_fence_retrieval_context(big_fence, ("# Perf",))
        elapsed = time.perf_counter() - t0
        assert "Code fences: python" in ctx
        assert elapsed < 0.25

    def test_bare_fence_without_language_or_symbols_stays_empty(self):
        assert build_markdown_fence_retrieval_context("```\n123\n```", ("# H1",)) == ""

    @pytest.mark.parametrize(
        ("fence_tag", "expected_lang"),
        [
            ("python", "python"),
            ("typescript", "typescript"),
            ("bash", "bash"),
            ("json", "json"),
            ("go", "go"),
            ("text", "text"),
            ("py", "python"),
            ("ts", "typescript"),
            ("rs", "rust"),
            ("postgresql", "sql"),
            ('python title="app.py"', "python"),
            ("{.bash}", "bash"),
            ("mermaid", "mermaid"),
            ("custom_dsl_v2", "custom_dsl_v2"),
        ],
    )
    def test_canonical_alias_and_unknown_fence_tags_chunk_cleanly(self, fence_tag, expected_lang):
        md = f"# Doc\n\n```{fence_tag}\nx = 1\n```\n"
        cfg = IndexingConfig(enrich_markdown_code_fences=True)
        (chunk,) = MarkdownChunker(cfg).chunk_file(Path("/notes/langs.md"), md)
        assert f"Code fences: {expected_lang}" in chunk.metadata.retrieval_context

    def test_section_overlap_borrowing_closing_fence_does_not_leak_into_following_prose(self):
        from dataclasses import replace as dataclass_replace

        from memtomem.search.entity_boost import apply_symbol_boost

        code_lines = [f"val_{i} = compute_step({i})" for i in range(64)]
        prose_paras = [
            f"Prose para {i} discussing prose_only_name_{i} in plain narrative text. " * 3
            for i in range(6)
        ]
        md = (
            "# Operations\n\n"
            "## Rollout\n\n"
            "```py\n" + "\n".join(code_lines) + "\n```\n\n" + "\n\n".join(prose_paras) + "\n"
        )
        cfg = IndexingConfig(
            enrich_markdown_code_fences=True,
            min_chunk_tokens=100,
            target_chunk_tokens=200,
            max_chunk_tokens=300,
            paragraph_split_threshold=100,
            chunk_overlap_tokens=40,
        )
        chunks = MarkdownChunker(cfg).chunk_file(Path("/notes/overlap.md"), md)
        assert len(chunks) >= 2
        second = chunks[1]
        assert second.metadata.overlap_before > 0
        assert "```" in second.content[: second.metadata.overlap_before + 4]
        assert "prose_only_name_0" in second.content
        # The owned span of chunk 2 is pure prose, so it must carry no fence cues.
        assert second.metadata.retrieval_context == ""

        # Symbol boost must ignore the borrowed closing fence both in-memory
        # (with line_map) and after SQLite round-trip (where line_map is None).
        for variant in (second, dataclass_replace(second, line_map=None)):
            scored = apply_symbol_boost(
                [SearchResult(chunk=variant, score=0.5, rank=1, source="bm25")],
                ["prose_only_name_0"],
                max_boost=1.35,
            )
            assert scored[0].score == pytest.approx(0.5)

    def test_short_sibling_merge_refreshes_breadcrumb_and_combines_fence_cues(self):
        md = (
            "# Playbook\n\n"
            "## Python Client\n\n"
            "```py\n"
            "def fetch_items():\n"
            "    return []\n"
            "```\n\n"
            "## Rust Worker\n\n"
            "```rs\n"
            "pub fn drain_queue() {}\n"
            "```\n"
        )
        cfg = IndexingConfig(enrich_markdown_code_fences=True)
        raw_chunks = MarkdownChunker(cfg).chunk_file(Path("/notes/playbook.md"), md)
        assert len(raw_chunks) == 2
        merged = _merge_short_chunks(raw_chunks, min_tokens=200, max_tokens=512, target_tokens=384)
        assert len(merged) == 1
        ctx_lines = merged[0].metadata.retrieval_context.splitlines()
        assert ctx_lines[0] == "# Playbook"
        assert "Code fences: python, rust" in ctx_lines[1]
        assert "fetch_items" in ctx_lines[1]
        assert "drain_queue" in ctx_lines[1]

    def test_structured_search_and_recall_preserve_default_and_prose_shape(self):
        md = "# Guide\n\n## Example\n\n```py\ndef run_check():\n    pass\n```\n"
        expected_keys = {
            "rank",
            "score",
            "source",
            "hierarchy",
            "namespace",
            "chunk_id",
            "content",
            "source_file",
            "heading_hierarchy",
            "section_start_line",
            "start_line",
            "end_line",
        }

        # Default (enrich_markdown_code_fences=False): exact minimal shape.
        (default_chunk,) = MarkdownChunker(IndexingConfig()).chunk_file(Path("/notes/guide.md"), md)
        default_search = json.loads(
            _format_structured_results(
                [SearchResult(chunk=default_chunk, score=0.9, rank=1, source="bm25")]
            )
        )
        default_recall = json.loads(_format_recall_structured([default_chunk]))
        assert set(default_search["results"][0]) == expected_keys
        assert set(default_recall["results"][0]) == {
            "chunk_id",
            "namespace",
            "source",
            "hierarchy",
            "content",
            "created_at",
            "tags",
            "source_file",
            "heading_hierarchy",
            "section_start_line",
            "start_line",
            "end_line",
        }

        # Opt-in (enrich_markdown_code_fences=True): exposes retrieval_context
        # while still omitting code-only chunk_type / language keys on Markdown.
        cfg_on = IndexingConfig(enrich_markdown_code_fences=True)
        (enriched_chunk,) = MarkdownChunker(cfg_on).chunk_file(Path("/notes/guide.md"), md)
        enriched_search = json.loads(
            _format_structured_results(
                [SearchResult(chunk=enriched_chunk, score=0.9, rank=1, source="bm25")]
            )
        )
        enriched_recall = json.loads(_format_recall_structured([enriched_chunk]))
        assert set(enriched_search["results"][0]) == expected_keys | {"retrieval_context"}
        assert "chunk_type" not in enriched_search["results"][0]
        assert "language" not in enriched_search["results"][0]
        assert "chunk_type" not in enriched_recall["results"][0]
        assert "language" not in enriched_recall["results"][0]


class TestMarkdownFenceEnrichmentBoundedAndSearch:
    def test_bound_chunks_avoids_duplicate_breadcrumb_and_scopes_fragment_cues(self, tmp_path):
        tokenizers = pytest.importorskip("tokenizers")
        from memtomem.chunking.bounded import bound_chunks

        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tokenizer = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={char: index for index, char in enumerate(alphabet)},
                merges=[],
            )
        )
        tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tokenizer.save(str(tok_path))

        prose_block = " ".join(["architecture decision prose rationale"] * 12)
        md = (
            "# System Design\n\n"
            "## Storage Layer\n\n"
            f"{prose_block}\n\n"
            "```py\n"
            "def rebuild_fts_shadow():\n"
            "    return True\n"
            "```\n"
        )
        cfg = IndexingConfig(
            enrich_markdown_code_fences=True,
            max_chunk_tokens=1024,
            hard_max_chunk_tokens=180,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=256,
            chunk_model_tokens=512,
        )
        raw = MarkdownChunker(cfg).chunk_file(Path("/notes/design.md"), md)
        assert len(raw) == 1
        bounded = bound_chunks(raw, cfg, source_labels=True)
        assert len(bounded) >= 2

        for part in bounded:
            ctx_lines = part.metadata.retrieval_context.splitlines()
            assert ctx_lines.count("# System Design > ## Storage Layer") == 1
            if "```py" in part.content:
                assert any("Code fences: python" in ln for ln in ctx_lines)
            else:
                assert not any("Code fences:" in ln for ln in ctx_lines)

    def test_bound_chunks_splits_oversized_fence_preserving_continuation_and_closing_prose(
        self, tmp_path
    ):
        tokenizers = pytest.importorskip("tokenizers")
        from memtomem.chunking.bounded import bound_chunks

        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tokenizer = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={char: index for index, char in enumerate(alphabet)},
                merges=[],
            )
        )
        tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tokenizer.save(str(tok_path))

        code_lines = [
            f"def step_handler_{i:02d}(input_val: int) -> int:\n    return input_val + {i}"
            for i in range(12)
        ]
        trailing_prose = "\n\n".join(
            [f"Follow-up prose paragraph {i} mentioning prose_only_marker_{i}." for i in range(4)]
        )
        md = (
            "# Runbook\n\n"
            "## Pipeline Steps\n\n"
            "```py\n" + "\n\n".join(code_lines) + "\n```\n\n" + trailing_prose + "\n"
        )
        cfg = IndexingConfig(
            enrich_markdown_code_fences=True,
            max_chunk_tokens=4096,
            hard_max_chunk_tokens=160,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=256,
            chunk_model_tokens=512,
        )
        raw = MarkdownChunker(cfg).chunk_file(Path("/notes/runbook.md"), md)
        assert len(raw) == 1
        bounded = bound_chunks(raw, cfg, source_labels=True)
        assert len(bounded) >= 4

        # Continuation fragments inside the fence (no opening ```py line of their own)
        # must keep ``Code fences: python`` and their own step_handler_* symbols.
        continuation_frags = [
            p
            for p in bounded
            if "def step_handler_" in p.content and not p.content.lstrip().startswith("```py")
        ]
        assert continuation_frags, "expected at least one mid-fence continuation fragment"
        for frag in continuation_frags:
            assert "Code fences: python" in frag.metadata.retrieval_context
            assert "Symbols: step_handler_" in frag.metadata.retrieval_context

        # Pure trailing-prose fragments (including one starting with the closing ```)
        # must never treat the closing delimiter as an opener over trailing prose.
        from memtomem.search.entity_boost import apply_symbol_boost

        prose_frags = [p for p in bounded if "def step_handler_" not in p.content]
        assert prose_frags, "expected trailing prose fragment(s)"
        for frag in prose_frags:
            assert "Code fences:" not in frag.metadata.retrieval_context
            assert "prose_only_marker_" not in frag.metadata.retrieval_context
            scored = apply_symbol_boost(
                [SearchResult(chunk=frag, score=0.5, rank=1, source="bm25")],
                ["prose_only_marker_0"],
                max_boost=1.5,
            )
            assert scored[0].score == pytest.approx(0.5)

    @pytest.mark.parametrize("enrich", [True, False])
    def test_mixed_code_closing_fence_and_prose_fragment_boosts_only_code(self, tmp_path, enrich):
        tokenizers = pytest.importorskip("tokenizers")
        from memtomem.chunking.bounded import bound_chunks
        from memtomem.search.entity_boost import apply_symbol_boost

        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tokenizer = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={char: index for index, char in enumerate(alphabet)},
                merges=[],
            )
        )
        tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tokenizer.save(str(tok_path))

        code_lines = [f"step_{i:02d} = run_step_{i:02d}()" for i in range(9)]
        md = (
            "# Runbook\n\n"
            "```py\n" + "\n".join(code_lines) + "\n```\n\n"
            "Short prose_only_marker here.\n"
        )
        cfg = IndexingConfig(
            enrich_markdown_code_fences=enrich,
            max_chunk_tokens=4096,
            hard_max_chunk_tokens=160,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=256,
            chunk_model_tokens=512,
        )
        raw = MarkdownChunker(cfg).chunk_file(Path("/notes/mixed_frag.md"), md)
        bounded = bound_chunks(raw, cfg, source_labels=True)
        mixed_frags = [
            p
            for p in bounded
            if "run_step_" in p.content and "```" in p.content and "prose_only_marker" in p.content
        ]
        assert mixed_frags, "expected a continuation fragment holding code + closing ``` + prose"
        frag = mixed_frags[0]

        # Trailing prose identifier after the closing fence must NOT be boosted.
        prose_scored = apply_symbol_boost(
            [SearchResult(chunk=frag, score=0.5, rank=1, source="bm25")],
            ["prose_only_marker"],
            max_boost=1.5,
        )
        assert prose_scored[0].score == pytest.approx(0.5)

        # Real code identifier before the closing fence MUST receive half-weight reference boost.
        code_scored = apply_symbol_boost(
            [SearchResult(chunk=frag, score=0.5, rank=1, source="bm25")],
            ["run_step_08"],
            max_boost=1.5,
        )
        assert code_scored[0].score == pytest.approx(0.5 * 1.25)

    @pytest.mark.asyncio
    async def test_bm25_matches_normalized_fence_language_when_enabled(self, bm25_only_components):
        components, mem_dir = bm25_only_components
        note = mem_dir / "snippet.md"
        note.write_text(
            "# Operations\n\n## Helper\n\n```py\ndef sync_cursor_batch():\n    return 1\n```\n",
            encoding="utf-8",
        )
        # Default off: "python" does not appear anywhere in the note (only ``py``).
        await components.index_engine.index_path(mem_dir, recursive=True)
        hits_off, _ = await components.search_pipeline.search("python sync_cursor_batch", top_k=5)
        assert not any("python" in r.chunk.retrieval_content.lower() for r in hits_off)

        # Opt-in on: re-indexing with enrich_markdown_code_fences=True indexes "python".
        components.config.indexing.enrich_markdown_code_fences = True
        components.index_engine._config.enrich_markdown_code_fences = True
        await components.index_engine.index_path(mem_dir, recursive=True, force=True)
        hits_on, _ = await components.search_pipeline.search("python", top_k=5)
        assert any(Path(r.chunk.metadata.source_file).name == "snippet.md" for r in hits_on)

    @pytest.mark.asyncio
    async def test_memory_doctor_detects_fence_enrichment_toggles_in_both_directions(
        self, tmp_path, monkeypatch
    ):
        from helpers import isolate_memtomem_env
        import memtomem.cli.memory_doctor_cmd as doc_mod
        from memtomem.config import Mem2MemConfig, StorageConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.indexing.engine import IndexEngine
        from memtomem.storage.sqlite_backend import SqliteBackend

        isolate_memtomem_env(monkeypatch)
        mem_dir = tmp_path / "notes"
        mem_dir.mkdir()
        note = mem_dir / "guide.md"
        note.write_text(
            "# Operations\n\n## Helper\n\n```py\ndef sync_cursor_batch():\n    return 1\n```\n",
            encoding="utf-8",
        )
        db_path = tmp_path / "doctor_fence.db"
        cfg = Mem2MemConfig(
            storage=StorageConfig(sqlite_path=db_path),
            indexing=IndexingConfig(
                memory_dirs=[str(mem_dir)],
                min_chunk_tokens=0,
                enrich_markdown_code_fences=False,
            ),
        )
        storage = SqliteBackend(
            cfg.storage, dimension=0, embedding_provider="none", embedding_model=""
        )
        await storage.initialize()
        try:
            engine_off = IndexEngine(storage, NoopEmbedder(), cfg.indexing)
            assert not (await engine_off.index_file(note)).errors

            def _stale_items(active_cfg: Mem2MemConfig) -> list[str]:
                reports = doc_mod._gather_reports(config=active_cfg, inspect_dirs=[mem_dir])
                report = next(r for r in reports if not r.path.startswith("("))
                for finding in report.findings:
                    if finding.check == "stale_index":
                        return list(finding.items)
                return []

            # Fresh when enrichment stays False.
            assert _stale_items(cfg) == []

            # Toggle False -> True: doctor reports stale_index, and plain index_file repairs it.
            cfg.indexing.enrich_markdown_code_fences = True
            assert _stale_items(cfg) == ["guide.md"]

            engine_on = IndexEngine(storage, NoopEmbedder(), cfg.indexing)
            assert not (await engine_on.index_file(note, force=False)).errors
            assert _stale_items(cfg) == []
            stored_on = await storage.list_chunks_by_source(note, limit=None)
            assert "Code fences: python" in stored_on[0].metadata.retrieval_context

            # Toggle True -> False: doctor reports stale_index again, and plain index_file clears it.
            cfg.indexing.enrich_markdown_code_fences = False
            assert _stale_items(cfg) == ["guide.md"]

            assert not (await engine_off.index_file(note, force=False)).errors
            assert _stale_items(cfg) == []
            stored_off = await storage.list_chunks_by_source(note, limit=None)
            assert stored_off[0].metadata.retrieval_context == ""
        finally:
            await storage.close()

    @pytest.mark.asyncio
    async def test_engine_to_sqlite_double_overlap_strips_full_borrowed_extent(
        self, tmp_path
    ) -> None:
        from memtomem.config import StorageConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.indexing.engine import IndexEngine
        from memtomem.search.entity_boost import _owned_chunk_content, apply_symbol_boost
        from memtomem.storage.sqlite_backend import SqliteBackend

        mem_dir = tmp_path / "notes"
        mem_dir.mkdir()
        note = mem_dir / "overlap_engine.md"
        code_lines = [f"val_{i} = compute_step({i})" for i in range(64)]
        prose_paras = [
            f"Prose para {i} discussing prose_only_name_{i} in plain narrative text. " * 3
            for i in range(6)
        ]
        note.write_text(
            "# Operations\n\n## Rollout\n\n```py\n"
            + "\n".join(code_lines)
            + "\n```\n\n"
            + "\n\n".join(prose_paras)
            + "\n",
            encoding="utf-8",
        )
        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "double_overlap.db"),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
        )
        await storage.initialize()
        try:
            idx_cfg = IndexingConfig(
                memory_dirs=[str(mem_dir)],
                enrich_markdown_code_fences=True,
                min_chunk_tokens=100,
                target_chunk_tokens=200,
                max_chunk_tokens=300,
                paragraph_split_threshold=100,
                chunk_overlap_tokens=40,
            )
            engine = IndexEngine(storage, NoopEmbedder(), idx_cfg)
            assert not (await engine.index_file(note)).errors

            stored = await storage.list_chunks_by_source(note, limit=None)
            assert len(stored) >= 2
            second = stored[1]
            # SQLite round-trip drops line_map; cumulative overlap_before must cover both
            # MarkdownChunker's section overlap and IndexEngine._add_overlap's prefix.
            assert second.line_map is None
            assert second.metadata.overlap_before > 0
            owned = _owned_chunk_content(second)
            assert "```" not in owned
            assert "prose_only_name_0" in owned

            scored = apply_symbol_boost(
                [SearchResult(chunk=second, score=0.5, rank=1, source="bm25")],
                ["prose_only_name_0"],
                max_boost=1.35,
            )
            assert scored[0].score == pytest.approx(0.5)
        finally:
            await storage.close()

    @pytest.mark.asyncio
    async def test_read_only_root_intact_markdown_with_unclosed_bare_fence_boosts_only_code(
        self, tmp_path
    ) -> None:
        from memtomem.config import StorageConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.indexing.engine import IndexEngine
        from memtomem.search.entity_boost import apply_symbol_boost
        from memtomem.storage.sqlite_backend import SqliteBackend

        writable_dir = tmp_path / "writable_notes"
        writable_dir.mkdir()
        ro_dir = tmp_path / "ro_notes"
        ro_dir.mkdir()
        note = ro_dir / "unclosed.md"
        note.write_text(
            "# Incident\n\n"
            "Prose narrative mentioning retry_request before an unclosed bare fence.\n\n"
            "```\n"
            "def actual_fenced_fn():\n"
            "    return retry_budget()\n",
            encoding="utf-8",
        )
        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "ro_fence.db"),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
        )
        await storage.initialize()
        try:
            idx_cfg = IndexingConfig(
                memory_dirs=[str(writable_dir)],
                read_only_memory_dirs=[str(ro_dir)],
                min_chunk_tokens=0,
            )
            engine = IndexEngine(storage, NoopEmbedder(), idx_cfg)
            assert not (await engine.index_file(note)).errors

            (stored_chunk,) = await storage.list_chunks_by_source(note, limit=None)
            assert stored_chunk.metadata.source_read_only is True
            assert stored_chunk.metadata.open_code_fence == ""

            # Prose identifier before the unclosed bare fence must receive 0 boost.
            prose_scored = apply_symbol_boost(
                [SearchResult(chunk=stored_chunk, score=0.5, rank=1, source="bm25")],
                ["retry_request"],
                max_boost=1.5,
            )
            assert prose_scored[0].score == pytest.approx(0.5)

            # Declared function inside the unclosed bare fence receives full 1.0 weight.
            def_scored = apply_symbol_boost(
                [SearchResult(chunk=stored_chunk, score=0.5, rank=1, source="bm25")],
                ["actual_fenced_fn"],
                max_boost=1.5,
            )
            assert def_scored[0].score == pytest.approx(0.5 * 1.5)

            # Referenced identifier inside the unclosed bare fence receives half 0.5 weight.
            ref_scored = apply_symbol_boost(
                [SearchResult(chunk=stored_chunk, score=0.5, rank=1, source="bm25")],
                ["retry_budget"],
                max_boost=1.5,
            )
            assert ref_scored[0].score == pytest.approx(0.5 * 1.25)
        finally:
            await storage.close()

    def test_fence_location_runs_once_per_parent_section_and_bounded_chunk(
        self, tmp_path, monkeypatch
    ) -> None:
        tokenizers = pytest.importorskip("tokenizers")
        import memtomem.chunking.markdown as md_mod
        from memtomem.chunking.bounded import bound_chunks

        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tokenizer = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={char: index for index, char in enumerate(alphabet)},
                merges=[],
            )
        )
        tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tokenizer.save(str(tok_path))

        locate_calls = 0
        real_locate = md_mod._locate_fences

        def counting_locate(text: str):
            nonlocal locate_calls
            locate_calls += 1
            return real_locate(text)

        monkeypatch.setattr(md_mod, "_locate_fences", counting_locate)

        # 1) MarkdownChunker splitting a long prose-only section and a fenced section
        prose_paras = [f"Narrative paragraph {i} without any code blocks. " * 6 for i in range(18)]
        fenced_paras = [
            f"```py\ndef stage_{i}():\n    return {i}\n```\n\n" + ("Explanation prose. " * 6)
            for i in range(10)
        ]
        md_doc = (
            "# Long Prose\n\n"
            + "\n\n".join(prose_paras)
            + "\n\n# Fenced Steps\n\n"
            + "\n\n".join(fenced_paras)
            + "\n"
        )
        split_cfg = IndexingConfig(
            enrich_markdown_code_fences=True,
            min_chunk_tokens=40,
            target_chunk_tokens=80,
            max_chunk_tokens=110,
            paragraph_split_threshold=40,
        )
        locate_calls = 0
        sub_chunks = MarkdownChunker(split_cfg).chunk_file(Path("/notes/long.md"), md_doc)
        assert len(sub_chunks) >= 12
        # Only 2 sections in the document -> exactly 2 _locate_fences calls total.
        assert locate_calls == 2

        # 2) bound_chunks splitting one large parent MARKDOWN_SECTION into many fragments
        bound_cfg = IndexingConfig(
            enrich_markdown_code_fences=True,
            max_chunk_tokens=8192,
            hard_max_chunk_tokens=140,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=256,
            chunk_model_tokens=512,
        )
        one_section = "# Single Section\n\n" + "\n\n".join(fenced_paras) + "\n"
        raw_parent = MarkdownChunker(bound_cfg).chunk_file(Path("/notes/parent.md"), one_section)
        assert len(raw_parent) == 1

        locate_calls = 0
        fragments = bound_chunks(raw_parent, bound_cfg, source_labels=True)
        assert len(fragments) >= 8
        # Locate fences runs once on the parent chunk, never once per fragment.
        assert locate_calls == 1

    @pytest.mark.asyncio
    async def test_bounded_fragment_starting_on_closing_fence_does_not_boost_trailing_prose(
        self, tmp_path, monkeypatch
    ) -> None:
        tokenizers = pytest.importorskip("tokenizers")
        import memtomem.chunking.bounded as bounded_mod
        from memtomem.config import StorageConfig
        from memtomem.search.entity_boost import apply_symbol_boost
        from memtomem.storage.sqlite_backend import SqliteBackend

        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tokenizer = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={char: index for index, char in enumerate(alphabet)},
                merges=[],
            )
        )
        tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tokenizer.save(str(tok_path))

        cfg = IndexingConfig(
            enrich_markdown_code_fences=True,
            max_chunk_tokens=8192,
            hard_max_chunk_tokens=200,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=128,
            chunk_model_tokens=512,
        )
        md = (
            "# Handler\n\n"
            "```python\n"
            "def actual_code_fn():\n"
            "    return compute_budget()\n"
            "```\n"
            "Trailing prose mentioning leak_symbol and casual narrative after closer.\n"
        )
        (parent_chunk,) = MarkdownChunker(cfg).chunk_file(tmp_path / "closer_split.md", md)
        closer_idx = parent_chunk.content.rindex("```")

        monkeypatch.setattr(
            bounded_mod.TokenBudget,
            "spans",
            lambda self, text: [(0, closer_idx), (closer_idx, len(text))],
        )
        frag_code, frag_closer = bounded_mod.bound_chunks([parent_chunk], cfg, source_labels=False)
        assert frag_closer.content.startswith("```\nTrailing prose")
        assert frag_closer.metadata.open_code_fence == "```"
        assert "Code fences:" not in frag_closer.metadata.retrieval_context
        assert "Symbols:" not in frag_closer.metadata.retrieval_context
        assert "Identifiers:" not in frag_closer.metadata.retrieval_context

        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "closer.db"),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
        )
        await storage.initialize()
        try:
            await storage.upsert_chunks([frag_code, frag_closer])
            stored = await storage.list_chunks_by_source(tmp_path / "closer_split.md", limit=None)
            stored_by_line = sorted(stored, key=lambda c: c.metadata.start_line)
            stored_code, stored_closer = stored_by_line[0], stored_by_line[1]
            assert stored_closer.metadata.open_code_fence == "```"

            prose_scored = apply_symbol_boost(
                [SearchResult(chunk=stored_closer, score=0.5, rank=1, source="bm25")],
                ["leak_symbol"],
                max_boost=1.5,
            )
            assert prose_scored[0].score == pytest.approx(0.5)

            code_scored = apply_symbol_boost(
                [SearchResult(chunk=stored_code, score=0.5, rank=1, source="bm25")],
                ["actual_code_fn"],
                max_boost=1.5,
            )
            assert code_scored[0].score == pytest.approx(0.5 * 1.5)
        finally:
            await storage.close()

    @pytest.mark.parametrize(
        "outer_open,outer_close", [("````python", "````"), ("~~~python", "~~~")]
    )
    @pytest.mark.asyncio
    async def test_four_backtick_and_tilde_fence_continuations_ignore_inner_triple_backticks(
        self, tmp_path, outer_open: str, outer_close: str
    ) -> None:
        tokenizers = pytest.importorskip("tokenizers")
        from dataclasses import replace as _dc_replace
        from memtomem.config import StorageConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.indexing.engine import IndexEngine
        from memtomem.search.entity_boost import _owned_chunk_content, apply_symbol_boost
        from memtomem.storage.sqlite_backend import SqliteBackend

        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tokenizer = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={char: index for index, char in enumerate(alphabet)},
                merges=[],
            )
        )
        tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tokenizer.save(str(tok_path))

        mem_dir = tmp_path / "notes"
        mem_dir.mkdir()
        note = mem_dir / "nested_fence.md"
        first_half = "\n".join(
            f"def warmup_stage_{i}():\n    return helper_step_{i}()" for i in range(10)
        )
        note.write_text(
            "# Nested Fence\n\n"
            f"{outer_open}\n"
            f"{first_half}\n\n"
            "```\n"
            "inner literal triple backtick block\n"
            "```\n"
            "def survived_after_inner_ticks():\n"
            "    return post_inner_helper()\n"
            f"{outer_close}\n"
            "Trailing prose after outer closer mentioning outside_prose_token.\n",
            encoding="utf-8",
        )
        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "nested.db"),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
        )
        await storage.initialize()
        try:
            idx_cfg = IndexingConfig(
                memory_dirs=[str(mem_dir)],
                enrich_markdown_code_fences=True,
                min_chunk_tokens=0,
                max_chunk_tokens=8192,
                hard_max_chunk_tokens=360,
                chunk_tokenizer_path=str(tok_path),
                chunk_context_tokens=128,
                chunk_model_tokens=512,
                chunk_overlap_tokens=0,
            )
            engine = IndexEngine(storage, NoopEmbedder(), idx_cfg)
            assert not (await engine.index_file(note)).errors

            stored = sorted(
                await storage.list_chunks_by_source(note, limit=None),
                key=lambda c: c.metadata.start_line,
            )
            assert len(stored) >= 2
            continuation = next(
                c for c in stored if "survived_after_inner_ticks" in _owned_chunk_content(c)
            )
            assert "```\ninner literal triple backtick block\n```" in _owned_chunk_content(
                continuation
            )
            assert continuation.metadata.open_code_fence == outer_open
            assert "Code fences: python" in continuation.metadata.retrieval_context
            assert "survived_after_inner_ticks" in continuation.metadata.retrieval_context

            raw_cont = _dc_replace(
                continuation,
                metadata=_dc_replace(continuation.metadata, retrieval_context=""),
            )
            boosted_def = apply_symbol_boost(
                [SearchResult(chunk=raw_cont, score=0.5, rank=1, source="bm25")],
                ["survived_after_inner_ticks"],
                max_boost=1.5,
            )
            assert boosted_def[0].score == pytest.approx(0.5 * 1.5)

            for ch in stored:
                if "outside_prose_token" in _owned_chunk_content(ch):
                    raw_ch = _dc_replace(
                        ch,
                        metadata=_dc_replace(ch.metadata, retrieval_context=""),
                    )
                    prose_res = apply_symbol_boost(
                        [SearchResult(chunk=raw_ch, score=0.5, rank=1, source="bm25")],
                        ["outside_prose_token"],
                        max_boost=1.5,
                    )
                    assert prose_res[0].score == pytest.approx(0.5)
        finally:
            await storage.close()

    @pytest.mark.asyncio
    async def test_hash_matched_reindex_upgrades_legacy_overlap_and_fence_and_receipt(
        self, tmp_path
    ) -> None:
        from memtomem.config import StorageConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.indexing import source_receipt
        from memtomem.indexing.engine import IndexEngine
        from memtomem.search.entity_boost import apply_symbol_boost
        from memtomem.storage.sqlite_backend import SqliteBackend
        from memtomem.storage.sqlite_helpers import norm_path

        class _CountingNoopEmbedder(NoopEmbedder):
            def __init__(self) -> None:
                super().__init__()
                self.embed_calls = 0

            async def embed_texts(self, texts):
                self.embed_calls += 1
                return await super().embed_texts(texts)

        mem_dir = tmp_path / "notes"
        mem_dir.mkdir()
        note = mem_dir / "upgrade.md"
        code_block = "\n".join(
            f"def legacy_code_fn_{i}():\n    return legacy_ref_{i}()" for i in range(14)
        )
        prose_tail = " ".join(
            f"Prose explanation sentence {i} without code symbols." for i in range(35)
        )
        note.write_text(
            f"# Upgrade\n\n````python\n{code_block}\n````\n\n{prose_tail}\n",
            encoding="utf-8",
        )
        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "upgrade.db"),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
        )
        await storage.initialize()
        try:
            idx_cfg = IndexingConfig(
                memory_dirs=[str(mem_dir)],
                enrich_markdown_code_fences=False,
                min_chunk_tokens=0,
                target_chunk_tokens=60,
                max_chunk_tokens=100,
                chunk_overlap_tokens=16,
                paragraph_split_threshold=30,
            )
            embedder = _CountingNoopEmbedder()
            engine = IndexEngine(storage, embedder, idx_cfg)
            assert not (await engine.index_file(note)).errors

            key = norm_path(note)
            db = storage._get_db()
            src_hash, policy = db.execute(
                "SELECT source_hash, policy FROM source_index_receipts WHERE source_file=?",
                (key,),
            ).fetchone()
            initial_chunks = sorted(
                await storage.list_chunks_by_source(note, limit=None),
                key=lambda c: c.metadata.start_line,
            )
            assert len(initial_chunks) >= 2
            assert source_receipt.reusable(db, key, src_hash, policy, 0) == len(initial_chunks)

            expected_meta = {
                str(c.id): (
                    c.metadata.overlap_before,
                    c.metadata.overlap_after,
                    c.metadata.open_code_fence,
                )
                for c in initial_chunks
            }
            assert any(v[0] > 0 for v in expected_meta.values())

            # Simulate pre-upgrade rows holding truncated non-cumulative overlap and blank fence spec
            db.execute(
                "UPDATE chunks SET overlap_before = CASE WHEN overlap_before > 4 THEN 4 ELSE 0 END, "
                "overlap_after = 0, open_code_fence = '' WHERE source_file = ?",
                (key,),
            )
            db.commit()

            # Receipt digest now covers overlap_before/overlap_after/open_code_fence -> invalidates!
            assert source_receipt.reusable(db, key, src_hash, policy, 0) is None

            embedder.embed_calls = 0
            assert not (await engine.index_file(note)).errors
            # Hash-matched path refreshes columns in place without re-embedding!
            assert embedder.embed_calls == 0

            refreshed_chunks = sorted(
                await storage.list_chunks_by_source(note, limit=None),
                key=lambda c: c.metadata.start_line,
            )
            for c in refreshed_chunks:
                assert (
                    c.metadata.overlap_before,
                    c.metadata.overlap_after,
                    c.metadata.open_code_fence,
                ) == expected_meta[str(c.id)]
            assert source_receipt.reusable(db, key, src_hash, policy, 0) == len(refreshed_chunks)

            prose_chunk = refreshed_chunks[-1]
            scored = apply_symbol_boost(
                [SearchResult(chunk=prose_chunk, score=0.5, rank=1, source="bm25")],
                ["legacy_code_fn_13", "legacy_ref_13"],
                max_boost=1.5,
            )
            assert scored[0].score == pytest.approx(0.5)
        finally:
            await storage.close()

    @pytest.mark.asyncio
    async def test_export_import_preserves_open_code_fence_and_rejects_malformed_spec(
        self, tmp_path
    ) -> None:
        import json as _json
        from memtomem.config import StorageConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.models import Chunk, ChunkMetadata
        from memtomem.search.entity_boost import apply_symbol_boost
        from memtomem.storage.sqlite_backend import SqliteBackend
        from memtomem.tools.bundle_format import BundleValidationError, validate_records
        from memtomem.tools.export_import import (
            _chunk_to_dict,
            _dict_to_chunk,
            export_chunks,
            import_chunks,
        )

        note_path = tmp_path / "exported_fence.md"
        cont_chunk = Chunk(
            content=(
                "```\ninner literal fence\n```\n"
                "def imported_after_inner_fn():\n"
                "    return imported_helper()\n"
                "````\n"
                "Trailing prose mentioning unboosted_prose_ident.\n"
            ),
            metadata=ChunkMetadata(
                source_file=note_path,
                heading_hierarchy=("# Exported",),
                chunk_type=ChunkType.MARKDOWN_SECTION,
                start_line=10,
                end_line=17,
                open_code_fence="````python",
            ),
        )
        plain_chunk = Chunk(
            content="Plain prose note.",
            metadata=ChunkMetadata(
                source_file=note_path,
                heading_hierarchy=("# Plain",),
                chunk_type=ChunkType.MARKDOWN_SECTION,
                start_line=1,
                end_line=3,
            ),
        )

        # Ordinary chunks omit open_code_fence from wire dict; continuation chunks include it.
        assert "open_code_fence" not in _chunk_to_dict(plain_chunk)
        cont_dict = _chunk_to_dict(cont_chunk)
        assert cont_dict["open_code_fence"] == "````python"

        # Malformed open_code_fence is rejected by both validate_records and _dict_to_chunk.
        bad_record = dict(cont_dict, open_code_fence="``invalid")
        with pytest.raises(BundleValidationError):
            validate_records([bad_record], [], "4")
        with pytest.raises(ValueError, match="Invalid open_code_fence"):
            _dict_to_chunk(bad_record)

        # Legacy v4 record without open_code_fence still validates and defaults to "".
        legacy_record = dict(cont_dict)
        legacy_record.pop("open_code_fence")
        validate_records([legacy_record], [], "4")
        assert _dict_to_chunk(legacy_record)[0].metadata.open_code_fence == ""

        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "exp_imp.db"),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
        )
        await storage.initialize()
        try:
            await storage.upsert_chunks([plain_chunk, cont_chunk])
            bundle_path = tmp_path / "bundle.json"
            await export_chunks(storage, output_path=bundle_path)
            raw_payload = _json.loads(bundle_path.read_text(encoding="utf-8"))
            assert any(r.get("open_code_fence") == "````python" for r in raw_payload["chunks"])

            await storage.delete_by_source(note_path)
            assert await storage.list_chunks_by_source(note_path) == []

            stats = await import_chunks(
                storage,
                NoopEmbedder(),
                bundle_path,
                preserve_ids=True,
                extract_entities=False,
            )
            assert stats.imported_chunks == 2
            restored = {
                c.metadata.start_line: c
                for c in await storage.list_chunks_by_source(note_path, limit=None)
            }
            restored_cont = restored[10]
            assert restored_cont.metadata.open_code_fence == "````python"

            code_scored = apply_symbol_boost(
                [SearchResult(chunk=restored_cont, score=0.5, rank=1, source="bm25")],
                ["imported_after_inner_fn"],
                max_boost=1.5,
            )
            assert code_scored[0].score == pytest.approx(0.5 * 1.5)

            prose_scored = apply_symbol_boost(
                [SearchResult(chunk=restored_cont, score=0.5, rank=1, source="bm25")],
                ["unboosted_prose_ident"],
                max_boost=1.5,
            )
            assert prose_scored[0].score == pytest.approx(0.5)

            # Foreign bundle smuggling a secret in open_code_fence is blocked by
            # ADR-0006 Axis F.3 metadata redaction scan.
            from memtomem.tools.export_import import ImportPrivacyError

            foreign_payload = dict(raw_payload)
            foreign_payload.pop("provenance", None)
            foreign_chunks = [dict(rec) for rec in raw_payload["chunks"]]
            foreign_chunks[1]["open_code_fence"] = "```ghp_" + "a" * 36
            foreign_payload["chunks"] = foreign_chunks
            foreign_bundle_path = tmp_path / "foreign_secret_fence.json"
            foreign_bundle_path.write_text(_json.dumps(foreign_payload), encoding="utf-8")
            with pytest.raises(ImportPrivacyError):
                await import_chunks(
                    storage,
                    NoopEmbedder(),
                    foreign_bundle_path,
                    extract_entities=False,
                )
        finally:
            await storage.close()

    @pytest.mark.asyncio
    async def test_sibling_merge_strips_borrowed_closing_fence_before_restoring_heading(
        self, tmp_path
    ) -> None:
        from memtomem.config import StorageConfig
        from memtomem.embedding.noop import NoopEmbedder
        from memtomem.indexing.engine import IndexEngine
        from memtomem.search.entity_boost import _owned_chunk_content, apply_symbol_boost
        from memtomem.storage.sqlite_backend import SqliteBackend

        mem_dir = tmp_path / "notes"
        mem_dir.mkdir()
        note = mem_dir / "sibling_merge.md"
        sec_a_intro = ("Intro context words. " * 12).strip()
        note.write_text(
            "# Runbook\n\n"
            "## Section A\n\n"
            f"{sec_a_intro}\n\n"
            "```python\n"
            "def only_in_sec_a_fence():\n"
            "    return helper_in_fence()\n"
            "```\n\n"
            "Short tail note after fence.\n\n"
            "## Section B\n\n"
            "Ordinary prose mentioning sibling_prose_symbol after merge.\n",
            encoding="utf-8",
        )

        idx_cfg = IndexingConfig(
            memory_dirs=[str(mem_dir)],
            enrich_markdown_code_fences=True,
            min_chunk_tokens=30,
            target_chunk_tokens=60,
            max_chunk_tokens=85,
            chunk_overlap_tokens=15,
            paragraph_split_threshold=20,
        )

        # Verify raw MarkdownChunker produces a short continuation sub-chunk carrying
        # a borrowed closing fence in overlap_before before IndexEngine merges it with Section B.
        raw_chunks = MarkdownChunker(idx_cfg).chunk_file(note, note.read_text(encoding="utf-8"))
        sec_a_tail = next(c for c in raw_chunks if "Short tail note after fence." in c.content)
        assert sec_a_tail.metadata.overlap_before > 0
        assert "```" in sec_a_tail.content[: sec_a_tail.metadata.overlap_before]

        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "sibling.db"),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
        )
        await storage.initialize()
        try:
            engine = IndexEngine(storage, NoopEmbedder(), idx_cfg)
            in_mem_chunks = engine.chunk_content(note, note.read_text(encoding="utf-8"))
            merged_mem = next(c for c in in_mem_chunks if "sibling_prose_symbol" in c.content)
            # Line-map length invariant holds after stripping borrowed prefix and restoring headings.
            assert len(merged_mem.source_line_map()) == merged_mem.content.count("\n") + 1
            assert "```" not in _owned_chunk_content(merged_mem)

            assert not (await engine.index_file(note)).errors
            stored = await storage.list_chunks_by_source(note, limit=None)
            merged_stored = next(
                c for c in stored if "sibling_prose_symbol" in _owned_chunk_content(c)
            )
            assert "## Section A" in _owned_chunk_content(merged_stored)
            assert "## Section B" in _owned_chunk_content(merged_stored)
            assert "```" not in _owned_chunk_content(merged_stored)

            # After SQLite reload (line_map=None), prose in Section B must receive 0 symbol boost.
            prose_scored = apply_symbol_boost(
                [SearchResult(chunk=merged_stored, score=0.5, rank=1, source="bm25")],
                ["sibling_prose_symbol"],
                max_boost=1.5,
            )
            assert prose_scored[0].score == pytest.approx(0.5)
        finally:
            await storage.close()

    def test_plain_markdown_headings_with_symbols_or_identifiers_labels_receive_zero_boost(
        self, tmp_path
    ) -> None:
        tokenizers = pytest.importorskip("tokenizers")
        from memtomem.chunking.bounded import bound_chunks
        from memtomem.search.entity_boost import apply_symbol_boost

        alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
        tokenizer = tokenizers.Tokenizer(
            tokenizers.models.BPE(
                vocab={char: index for index, char in enumerate(alphabet)},
                merges=[],
            )
        )
        tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
        tok_path = tmp_path / "tokenizer.json"
        tokenizer.save(str(tok_path))

        md = (
            "# Migration | Symbols: target_function\n\n"
            "Plain prose body discussing migration steps without any fenced code.\n\n"
            "## Symbols: heading_defined_fn\n\n"
            "More prose without code fences.\n\n"
            "### Identifiers: heading_referenced_fn\n\n"
            "Still only prose narrative.\n"
        )
        cfg = IndexingConfig(
            enrich_markdown_code_fences=True,
            min_chunk_tokens=0,
            max_chunk_tokens=4096,
            hard_max_chunk_tokens=200,
            chunk_tokenizer_path=str(tok_path),
            chunk_context_tokens=256,
            chunk_model_tokens=512,
        )
        raw_chunks = MarkdownChunker(cfg).chunk_file(Path("/notes/migration.md"), md)
        bounded_chunks = bound_chunks(raw_chunks, cfg, source_labels=True)
        assert any(
            "Symbols: target_function" in c.metadata.retrieval_context for c in bounded_chunks
        )
        assert any(
            "Identifiers: heading_referenced_fn" in c.metadata.retrieval_context
            for c in bounded_chunks
        )

        for pool in (raw_chunks, bounded_chunks):
            for ch in pool:
                scored = apply_symbol_boost(
                    [SearchResult(chunk=ch, score=0.5, rank=1, source="bm25")],
                    ["target_function", "heading_defined_fn", "heading_referenced_fn"],
                    max_boost=1.5,
                )
                assert scored[0].score == pytest.approx(0.5)

    @pytest.mark.asyncio
    async def test_continuation_merged_across_sibling_headings_preserves_synthesized_fence_cues(
        self, tmp_path
    ) -> None:
        from memtomem.config import StorageConfig
        from memtomem.indexing.engine import _merge_pair
        from memtomem.models import Chunk, ChunkMetadata
        from memtomem.search.entity_boost import apply_symbol_boost
        from memtomem.storage.sqlite_backend import SqliteBackend

        note_path = tmp_path / "cont_sibling.md"
        cont_sec_a = Chunk(
            content="def cont_merged_fn():\n    return cont_merged_ref()\n```\nShort tail.",
            metadata=ChunkMetadata(
                source_file=note_path,
                heading_hierarchy=("# Runbook", "## Section A"),
                chunk_type=ChunkType.MARKDOWN_SECTION,
                start_line=5,
                end_line=9,
                open_code_fence="```python",
                retrieval_context=(
                    "# Runbook > ## Section A\n"
                    "Code fences: python | Symbols: cont_merged_fn | Identifiers: cont_merged_ref"
                ),
            ),
        )
        sec_b = Chunk(
            content="Ordinary sibling prose mentioning unboosted_sibling_word.",
            metadata=ChunkMetadata(
                source_file=note_path,
                heading_hierarchy=("# Runbook", "## Section B"),
                chunk_type=ChunkType.MARKDOWN_SECTION,
                start_line=11,
                end_line=13,
            ),
        )

        merged = _merge_pair(cont_sec_a, sec_b)
        assert merged.metadata.open_code_fence == ""
        assert len(merged.source_line_map()) == merged.content.count("\n") + 1
        assert "Code fences: python" in merged.metadata.retrieval_context
        assert "Symbols: cont_merged_fn" in merged.metadata.retrieval_context
        assert "Identifiers: cont_merged_ref" in merged.metadata.retrieval_context
        assert "unboosted_sibling_word" not in merged.metadata.retrieval_context

        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "cont_sib.db"),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
        )
        await storage.initialize()
        try:
            await storage.upsert_chunks([merged])
            (reloaded,) = await storage.list_chunks_by_source(note_path, limit=None)

            def_scored = apply_symbol_boost(
                [SearchResult(chunk=reloaded, score=0.5, rank=1, source="bm25")],
                ["cont_merged_fn"],
                max_boost=1.5,
            )
            assert def_scored[0].score == pytest.approx(0.5 * 1.5)

            prose_scored = apply_symbol_boost(
                [SearchResult(chunk=reloaded, score=0.5, rank=1, source="bm25")],
                ["unboosted_sibling_word"],
                max_boost=1.5,
            )
            assert prose_scored[0].score == pytest.approx(0.5)
        finally:
            await storage.close()
