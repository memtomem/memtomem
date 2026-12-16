"""The derived entity graph (ADR-0048): neighbours, paths and their boundary.

Storage reads run against a real SQLite store; the tool tests check what the
caller is told, in particular that a limited search or an incomplete entity
index is never reported as a definite "no".
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers import make_chunk

from memtomem.models import NamespaceFilter
from memtomem.tools.entity_graph import GraphBoundary, find_path, node_key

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


class TestTool:
    @pytest.fixture
    def call(self, storage, monkeypatch):
        from memtomem.server.tools import entity as entity_mod

        app = MagicMock()
        app.current_namespace = None
        app.config.search.system_namespace_prefixes = ["archive:"]
        app.storage = storage
        monkeypatch.setattr(entity_mod, "_get_app_initialized", AsyncMock(return_value=app))
        monkeypatch.setattr(entity_mod, "_resolve_project_context_root", lambda _app: None)

        async def _call(**kwargs):
            return await entity_mod.mem_entity_graph(ctx=SimpleNamespace(), **kwargs)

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

        assert (await call(entity="redis")).startswith("No entity 'redis' found.")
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
