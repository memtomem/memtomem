#!/usr/bin/env python3
"""Code & citation retrieval evaluation harness (Phase 0 baseline + Phase 1-4 gates).

Evaluates the public synthetic ``code_search_v1`` corpus across seven axes:
1. Mixed module docstring, imports, constants, short class, and short function
2. Large class (>500 lines) late-method retrieval (unbounded vs bounded)
3. Compound camelCase / PascalCase / ACRONYMCase subtokens + negative tail phrases
4. File/path/symbol citations, segment boundaries, and >top_k citing notes
5. Path + keyword mixed queries (in-file symbol and out-of-file intent verbs)
6. Markdown fenced code blocks under hierarchical headings
7. >4,096-vector (10,200 chunks, ~1% rare code language) skewed dense store
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import shutil
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from memtomem.config import IndexingConfig, MMRConfig, SearchConfig, StorageConfig
from memtomem.indexing.engine import IndexEngine
from memtomem.models import CODE_CHUNK_TYPES, Chunk, ChunkMetadata, ChunkType
from memtomem.search.pipeline import SearchPipeline
from memtomem.storage.base import SearchMetadataFilter
from memtomem.storage.sqlite_backend import SqliteBackend

REPO_ROOT = Path(__file__).resolve().parents[2]
CORPUS_ROOT = REPO_ROOT / "packages/memtomem/tests/fixtures/code_search_v1"

CODE_CHUNK_TYPES_TUPLE: tuple[str, ...] = tuple(sorted(ct.value for ct in CODE_CHUNK_TYPES))


@dataclass(frozen=True)
class CodeEvalCase:
    case_id: str
    axis: str
    query: str
    expected_rel_paths: tuple[str, ...] = ()
    expected_content_substrings: tuple[str, ...] = ()
    forbidden_rel_paths: tuple[str, ...] = ()
    expect_zero_hits: bool = False
    require_both_code_and_note: bool = False
    expected_citing_note_paths: tuple[str, ...] = ()


EVAL_CASES: tuple[CodeEvalCase, ...] = (
    # Axis 1: Mixed module docstring + imports + constants + short class + short function
    CodeEvalCase(
        case_id="axis1_module_constant",
        axis="axis1_mixed_module",
        query="MODULE_STANDALONE_SENTINEL SYNTHETIC_SCHEMA_V1_FROZEN",
        expected_rel_paths=("src/config_loader.py",),
        expected_content_substrings=("MODULE_STANDALONE_SENTINEL",),
    ),
    CodeEvalCase(
        case_id="axis1_short_class",
        axis="axis1_mixed_module",
        query="LoaderOptions strict_mode",
        expected_rel_paths=("src/config_loader.py",),
        expected_content_substrings=("class LoaderOptions",),
    ),
    CodeEvalCase(
        case_id="axis1_short_function",
        axis="axis1_mixed_module",
        query="resolve_retry_budget",
        expected_rel_paths=("src/config_loader.py",),
        expected_content_substrings=("def resolve_retry_budget",),
    ),
    # Axis 2: Large class (>500 lines) late method
    CodeEvalCase(
        case_id="axis2_late_method",
        axis="axis2_large_class",
        query="finalize_quarantine_batch quarantine_sealed",
        expected_rel_paths=("src/orchestrator_engine.py",),
        expected_content_substrings=("def finalize_quarantine_batch",),
    ),
    # Axis 3: Compound camelCase / PascalCase / ACRONYMCase subtokens + negative phrases
    CodeEvalCase(
        case_id="axis3_pascal_subtoken_verifier",
        axis="axis3_compound_subtokens",
        query="Verifier",
        expected_rel_paths=("src/tools/code_refs.py",),
        expected_content_substrings=("CodeVerifier",),
    ),
    CodeEvalCase(
        case_id="axis3_acronym_subtoken_header",
        axis="axis3_compound_subtokens",
        query="HeaderParser",
        expected_rel_paths=("src/registry_adapter.py",),
        expected_content_substrings=("HTMLHeaderParser",),
    ),
    CodeEvalCase(
        case_id="axis3_exact_dotted_phrase",
        axis="axis3_compound_subtokens",
        query='"ChunkerRegistry.get"',
        expected_rel_paths=("src/registry_adapter.py",),
        expected_content_substrings=("ChunkerRegistry.get",),
    ),
    CodeEvalCase(
        case_id="axis3_negative_bar_chunker",
        axis="axis3_compound_subtokens",
        query='"bar.Chunker"',
        expect_zero_hits=True,
    ),
    CodeEvalCase(
        case_id="axis3_negative_client_retry",
        axis="axis3_compound_subtokens",
        query='"client.retry"',
        expect_zero_hits=True,
    ),
    CodeEvalCase(
        case_id="axis3_negative_policy_chunker",
        axis="axis3_compound_subtokens",
        query='"policy/chunker"',
        expect_zero_hits=True,
    ),
    # Axis 4: Path/citation queries, segment boundaries, and >top_k citing notes
    CodeEvalCase(
        case_id="axis4_bare_filename",
        axis="axis4_path_citations",
        query="config_loader.py",
        expected_rel_paths=("src/config_loader.py",),
    ),
    CodeEvalCase(
        case_id="axis4_symbol_citation",
        axis="axis4_path_citations",
        query="code_refs.py::CodeVerifier",
        expected_rel_paths=("src/tools/code_refs.py",),
        expected_content_substrings=("class CodeVerifier",),
    ),
    # Note: ``src/research/pipeline.py`` is a pure path segment-boundary distractor
    # (its path ends with the character substring ``search/pipeline.py`` after ``re``)
    # and deliberately does not mention ``search/pipeline.py`` in its body text; code
    # or notes whose *content* explicitly cites ``search/pipeline.py`` are legitimately
    # eligible via the content leg (tested separately in ``test_code_path_and_subtoken_search.py``).
    CodeEvalCase(
        case_id="axis4_subpath_with_citing_notes",
        axis="axis4_path_citations",
        query="search/pipeline.py",
        expected_rel_paths=("src/search/pipeline.py",),
        forbidden_rel_paths=("src/research/pipeline.py",),
        require_both_code_and_note=True,
        expected_citing_note_paths=(
            "notes/cite_pipeline_01.md",
            "notes/cite_pipeline_02.md",
            "notes/cite_pipeline_03.md",
            "notes/cite_pipeline_04.md",
            "notes/cite_pipeline_05.md",
            "notes/cite_pipeline_06.md",
        ),
    ),
    # Axis 5: Path + keyword mixed queries (in-file keyword + out-of-file intent verb)
    CodeEvalCase(
        case_id="axis5_mixed_in_file_symbol",
        axis="axis5_mixed_path_intent",
        query="run_adaptive_knn search/pipeline.py",
        expected_rel_paths=("src/search/pipeline.py",),
        expected_content_substrings=("def run_adaptive_knn",),
        forbidden_rel_paths=("src/research/pipeline.py",),
    ),
    CodeEvalCase(
        case_id="axis5_mixed_intent_verb_fix",
        axis="axis5_mixed_path_intent",
        query="fix search/pipeline.py",
        expected_rel_paths=("src/search/pipeline.py",),
        forbidden_rel_paths=("src/research/pipeline.py",),
    ),
    CodeEvalCase(
        case_id="axis5_mixed_intent_verb_refactor",
        axis="axis5_mixed_path_intent",
        query="refactor search/pipeline.py",
        expected_rel_paths=("src/search/pipeline.py",),
        forbidden_rel_paths=("src/research/pipeline.py",),
    ),
    # Axis 6: Markdown fenced code block with heading keywords
    CodeEvalCase(
        case_id="axis6_markdown_code_fence",
        axis="axis6_markdown_fences",
        query="SQLite Busy Timeout PRAGMA busy_timeout",
        expected_rel_paths=("notes/sqlite_wal_guide.md",),
        expected_content_substrings=("busy_timeout = 10000",),
    ),
)


class _DeterministicEmbedder:
    """Offline deterministic 8-d embedder so evaluation needs no network or model weights."""

    @property
    def dimension(self) -> int:
        return 8

    @property
    def model_name(self) -> str:
        return "deterministic-8d"

    async def embed_texts(
        self,
        texts: Sequence[str],
        *,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> list[list[float]]:
        out = [self._vec(t) for t in texts]
        if on_progress is not None:
            on_progress(len(out), len(out))
        return out

    async def embed_query(self, query: str) -> list[float]:
        return self._vec(query)

    async def close(self) -> None:
        return None

    @staticmethod
    def _vec(text: str) -> list[float]:
        buckets = [0.0] * 8
        for idx, byte in enumerate(text.encode("utf-8")):
            buckets[idx % 8] += (byte % 31) + 1.0
        norm = math.sqrt(sum(v * v for v in buckets)) or 1.0
        return [v / norm for v in buckets]


def _make_byte_tokenizer(dest: Path) -> Path:
    import tokenizers

    alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
    tok = tokenizers.Tokenizer(
        tokenizers.models.BPE(
            vocab={ch: idx for idx, ch in enumerate(alphabet)},
            merges=[],
        )
    )
    tok.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
    tok.save(str(dest))
    return dest


def _percentile(values: list[float], pct: float) -> float:
    """Return the nearest-rank percentile (``ceil(pct * N)``) over *values*."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if pct <= 0.0:
        return ordered[0]
    idx = min(len(ordered) - 1, max(0, math.ceil(pct * len(ordered)) - 1))
    return ordered[idx]


def _ndcg_at_k(gains: list[float], ideal_count: int, k: int = 10) -> float:
    dcg = sum(g / math.log2(i + 2) for i, g in enumerate(gains[:k]) if g > 0)
    idcg = sum(1.0 / math.log2(i + 2) for i in range(min(ideal_count, k)))
    return dcg / idcg if idcg > 0 else 0.0


def _rel_path(source_file: Path, root: Path) -> str:
    return source_file.resolve().relative_to(root.resolve()).as_posix()


def _chunk_matches_case(chunk: Chunk, case: CodeEvalCase, corpus_root: Path) -> bool:
    rel = _rel_path(chunk.metadata.source_file, corpus_root)
    if case.expected_rel_paths and rel not in case.expected_rel_paths:
        return False
    if case.expected_content_substrings:
        return all(sub in chunk.content for sub in case.expected_content_substrings)
    return True


def _result_matches_case(result: Any, case: CodeEvalCase, corpus_root: Path) -> bool:
    return _chunk_matches_case(result.chunk, case, corpus_root)


def _cutoff_gates(rels: Sequence[str], case: CodeEvalCase) -> tuple[bool, bool]:
    """Return ``(forbidden_hit, gate_ok)`` evaluated strictly within *rels*."""
    forbidden_hit = any(rel in case.forbidden_rel_paths for rel in rels)
    note_gate_ok = True
    if case.require_both_code_and_note:
        if not case.expected_citing_note_paths:
            raise ValueError(
                f"eval case {case.case_id!r} sets require_both_code_and_note=True "
                "without expected_citing_note_paths"
            )
        note_gate_ok = any(rel in case.expected_citing_note_paths for rel in rels)
    return forbidden_hit, (not forbidden_hit) and note_gate_ok


def score_eval_case(
    case: CodeEvalCase,
    results: Sequence[Any],
    indexed_chunks: Sequence[Chunk],
    corpus_root: Path,
    *,
    top_k: int = 5,
    elapsed_ms: float = 0.0,
) -> dict[str, Any]:
    """Score one :class:`CodeEvalCase` against corpus ground-truth relevance counts."""
    if top_k < 1:
        raise ValueError("top_k must be >= 1")
    top_slice = results[:top_k]
    top_rels = [_rel_path(r.chunk.metadata.source_file, corpus_root) for r in top_slice]

    if case.expect_zero_hits:
        return {
            "case_id": case.case_id,
            "axis": case.axis,
            "negative": True,
            "passed": len(results) == 0,
            "hit_count": len(results),
            "latency_ms": round(elapsed_ms, 3),
        }

    ideal_hits = sum(1 for chunk in indexed_chunks if _chunk_matches_case(chunk, case, corpus_root))
    if ideal_hits <= 0:
        raise ValueError(
            f"positive eval case {case.case_id!r} matched 0 indexed chunks in {corpus_root}"
        )

    forbidden_hit_k, gate_ok_k = _cutoff_gates(top_rels, case)
    matched_ids_at_k = {r.chunk.id for r in top_slice if _result_matches_case(r, case, corpus_root)}
    hit_at_k = 1.0 if (bool(matched_ids_at_k) and gate_ok_k) else 0.0
    recall_at_k = (
        round(min(1.0, len(matched_ids_at_k) / ideal_hits), 4)
        if (matched_ids_at_k and gate_ok_k)
        else 0.0
    )

    slice_10 = results[:10]
    rels_10 = [_rel_path(r.chunk.metadata.source_file, corpus_root) for r in slice_10]
    _forbidden_hit_10, gate_ok_10 = _cutoff_gates(rels_10, case)
    seen_10: set[Any] = set()
    gains_10: list[float] = []
    for r in slice_10:
        cid = r.chunk.id
        if cid not in seen_10 and _result_matches_case(r, case, corpus_root):
            seen_10.add(cid)
            gains_10.append(1.0)
        else:
            gains_10.append(0.0)
    rr = 0.0
    if gate_ok_10:
        for idx, g in enumerate(gains_10, start=1):
            if g > 0:
                rr = 1.0 / idx
                break
    ndcg = 0.0 if not gate_ok_10 else _ndcg_at_k(gains_10, ideal_count=ideal_hits, k=10)
    recall_key = f"recall_at_{top_k}"
    hit_key = f"hit_at_{top_k}"
    return {
        "case_id": case.case_id,
        "axis": case.axis,
        "negative": False,
        "ideal_hits": ideal_hits,
        recall_key: recall_at_k,
        hit_key: hit_at_k,
        "mrr_at_10": round(rr, 4),
        "ndcg_at_10": round(ndcg, 4),
        "forbidden_hit": forbidden_hit_k,
        "top_sources": top_rels,
        "latency_ms": round(elapsed_ms, 3),
    }


async def evaluate_corpus(*, bounded: bool = False, top_k: int = 5) -> dict[str, Any]:
    """Index ``code_search_v1`` and compute per-axis Recall@5, MRR@10, nDCG@10."""
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        corpus_dir = tmp / "corpus"
        shutil.copytree(
            CORPUS_ROOT,
            corpus_dir,
            ignore=shutil.ignore_patterns(".*.lock"),
        )
        embedder = _DeterministicEmbedder()
        if bounded:
            tok_path = _make_byte_tokenizer(tmp / "tokenizer.json")
            idx_cfg = IndexingConfig(
                memory_dirs=[str(corpus_dir)],
                hard_max_chunk_tokens=384,
                chunk_tokenizer_path=str(tok_path),
                chunk_context_tokens=96,
                chunk_model_tokens=512,
                max_chunk_tokens=384,
                target_chunk_tokens=320,
                min_chunk_tokens=96,
            )
        else:
            idx_cfg = IndexingConfig(
                memory_dirs=[str(corpus_dir)],
                max_chunk_tokens=250,
                target_chunk_tokens=200,
                min_chunk_tokens=40,
            )
        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp / "eval.db"),
            dimension=embedder.dimension,
            fts_tokenizer="unicode61",
        )
        await storage.initialize()
        pipeline: SearchPipeline | None = None
        try:
            engine = IndexEngine(storage, embedder, idx_cfg)
            stats = await engine.index_path(corpus_dir, path_scope="explicit")
            indexed_chunks: list[Chunk] = []
            for src_file in engine.discover_indexable_files(corpus_dir, path_scope="explicit"):
                indexed_chunks.extend(await storage.list_chunks_by_source(src_file, limit=None))
            pipeline = SearchPipeline(
                storage,
                embedder,
                SearchConfig(
                    enable_bm25=True,
                    enable_dense=False,
                ),
                mmr_config=MMRConfig(enabled=False),
            )

            case_reports: list[dict[str, Any]] = []
            by_axis: dict[str, list[dict[str, Any]]] = defaultdict(list)
            latencies_ms: list[float] = []

            for case in EVAL_CASES:
                t0 = time.perf_counter()
                results, _ = await pipeline.search(
                    case.query,
                    top_k=max(top_k, 10),
                    record=False,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                latencies_ms.append(elapsed_ms)

                report = score_eval_case(
                    case,
                    results,
                    indexed_chunks,
                    corpus_dir,
                    top_k=top_k,
                    elapsed_ms=elapsed_ms,
                )
                case_reports.append(report)
                by_axis[case.axis].append(report)

            recall_key = f"recall_at_{top_k}"
            hit_key = f"hit_at_{top_k}"
            positives = [c for c in case_reports if not c["negative"]]
            negatives = [c for c in case_reports if c["negative"]]
            axis_summary: dict[str, dict[str, float]] = {}
            for axis_name, items in sorted(by_axis.items()):
                pos = [x for x in items if not x["negative"]]
                neg = [x for x in items if x["negative"]]
                entry: dict[str, float] = {}
                if pos:
                    entry[recall_key] = round(sum(x[recall_key] for x in pos) / len(pos), 4)
                    entry[hit_key] = round(sum(x[hit_key] for x in pos) / len(pos), 4)
                    entry["mrr_at_10"] = round(sum(x["mrr_at_10"] for x in pos) / len(pos), 4)
                    entry["ndcg_at_10"] = round(sum(x["ndcg_at_10"] for x in pos) / len(pos), 4)
                if neg:
                    entry["negative_pass_rate"] = round(
                        sum(1.0 for x in neg if x["passed"]) / len(neg), 4
                    )
                axis_summary[axis_name] = entry

            return {
                "mode": "bounded" if bounded else "unbounded",
                "files_indexed": stats.total_files,
                "chunks_created": stats.indexed_chunks,
                "overall": {
                    recall_key: round(sum(x[recall_key] for x in positives) / len(positives), 4),
                    hit_key: round(sum(x[hit_key] for x in positives) / len(positives), 4),
                    "mrr_at_10": round(sum(x["mrr_at_10"] for x in positives) / len(positives), 4),
                    "ndcg_at_10": round(
                        sum(x["ndcg_at_10"] for x in positives) / len(positives), 4
                    ),
                    "negative_pass_rate": round(
                        sum(1.0 for x in negatives if x["passed"]) / len(negatives), 4
                    ),
                    "p95_latency_ms": round(_percentile(latencies_ms, 0.95), 3),
                },
                "axes": axis_summary,
                "cases": case_reports,
            }
        finally:
            if pipeline is not None:
                await pipeline.close()
            await storage.close()


def score_skewed_dense_hits(
    hits: Sequence[Any], *, top_k: int, rare_code_chunks: int
) -> tuple[float, float]:
    """Return ``(rust_recall_at_k, fill_rate_at_k)`` counting distinct Rust chunk IDs."""
    top_hits = hits[:top_k]
    fill_rate = min(len(hits), top_k) / top_k
    rust_ids = {h.chunk.id for h in top_hits if h.chunk.metadata.language == "rust"}
    recall = min(1.0, len(rust_ids) / min(top_k, rare_code_chunks))
    return recall, fill_rate


async def evaluate_skewed_dense_store(
    *,
    total_chunks: int = 10_200,
    rare_code_chunks: int = 100,
    trials: int = 10,
    top_k: int = 5,
    extra_filters: dict[str, SearchMetadataFilter] | None = None,
) -> dict[str, Any]:
    """Axis 7: >4,096-vector skewed store (99% Markdown / ~1% rare Rust code chunks).

    All Markdown vectors sit closer to the query vector than the rare Rust code
    vectors, so unfiltered KNN top-4,096 contains 0 Rust rows. Phase 0 records
    the unfiltered and explicit ``chunk_types`` tuple baseline; Phase 1-B passes
    ``SearchMetadataFilter(languages=("rust",))`` to verify the bounded exact
    ``vec_distance_L2`` fallback meets ``p95 < 150 ms`` and ``Recall@5 >= 0.90``.
    """
    if (
        total_chunks <= 4096
        or rare_code_chunks <= 0
        or rare_code_chunks >= total_chunks
        or (total_chunks - rare_code_chunks) < 4096
    ):
        raise ValueError(
            "total_chunks must exceed 4096 with rare_code_chunks > 0 and "
            "total_chunks - rare_code_chunks >= 4096"
        )
    if trials < 1:
        raise ValueError("trials must be >= 1")
    if top_k < 1:
        raise ValueError("top_k must be >= 1")

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        storage = SqliteBackend(
            StorageConfig(sqlite_path=tmp / "skewed.db"),
            dimension=8,
            fts_tokenizer="unicode61",
        )
        await storage.initialize()
        try:
            prose_count = total_chunks - rare_code_chunks
            proj_a = tmp / "proj_a"
            proj_b = tmp / "proj_b"
            batch: list[Chunk] = []
            for idx in range(prose_count):
                scope = "project_shared" if idx % 2 == 0 else "user"
                proj = str(proj_b) if scope == "project_shared" else None
                batch.append(
                    Chunk(
                        content=f"Synthetic prose note {idx} about deployment architecture.",
                        metadata=ChunkMetadata(
                            source_file=tmp / "notes" / f"note_{idx:05d}.md",
                            chunk_type=ChunkType.MARKDOWN_SECTION,
                            language="en",
                            scope=scope,
                            project_root=proj,
                        ),
                        embedding=[0.98, 0.02, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    )
                )
                if len(batch) >= 1000:
                    await storage.upsert_chunks(batch)
                    batch.clear()

            for idx in range(rare_code_chunks):
                batch.append(
                    Chunk(
                        content=f"pub fn bridge_step_{idx}() -> usize {{ {idx} }}",
                        metadata=ChunkMetadata(
                            source_file=tmp / "src" / "ffi" / f"bridge_{idx:03d}.rs",
                            chunk_type=ChunkType.CODE_FUNCTION,
                            language="rust",
                            scope="project_shared",
                            project_root=str(proj_a),
                        ),
                        embedding=[0.15, 0.95, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
                    )
                )
            if batch:
                await storage.upsert_chunks(batch)

            query_vec = [0.95, 0.25, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            filters_to_run: dict[str, SearchMetadataFilter | None] = {
                "unfiltered": None,
                "explicit_code_chunk_types": SearchMetadataFilter(
                    chunk_types=CODE_CHUNK_TYPES_TUPLE
                ),
                "rust_language": SearchMetadataFilter(languages=("rust",)),
            }
            if extra_filters:
                filters_to_run.update(extra_filters)

            recall_key = f"recall_at_{top_k}"
            fill_key = f"fill_rate_at_{top_k}"
            summaries: dict[str, Any] = {}
            for label, mf in filters_to_run.items():
                times_ms: list[float] = []
                recalls: list[float] = []
                fills: list[float] = []
                for _ in range(trials):
                    t0 = time.perf_counter()
                    hits = await storage.dense_search(
                        query_vec,
                        top_k=top_k,
                        metadata_filter=mf,
                        project_context_root=proj_a,
                    )
                    times_ms.append((time.perf_counter() - t0) * 1000.0)
                    rec, fill = score_skewed_dense_hits(
                        hits, top_k=top_k, rare_code_chunks=rare_code_chunks
                    )
                    fills.append(fill)
                    recalls.append(rec)
                summaries[label] = {
                    recall_key: round(sum(recalls) / len(recalls), 4),
                    fill_key: round(sum(fills) / len(fills), 4),
                    "p95_ms": round(_percentile(times_ms, 0.95), 3),
                }

            return {
                "total_chunks": total_chunks,
                "rare_code_chunks": rare_code_chunks,
                "runs": summaries,
            }
        finally:
            await storage.close()


async def _amain(args: argparse.Namespace) -> int:
    unbounded = await evaluate_corpus(bounded=False)
    bounded = await evaluate_corpus(bounded=True)
    payload: dict[str, Any] = {
        "unbounded": unbounded,
        "bounded": bounded,
    }
    if args.include_skewed:
        payload["axis7_skewed_dense"] = await evaluate_skewed_dense_store()
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--include-skewed",
        action="store_true",
        help="Also run the 10,200-vector skewed dense-store benchmark (Axis 7).",
    )
    return asyncio.run(_amain(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
