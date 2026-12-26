"""Segment-boundary distractor (research/pipeline.py != search/pipeline.py)."""

from __future__ import annotations


def archive_experiment_batch(experiment_id: str) -> str:
    """Unrelated research pipeline function that shares the pipeline.py stem."""
    return f"archived:{experiment_id}"
