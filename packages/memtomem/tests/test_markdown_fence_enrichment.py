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

    def test_structured_search_and_recall_preserve_11_key_default_and_prose_shape(self):
        md = "# Guide\n\n## Example\n\n```py\ndef run_check():\n    pass\n```\n"
        expected_11_keys = {
            "rank",
            "score",
            "source",
            "hierarchy",
            "namespace",
            "chunk_id",
            "content",
            "source_file",
            "heading_hierarchy",
            "start_line",
            "end_line",
        }

        # Default (enrich_markdown_code_fences=False): exact 11-key minimal shape.
        (default_chunk,) = MarkdownChunker(IndexingConfig()).chunk_file(Path("/notes/guide.md"), md)
        default_search = json.loads(
            _format_structured_results(
                [SearchResult(chunk=default_chunk, score=0.9, rank=1, source="bm25")]
            )
        )
        default_recall = json.loads(_format_recall_structured([default_chunk]))
        assert set(default_search["results"][0]) == expected_11_keys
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
        assert set(enriched_search["results"][0]) == expected_11_keys | {"retrieval_context"}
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
