"""What a write into an opted-in ``project_shared`` tier adds to its entry (ADR-0051).

A repository that keeps one file per write (``memory_scope.uses_entry_files``)
also has each entry name its author, as the tag ``author:<handle>``. Every
surface that can write there asks :func:`shared_entry_rules` before its privacy
guard, so the guard scans the tag with the rest of the entry. Everywhere else
the answer changes nothing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess  # nosec B404
import time
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem.memory_scope import (
    RETIRED_LINE_REFUSAL,
    MemoryScopeError,
    holds_retired_line,
    uses_entry_files,
)

if TYPE_CHECKING:
    from memtomem.config import Mem2MemConfig

logger = logging.getLogger(__name__)

AUTHOR_TAG_PREFIX = "author:"
AUTHOR_MAX_CHARS = 64

NO_AUTHOR_NOTICE = (
    "The entry has no author tag: neither memory.author nor `git config user.name` gave a "
    "name. Set one to have later entries say who wrote them."
)

_GIT_TIMEOUT_S = 3.0
_GIT_NAME_TTL_S = 60.0
#: Project root -> when its ``user.name`` is asked for again, and the name.
_git_names: dict[Path, tuple[float, str]] = {}
# A caller inside a Git hook has the hook's repository in these; the question is
# about the project the entry is written to.
_GIT_REPOSITORY_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
_EMAIL_RE = re.compile(r"<?[^\s@<>]+@[^\s@<>]+>?")


def bounded_handle(raw: str) -> str:
    """``raw`` as one line of at most :data:`AUTHOR_MAX_CHARS` characters, or ``""``.

    Control, format and surrogate characters and line separators are removed, and a comma
    becomes a space, because the tag filters split on commas.
    """
    kept = (
        " " if ch in ",\t" else ch
        for ch in raw
        if ch == "\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp")
    )
    return " ".join("".join(kept).split())[:AUTHOR_MAX_CHARS].rstrip()


def _git_user_name(project_root: Path) -> str:
    """``git config user.name`` in ``project_root``, or ``""``.

    Only that key is asked for. A name that is itself an email address counts as
    none, so an address never reaches a file the project commits.
    """
    git = shutil.which("git")
    if git is None:
        return ""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPOSITORY_VARIABLES}
    try:
        result = subprocess.run(  # nosec B603
            [git, "-C", str(project_root), "config", "--get", "user.name"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("could not ask git for user.name", exc_info=True)
        return ""
    if result.returncode != 0:
        return ""
    name = result.stdout.decode("utf-8", errors="replace").strip()
    return "" if _EMAIL_RE.search(name) else name


def _author_from_git(project_root: Path) -> str:
    """The bounded ``user.name`` of ``project_root``, asked of git at most once a minute.

    Many agents can save through one server, and a git process for each write
    would be the slowest part of it. Only a name is kept: a repository without
    one is asked again, so setting it takes effect on the next write.
    """
    now = time.monotonic()
    known = _git_names.get(project_root)
    if known is not None and now < known[0]:
        return known[1]
    name = bounded_handle(_git_user_name(project_root))
    if name:
        _git_names[project_root] = (now + _GIT_NAME_TTL_S, name)
    return name


def _names_author(tags: Iterable[object] | None) -> bool:
    return any(
        isinstance(tag, str) and tag.strip().casefold().startswith(AUTHOR_TAG_PREFIX)
        for tag in tags or ()
    )


@dataclass(frozen=True, slots=True)
class SharedEntryRules:
    """How one write's entries are written: unchanged, unless the tier opted in."""

    entry_files: bool = False
    #: ``author:<handle>``, or ``None`` when no name was found.
    author_tag: str | None = None

    def tagged(self, tags: list[str] | None) -> list[str] | None:
        """``tags`` with the author, unless the caller named one or there is none to add."""
        if self.author_tag is None or _names_author(tags):
            return tags
        return [*(tags or []), self.author_tag]

    def refusal(self, content: str, title: str | None, tags: list[str] | None) -> str | None:
        """Why this entry cannot be written to an entry file, or ``None``."""
        if not self.entry_files:
            return None
        from memtomem.indexing.redaction_exemption import indexer_text

        parts = "\n".join([content, title or "", *(tags or [])])
        text = indexer_text(parts.encode("utf-8", "replace"))
        return RETIRED_LINE_REFUSAL if holds_retired_line(text) else None

    def notice(self, *tag_lists: Sequence[str] | None) -> str | None:
        """What the result says when an entry with one of ``tag_lists`` has no author."""
        if not self.entry_files or self.author_tag is not None:
            return None
        return None if all(map(_names_author, tag_lists)) else NO_AUTHOR_NOTICE


_UNCHANGED = SharedEntryRules()


async def shared_entry_rules(
    path: Path | None,
    *,
    scope: str,
    config: Mem2MemConfig,
    named_file: str | None = None,
) -> SharedEntryRules:
    """The rules for a ``scope`` write at or below ``path``, a tier directory or a file in it.

    ``path=None`` is a caller that has no project; its own resolver says so.
    ``config`` is read for ``memory.author`` once the tier is known to have opted
    in. ``named_file`` is how the caller spells the
    argument that named the target, when one did: two writers naming one file is
    the conflict entry files remove, so it is refused.

    Raises:
        MemoryScopeError: The project's marker cannot be used, or ``named_file``
            was given for a tier that keeps one file per write.
    """
    if path is None or not await asyncio.to_thread(uses_entry_files, path, scope):
        return _UNCHANGED
    if named_file is not None:
        raise MemoryScopeError(
            f"This repository keeps one file per shared memory (.memtomem/shared-memory.json), "
            f"so {named_file} cannot be used for a project_shared write; nothing was written. "
            f"Leave {named_file} out and the entry gets a file of its own."
        )
    handle = bounded_handle(config.memory.author)
    if not handle:
        # ``uses_entry_files`` found ``path`` under ``<root>/.memtomem/memories``.
        root = next(p for p in (path, *path.parents) if p.name == ".memtomem").parent
        handle = await asyncio.to_thread(_author_from_git, root)
    return SharedEntryRules(True, f"{AUTHOR_TAG_PREFIX}{handle}" if handle else None)
