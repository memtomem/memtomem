"""Tests for the Phase 0 synthetic code search evaluation corpus and harness."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from memtomem import privacy

_REPO_ROOT = Path(__file__).resolve().parents[3]
_HARNESS_PATH = _REPO_ROOT / "tools/retrieval-eval/code_search_eval.py"


def _load_eval_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("code_search_eval_harness", _HARNESS_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_code_search_v1_corpus_is_clean_and_synthetic() -> None:
    harness = _load_eval_module()
    corpus_root: Path = harness.CORPUS_ROOT
    files = sorted(p for p in corpus_root.rglob("*") if p.is_file())
    assert len(files) >= 14
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert privacy.scan(text) == [], f"unexpected secret pattern in {path}"
        if path.suffix == ".md":
            assert text.startswith("> Synthetic content for search regression testing"), path


@pytest.mark.asyncio
async def test_code_search_eval_harness_runs_unbounded_and_bounded() -> None:
    harness = _load_eval_module()
    unbounded = await harness.evaluate_corpus(bounded=False)
    bounded = await harness.evaluate_corpus(bounded=True)

    assert unbounded["files_indexed"] >= 14
    assert bounded["files_indexed"] >= 14
    assert unbounded["overall"]["negative_pass_rate"] == 1.0
    assert bounded["overall"]["negative_pass_rate"] == 1.0
    expected_axes = {
        "axis1_mixed_module",
        "axis2_large_class",
        "axis3_compound_subtokens",
        "axis4_path_citations",
        "axis5_mixed_path_intent",
        "axis6_markdown_fences",
    }
    assert set(unbounded["axes"]) == expected_axes
    assert set(bounded["axes"]) == expected_axes
    for passing_axis in expected_axes:
        assert unbounded["axes"][passing_axis]["recall_at_5"] == 1.0
        assert bounded["axes"][passing_axis]["recall_at_5"] == 1.0


@pytest.mark.asyncio
async def test_skewed_dense_store_benchmark_runs_above_4096_vectors() -> None:
    harness = _load_eval_module()
    report = await harness.evaluate_skewed_dense_store(
        total_chunks=4200,
        rare_code_chunks=40,
        trials=2,
    )
    assert report["total_chunks"] == 4200
    assert report["runs"]["unfiltered"]["recall_at_5"] == 0.0
    assert report["runs"]["unfiltered"]["fill_rate_at_5"] == 1.0
    assert report["runs"]["explicit_code_chunk_types"]["recall_at_5"] == 1.0
    assert report["runs"]["explicit_code_chunk_types"]["fill_rate_at_5"] == 1.0
    assert report["runs"]["rust_language"]["recall_at_5"] == 1.0
    assert report["runs"]["rust_language"]["fill_rate_at_5"] == 1.0


def test_score_eval_case_penalizes_missing_relevant_corpus_chunks(tmp_path: Path) -> None:
    import math
    from memtomem.models import Chunk, ChunkMetadata, SearchResult

    harness = _load_eval_module()
    target = tmp_path / "src" / "config_loader.py"
    other = tmp_path / "src" / "other.py"
    target.parent.mkdir(parents=True)
    target.write_text("# synthetic\n", encoding="utf-8")
    other.write_text("# distractor\n", encoding="utf-8")

    rel_chunk_1 = Chunk(
        content="def load_primary():\n    return 1\n",
        metadata=ChunkMetadata(source_file=target, start_line=1, end_line=2),
    )
    rel_chunk_2 = Chunk(
        content="def load_secondary():\n    return 2\n",
        metadata=ChunkMetadata(source_file=target, start_line=4, end_line=5),
    )
    distractor = Chunk(
        content="def unrelated():\n    return 0\n",
        metadata=ChunkMetadata(source_file=other, start_line=1, end_line=2),
    )
    indexed_chunks = [rel_chunk_1, rel_chunk_2, distractor]
    case = harness.CodeEvalCase(
        case_id="partial_recall_case",
        axis="axis4_path_citations",
        query="config_loader.py",
        expected_rel_paths=("src/config_loader.py",),
    )

    # Only 1 of 2 relevant corpus chunks retrieved at rank 1 -> recall_at_5 == 0.5, nDCG@10 < 1.0.
    partial_results = [
        SearchResult(chunk=rel_chunk_1, score=0.9, rank=1, source="bm25"),
        SearchResult(chunk=distractor, score=0.4, rank=2, source="bm25"),
    ]
    partial_report = harness.score_eval_case(case, partial_results, indexed_chunks, tmp_path)
    expected_partial_ndcg = round(1.0 / (1.0 + 1.0 / math.log2(3)), 4)
    assert partial_report["ideal_hits"] == 2
    assert partial_report["recall_at_5"] == 0.5
    assert partial_report["hit_at_5"] == 1.0
    assert partial_report["ndcg_at_10"] == expected_partial_ndcg
    assert partial_report["ndcg_at_10"] < 1.0

    # Custom top_k cutoff aligns reported metric keys with the evaluated cutoff.
    cutoff_3_report = harness.score_eval_case(
        case, partial_results, indexed_chunks, tmp_path, top_k=3
    )
    assert cutoff_3_report["recall_at_3"] == 0.5
    assert cutoff_3_report["hit_at_3"] == 1.0
    assert "recall_at_5" not in cutoff_3_report

    # Retrieving both relevant corpus chunks at ranks 1 and 2 achieves perfect recall and nDCG@10.
    full_results = [
        SearchResult(chunk=rel_chunk_1, score=0.9, rank=1, source="bm25"),
        SearchResult(chunk=rel_chunk_2, score=0.8, rank=2, source="bm25"),
    ]
    full_report = harness.score_eval_case(case, full_results, indexed_chunks, tmp_path)
    assert full_report["ideal_hits"] == 2
    assert full_report["recall_at_5"] == 1.0
    assert full_report["hit_at_5"] == 1.0
    assert full_report["ndcg_at_10"] == 1.0


def test_axis5_symbol_and_citing_note_gates_reject_wrong_function_and_unrelated_note(
    tmp_path: Path,
) -> None:
    from memtomem.models import Chunk, ChunkMetadata, SearchResult

    harness = _load_eval_module()
    pipeline_path = tmp_path / "src" / "search" / "pipeline.py"
    citing_note_path = tmp_path / "notes" / "cite_pipeline_01.md"
    unrelated_note_path = tmp_path / "notes" / "unrelated_fix_note.md"
    pipeline_path.parent.mkdir(parents=True)
    citing_note_path.parent.mkdir(parents=True)
    pipeline_path.write_text("# synthetic\n", encoding="utf-8")
    citing_note_path.write_text("# citing\n", encoding="utf-8")
    unrelated_note_path.write_text("# unrelated\n", encoding="utf-8")

    right_fn = Chunk(
        content="def run_adaptive_knn(query_text: str) -> list[str]:\n    return []\n",
        metadata=ChunkMetadata(source_file=pipeline_path, start_line=1, end_line=2),
    )
    wrong_fn = Chunk(
        content="def fuse_lexical_and_dense(a, b) -> list[str]:\n    return []\n",
        metadata=ChunkMetadata(source_file=pipeline_path, start_line=4, end_line=5),
    )
    citing_note = Chunk(
        content="Reviewed `search/pipeline.py` stage ordering.\n",
        metadata=ChunkMetadata(source_file=citing_note_path, start_line=1, end_line=1),
    )
    unrelated_note = Chunk(
        content="Remember to fix CSS alignment in the next sprint.\n",
        metadata=ChunkMetadata(source_file=unrelated_note_path, start_line=1, end_line=1),
    )
    indexed = [right_fn, wrong_fn, citing_note, unrelated_note]

    cases_by_id = {c.case_id: c for c in harness.EVAL_CASES}
    sym_case = cases_by_id["axis5_mixed_in_file_symbol"]
    wrong_fn_report = harness.score_eval_case(
        sym_case,
        [SearchResult(chunk=wrong_fn, score=0.9, rank=1, source="bm25")],
        indexed,
        tmp_path,
    )
    assert wrong_fn_report["recall_at_5"] == 0.0
    assert wrong_fn_report["hit_at_5"] == 0.0
    assert wrong_fn_report["mrr_at_10"] == 0.0

    right_fn_report = harness.score_eval_case(
        sym_case,
        [SearchResult(chunk=right_fn, score=0.9, rank=1, source="bm25")],
        indexed,
        tmp_path,
    )
    assert right_fn_report["recall_at_5"] == 1.0
    assert right_fn_report["hit_at_5"] == 1.0

    citing_case = cases_by_id["axis4_subpath_with_citing_notes"]
    unrelated_note_report = harness.score_eval_case(
        citing_case,
        [
            SearchResult(chunk=right_fn, score=0.9, rank=1, source="bm25"),
            SearchResult(chunk=wrong_fn, score=0.85, rank=2, source="bm25"),
            SearchResult(chunk=unrelated_note, score=0.8, rank=3, source="bm25"),
        ],
        indexed,
        tmp_path,
    )
    assert unrelated_note_report["recall_at_5"] == 0.0
    assert unrelated_note_report["hit_at_5"] == 0.0
    assert unrelated_note_report["ndcg_at_10"] == 0.0

    real_citing_report = harness.score_eval_case(
        citing_case,
        [
            SearchResult(chunk=right_fn, score=0.9, rank=1, source="bm25"),
            SearchResult(chunk=citing_note, score=0.85, rank=2, source="bm25"),
            SearchResult(chunk=wrong_fn, score=0.8, rank=3, source="bm25"),
        ],
        indexed,
        tmp_path,
    )
    assert real_citing_report["recall_at_5"] == 1.0
    assert real_citing_report["hit_at_5"] == 1.0

    # Cross-cutoff independence: required citing note at rank 6 fails @5 metrics
    # while @10 metrics (mrr_at_10, ndcg_at_10) stay positive and invariant to top_k.
    fillers = [
        SearchResult(
            chunk=Chunk(
                content=f"unrelated filler {idx}",
                metadata=ChunkMetadata(
                    source_file=unrelated_note_path, start_line=idx, end_line=idx
                ),
            ),
            score=0.7 - idx * 0.01,
            rank=idx + 1,
            source="bm25",
        )
        for idx in range(1, 5)
    ]
    rank6_results = [
        SearchResult(chunk=right_fn, score=0.95, rank=1, source="bm25"),
        *fillers,
        SearchResult(chunk=citing_note, score=0.5, rank=6, source="bm25"),
    ]
    at5_report = harness.score_eval_case(citing_case, rank6_results, indexed, tmp_path, top_k=5)
    at10_report = harness.score_eval_case(citing_case, rank6_results, indexed, tmp_path, top_k=10)
    assert at5_report["recall_at_5"] == 0.0
    assert at5_report["hit_at_5"] == 0.0
    assert at5_report["mrr_at_10"] == 1.0
    assert at5_report["ndcg_at_10"] > 0.0
    assert at5_report["mrr_at_10"] == at10_report["mrr_at_10"]
    assert at5_report["ndcg_at_10"] == at10_report["ndcg_at_10"]
    assert at10_report["hit_at_10"] == 1.0


def test_nearest_rank_percentile_exposes_tenth_trial_outlier() -> None:
    harness = _load_eval_module()
    ten_trials = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 250.0]
    assert harness._percentile(ten_trials, 0.95) == 250.0
    assert harness._percentile(ten_trials, 0.90) == 9.0
    assert harness._percentile([], 0.95) == 0.0


@pytest.mark.asyncio
async def test_duplicate_result_ndcg_cap_and_skewed_benchmark_parameter_guards(
    tmp_path: Path,
) -> None:
    from memtomem.models import Chunk, ChunkMetadata, SearchResult

    harness = _load_eval_module()
    target = tmp_path / "src" / "config_loader.py"
    target.parent.mkdir(parents=True)
    target.write_text("# synthetic\n", encoding="utf-8")

    only_chunk = Chunk(
        content="MODULE_STANDALONE_SENTINEL = 'SYNTHETIC_SCHEMA_V1_FROZEN'\n",
        metadata=ChunkMetadata(source_file=target, start_line=1, end_line=1),
    )
    case = harness.CodeEvalCase(
        case_id="dup_ndcg_case",
        axis="axis1_mixed_module",
        query="MODULE_STANDALONE_SENTINEL",
        expected_rel_paths=("src/config_loader.py",),
        expected_content_substrings=("MODULE_STANDALONE_SENTINEL",),
    )
    dup_results = [
        SearchResult(chunk=only_chunk, score=0.95, rank=1, source="bm25"),
        SearchResult(chunk=only_chunk, score=0.90, rank=2, source="bm25"),
    ]
    dup_report = harness.score_eval_case(case, dup_results, [only_chunk], tmp_path)
    assert dup_report["ideal_hits"] == 1
    assert dup_report["recall_at_5"] == 1.0
    assert dup_report["ndcg_at_10"] == 1.0

    with pytest.raises(ValueError, match="total_chunks - rare_code_chunks >= 4096"):
        await harness.evaluate_skewed_dense_store(total_chunks=4200, rare_code_chunks=200)
    with pytest.raises(ValueError, match="trials must be >= 1"):
        await harness.evaluate_skewed_dense_store(total_chunks=4200, rare_code_chunks=40, trials=0)

    # Five duplicate copies of one Rust chunk score 1/5 == 0.2 (never 1.0 or > 1.0).
    from memtomem.models import ChunkType

    rust_chunk = Chunk(
        content="pub fn bridge_step_0() -> usize { 0 }",
        metadata=ChunkMetadata(
            source_file=tmp_path / "src" / "bridge.rs",
            chunk_type=ChunkType.CODE_FUNCTION,
            language="rust",
        ),
    )
    five_dups = [
        SearchResult(chunk=rust_chunk, score=0.9 - i * 0.01, rank=i + 1, source="dense")
        for i in range(5)
    ]
    rec_5, fill_5 = harness.score_skewed_dense_hits(five_dups, top_k=5, rare_code_chunks=40)
    assert rec_5 == 0.2
    assert fill_5 == 1.0
    rec_2, fill_2 = harness.score_skewed_dense_hits(five_dups, top_k=5, rare_code_chunks=2)
    assert rec_2 == 0.5
    assert fill_2 == 1.0
