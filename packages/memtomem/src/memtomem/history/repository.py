"""The Git repository a directory is in, and the checkout whose memories it uses."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from memtomem.history.git import HistoryError, git


@dataclass(frozen=True)
class Repository:
    top: Path
    """The worktree the person is in. Its history and files are read."""
    project: Path
    """The main checkout, whose memories a linked worktree uses too (ADR-0050)."""


def find_repository(start: Path) -> Repository | None:
    """The repository around *start*, or ``None`` outside a Git working tree.

    Raises:
        HistoryError: when Git cannot be run, or refuses the repository.
    """

    def ask(*args: str) -> str | None:
        try:
            # Git ends the path with one line feed. Any other white space belongs to the name.
            return os.fsdecode(git(start, "rev-parse", *args, timeout=20)).removesuffix("\n")
        except HistoryError as exc:
            if exc.__cause__ is not None or "safe.directory" in str(exc):
                raise
            return None

    top = ask("--show-toplevel")
    if not top:
        return None
    here = Path(top).resolve()
    common = Path(ask("--path-format=absolute", "--git-common-dir") or here / ".git")
    # A linked worktree shares its main checkout's memories (ADR-0050).
    main = common.parent.resolve() if common.name == ".git" else here
    linked = main != here and _is_worktree_of(here, main, common)
    return Repository(top=here, project=main if linked else here)


def _is_worktree_of(here: Path, main: Path, common: Path) -> bool:
    """Whether *main* is a checkout that lists *here* as its linked worktree.

    Git also answers in a directory that holds a copy of a ``.git`` file, and that must not
    reach a project (ADR-0050 D2). Beside a bare ``repo/.git``, ``repo`` is no checkout.
    """
    from memtomem.indexing.dir_stats import linked_worktree_owner

    if linked_worktree_owner(here, [main]) != (main, here):
        return False
    question = ("config", "--type=bool", "--default=false", "--get", "core.bare")
    try:
        bare = git(here, f"--git-dir={common}", *question, timeout=20)
    except HistoryError as exc:
        if exc.__cause__ is not None:
            raise
        return False
    return bare.strip() != b"true"
