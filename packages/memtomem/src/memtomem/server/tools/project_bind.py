"""Tool: mem_project_bind (#2920).

A host plugin can start the stdio server outside the user's project — the
Antigravity CLI starts it in the plugin's own directory — and the project
context comes from the working directory, so ``project_local`` never resolves
there. Binding names the project explicitly, once, for the process.

The binding is set-once and never re-checked. A rebind or a clear would let an
operation that spans awaits see two roots — and so would a first bind on a
server whose working directory already resolves a different registered
project, which is why that is refused too: the only boundary change a binding
makes is from no project, where an in-flight check admits only user rows,
which every project may read anyway. Re-checking registration on
each call would have to answer "unregistered" with ``None`` (every project's
rows under an explicit scope filter) or an exception (raised after a write
already landed). Registration is checked here; after an unregistration the
binding stays until the server restarts, while the write paths that check
registration themselves keep refusing adds to the tier.

The target is named by containment alone. A path in a linked git worktree
beside a registered main checkout is still answered "no registered project
tier covers" here, although a server running in that worktree reads the main
checkout's project (#3948): the workflows that call this compare the bound root
with their live Git root and stop on a difference, so binding the main checkout
from a worktree would take away the user-scope fallback they have today. The
server's own directory is judged the way a read judges it, linked worktrees
included, so a bind cannot move a server out of the project its reads already
resolve. While a registered repository's worktree list, or a worktree it
names, cannot be read, whether that directory is one of its worktrees is
unknown, and the bind is refused: a binding is never re-checked, so it would
outlast the list becoming readable. The directory itself is still judged by
its spelling when it cannot be resolved, since a bind is the remedy for that.

The binding is the memory context boundary (ADR-0011 §6) that
``_resolve_project_context_root`` serves. The context gateway's
``context_*`` actions resolve their project separately, from the working
directory, and do not follow it.
"""

from __future__ import annotations

from pathlib import Path

from memtomem.errors import (
    PROJECT_WORKTREE_OWNER_AMBIGUOUS_REMEDY,
    PROJECT_WORKTREES_UNREADABLE_REMEDY,
    ProjectWorktreesUnreadable,
)
from memtomem.runtime.project_context import _resolve_project_context_from_dirs
from memtomem.server import mcp
from memtomem.server.client_paths import client_cwd_of
from memtomem.server.context import CtxType, _get_app_initialized, _get_server_transport
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register


@mcp.tool()
@tool_handler
@register("sessions")
async def mem_project_bind(project_root: str, ctx: CtxType = None) -> str:
    """Bind this server to a registered project for project-scoped memory.

    For a stdio server started outside the project: project_local and
    project_shared then resolve against this project instead of the
    server's working directory. Once per server process; restart the
    server to bind another project.

    Args:
        project_root: Absolute path inside a project with a registered .memtomem tier.
    """
    transport = _get_server_transport()
    if transport != "stdio":
        return (
            "Error: project_bind works only on a stdio server, where one client owns the "
            f"process (this server's transport: {transport or 'unknown'})."
        )
    # mem_do passes params through unvalidated.
    if not isinstance(project_root, str) or not project_root.strip():
        return "Error: project_root must be a non-empty absolute path."
    given = Path(project_root)
    if not given.is_absolute():
        return f"Error: project_root must be an absolute path, got {project_root!r}."
    try:
        resolved = given.resolve(strict=True)
    except OSError:
        return f"Error: project_root does not exist: {project_root}"
    if not resolved.is_dir():
        return f"Error: project_root is not a directory: {project_root}"

    app = await _get_app_initialized(ctx)
    # Containment alone names the target (see the module docstring); the
    # server's own directory, below, is judged the way a read judges it.
    root = _resolve_project_context_from_dirs(
        app.config.indexing.project_memory_dirs, anchor=resolved, link_worktrees=False
    )
    # No await from here to the assignment, so two concurrent binds cannot both
    # pass the check.
    bound = app.bound_project_root
    if bound is not None:
        # A path in the bound project repeats the binding even after its tier
        # was unregistered, when registration finds nothing (``None``) or the
        # registered parent; only a deeper registered project is a different one.
        if resolved.is_relative_to(bound) and (root is None or bound.is_relative_to(root)):
            return f"Project root already bound: {bound}"
        return (
            f"Error: this server is already bound to {bound}; restart the server to bind "
            f"{root or resolved} instead."
        )
    if root is None:
        return (
            f"Error: no registered project tier covers {resolved}. Register one with: "
            f"cd {resolved} && mm mem init --scope project_local"
        )
    try:
        # ``None`` for "cannot tell" would let the bind through, and nothing
        # looks at the server's directory again. Only the worktree lookup is
        # strict: a directory that cannot be resolved is what a bind is the
        # remedy for (#4050), and is judged by its spelling.
        cwd_root = _resolve_project_context_from_dirs(
            app.config.indexing.project_memory_dirs,
            anchor=client_cwd_of(app),
            strict_worktrees=True,
        )
    except ProjectWorktreesUnreadable as unknown:
        if unknown.ambiguous:
            return (
                "Error: two registered projects list the same git worktree, so which of them "
                f"this server's working directory belongs to is unknown, and {root} was not "
                "bound. " + PROJECT_WORKTREE_OWNER_AMBIGUOUS_REMEDY
            )
        return (
            "Error: a registered project's list of git worktrees could not be read, so this "
            "server's working directory may be one of that project's worktrees, and "
            f"{root} was not bound. Make " + PROJECT_WORKTREES_UNREADABLE_REMEDY
        )
    if cwd_root is not None and cwd_root != root:
        return (
            f"Error: this server's working directory is already in project {cwd_root}; "
            f"start the server outside it to bind {root}."
        )
    app.bound_project_root = root
    return (
        f"Bound project root: {root}\n"
        "Project-scoped memory now resolves against it for the rest of this server process."
    )
