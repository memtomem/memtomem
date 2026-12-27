"""Segment-boundary distractor sharing the pipeline.py filename under research/."""

from __future__ import annotations


def archive_experiment_batch(experiment_id: str) -> str:
    """Unrelated research pipeline function that shares the pipeline.py stem."""
    return f"archived:{experiment_id}"
