"""ADR-0036: resolving a chunk id inside the caller's project boundary.

One helper, so that every tool taking a chunk id screens it the same way and
a new one cannot quietly skip the check by reaching for ``storage.get_chunk``.
The rule and its rationale live in
:func:`memtomem.search.visibility.resolve_visible_chunk`; this module only
binds it to an ``app``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from memtomem.models import Chunk
from memtomem.search.visibility import chunk_in_scope_boundary, resolve_visible_chunk


def not_found(chunk_id: str) -> str:
    """The one answer for "no such id" and "not yours" alike.

    Callers must not vary it. An out-of-boundary id that reported anything a
    nonexistent id would not — a different message, a different code, a
    different latency-visible branch — would confirm the row exists, which is
    the fact the boundary is there to withhold.
    """
    return f"Chunk {chunk_id} not found."


class _UnresolvedBoundary:
    """Sentinel for "no boundary handed in" in :func:`resolve_chunk`.

    Distinct from ``None``, which is a real boundary: outside every registered
    project, where only ``scope='user'`` chunks resolve.
    """


_UNRESOLVED = _UnresolvedBoundary()


async def resolve_chunk(
    app,
    chunk_id: UUID,
    *,
    boundary: Path | None | _UnresolvedBoundary = _UNRESOLVED,
) -> Chunk | None:
    """Fetch a chunk by id, or ``None`` if it is outside the caller's project.

    ``None`` covers both cases on purpose; render it with :func:`not_found`.

    ``boundary`` is the caller's pre-resolved project context root. A tool
    that screens more than one chunk in one call must resolve it once with
    :func:`caller_boundary` and pass it here, so every chunk of the call is
    judged against the same root (#4460). Omitted, it is resolved here — the
    one-id callers keep their single-argument call site.
    """
    if isinstance(boundary, _UnresolvedBoundary):
        boundary = caller_boundary(app)
    return await resolve_visible_chunk(
        app.storage,
        chunk_id,
        project_context_root=boundary,
    )


def caller_boundary(app) -> Path | None:
    """The caller's project context root, for screening a batch of chunks.

    Use with :func:`in_boundary` where a surface has already fetched the
    chunks (a relation listing, a window) and re-fetching through
    :func:`resolve_chunk` would double the queries or erase the distinction
    between an absent row and a hidden one. It is also the ``boundary`` a
    multi-chunk call passes to :func:`resolve_chunk`, so that every chunk of
    the call is screened against the one value (#4460).

    Resolved through ``server.tools.search``'s re-export, imported late: that
    is the patch point the MCP tools' tests have always used
    (``runtime/project_context.py``), and reading the root anywhere else would
    give this module a second, unpatched way to answer the same question.
    The import is inside the call because ``search`` imports this module.
    """
    from memtomem.server.tools.search import _resolve_project_context_root

    return _resolve_project_context_root(app)


def read_check(app) -> Callable[[Chunk], bool]:
    """Whether an id-taking tool would resolve a chunk that a search returned.

    The boundary is resolved on first use: most searches cut no result and never ask.
    """
    root: list[Path | None] = []

    def check(chunk: Chunk) -> bool:
        if not root:
            root.append(caller_boundary(app))
        return in_boundary(chunk, root[0])

    return check


def in_boundary(chunk: Chunk, project_context_root: Path | None) -> bool:
    """Whether ``chunk`` is inside ``project_context_root``'s boundary.

    A surface that fetches its own rows pairs this with
    ``get_chunk(..., exclude_withheld=True)``, the redaction-hold half of what
    :func:`resolve_chunk` applies (#2777).
    """
    return chunk_in_scope_boundary(chunk.metadata, project_context_root)
