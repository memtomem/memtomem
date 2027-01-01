"""Synthetic search pipeline module for Axis 4 and Axis 5 path-citation tests."""

from __future__ import annotations


def run_adaptive_knn(query_text: str, top_k: int = 10) -> list[str]:
    """Execute synthetic adaptive vector lookup for search/pipeline.py."""
    if not query_text.strip() or top_k <= 0:
        return []
    return [f"hit:{idx}:{query_text}" for idx in range(min(top_k, 3))]


def fuse_lexical_and_dense(lexical_ids: list[str], dense_ids: list[str]) -> list[str]:
    """Combine ranked lists via reciprocal rank fusion."""
    seen: list[str] = []
    for item in [*lexical_ids, *dense_ids]:
        if item not in seen:
            seen.append(item)
    return seen
