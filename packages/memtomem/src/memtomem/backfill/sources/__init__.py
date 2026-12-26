"""Read what a project already has, newest first, without asking a model.

Every collector returns ``SourceItem``s whose title and text are already masked.
A source that cannot be read is left out, and ``skipped`` says why.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from memtomem.backfill.model import SourceItem
from memtomem.backfill.sources.commits import collect_commits
from memtomem.backfill.sources.github import collect_github
from memtomem.backfill.sources.sessions import collect_sessions
from memtomem.backfill.sources.text import mask_secrets

__all__ = [
    "collect_all",
    "collect_commits",
    "collect_github",
    "collect_sessions",
    "mask_secrets",
]

GITHUB_LIMIT = 500
SESSION_LIMIT = 500
_SQUASHED = re.compile(r"\(#(\d+)\)$")


def collect_all(root: Path, options: Any) -> tuple[list[SourceItem], dict[str, int]]:
    """Every source that ``options`` leaves on, and how many of what were skipped.

    ``options`` is read by name, and what it lacks takes the default: ``limit``, ``until``,
    ``min_words``, ``github``, ``github_limit``, ``sessions``, ``session_limit``, ``home``.
    """

    def option(name: str, default: Any) -> Any:
        value = options.get(name) if isinstance(options, Mapping) else getattr(options, name, None)
        return default if value is None else value

    skipped: Counter[str] = Counter()
    limit, until = option("limit", None), option("until", None)

    def capped(most: int) -> int:
        return most if limit is None else min(most, limit)

    commits = collect_commits(
        root, until=until, limit=limit, min_words=option("min_words", 15), skipped=skipped
    )
    pulls: list[SourceItem] = []
    if option("github", True):
        most = capped(option("github_limit", GITHUB_LIMIT))
        pulls = collect_github(root, limit=most, until=until, skipped=skipped)
    sessions: list[SourceItem] = []
    if option("sessions", True):
        most = capped(option("session_limit", SESSION_LIMIT))
        home = option("home", None)
        sessions = collect_sessions(root, home=home, limit=most, until=until, skipped=skipped)

    kept = _without_repeats(commits, pulls, skipped)
    items = sorted(kept + pulls + sessions, key=lambda i: i.date, reverse=True)
    return (items if limit is None else items[:limit]), dict(skipped)


def _without_repeats(
    commits: list[SourceItem], pulls: list[SourceItem], skipped: Counter[str]
) -> list[SourceItem]:
    """Leave out a merge or squash commit that says what its pull request already says."""
    read = {p.ref: _squeezed(p.text) for p in pulls}
    kept = []
    for item in commits:
        number = _SQUASHED.search(item.title)
        pull = read.get(f"pull:{number[1]}") if number else None
        body = _squeezed(item.text.partition("\n")[2])
        if item.ref in read or (pull is not None and body in pull):
            skipped["commit:same_as_pull"] += 1
        else:
            kept.append(item)
    return kept


def _squeezed(text: str) -> str:
    return " ".join(text.split())
