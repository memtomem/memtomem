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
    # Phase 1 passing axes (axis3/axis4/axis5 track baseline sub-token & path recall for Phase 2/3)
    for passing_axis in ("axis1_mixed_module", "axis2_large_class", "axis6_markdown_fences"):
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
