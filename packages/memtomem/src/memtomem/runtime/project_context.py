"""Project-context resolution for the ADR-0011 scope boundary.

Answers "which registered project root contains the current process?" — the
always-on anchor every read surface threads as ``project_context_root``. Lives
in the runtime layer because all four entry points need it: the MCP tools, the
CLI, the web routes, and the in-process LangGraph adapter. It reads only
configuration and the cwd, so it pulls in no transport.

``memtomem.server.tools.search`` re-exports both names, so no call site had to
move. That leaves three different places a test can patch, and which one works
depends on how the consumer binds the name:

- ``memtomem.runtime.project_context`` — for callers that import from the
  defining module inside a function (``integrations/langgraph.py``,
  ``cli/memory.py``, ``cli/agent_cmd.py``, ``cli/tags_cmd.py``).
- ``memtomem.server.tools.search`` — for callers that import from the
  re-export *inside a function*, so the lookup happens per call. Most MCP
  tools work this way, and the long-standing patch target in the suite is
  this one.
- the consumer's own module — for callers that bind at import time
  (``cli/search.py``, ``web/routes/{search,chunks,timeline}.py``). Patching
  either module above does not reach these; their local name is already
  resolved.
"""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path
from typing import Literal, NamedTuple


class DirectoryProject(NamedTuple):
    """The registered project a directory belongs to, and how."""

    root: Path | None
    #: ``root``: the directory is the project root. ``linked_worktree``: it is the
    #: top of a git worktree the project's own repository lists. ``inside``: it is
    #: anywhere else in the project, which includes a separate repository in it or
    #: in one of its worktrees. ``none``: no registered project covers it.
    relation: Literal["root", "linked_worktree", "inside", "none"]


def has_control_character(text: str) -> bool:
    """Whether printing ``text`` could start a new line or move a terminal's cursor."""
    return any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in text)


def one_line_path(path: Path) -> str:
    """``path`` for a reply the workflows read by line: escaped if it could start one.

    For a registered root, which no argument check has seen. An escaped path
    matches no directory, so a workflow stops on it.
    """
    from memtomem._runtime_paths import scrub_text

    text = str(path)
    return scrub_text(text) if has_control_character(text) else text


def resolve_directory_argument(value: object, name: str) -> Path:
    """The resolved directory a tool argument names; ``ValueError`` says what is wrong.

    The resolver judges a directory that does not exist by its spelling. A
    caller naming a directory has to be told it is not there. Every message
    starts with ``name``, which the workflows look for.

    A path with a line break is refused, as given or as resolved: the replies
    print the path on a line of its own, and the workflows read those lines, so
    a directory's name could add a line that answers for the server.
    """
    # mem_do passes params through unvalidated.
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty absolute path.")
    if has_control_character(value):
        raise ValueError(f"{name} has a line break or another control character in it.")
    given = Path(value)
    if not given.is_absolute():
        raise ValueError(f"{name} must be an absolute path, got {value!r}.")
    try:
        resolved = given.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):  # Python 3.12: RuntimeError for a link loop
        raise ValueError(f"{name} does not exist: {value}") from None
    if has_control_character(str(resolved)):
        raise ValueError(f"{name} leads to a path with a control character in it.")
    if not resolved.is_dir():
        raise ValueError(f"{name} is not a directory: {value}")
    return resolved


def is_linked_worktree_top(directory: Path, root: Path) -> bool:
    """Whether resolved ``directory`` is the top of a worktree that ``root``'s repository lists.

    Raises :class:`~memtomem.errors.ProjectWorktreesUnreadable` when the list
    cannot be read far enough to tell.
    """
    from memtomem.errors import ProjectWorktreesUnreadable
    from memtomem.indexing.dir_stats import (
        WorktreeListUnreadable,
        _same_directory,
        linked_worktree_owner,
    )

    try:
        found = linked_worktree_owner(directory, [root], strict=True)
    except WorktreeListUnreadable:
        raise ProjectWorktreesUnreadable() from None
    if found is None or found[0] != root:
        return False
    if found[1] == directory:
        return True
    same = _same_directory(found[1], directory)
    if same is None:
        raise ProjectWorktreesUnreadable()
    return same


def project_of_directory(project_memory_dirs, directory: Path) -> DirectoryProject:
    """The project of a resolved, existing ``directory``, whatever project the caller is in.

    Raises :class:`~memtomem.errors.ProjectWorktreesUnreadable` when that
    cannot be told.
    """
    from memtomem.errors import ProjectWorktreesUnreadable
    from memtomem.indexing.dir_stats import _path_at_or_below

    root = _resolve_project_context_from_dirs(
        project_memory_dirs, anchor=directory, strict_worktrees=True
    )
    if root is None:
        return DirectoryProject(None, "none")
    if len(root.parts) == len(directory.parts):
        # The lookup can find the root under another letter case (#4490).
        same = _path_at_or_below(directory, root)
        if same is None:
            raise ProjectWorktreesUnreadable()
        if same:
            return DirectoryProject(root, "root")
    if is_linked_worktree_top(directory, root):
        return DirectoryProject(root, "linked_worktree")
    return DirectoryProject(root, "inside")


def _reaches_project_tier(scope: str | None) -> bool:
    """Whether ``scope``, as its surface validated it, asks for a project tier's rows."""
    from memtomem.models import ScopeFilter

    parsed = ScopeFilter.parse(scope)
    return parsed is not None and parsed.reaches_project_tier()


def _resolve_project_context_from_dirs(
    project_memory_dirs,
    anchor: Path | None = None,
    *,
    scope: str | None = None,
    link_worktrees: bool = True,
    strict_worktrees: bool = False,
) -> Path | None:
    """Same as :func:`_resolve_project_context_root` but takes the dirs
    list directly (no ``app`` / ``comp`` wrapper), and ignores any binding.

    Used by web routes that have ``Mem2MemConfig`` directly via
    ``get_config`` and by any caller that already extracted the
    registered project tier list. The wrapper :func:`_resolve_project_context_root`
    delegates here so MCP tool callers (``app``) and CLI callers
    (``comp``) keep their existing one-arg signature.

    ``anchor`` replaces the cwd as the path a registered root must contain;
    ``mem_project_bind`` passes the path it was given.

    ``scope`` is the filter the caller will read with, validated. Returning
    ``None`` means "outside every registered project", and a filter that
    reaches a project tier then reads every project's rows, so for such a
    filter the cwd or ``anchor`` has to resolve strictly: one that was deleted,
    loops or cannot be reached raises
    :class:`~memtomem.errors.ProjectContextUnresolved` (#4050). With no
    registered directory the answer is ``None`` wherever the caller is, and the
    path is not looked at. Every read surface that takes a ``scope`` passes it.
    When ``scope`` is omitted or reaches only the user tier, the read stays
    within the user tier and the project returned here, so a cwd that cannot be
    resolved returns ``None``, and an ``anchor`` that no longer exists is still
    judged by its spelling.

    Raises :class:`~memtomem.errors.ProjectDirUnavailable` when any registered
    directory is a symlink loop, whichever project it is in (#3987). Its project
    cannot be told: a loop's resolution can leave the ``.memtomem`` spelling,
    and skipping the entry could return ``None``, which an explicit scope
    filter reads as every project. The registrations are judged before the cwd
    or ``anchor`` is resolved, so neither a cwd that cannot be resolved nor an
    anchor that runs through a loop gets in first. A
    directory that does not exist yet still counts by its spelling, and one
    that cannot be resolved for another ``OSError`` is still skipped.

    Containment is judged first and decides whenever it finds a root. A root
    whose spelling differs from the path in letter case only is compared on disk
    (#4490); when that cannot be done, and no deeper root contains the path, the
    answer is unknown, as for an unreadable worktree list below. Only
    when no registered root contains the path does a linked git worktree
    count: a registered project that is its repository's main checkout also
    answers for the worktrees that repository lists
    (:func:`~memtomem.indexing.dir_stats.linked_worktree_main_root`), so a
    worktree beside the main checkout shares its project memory (#3948). The
    order keeps every answer containment gives, a worktree with a tier of its
    own included, and a path under a worktree is judged by its spelling the
    way a path under a registered root is. ``link_worktrees=False`` asks for
    containment alone; ``mm memory verify`` judges git's main worktree that way.

    A registered repository whose worktree list is there and cannot be read
    leaves it unknown whether the path is one of its worktrees. For a filter
    that reaches a project tier that raises
    :class:`~memtomem.errors.ProjectWorktreesUnreadable`, for the reason an
    unresolvable cwd raises; otherwise the answer is ``None``, which also
    keeps a project-tier write from being placed in a project the path may
    not belong to. Two registered roots confirmed for the same worktree leave
    it unknown too, and are answered the same way, with ``ambiguous`` set on
    the exception.

    ``strict_worktrees`` asks for that refusal without a project-tier filter
    and changes nothing else: the cwd or ``anchor`` still resolves the way it
    does without one. ``mem_project_bind`` passes it for its target and for the
    server's own directory, because its answer outlasts the call, while a directory that
    cannot be resolved is the state a bind is the remedy for (#4050).
    """
    from memtomem.config import resolve_registered_project_dir
    from memtomem.errors import ProjectContextUnresolved, ProjectWorktreesUnreadable
    from memtomem.indexing.dir_stats import _path_at_or_below

    project_dirs = list(project_memory_dirs)
    if not project_dirs:
        return None
    registered: list[Path] = []
    for d in project_dirs:
        try:
            registered.append(resolve_registered_project_dir(d))
        except OSError:
            continue
    names_project_tier = _reaches_project_tier(scope)
    try:
        start = anchor if anchor is not None else Path(os.getcwd())
        cwd = start.resolve(strict=names_project_tier)
    except (OSError, RuntimeError):
        # ``RuntimeError``: Python 3.12 for a symlink loop, naming the path.
        if names_project_tier:
            raise ProjectContextUnresolved() from None
        return None
    best_root: Path | None = None
    best_depth = -1
    unknown_depth = -1
    project_roots: list[Path] = []
    for resolved in registered:
        # ``resolved`` is expected to be ``<root>/.memtomem/memories``
        # or ``<root>/.memtomem/memories.local``. Project root is
        # grandparent.
        if resolved.parent.name != ".memtomem":
            continue
        project_root = resolved.parent.parent
        project_roots.append(project_root)
        depth = len(project_root.parts)
        contains = _path_at_or_below(cwd, project_root)
        if contains is None:
            unknown_depth = max(unknown_depth, depth)
        elif contains and depth > best_depth:
            best_depth = depth
            best_root = project_root
    if unknown_depth > best_depth:
        if names_project_tier or strict_worktrees:
            raise ProjectWorktreesUnreadable()
        return None
    if best_root is None and link_worktrees and project_roots:
        from memtomem.indexing.dir_stats import (
            WorktreeListUnreadable,
            WorktreeOwnerAmbiguous,
            linked_worktree_main_root,
        )

        try:
            best_root = linked_worktree_main_root(
                cwd, project_roots, strict=names_project_tier or strict_worktrees
            )
        except WorktreeOwnerAmbiguous:
            raise ProjectWorktreesUnreadable(ambiguous=True) from None
        except WorktreeListUnreadable:
            raise ProjectWorktreesUnreadable() from None
    return best_root


def _resolve_project_context_root(app, *, scope: str | None = None) -> Path | None:
    """Find the registered project root that contains the current cwd.

    Returns the project root for the current process, or ``None`` if no
    registered project tier covers the current cwd. Used by MCP read
    tools as the always-on context-boundary anchor (ADR-0011 §6) so a
    memtomem server started from inside a project naturally pins memory
    queries to that project's project_shared / project_local rows.

    Resolution: for each ``project_memory_dir`` registered in the user
    config, derive its project root (the grandparent of the
    ``.memtomem/memories[.local]`` entry); if the current cwd lives
    under that root, return it. Multiple matching roots → return the
    deepest match (most specific project context wins for nested
    project layouts). A cwd that no root contains, in a linked git worktree
    of a registered main checkout, returns that checkout's root (#3948).

    Empty ``project_memory_dirs`` → ``None``. A cwd that cannot be resolved →
    ``None``, or :class:`~memtomem.errors.ProjectContextUnresolved` when
    ``scope``, the filter the caller will read with, reaches a project tier
    (:func:`_resolve_project_context_from_dirs`).

    Accepts either ``app`` (MCP) or ``comp`` (CLI) — both expose
    ``.config.indexing.project_memory_dirs`` so the duck-typed access
    is symmetric.

    A stdio server whose host launched it outside the project (#2920) has
    a root bound by ``mem_project_bind``; that exact root is returned
    instead of the cwd match, and is not re-checked against the registered
    tiers. Re-searching would turn an unregistered bound root into ``None``
    — which reads every project's rows under an explicit scope filter — or
    into a registered parent. Registration was checked at bind time, and the
    binding stays until the server restarts. Only an MCP
    ``AppContext`` carries a binding; ``comp`` never does.
    """
    bound = getattr(app, "bound_project_root", None)
    if bound is not None:
        return bound
    return _resolve_project_context_from_dirs(
        app.config.indexing.project_memory_dirs,
        anchor=getattr(app, "client_cwd", None),
        scope=scope,
    )
