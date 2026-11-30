"""Namespace counts follow the Sources visibility rule on display surfaces (#3718).

``mem_ns_list``, ``memtomem://namespaces``, ``GET /api/namespaces``, the CLI
empty-result hint, ``mm shell`` stats and ``mm agent list`` counted every stored
row, so a namespace whose only source is held reported chunks that a search
naming it does not return. They now count under ``visible_path_sql``, the rule
the Sources tree lists by. Existence checks (rename, delete, the 404 of
``GET /api/namespaces/{ns}``) and ``mem_stats`` keep counting stored rows, and
``mem_stats`` / ``mem_activity`` say so. These run against a real
``SqliteBackend``.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import isolate_config_paths
from memtomem.models import CONSOLIDATED_SUFFIX, ORIGIN_CONSOLIDATION_POLICY, Chunk, ChunkMetadata
from memtomem.server.context import AppContext
from memtomem.web import hot_reload
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured

from test_validate_namespace import _StubCtx

_AGENT_NS = "agent-runtime:idle"


def _chunk(source: Path, namespace: str, origin: str | None = None) -> Chunk:
    return Chunk(
        content=f"chunk {uuid4().hex}",
        metadata=ChunkMetadata(source_file=source, namespace=namespace, origin=origin),
        content_hash=f"hash-{uuid4().hex}",
        embedding=[0.1] * 1024,
    )


@pytest.fixture
async def store(bm25_only_components, tmp_path_factory, monkeypatch):
    """Stored and listed chunks per namespace.

    ``visible.md`` holds two ``default`` chunks and one ``mixed`` chunk (a source
    spanning two namespaces, so counting sources instead of chunks undercounts).
    ``pending.md`` (``mixed``) has a queued check; ``held.md`` is the only source
    of ``onlyheld``. ``parent.md`` is held, and its summary path carries a policy
    row and an ordinary row: the path-level rule hides both. ``agent-runtime:idle``
    is registered with no chunks.

    Stored: default 5, mixed 2, onlyheld 1. Listed: default 2, mixed 1.
    """
    comp, mem_dir = bm25_only_components
    isolate_config_paths(monkeypatch, tmp_path_factory.mktemp("config-home"))
    m = mem_dir.resolve()
    summary = m / f"parent.md{CONSOLIDATED_SUFFIX}"
    await comp.storage.upsert_chunks(
        [
            _chunk(m / "visible.md", "default"),
            _chunk(m / "visible.md", "default"),
            _chunk(m / "visible.md", "mixed"),
            _chunk(m / "pending.md", "mixed"),
            _chunk(m / "held.md", "onlyheld"),
            _chunk(m / "parent.md", "default"),
            _chunk(summary, "default", ORIGIN_CONSOLIDATION_POLICY),
            _chunk(summary, "default"),
        ]
    )
    for name in ("held.md", "parent.md"):
        assert await comp.storage.hold_source(m / name, "test_hold")
    assert comp.storage.queue_source_check_sync(m / "pending.md")
    await comp.storage.set_namespace_meta(_AGENT_NS, description="idle agent")
    return comp


_STORED = [("default", 5), ("mixed", 2), ("onlyheld", 1)]
_LISTED = [("default", 2), ("mixed", 1)]


def _ctx(comp) -> _StubCtx:
    return _StubCtx(AppContext.from_components(comp))


def _web_app(comp):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.dependency_overrides[require_configured] = lambda: None
    app.state.config_signature = hot_reload.current_signature()
    app.state.last_reload_error = None
    return app


@asynccontextmanager
async def _client(comp):
    app = _web_app(comp)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        yield client


# ---- storage ---------------------------------------------------------------


async def test_listed_namespaces_count_chunks_of_listed_sources(store):
    assert await store.storage.list_namespaces() == _STORED
    assert await store.storage.list_listed_namespaces() == _LISTED


async def test_listed_meta_keeps_every_namespace_with_its_listed_count(store):
    stored = {m["namespace"]: m["chunk_count"] for m in await store.storage.list_namespace_meta()}
    listed = {
        m["namespace"]: m["chunk_count"]
        for m in await store.storage.list_namespace_meta(listed=True)
    }

    assert stored == {**dict(_STORED), _AGENT_NS: 0}
    assert listed == {"default": 2, "mixed": 1, "onlyheld": 0, _AGENT_NS: 0}


async def test_one_namespace_reads_stored_and_listed_together(store):
    storage = store.storage
    assert await storage.count_namespace_stored_and_listed("default") == (5, 2)
    assert await storage.count_namespace_stored_and_listed("onlyheld") == (1, 0)
    assert await storage.count_namespace_stored_and_listed(_AGENT_NS) == (0, 0)
    assert await storage.count_namespace_stored_and_listed("ghost") == (0, 0)


async def test_listed_namespaces_on_an_empty_store(bm25_only_components):
    comp, _ = bm25_only_components
    assert await comp.storage.list_listed_namespaces() == []
    assert await comp.storage.list_namespace_meta(listed=True) == []


async def test_listed_read_inside_a_writer_transaction_sees_its_own_hold(store):
    """A hold made inside the transaction and not yet committed is read back."""
    from memtomem.web.routes._writer_wait import writer_transaction

    visible = next(
        p for p in await store.storage.get_all_source_files() if Path(p).name == "visible.md"
    )
    async with writer_transaction(store.storage):
        assert await store.storage.hold_source(Path(visible), "test_hold")
        assert await store.storage.list_listed_namespaces() == []
        listed_meta = await store.storage.list_namespace_meta(listed=True)
        assert {m["namespace"]: m["chunk_count"] for m in listed_meta}["default"] == 0


# ---- MCP -------------------------------------------------------------------


async def test_mem_ns_list_lists_only_namespaces_with_listed_chunks(store):
    from memtomem.server.tools.namespace import mem_ns_list

    out = await mem_ns_list(ctx=_ctx(store))

    assert "onlyheld" not in out
    assert "  default: 2 chunks" in out
    assert "  mixed: 1 chunks" in out


async def test_mem_ns_list_on_an_all_held_store_does_not_call_it_empty(bm25_only_components):
    from memtomem.server.tools.namespace import mem_ns_list

    comp, mem_dir = bm25_only_components
    held = mem_dir.resolve() / "held.md"
    await comp.storage.upsert_chunks([_chunk(held, "onlyheld")])
    assert await comp.storage.hold_source(held, "test_hold")

    out = await mem_ns_list(ctx=_ctx(comp))

    assert "index is empty" not in out
    assert "Sources visibility rule" in out


async def test_namespaces_resource_counts_listed_chunks(store, monkeypatch):
    from memtomem.server import resources

    app = AppContext.from_components(store)

    async def _active():
        return app

    monkeypatch.setattr(resources, "_get_active_app_initialized", _active)
    data = json.loads(await resources.namespaces_resource())

    assert data == [{"namespace": ns, "chunks": n} for ns, n in _LISTED]


async def test_held_only_namespace_still_renames(store):
    """Existence stays stored: rename finds a namespace whose only source is held."""
    from memtomem.server.tools.namespace import mem_ns_rename

    out = await mem_ns_rename(old="onlyheld", new="renamed", ctx=_ctx(store))

    assert out.startswith("Renamed namespace 'onlyheld' -> 'renamed' (1 chunks moved")


async def test_held_only_namespace_still_deletes(store):
    from memtomem.server.tools.namespace import mem_ns_delete

    out = await mem_ns_delete(namespace="onlyheld", ctx=_ctx(store))

    assert out == "Deleted 1 chunks from namespace 'onlyheld'"
    assert "onlyheld" not in dict(await store.storage.list_namespaces())


async def test_held_only_legacy_name_still_takes_the_stored_name_exception(bm25_only_components):
    """``!system`` fails the name gate; only its stored chunk lets rename take it."""
    from memtomem.server.tools.namespace import mem_ns_rename

    comp, mem_dir = bm25_only_components
    held = mem_dir.resolve() / "legacy.md"
    await comp.storage.upsert_chunks([_chunk(held, "!system")])
    assert await comp.storage.hold_source(held, "test_hold")

    out = await mem_ns_rename(old="!system", new="legacy-system", ctx=_ctx(comp))

    assert out.startswith("Renamed namespace '!system' -> 'legacy-system' (1 chunks moved")


async def test_mem_stats_says_it_counts_stored_rows(store):
    from memtomem.server.tools.status_config import mem_stats

    out = await mem_stats(ctx=_ctx(store))

    assert "- Stored chunks: 8 (held and pending sources included)" in out
    assert "- Stored sources: 5" in out


async def test_mem_activity_says_what_its_columns_count(store):
    from memtomem.server.tools.temporal import mem_activity

    out = await mem_activity(ctx=_ctx(store))

    assert "Totals: 8 created" in out
    assert out.splitlines()[-1] == (
        "Created and updated count stored chunk rows, held and pending sources "
        "included; accessed counts recorded accesses, in every namespace."
    )


# ---- Web -------------------------------------------------------------------


async def test_api_namespaces_keeps_every_namespace_at_its_listed_count(store):
    async with _client(store) as client:
        resp = await client.get("/api/namespaces")
    assert resp.status_code == 200, resp.text

    counts = {n["namespace"]: n["chunk_count"] for n in resp.json()["namespaces"]}
    assert counts == {"default": 2, "mixed": 1, "onlyheld": 0, _AGENT_NS: 0}


async def test_api_namespace_detail_of_a_held_only_namespace_is_zero_not_404(store):
    async with _client(store) as client:
        found = await client.get("/api/namespaces/onlyheld")
        mixed = await client.get("/api/namespaces/mixed")
        missing = await client.get("/api/namespaces/ghost")

    assert found.status_code == 200, found.text
    assert found.json()["chunk_count"] == 0
    # ``mixed`` stores 2 chunks and lists 1.
    assert mixed.status_code == 200, mixed.text
    assert mixed.json()["chunk_count"] == 1
    assert missing.status_code == 404


async def test_api_namespace_meta_receipt_counts_listed_chunks(store):
    async with _client(store) as client:
        resp = await client.patch("/api/namespaces/onlyheld", json={"description": "kept"})
        mixed = await client.patch("/api/namespaces/mixed", json={"description": "two"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["chunk_count"] == 0
    assert resp.json()["description"] == "kept"
    assert mixed.status_code == 200, mixed.text
    assert mixed.json()["chunk_count"] == 1


async def test_api_rename_receipt_counts_listed_chunks(store):
    """The receipt's ``chunk_count`` means what the list and detail mean."""
    async with _client(store) as client:
        held = await client.post("/api/namespaces/onlyheld/rename", json={"new_name": "moved"})
        mixed = await client.post("/api/namespaces/mixed/rename", json={"new_name": "mixed2"})
        detail = await client.get("/api/namespaces/moved")

    assert held.status_code == 200, held.text
    assert (held.json()["chunk_count"], held.json()["chunks_moved"]) == (0, 1)
    assert detail.json()["chunk_count"] == held.json()["chunk_count"]
    assert mixed.status_code == 200, mixed.text
    # ``mixed`` moves 2 stored chunks and lists 1.
    assert (mixed.json()["chunk_count"], mixed.json()["chunks_moved"]) == (1, 2)


async def test_api_rename_receipt_reads_past_an_open_pool_statement(store, monkeypatch):
    """A pool reader still holding a pre-rename snapshot does not answer the receipt."""
    from test_storage_read_routing import pool_reader_mid_statement

    with pool_reader_mid_statement(store.storage, monkeypatch):
        async with _client(store) as client:
            resp = await client.post("/api/namespaces/default/rename", json={"new_name": "moved"})

    assert resp.status_code == 200, resp.text
    # ``default`` lists 2 of its 5 stored chunks; all 5 move.
    assert (resp.json()["chunk_count"], resp.json()["chunks_moved"]) == (2, 5)


def test_settings_delete_confirmation_says_held_chunks_go_too():
    """The Settings card shows the listed count; Delete removes every stored chunk.

    ``settings.ns.group_chunks`` is not relabelled: the Sources browser's chunk
    badge reuses that key after a chunk delete, so it stays a plain count.
    """
    locales = Path(__file__).parents[1] / "src" / "memtomem" / "web" / "static" / "locales"
    en = json.loads((locales / "en.json").read_text(encoding="utf-8"))
    ko = json.loads((locales / "ko.json").read_text(encoding="utf-8"))

    assert en["settings.ns.group_chunks"] == "{count} chunks"
    assert ko["settings.ns.group_chunks"] == "{count}개 청크"
    assert en["confirm.ns_delete_msg"] == (
        "Delete all chunks in namespace '{name}'? This includes chunks of held or pending "
        "sources, which the listed count leaves out. This cannot be undone."
    )
    assert ko["confirm.ns_delete_msg"] == (
        "네임스페이스 '{name}'의 모든 청크를 삭제하시겠습니까? 목록 개수에서 빠진 보류·대기 중인 "
        "소스의 청크도 함께 삭제됩니다. 이 작업은 취소할 수 없습니다."
    )


# ---- CLI -------------------------------------------------------------------


async def test_empty_result_hint_reads_the_listed_inventory(store):
    from memtomem.cli._empty_results import explain_empty_result

    msg = await explain_empty_result(
        store.storage, namespace="onlyheld", filters=[], count_flag="-k"
    )

    assert "matches none of the namespaces" in msg
    assert "default (2), mixed (1)" in msg
    assert "onlyheld" not in msg.split("\n", 1)[1]


async def test_empty_result_hint_inventory_sums_listed_chunks(store):
    from memtomem.cli._empty_results import explain_empty_result

    msg = await explain_empty_result(store.storage, namespace=None, filters=[], count_flag="-k")

    assert "3 chunks" in msg
    assert "2 namespaces" in msg


async def test_empty_result_hint_on_an_all_held_store_is_the_index_hint(bm25_only_components):
    from memtomem.cli._empty_results import INDEX_HINT, explain_empty_result

    comp, mem_dir = bm25_only_components
    held = mem_dir.resolve() / "held.md"
    await comp.storage.upsert_chunks([_chunk(held, "onlyheld")])
    assert await comp.storage.hold_source(held, "test_hold")

    msg = await explain_empty_result(comp.storage, namespace=None, filters=[], count_flag="-k")

    assert msg == INDEX_HINT


async def test_shell_stats_counts_namespaces_with_listed_chunks(store, capsys):
    from memtomem.cli.shell import _cmd_stats

    await _cmd_stats(store)

    lines = capsys.readouterr().out.splitlines()
    assert "  Stored chunks:     8" in lines
    assert "  Stored sources:    5" in lines
    assert "  Listed namespaces: 2" in lines


async def test_agent_list_keeps_a_held_only_shared_namespace_at_zero(
    bm25_only_components, monkeypatch, capsys
):
    """``shared`` with no metadata row shows from its stored chunks, counted listed."""
    from memtomem.cli import agent_cmd

    comp, mem_dir = bm25_only_components
    held = mem_dir.resolve() / "shared.md"
    await comp.storage.upsert_chunks([_chunk(held, "shared"), _chunk(held, _AGENT_NS)])
    assert await comp.storage.hold_source(held, "test_hold")
    await comp.storage.set_namespace_meta(_AGENT_NS, description="idle agent")

    @asynccontextmanager
    async def _components():
        yield comp

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _components)
    await agent_cmd._run_list(as_json=True)

    payload = json.loads(capsys.readouterr().out)
    assert payload["shared"] == {"namespace": "shared", "description": None, "chunks": 0}
    assert [(a["agent_id"], a["chunks"]) for a in payload["agents"]] == [("idle", 0)]
