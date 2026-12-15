"""Regression tests for #3980: shared tier registered inside a local tier.

Files on disk in a ``project_shared`` tier registered inside a ``project_local``
tier must be indexed as ``project_shared``, listed by Sources/stats, gated by
Gate B on by-id rewrites, and refused by by-id rewrites while their stored
rows carry a weaker scope (``project_local`` or ``user``) until re-indexed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.server.tools.memory_crud import mem_delete, mem_edit
from memtomem.storage.source_holds import SCOPE_LOST_HOLD
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured

_NOTE = "## Plans\n\nnested shared falcon note\n"


def _nested_tiers(base: Path) -> tuple[Path, Path, Path, Path]:
    proj = base / "proj"
    local = proj / ".memtomem" / "memories.local"
    child_proj = local / "child"
    shared = child_proj / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    return proj.resolve(), local.resolve(), child_proj.resolve(), shared.resolve()


def _web_client(comp):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.state.project_root = None
    app.state.csrf_enforce = False
    app.dependency_overrides[require_configured] = lambda: None
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    )


async def _chunk_id(comp, target: Path) -> str:
    rows = await comp.storage.list_chunks_by_source(target, limit=None)
    assert rows, f"expected chunks for {target}"
    return str(rows[0].id)


@pytest.mark.asyncio
async def test_file_in_nested_shared_tier_indexes_as_project_shared_and_enforces_gate_b(
    bm25_only_components, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    comp, _ = bm25_only_components
    _proj, local, child_proj, shared = _nested_tiers(tmp_path)
    comp.config.indexing.project_memory_dirs = [local, shared]
    monkeypatch.chdir(child_proj)

    note = shared / "note.md"
    note.write_text(_NOTE, encoding="utf-8")
    stats = await comp.index_engine.index_file(note)
    assert not stats.errors, stats.errors

    rows = await comp.storage.list_chunks_by_source(note, limit=None)
    assert rows
    assert all(r.metadata.scope == "project_shared" for r in rows)
    assert all(r.metadata.project_root == child_proj for r in rows)

    chunk_id = str(rows[0].id)
    ctx = StubCtx(AppContext.from_components(comp))

    # Gate B refuses edits and deletes without confirm_project_shared=True.
    refused_edit = await mem_edit(chunk_id=chunk_id, new_content="edited body", ctx=ctx)
    assert "confirm_project_shared=True" in refused_edit, refused_edit
    assert note.read_text(encoding="utf-8") == _NOTE

    refused_del = await mem_delete(chunk_id=chunk_id, ctx=ctx)
    assert "confirm_project_shared=True" in refused_del, refused_del
    assert note.read_text(encoding="utf-8") == _NOTE

    # With confirm_project_shared=True, edit succeeds and keeps project_shared scope.
    ok_edit = await mem_edit(
        chunk_id=chunk_id, new_content="edited body", confirm_project_shared=True, ctx=ctx
    )
    assert ok_edit.startswith("Memory updated in"), ok_edit
    assert "edited body" in note.read_text(encoding="utf-8")
    updated_rows = await comp.storage.list_chunks_by_source(note, limit=None)
    assert updated_rows and all(r.metadata.scope == "project_shared" for r in updated_rows)

    # Web DELETE also enforces Gate B.
    updated_id = str(updated_rows[0].id)
    async with _web_client(comp) as client:
        web_refused = await client.delete(f"/api/chunks/{updated_id}")
        assert web_refused.status_code == 403, web_refused.text
        assert web_refused.json()["detail"]["detail"] == "blocked_project_shared"

        web_ok = await client.delete(
            f"/api/chunks/{updated_id}", params={"confirm_project_shared": "true"}
        )
        assert web_ok.status_code == 200, web_ok.text


@pytest.mark.asyncio
async def test_sources_and_stats_list_nested_shared_tier_while_hiding_local_sibling(
    bm25_only_components, tmp_path: Path
) -> None:
    comp, _ = bm25_only_components
    _proj, local, _child_proj, shared = _nested_tiers(tmp_path)
    comp.config.indexing.project_memory_dirs = [local, shared]

    local_note = local / "draft.md"
    local_note.write_text("## Draft\n\nlocal only draft\n", encoding="utf-8")
    shared_note = shared / "shared.md"
    shared_note.write_text("## Shared\n\nteam shared note\n", encoding="utf-8")

    assert not (await comp.index_engine.index_file(local_note)).errors
    assert not (await comp.index_engine.index_file(shared_note)).errors

    async with _web_client(comp) as client:
        stats_resp = await client.get("/api/stats", params={"totals_only": "true"})
        sources_resp = await client.get("/api/sources")

    assert stats_resp.status_code == 200, stats_resp.text
    stats_data = stats_resp.json()
    assert stats_data["total_sources"] == 1
    assert stats_data["total_chunks"] == 1

    assert sources_resp.status_code == 200, sources_resp.text
    listed = sources_resp.json()["sources"]
    assert len(listed) == 1
    assert listed[0]["path"] == str(shared_note)
    assert listed[0]["target_scope"] == "project_shared"


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_scope", ["project_local", "user"])
async def test_by_id_rewrites_refuse_weaker_stored_scope_until_reindexed(
    bm25_only_components, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale_scope: str
) -> None:
    comp, _ = bm25_only_components
    proj, local, child_proj, shared = _nested_tiers(tmp_path)
    comp.config.indexing.project_memory_dirs = [local, shared]
    # Caller sits in the outer project when stored as project_local(proj).
    monkeypatch.chdir(proj if stale_scope == "project_local" else child_proj)

    note = shared / "legacy.md"
    note.write_text(_NOTE, encoding="utf-8")
    assert not (await comp.index_engine.index_file(note)).errors

    # Simulate rows already stored under the weaker pre-#3980 scope.
    stale_root = str(proj) if stale_scope == "project_local" else None
    db = comp.storage._get_db()
    db.execute(
        "UPDATE chunks SET scope=?, project_root=? WHERE source_file=?",
        (stale_scope, stale_root, str(note)),
    )
    db.commit()

    chunk_id = await _chunk_id(comp, note)
    ctx = StubCtx(AppContext.from_components(comp))

    mcp_edit = await mem_edit(chunk_id=chunk_id, new_content="hijacked", ctx=ctx)
    assert mcp_edit.startswith(f"Error: chunk {chunk_id} rewrite refused:"), mcp_edit
    assert f"stored as {stale_scope}" in mcp_edit
    assert "mm index --force" in mcp_edit
    assert note.read_text(encoding="utf-8") == _NOTE

    mcp_del = await mem_delete(chunk_id=chunk_id, ctx=ctx)
    assert mcp_del.startswith(f"Error: chunk {chunk_id} rewrite refused:"), mcp_del
    assert note.read_text(encoding="utf-8") == _NOTE

    async with _web_client(comp) as client:
        web_edit = await client.patch(f"/api/chunks/{chunk_id}", json={"new_content": "hijacked"})
        web_del = await client.delete(f"/api/chunks/{chunk_id}")

    for resp in (web_edit, web_del):
        assert resp.status_code == 409, resp.text
        message = resp.json()["detail"]["message"]
        assert f"stored as {stale_scope}" in message
        assert "nothing was written" in message
        for foreign in ("mm ", "mem_", "`", "/"):
            assert foreign not in message, (foreign, message)
    assert note.read_text(encoding="utf-8") == _NOTE

    # Re-indexing with --force reconciles the stored rows without holding the source.
    reindexed = await comp.index_engine.index_file(note, force=True)
    assert not reindexed.errors, reindexed.errors
    assert not reindexed.scope_held
    rows = await comp.storage.list_chunks_by_source(note, limit=None)
    assert rows and all(
        r.metadata.scope == "project_shared" and r.metadata.project_root == child_proj for r in rows
    )

    # Once reconciled, edits are gated by Gate B and succeed with confirmation.
    monkeypatch.chdir(child_proj)
    reconciled_id = str(rows[0].id)
    assert "confirm_project_shared=True" in await mem_edit(
        chunk_id=reconciled_id, new_content="legit edit", ctx=ctx
    )
    ok = await mem_edit(
        chunk_id=reconciled_id,
        new_content="legit edit",
        confirm_project_shared=True,
        ctx=ctx,
    )
    assert ok.startswith("Memory updated in"), ok
    assert "legit edit" in note.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_by_id_rewrite_refuses_user_row_stored_under_case_alias_of_shared_tier(
    bm25_only_components, tmp_path: Path
) -> None:
    (tmp_path / "case-probe").mkdir()
    if not (tmp_path / "CASE-PROBE").exists():
        pytest.skip("this filesystem distinguishes case")

    comp, _ = bm25_only_components
    proj = tmp_path / "proj"
    shared = proj / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [shared]

    alias_dir = proj / ".MEMTOMEM" / "MEMORIES"
    alias_note = alias_dir / "alias.md"
    alias_note.write_text(_NOTE, encoding="utf-8")
    if alias_note.resolve().parts == (shared / "alias.md").resolve().parts:
        pytest.skip("resolve() normalizes to canonical spelling on this platform")

    assert not (await comp.index_engine.index_file(alias_note)).errors
    rows = await comp.storage.list_chunks_by_source(alias_note, limit=None)
    assert rows and rows[0].metadata.scope == "user"

    chunk_id = str(rows[0].id)
    ctx = StubCtx(AppContext.from_components(comp))
    refused = await mem_edit(chunk_id=chunk_id, new_content="hijacked", ctx=ctx)
    assert refused.startswith(f"Error: chunk {chunk_id} rewrite refused:"), refused
    assert "stored as user" in refused
    assert "mm index --force" not in refused
    assert "Sources tab" in refused
    assert alias_note.read_text(encoding="utf-8") == _NOTE


@pytest.mark.asyncio
async def test_cross_project_local_to_shared_move_is_still_held_on_reindex(
    bm25_only_components, tmp_path: Path
) -> None:
    comp, _ = bm25_only_components
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    shared_b = proj_b / ".memtomem" / "memories"
    shared_b.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [shared_b]

    note_b = shared_b / "note.md"
    note_b.write_text(_NOTE, encoding="utf-8")
    assert not (await comp.index_engine.index_file(note_b)).errors

    # Stored as project_local under proj_a, now indexed under proj_b's shared tier:
    # NOT nested under proj_a/.memtomem/memories.local, so re-index must hold it.
    db = comp.storage._get_db()
    db.execute(
        "UPDATE chunks SET scope=?, project_root=? WHERE source_file=?",
        ("project_local", str(proj_a.resolve()), str(note_b.resolve())),
    )
    db.commit()

    held = await comp.index_engine.index_file(note_b, force=True)
    assert held.scope_held
    row = db.execute(
        "SELECT reason FROM held_sources WHERE source_file=?", (str(note_b.resolve()),)
    ).fetchone()
    assert row is not None and row[0] == SCOPE_LOST_HOLD
