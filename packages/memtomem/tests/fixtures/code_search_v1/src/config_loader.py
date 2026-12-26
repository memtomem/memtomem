"""Synthetic configuration loader module for Axis 1 chunking and merge tests."""

from __future__ import annotations

import os
from dataclasses import dataclass

DEFAULT_RETRY_BUDGET = 5
ENV_TIMEOUT_KEY = "SYNTHETIC_LOADER_TIMEOUT_MS"
MODULE_STANDALONE_SENTINEL = "SYNTHETIC_SCHEMA_V1_FROZEN"


@dataclass(frozen=True)
class LoaderOptions:
    """Immutable options for synthetic config loading."""

    strict_mode: bool = True


def resolve_retry_budget(override: int | None = None) -> int:
    """Return explicit override or the default retry budget."""
    if override is not None:
        return max(0, override)
    raw = os.environ.get(ENV_TIMEOUT_KEY, "")
    return DEFAULT_RETRY_BUDGET if not raw.isdigit() else int(raw)
