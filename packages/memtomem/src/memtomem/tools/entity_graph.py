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
PATH_FANOUT = 40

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
    # True when a path was found but a node nearer the start had more
    # neighbours than one read returns, so a chain through one of the
    # neighbours left unread could be shorter than ``hops``.
    shorter_possible: bool = False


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

    Breadth-first over what each read returns; neighbours are visited
    strongest link first, so among equally short paths the one found leans on
    the better-attested links. Intermediate nodes are limited to ``hop_types``;
    the goal may be of any type.

    A read returns at most ``PATH_FANOUT`` neighbours, so the path found is
    the shortest only among the links that were read. Two things keep that
    honest. The goal is pinned to the front of every read, so a direct link to
    it is never one of the links left out. And when a node was read only in
    part early enough that a chain through its unread neighbours could be
    shorter than the one found, the result says so (``shorter_possible``).
    """
    if start == goal:
        return PathResult()
    # node -> (parent, the neighbour row that reached it)
    seen: dict[NodeKey, tuple[NodeKey, dict] | None] = {start: None}
    frontier = [start]
    expansions = 0
    # Per level: whether some node expanded at that level had more neighbours
    # than one read returns. Any such node was only partly explored, so a miss
    # after it is not proof of absence.
    capped_levels: list[bool] = []
    types = sorted({*hop_types, goal[0]})

    for level in range(max_hops):
        capped_levels.append(False)
        next_frontier: list[NodeKey] = []
        for node in frontier:
            if expansions >= _MAX_EXPANSIONS:
                return PathResult(truncated=True)
            expansions += 1
            rows = await storage.get_entity_neighbors(
                node[0],
                node[1],
                neighbor_types=types,
                limit=PATH_FANOUT,
                pin=goal,
                **boundary.kwargs(),
            )
            if len(rows) >= PATH_FANOUT:
                capped_levels[level] = True
            for row in rows:
                key = (row["entity_type"], row["key"])
                if key in seen:
                    continue
                if key != goal and key[0] not in hop_types:
                    continue
                seen[key] = (node, row)
                if key == goal:
                    # The path has ``level + 1`` hops. A neighbour left unread
                    # at level ``j`` sits ``j + 1`` hops out and, the goal
                    # being pinned, needs at least one more hop to reach it:
                    # ``j + 2`` in all, shorter only when ``j < level - 1``.
                    return PathResult(
                        hops=_unwind(seen, goal),
                        shorter_possible=any(capped_levels[: max(level - 1, 0)]),
                    )
                next_frontier.append(key)
        if not next_frontier:
            return PathResult(truncated=any(capped_levels))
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
