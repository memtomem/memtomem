"""Checks for the bilingual E5 pair evaluation that run without model weights."""

import json
from collections import Counter
from pathlib import Path

import pytest


@pytest.fixture
def evaluation(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "tools/retrieval-eval"))
    import measure_similarity_pairs

    return measure_similarity_pairs


def test_fixture_covers_both_languages_and_lengths(evaluation):
    groups = json.loads(evaluation.FIXTURE.read_text(encoding="utf-8"))
    assert len({g["id"] for g in groups}) == len(groups)
    assert Counter((g["language"], g["length"]) for g in groups) == {
        ("EN", "short"): 4,
        ("EN", "long"): 1,
        ("KO", "short"): 4,
        ("KO", "long"): 1,
    }
    for group in groups:
        assert set(group["variants"]) == {
            "restatement",
            "paraphrase",
            "contradiction",
            "contradiction_reworded",
            "same_topic",
            "unrelated",
        }
        assert len({group["stored"], *group["variants"].values()}) == 7


def test_summary_counts_unrounded_scores_and_conflict_labels_separately(evaluation, capsys):
    dense = evaluation.DENSE_SCORE_THRESHOLD
    dedup = evaluation.DEDUP_CUTOFF
    rows = [
        evaluation.Measurement("a", "KO", "short", "contradiction", dense, 0.5, "related", dedup),
        evaluation.Measurement(
            "b", "KO", "long", "contradiction", dense - 0.0001, 0.0, "related", dedup - 0.0001
        ),
        evaluation.Measurement(
            "c", "KO", "short", "contradiction", dense, 0.1, "potential_conflict", 0.8
        ),
    ]
    evaluation.print_summary(rows)
    summary = capsys.readouterr().out.splitlines()[-1]
    assert summary.split(" | ")[4:6] == ["2", "1"]
    assert summary.endswith("| 1 |")
