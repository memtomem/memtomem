"""The derived entity graph (ADR-0048): neighbours, paths and their boundary.

Storage reads run against a real SQLite store; the tool tests check what the
caller is told, in particular that a limited search or an incomplete entity
index is never reported as a definite "no".
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers import make_chunk

from memtomem.models import NamespaceFilter, ScopeFilter
from memtomem.tools.entity_graph import PATH_FANOUT, GraphBoundary, find_path, node_key

pytestmark = pytest.mark.asyncio


async def _note(storage, content, entities, *, source="a.md", namespace="default", **meta):
    chunk = make_chunk(content, source=source, namespace=namespace)
    if meta:
        chunk = dataclasses.replace(chunk, metadata=dataclasses.replace(chunk.metadata, **meta))
    await storage.upsert_chunks([chunk])
    await storage.upsert_entities(
        str(chunk.id), [{"entity_type": t, "entity_value": v} for t, v in entities]
    )
    return chunk


async def _hub(storage, hub, count):
    """Give ``hub`` ``count`` neighbours T00.. that each share two chunks with it."""
    for i in range(count):
        for j in range(2):
            await _note(
                storage, f"hub {i} {j}", [hub, ("technology", f"T{i:02d}")], source=f"hub{i}-{j}.md"
            )


class TestNeighbors:
    async def test_ranked_by_shared_chunks_and_case_folded(self, storage):
        await _note(storage, "one", [("technology", "Redis"), ("person", "Alice")])
        await _note(storage, "two", [("technology", "redis"), ("person", "Alice")], source="b.md")
        await _note(storage, "three", [("technology", "Redis"), ("person", "Bob")])

        rows = await storage.get_entity_neighbors("technology", "REDIS")

        assert [(r["entity_value"], r["chunks"], r["sources"]) for r in rows] == [
            ("Alice", 2, 2),
            ("Bob", 1, 1),
        ]

    async def test_the_entity_is_not_its_own_neighbour(self, storage):
        await _note(storage, "x", [("technology", "Redis"), ("concept", "redis")])

        rows = await storage.get_entity_neighbors("technology", "redis")

        # Same value under another type is a different node, so it stays.
        assert [(r["entity_type"], r["entity_value"]) for r in rows] == [("concept", "redis")]

    async def test_neighbor_types_filter(self, storage):
        await _note(
            storage, "x", [("technology", "Redis"), ("person", "Alice"), ("date", "2026-01-01")]
        )

        rows = await storage.get_entity_neighbors("technology", "redis", neighbor_types=["person"])

        assert [r["entity_value"] for r in rows] == ["Alice"]

    async def test_namespace_filter_bounds_the_graph(self, storage):
        await _note(storage, "x", [("technology", "Redis"), ("person", "Alice")])
        await _note(
            storage, "y", [("technology", "Redis"), ("person", "Mallory")], namespace="other"
        )

        rows = await storage.get_entity_neighbors(
            "technology", "redis", namespace_filter=NamespaceFilter.parse("default")
        )

        assert [r["entity_value"] for r in rows] == ["Alice"]

    async def test_as_of_drops_notes_outside_their_validity_window(self, storage):
        await _note(
            storage, "old", [("technology", "Redis"), ("person", "Alice")], valid_to_unix=1_000
        )
        await _note(
            storage, "new", [("technology", "Redis"), ("person", "Bob")], valid_from_unix=2_000
        )

        async def names(as_of):
            rows = await storage.get_entity_neighbors("technology", "redis", as_of_unix=as_of)
            return [r["entity_value"] for r in rows]

        assert await names(500) == ["Alice"]
        assert await names(1_000) == ["Alice"]  # inclusive upper bound
        assert await names(1_500) == []
        assert await names(3_000) == ["Bob"]
        assert sorted(await names(None)) == ["Alice", "Bob"]

    async def test_count_is_the_length_of_the_unlimited_list(self, storage):
        await _note(storage, "1", [("technology", "Redis"), ("person", "Alice")])
        await _note(storage, "2", [("technology", "redis"), ("person", "alice")], source="b.md")
        await _note(storage, "3", [("technology", "Redis"), ("person", "Bob"), ("concept", "x")])
        await _note(
            storage, "4", [("technology", "Redis"), ("person", "Carol")], valid_to_unix=1_000
        )

        count = storage.count_entity_neighbors

        assert await count("technology", "redis") == 4
        assert await count("technology", "redis", neighbor_types=["person"]) == 3
        assert await count("technology", "redis", as_of_unix=2_000) == 3
        assert await count("technology", "nothing") == 0

    async def test_pin_puts_a_weak_neighbour_first(self, storage):
        await _hub(storage, ("person", "Alice"), 3)
        await _note(storage, "weak", [("person", "Alice"), ("person", "Bob")])

        async def first(**kwargs):
            rows = await storage.get_entity_neighbors("person", "alice", limit=2, **kwargs)
            return [r["entity_value"] for r in rows]

        assert await first() == ["T00", "T01"]
        assert await first(pin=("person", "bob")) == ["Bob", "T00"]
        # Pinning something that is not a neighbour changes nothing.
        assert await first(pin=("person", "nobody")) == ["T00", "T01"]

    async def test_evidence_names_the_chunks_holding_both(self, storage):
        both = await _note(
            storage, "Alice set up Redis", [("technology", "Redis"), ("person", "Alice")]
        )
        await _note(storage, "Redis alone", [("technology", "Redis")])

        rows = await storage.get_entity_edge_evidence(("technology", "redis"), ("person", "alice"))

        assert [r["chunk_id"] for r in rows] == [str(both.id)]
        assert rows[0]["content_preview"] == "Alice set up Redis"


class TestResolve:
    async def test_exact_not_substring(self, storage):
        await _note(storage, "x", [("technology", "GitHub")])

        assert await storage.resolve_entity_nodes("git") == []
        assert [n["entity_value"] for n in await storage.resolve_entity_nodes("github")] == [
            "GitHub"
        ]

    async def test_one_node_per_type_most_mentioned_first(self, storage):
        await _note(storage, "x", [("concept", "Atlas")])
        await _note(storage, "y", [("person", "Atlas")])
        await _note(storage, "z", [("person", "Atlas")])

        nodes = await storage.resolve_entity_nodes("atlas")

        assert [(n["entity_type"], n["chunks"]) for n in nodes] == [("person", 2), ("concept", 1)]

    async def test_suggestions_are_substring_matches_inside_the_boundary(self, storage):
        await _note(storage, "x", [("technology", "GitHub")])
        await _note(storage, "y", [("technology", "github"), ("technology", "GitLab")])
        await _note(storage, "z", [("technology", "Gitea")], valid_to_unix=1_000)
        await _note(storage, "w", [("technology", "git-svn")], namespace="other")

        async def names(**kwargs):
            rows = await storage.suggest_entity_nodes("git", **kwargs)
            return [r["entity_value"] for r in rows]

        # Most-mentioned first, then by name as stored (byte order).
        assert await names() == ["GitHub", "GitLab", "Gitea", "git-svn"]
        # A retired note's entity is not offered once its window has closed...
        assert await names(as_of_unix=2_000) == ["GitHub", "GitLab", "git-svn"]
        # ...nor one outside the namespace.
        assert await names(namespace_filter=NamespaceFilter.parse("default")) == [
            "GitHub",
            "GitLab",
            "Gitea",
        ]
        assert await names(limit=1) == ["GitHub"]

    async def test_suggestion_wildcards_are_literal(self, storage):
        await _note(storage, "x", [("technology", "GitHub")])

        assert await storage.suggest_entity_nodes("%") == []
        assert await storage.suggest_entity_nodes("g_t") == []


class TestPath:
    async def test_shortest_chain_with_stepping_stones(self, storage):
        await _note(storage, "1", [("person", "Alice"), ("technology", "Redis")])
        await _note(storage, "2", [("technology", "Redis"), ("concept", "caching")])
        await _note(storage, "3", [("concept", "caching"), ("person", "Bob")])

        result = await find_path(
            storage, node_key("person", "Alice"), node_key("person", "Bob"), GraphBoundary()
        )

        assert [h["entity_value"] for h in result.hops] == ["Redis", "caching", "Bob"]
        assert result.hops[0]["from"] == ("person", "alice")

    async def test_dates_are_not_stepping_stones(self, storage):
        await _note(storage, "1", [("person", "Alice"), ("date", "2026-01-01")])
        await _note(storage, "2", [("date", "2026-01-01"), ("person", "Bob")])

        result = await find_path(
            storage, node_key("person", "Alice"), node_key("person", "Bob"), GraphBoundary()
        )

        assert result.hops == []
        assert result.truncated is False

    async def test_a_date_can_still_be_the_goal(self, storage):
        await _note(storage, "1", [("person", "Alice"), ("date", "2026-01-01")])

        result = await find_path(
            storage, node_key("person", "Alice"), node_key("date", "2026-01-01"), GraphBoundary()
        )

        assert len(result.hops) == 1

    async def test_hop_limit_reports_truncation_not_absence(self, storage):
        await _note(storage, "1", [("person", "Alice"), ("technology", "Redis")])
        await _note(storage, "2", [("technology", "Redis"), ("concept", "caching")])
        await _note(storage, "3", [("concept", "caching"), ("person", "Bob")])

        result = await find_path(
            storage,
            node_key("person", "Alice"),
            node_key("person", "Bob"),
            GraphBoundary(),
            max_hops=2,
        )

        assert result.hops == []
        assert result.truncated is True

    async def test_a_direct_link_is_found_behind_a_full_fanout(self, storage):
        # More strong neighbours than one read returns, and the goal the
        # weakest of them: the read must still see it, or the search reports a
        # detour as the connection.
        await _hub(storage, ("person", "Alice"), PATH_FANOUT + 5)
        await _note(storage, "direct", [("person", "Alice"), ("person", "Bob")])
        await _note(storage, "detour", [("technology", "T00"), ("person", "Bob")])

        result = await find_path(
            storage, node_key("person", "Alice"), node_key("person", "Bob"), GraphBoundary()
        )

        assert [h["entity_value"] for h in result.hops] == ["Bob"]
        assert result.shorter_possible is False

    async def test_a_two_hop_path_is_shortest_even_when_the_start_was_cut(self, storage):
        # No direct link exists (the goal is pinned, so it would have been
        # read), and nothing is shorter than two hops otherwise.
        await _hub(storage, ("person", "Alice"), PATH_FANOUT + 5)
        await _note(storage, "detour", [("technology", "T00"), ("person", "Bob")])

        result = await find_path(
            storage, node_key("person", "Alice"), node_key("person", "Bob"), GraphBoundary()
        )

        assert [h["entity_value"] for h in result.hops] == ["T00", "Bob"]
        assert result.shorter_possible is False

    async def test_a_longer_path_past_a_cut_node_admits_a_shorter_one_may_exist(self, storage):
        # Alice — weak — Bob is two hops, but "weak" is behind the fan-out
        # limit, so the search finds the three-hop chain through T00.
        await _hub(storage, ("person", "Alice"), PATH_FANOUT + 5)
        await _note(storage, "a", [("person", "Alice"), ("concept", "weak")])
        await _note(storage, "b", [("concept", "weak"), ("person", "Bob")])
        await _note(storage, "c", [("technology", "T00"), ("concept", "caching")])
        await _note(storage, "d", [("concept", "caching"), ("person", "Bob")])

        result = await find_path(
            storage, node_key("person", "Alice"), node_key("person", "Bob"), GraphBoundary()
        )

        assert [h["entity_value"] for h in result.hops] == ["T00", "caching", "Bob"]
        assert result.shorter_possible is True

    async def test_a_miss_after_a_cut_node_is_not_a_definite_no(self, storage):
        await _hub(storage, ("person", "Alice"), PATH_FANOUT + 5)
        await _note(storage, "elsewhere", [("person", "Bob"), ("concept", "island")])

        result = await find_path(
            storage, node_key("person", "Alice"), node_key("person", "Bob"), GraphBoundary()
        )

        assert result.hops == []
        assert result.truncated is True


_PROJECT_A = Path("/proj/a")
_PROJECT_B = Path("/proj/b")
# The note each boundary case hides: a second link on Redis, to a person nobody
# else mentions.
_HIDDEN = [("technology", "Redis"), ("person", "Mallory")]


async def _hide_in_another_namespace(storage):
    await _note(storage, "hidden", _HIDDEN, source="hidden.md", namespace="other")
    return {"namespace_filter": NamespaceFilter.parse("default")}


async def _hide_in_a_system_namespace(storage):
    await _note(storage, "hidden", _HIDDEN, source="hidden.md", namespace="archive:2025")
    return {"namespace_filter": NamespaceFilter.parse(None, system_prefixes=("archive:",))}


async def _hide_in_another_project(storage):
    await _note(
        storage,
        "hidden",
        _HIDDEN,
        source="hidden.md",
        scope="project_shared",
        project_root=_PROJECT_B,
    )
    return {"project_context_root": _PROJECT_A}


async def _hide_in_a_project_seen_from_outside(storage):
    await _note(
        storage,
        "hidden",
        _HIDDEN,
        source="hidden.md",
        scope="project_shared",
        project_root=_PROJECT_B,
    )
    return {}


async def _hide_behind_a_source_hold(storage):
    chunk = await _note(storage, "hidden", _HIDDEN, source="hidden.md")
    assert await storage.hold_source(chunk.metadata.source_file, "scan_missing")
    return {}


async def _hide_outside_its_validity_window(storage):
    await _note(storage, "hidden", _HIDDEN, source="hidden.md", valid_to_unix=1_000)
    return {"as_of_unix": 2_000}


class TestBoundary:
    """ADR-0048 D3: what a search from the same place cannot return is not in the graph.

    Each case hides one note a different way. Every graph read has to leave
    it out, because one read that forgets the boundary is enough to name an
    entity, or quote a chunk, the caller was not shown.
    """

    @pytest.mark.parametrize(
        "hide",
        [
            _hide_in_another_namespace,
            _hide_in_a_system_namespace,
            _hide_in_another_project,
            _hide_in_a_project_seen_from_outside,
            _hide_behind_a_source_hold,
            _hide_outside_its_validity_window,
        ],
        ids=lambda hide: hide.__name__.removeprefix("_hide_"),
    )
    async def test_every_read_leaves_a_hidden_note_out(self, storage, hide):
        await _note(storage, "shown", [("technology", "Redis"), ("person", "Alice")])
        boundary = await hide(storage)
        redis, mallory = ("technology", "redis"), ("person", "mallory")

        assert await storage.resolve_entity_nodes("Mallory", **boundary) == []
        assert await storage.suggest_entity_nodes("Mall", **boundary) == []
        neighbours = await storage.get_entity_neighbors(*redis, **boundary)
        assert [r["entity_value"] for r in neighbours] == ["Alice"]
        assert await storage.count_entity_neighbors(*redis, **boundary) == 1
        assert await storage.get_entity_edge_evidence(redis, mallory, **boundary) == []
        # The counts on a node that is shown do not include the hidden note.
        (node,) = await storage.resolve_entity_nodes("Redis", **boundary)
        assert (node["chunks"], node["sources"]) == (1, 1)
        # No path leads through it or to it, and that "no" is definite.
        result = await find_path(
            storage, node_key("person", "Alice"), mallory, GraphBoundary(**boundary)
        )
        assert (result.hops, result.truncated) == ([], False)

    async def test_a_project_sees_its_own_notes_and_the_user_tier(self, storage):
        await _note(storage, "user", [("technology", "Redis"), ("person", "Alice")])
        await _note(
            storage,
            "ours",
            [("technology", "Redis"), ("person", "Bob")],
            source="ours.md",
            scope="project_shared",
            project_root=_PROJECT_A,
        )
        await _note(
            storage,
            "theirs",
            [("technology", "Redis"), ("person", "Mallory")],
            source="theirs.md",
            scope="project_shared",
            project_root=_PROJECT_B,
        )

        async def names(**boundary):
            rows = await storage.get_entity_neighbors("technology", "redis", **boundary)
            return sorted(r["entity_value"] for r in rows)

        assert await names() == ["Alice"]
        assert await names(project_context_root=_PROJECT_A) == ["Alice", "Bob"]
        # ``scope`` narrows inside the project...
        user_only = ScopeFilter.parse("user")
        assert await names(project_context_root=_PROJECT_A, scope_filter=user_only) == ["Alice"]
        # ...and from outside one, naming ``project_shared`` is the deliberate
        # cross-project read ``mem_entity_search`` documents.
        assert await names(scope_filter=ScopeFilter.parse("project_shared")) == ["Bob", "Mallory"]

    async def test_releasing_a_hold_returns_the_note_to_the_graph(self, storage):
        chunk = await _note(storage, "x", [("technology", "Redis"), ("person", "Alice")])
        source = chunk.metadata.source_file

        assert await storage.hold_source(source, "scan_missing")
        assert await storage.resolve_entity_nodes("Redis") == []
        assert await storage.release_source_hold(source)
        assert [n["entity_value"] for n in await storage.resolve_entity_nodes("Redis")] == ["Redis"]


class TestTool:
    @pytest.fixture
    def call(self, storage, monkeypatch):
        from memtomem.server.tools import entity as entity_mod

        app = MagicMock()
        app.current_namespace = None
        app.config.search.system_namespace_prefixes = ["archive:"]
        app.storage = storage
        where = SimpleNamespace(app=app, project_root=None)
        monkeypatch.setattr(entity_mod, "_get_app_initialized", AsyncMock(return_value=app))
        monkeypatch.setattr(
            entity_mod, "_resolve_project_context_root", lambda _app: where.project_root
        )

        async def _call(**kwargs):
            return await entity_mod.mem_entity_graph(ctx=SimpleNamespace(), **kwargs)

        # Tests move the caller by setting ``call.where.project_root`` or
        # ``call.where.app.current_namespace``.
        _call.where = where
        return _call

    async def test_neighbours_cite_their_source(self, storage, call):
        chunk = await _note(
            storage, "Alice set up Redis", [("technology", "Redis"), ("person", "Alice")]
        )
        await storage.entity_backfill_set_state("done")

        out = await call(entity="redis")

        assert out.startswith("technology: Redis — mentioned in 1 chunk(s)")
        assert "**person**: Alice — 1 chunk(s), 1 file(s)" in out
        assert f"(chunk {chunk.id})" in out
        assert "coverage is incomplete" not in out

    async def test_path_lists_each_hop(self, storage, call):
        await _note(storage, "1", [("person", "Alice"), ("technology", "Redis")])
        await _note(storage, "2", [("technology", "Redis"), ("person", "Bob")])
        await storage.entity_backfill_set_state("done")

        out = await call(entity="Alice", connect_to="Bob")

        assert "person: Alice → person: Bob: connected in 2 hop(s)" in out
        assert "1. Alice — technology: Redis" in out
        assert "2. Redis — person: Bob" in out

    async def test_a_cut_neighbour_list_says_how_many_there_are(self, storage, call):
        await _hub(storage, ("person", "Alice"), 5)

        cut = await call(entity="Alice", limit=3, evidence=0)
        whole = await call(entity="Alice", limit=5, evidence=0)

        assert "Connected entities (3 of 5, strongest first; raise limit to see more):" in cut
        assert "Connected entities (5, strongest first):" in whole

    async def test_path_says_when_a_shorter_one_may_exist(self, storage, call):
        await _hub(storage, ("person", "Alice"), PATH_FANOUT + 5)
        await _note(storage, "c", [("technology", "T00"), ("concept", "caching")])
        await _note(storage, "d", [("concept", "caching"), ("person", "Bob")])

        out = await call(entity="Alice", connect_to="Bob", evidence=0)

        assert "connected in 3 hop(s)" in out
        assert f"({PATH_FANOUT} per entity), so a shorter chain may exist." in out

    async def test_no_connection_is_definite_only_when_the_graph_was_exhausted(self, storage, call):
        await _note(storage, "1", [("person", "Alice"), ("technology", "Redis")])
        await _note(storage, "2", [("person", "Bob"), ("concept", "island")])
        await _note(storage, "3", [("technology", "Redis"), ("concept", "caching")])
        await _note(storage, "4", [("concept", "caching"), ("person", "Carol")])

        assert (await call(entity="Alice", connect_to="Bob", max_hops=4)).startswith(
            "No connection exists between person: Alice and person: Bob."
        )
        limited = await call(entity="Alice", connect_to="Carol", max_hops=2)
        assert limited.startswith("No connection found within 2 hop(s)")
        assert "one may still exist" in limited

    async def test_system_namespaces_are_hidden_until_named(self, storage, call):
        await _note(storage, "live", [("technology", "Redis"), ("person", "Alice")])
        await _note(
            storage,
            "archived",
            [("technology", "Redis"), ("person", "Carol")],
            source="old.md",
            namespace="archive:2025",
        )

        default = await call(entity="redis")
        named = await call(entity="redis", namespace="archive:2025")

        assert "Alice" in default and "Carol" not in default
        assert "Carol" in named and "Alice" not in named
        # A path does not cross into the archive either, and says so definitely.
        assert (await call(entity="Alice", connect_to="Carol")).startswith(
            "No entity 'Carol' found."
        )

    async def test_the_session_namespace_stands_in_for_an_omitted_one(self, storage, call):
        await _note(storage, "w", [("technology", "Redis"), ("person", "Alice")], namespace="work")
        await _note(
            storage,
            "p",
            [("technology", "Redis"), ("person", "Bob")],
            source="p.md",
            namespace="personal",
        )
        call.where.app.current_namespace = "work"

        session = await call(entity="redis")
        explicit = await call(entity="redis", namespace="personal")

        assert "Alice" in session and "Bob" not in session
        assert "Bob" in explicit and "Alice" not in explicit

    async def test_scope_follows_the_project_the_caller_is_in(self, storage, call):
        await _note(storage, "user", [("technology", "Redis"), ("person", "Alice")])
        await _note(
            storage,
            "ours",
            [("technology", "Redis"), ("person", "Bob")],
            source="ours.md",
            scope="project_shared",
            project_root=_PROJECT_A,
        )

        outside = await call(entity="redis")
        call.where.project_root = _PROJECT_A
        inside = await call(entity="redis")
        narrowed = await call(entity="redis", scope="user")

        assert "Alice" in outside and "Bob" not in outside
        assert "Alice" in inside and "Bob" in inside
        assert "Alice" in narrowed and "Bob" not in narrowed

    async def test_a_held_source_is_neither_a_link_nor_evidence(self, storage, call):
        await _note(storage, "shown", [("technology", "Redis"), ("person", "Alice")])
        held = await _note(
            storage,
            "held text",
            [("technology", "Redis"), ("person", "Alice"), ("person", "Bob")],
            source="held.md",
        )
        assert await storage.hold_source(held.metadata.source_file, "scan_missing")

        out = await call(entity="redis", evidence=5)

        assert "**person**: Alice — 1 chunk(s), 1 file(s)" in out
        assert "Bob" not in out
        assert "held.md" not in out and "held text" not in out

    async def test_the_expansion_budget_is_a_limit_not_an_answer(self, storage, call, monkeypatch):
        from memtomem.tools import entity_graph

        await _note(storage, "1", [("person", "Alice"), ("technology", "Redis")])
        await _note(storage, "2", [("person", "Bob"), ("concept", "island")])
        # Enough budget, the graph is exhausted and the answer is definite.
        assert (await call(entity="Alice", connect_to="Bob")).startswith("No connection exists")

        monkeypatch.setattr(entity_graph, "_MAX_EXPANSIONS", 1)

        out = await call(entity="Alice", connect_to="Bob")
        assert out.startswith("No connection found within 3 hop(s)")
        assert "one may still exist" in out

    async def test_reachable_through_mem_do(self, storage, call):
        """``core`` mode exposes no ``mem_entity_graph``; this is its route there."""
        from memtomem.server.tools.meta import mem_do

        await _note(storage, "1", [("person", "Alice"), ("technology", "Redis")])
        await _note(storage, "2", [("technology", "Redis"), ("person", "Bob")])

        neighbours = await mem_do(
            action="entity_graph", params={"entity": "Redis"}, ctx=SimpleNamespace()
        )
        path = await mem_do(
            action="entity_graph",
            params={"entity": "Alice", "connect_to": "Bob", "max_hops": 2},
            ctx=SimpleNamespace(),
        )
        refused = await mem_do(
            action="entity_graph", params={"entity": "Redis", "max_hops": 9}, ctx=SimpleNamespace()
        )

        assert neighbours == await call(entity="Redis")
        assert "person: Alice → person: Bob: connected in 2 hop(s)" in path
        assert refused == "Error: max_hops must be between 1 and 4, got 9."

    async def test_incomplete_coverage_is_disclosed(self, storage, call):
        await _note(storage, "x", [("technology", "Redis"), ("person", "Alice")])
        await storage.entity_backfill_set_state("stale")

        out = await call(entity="redis")

        assert "entity_backfill_v1=stale" in out

    async def test_unknown_entity_suggests_near_matches(self, storage, call):
        await _note(storage, "x", [("technology", "GitHub")])

        out = await call(entity="git")

        assert out.startswith("No entity 'git' found.")
        assert "technology: GitHub" in out

    async def test_retired_notes_leave_the_default_graph(self, storage, call):
        await _note(
            storage, "x", [("technology", "Redis"), ("person", "Alice")], valid_to_unix=86_400
        )

        # Gone, and not offered back as a "similar" entity either: a suggestion
        # the same call would then fail to find is a leak, not a hint.
        assert await call(entity="redis") == "No entity 'redis' found."
        assert "Alice" in await call(entity="redis", as_of="1970-01-01")

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"entity": " "},
            {"entity": "x", "limit": 0},
            {"entity": "x", "max_hops": 5},
            {"entity": "x", "evidence": 6},
            {"entity": "x", "entity_type": "persn"},
            {"entity": "x", "as_of": "yesterday"},
            {"entity": "x", "namespace": "work,proj:*"},
            {"entity": "x", "scope": "nonsense"},
        ],
    )
    async def test_bad_arguments_are_refused_before_the_app_opens(self, monkeypatch, kwargs):
        from memtomem.server.tools import entity as entity_mod

        opened = AsyncMock()
        monkeypatch.setattr(entity_mod, "_get_app_initialized", opened)

        out = await entity_mod.mem_entity_graph(ctx=SimpleNamespace(), **kwargs)

        assert out.startswith("Error: ")
        opened.assert_not_awaited()


class TestFollowsTheIndex:
    """The property the design rests on: there is no graph to fall out of date."""

    async def test_an_edited_note_changes_the_graph_without_a_rebuild(self, bm25_only_components):
        comp, mem_dir = bm25_only_components
        note = mem_dir / "note.md"

        async def neighbours() -> set[str]:
            rows = await comp.storage.get_entity_neighbors("technology", "python")
            return {r["entity_value"] for r in rows}

        note.write_text("We decided to use Python with SQLite for the parser.\n", encoding="utf-8")
        await comp.index_engine.index_file(note)
        assert "SQLite" in await neighbours()

        note.write_text("We decided to use Python with Redis for the parser.\n", encoding="utf-8")
        await comp.index_engine.index_file(note)

        after = await neighbours()
        assert "Redis" in after
        assert "SQLite" not in after
