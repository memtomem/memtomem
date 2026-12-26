"""The Git repository a directory is in, and the checkout whose memories it uses."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from memtomem.backfill.tree import HistoryError, git


@dataclass(frozen=True)
class Repository:
    top: Path
    """The worktree the person is in. Its history and files are read."""
    project: Path
    """Where the memories go: the main checkout, which a linked worktree's searches use too."""


def find_repository(start: Path) -> Repository | None:
    """The repository around *start*, or ``None`` outside a Git working tree.

    Raises:
        HistoryError: when Git itself cannot be run.
    """

    def ask(*args: str) -> str | None:
        try:
            # Git ends the path with one line feed. Any other white space belongs to the name.
            return os.fsdecode(git(start, "rev-parse", *args, timeout=20)).removesuffix("\n")
        except HistoryError as exc:
            if exc.__cause__ is not None:
                raise
            return None

    top = ask("--show-toplevel")
    if not top:
        return None
    here = Path(top).resolve()
    common = Path(ask("--path-format=absolute", "--git-common-dir") or here / ".git")
    # A linked worktree shares its main checkout's memories (ADR-0050).
    main = common.parent.resolve() if common.name == ".git" else here
    return Repository(top=here, project=main if (main / ".git").exists() else here)
