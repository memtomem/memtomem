"""Data passed between the stages of ``mm backfill``.

collect (``sources``) -> extract -> check -> write (``writer``)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

SourceKind = Literal["commit", "pull", "issue", "session"]
MemoryKind = Literal["decision", "rule", "trap", "fix", "context"]


@dataclass(frozen=True)
class SourceItem:
    """One piece of history, with secrets already masked."""

    ref: str
    """Stable citation: ``commit:<12 hex>``, ``pull:<n>``, ``issue:<n>``,
    ``session:<agent>/<session id>#<first>-<last message index>``."""
    kind: SourceKind
    date: str
    """ISO 8601 date (``YYYY-MM-DD``) of the event."""
    title: str
    text: str
    files: tuple[str, ...] = ()
    """Paths, relative to the repository's top, that it touched or discusses."""


@dataclass(frozen=True)
class CodeProof:
    """The line at HEAD that shows a memory holds. Without one nothing is kept: what today's
    code did not show was wrong one time in four."""

    path: str
    line: int
    quote: str


@dataclass(frozen=True)
class Memory:
    """One checked statement worth keeping."""

    id: str
    """First 12 hex of a digest over the statement and its sources; stable across runs."""
    title: str
    """What it is about, under 80 characters."""
    statement: str
    """One or two plain sentences that stand on their own."""
    why: str
    """The reason, or empty."""
    kind: MemoryKind
    sources: tuple[str, ...]
    """``SourceItem.ref`` values, oldest first."""
    quote: str
    """Words copied from the first source that support the statement."""
    date: str
    """Date of the newest source."""
    proof: CodeProof
    paths: tuple[str, ...] = ()
    symbols: tuple[str, ...] = ()
    search_terms: tuple[str, ...] = ()
    """Words a person might search for that the statement does not use."""
    gloss: str = ""
    """The statement again in the person's own language, when the history is in another."""


@dataclass
class RunReport:
    """What one run did; written next to the memories and shown by the CLI."""

    head: str
    sources: dict[str, int] = field(default_factory=dict)
    skipped_sources: dict[str, int] = field(default_factory=dict)
    candidates: int = 0
    kept: int = 0
    dropped: dict[str, int] = field(default_factory=dict)
    """Reason -> count, e.g. ``{"changed": 5, "no_quote": 2, "duplicate": 7}``."""
    agent_calls: int = 0
    failed_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    seconds: float = 0.0
