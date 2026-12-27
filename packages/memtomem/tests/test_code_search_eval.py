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
    assert report["runs"]["unfiltered"]["recall_at_5"] == 1.0
    assert report["runs"]["explicit_code_chunk_types"]["recall_at_5"] == 1.0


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

    # Only 1 of 2 relevant corpus chunks retrieved at rank 1 -> nDCG@10 must be < 1.0.
    partial_results = [
        SearchResult(chunk=rel_chunk_1, score=0.9, rank=1, source="bm25"),
        SearchResult(chunk=distractor, score=0.4, rank=2, source="bm25"),
    ]
    partial_report = harness.score_eval_case(case, partial_results, indexed_chunks, tmp_path)
    expected_partial_ndcg = round(1.0 / (1.0 + 1.0 / math.log2(3)), 4)
    assert partial_report["ideal_hits"] == 2
    assert partial_report["ndcg_at_10"] == expected_partial_ndcg
    assert partial_report["ndcg_at_10"] < 1.0

    # Retrieving both relevant corpus chunks at ranks 1 and 2 achieves perfect nDCG@10 == 1.0.
    full_results = [
        SearchResult(chunk=rel_chunk_1, score=0.9, rank=1, source="bm25"),
        SearchResult(chunk=rel_chunk_2, score=0.8, rank=2, source="bm25"),
    ]
    full_report = harness.score_eval_case(case, full_results, indexed_chunks, tmp_path)
    assert full_report["ideal_hits"] == 2
    assert full_report["ndcg_at_10"] == 1.0
