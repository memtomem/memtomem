"""Derived entity graph — neighbours and connection paths (ADR-0048).

The graph is not stored. A node is an extracted entity, an edge means two
entities are mentioned in the same chunk, and every edge can name the chunks
it stands on. All of it is read from ``chunk_entities`` when asked, behind the
same namespace, scope, hold and validity boundary a search applies, so there
is no second copy to drift, rebuild or reset.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from memtomem.models import NamespaceFilter, ScopeFilter

# Entity types whose values name a thing. ``date`` joins everything written on
# the same day and ``decision`` / ``action_item`` values are whole sentences
# that occur once, so as stepping stones they give either a meaningless path
# or none. They stay available as neighbours and as endpoints.
PATH_HOP_TYPES: tuple[str, ...] = ("person", "technology", "concept")

MAX_HOPS_LIMIT = 4
# Nodes expanded per path search. Each expansion is one indexed query.
_MAX_EXPANSIONS = 150
_PATH_FANOUT = 40

NodeKey = tuple[str, str]


@dataclass(frozen=True)
class GraphBoundary:
    """The read boundary one graph question is answered inside."""

    namespace_filter: NamespaceFilter | None = None
    scope_filter: ScopeFilter | None = None
    project_context_root: Path | None = None
    as_of_unix: int | None = None
    min_confidence: float = 0.0

    def kwargs(self) -> dict[str, Any]:
        return {
            "namespace_filter": self.namespace_filter,
            "scope_filter": self.scope_filter,
            "project_context_root": self.project_context_root,
            "as_of_unix": self.as_of_unix,
            "min_confidence": self.min_confidence,
        }


@dataclass
class PathResult:
    """Outcome of a path search. ``hops`` is empty when none was found."""

    hops: list[dict] = field(default_factory=list)
    # True when the search stopped at a hop, expansion or fan-out limit rather
    # than exhausting the graph, so "no path" means "none found", not "none
    # exists".
    truncated: bool = False


def node_key(entity_type: str, value: str) -> NodeKey:
    # ``str.lower`` here and ``lower()`` in SQL agree on ASCII, which is the
    # range ``COLLATE NOCASE`` folds; other scripts compare as written on both
    # sides.
    return entity_type, "".join(c.lower() if c.isascii() else c for c in value)


async def find_path(
    storage: Any,
    start: NodeKey,
    goal: NodeKey,
    boundary: GraphBoundary,
    *,
    max_hops: int = 3,
    hop_types: tuple[str, ...] = PATH_HOP_TYPES,
) -> PathResult:
    """Shortest chain of co-mentions from ``start`` to ``goal``.

    Breadth-first, so the first path found has the fewest hops; neighbours are
    visited strongest link first, so among equally short paths the one found
    leans on the better-attested links. Intermediate nodes are limited to
    ``hop_types``; the goal may be of any type.
    """
    if start == goal:
        return PathResult()
    # node -> (parent, the neighbour row that reached it)
    seen: dict[NodeKey, tuple[NodeKey, dict] | None] = {start: None}
    frontier = [start]
    expansions = 0
    # A node with more neighbours than one read returns was only partly
    # explored, so a miss after that is not proof of absence either.
    capped = False
    types = sorted({*hop_types, goal[0]})

    for _ in range(max_hops):
        next_frontier: list[NodeKey] = []
        for node in frontier:
            if expansions >= _MAX_EXPANSIONS:
                return PathResult(truncated=True)
            expansions += 1
            rows = await storage.get_entity_neighbors(
                node[0], node[1], neighbor_types=types, limit=_PATH_FANOUT, **boundary.kwargs()
            )
            capped = capped or len(rows) >= _PATH_FANOUT
            for row in rows:
                key = (row["entity_type"], row["key"])
                if key in seen:
                    continue
                if key != goal and key[0] not in hop_types:
                    continue
                seen[key] = (node, row)
                if key == goal:
                    return PathResult(hops=_unwind(seen, goal))
                next_frontier.append(key)
        if not next_frontier:
            return PathResult(truncated=capped)
        frontier = next_frontier
    # Ran out of hops with nodes still unexplored: not an exhaustive "no".
    return PathResult(truncated=True)


def _unwind(seen: dict[NodeKey, tuple[NodeKey, dict] | None], goal: NodeKey) -> list[dict]:
    hops: list[dict] = []
    cursor = goal
    while (step := seen[cursor]) is not None:
        parent, row = step
        hops.append({"from": parent, "to": cursor, **row})
        cursor = parent
    hops.reverse()
    return hops
