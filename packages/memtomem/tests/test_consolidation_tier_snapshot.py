"""``mem_consolidate_apply`` chooses the summary's tier from committed state (#3229).

The apply decides the summary's tier (scope and project root) from its originals
before it writes the summary. That read used a read-pool connection, and a pool
connection that still has a statement open serves the snapshot from before
later commits (#3202): after ``memory-migrate`` re-scoped the originals, the
apply judged them by their old tier. It now reads the writer.

A re-scope can still commit while the summary is being written; the summary
then stays in the tier chosen before the write. The link step re-reads the
originals under the transaction that writes the edges and the decay, and when
any one of them is not in the tier judged before the write, or was not found
then, no original of the group is linked or decayed.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from helpers import StubCtx
from memtomem.models import Chunk, ChunkMetadata
from memtomem.server.context import AppContext
from test_storage_read_routing import pool_reader_mid_statement

pytestmark = pytest.mark.asyncio


def _original(
    text: str, source: Path, scope: str = "user", project_root: Path | None = None
) -> Chunk:
    return Chunk(
        content=text,
        metadata=ChunkMetadata(
            source_file=source,
            scope=scope,
            project_root=project_root,
            start_line=1,
            end_line=2,
        ),
        embedding=[0.1] * 1024,
    )


async def _stage(comp, stored: list[Chunk], *, extra_ids: tuple = ()) -> list[str]:
    """Store *stored* and a one-group preview listing them (and *extra_ids*)."""
    await comp.storage.upsert_chunks(stored)
    ids = [str(c.id) for c in stored] + [str(i) for i in extra_ids]
    group = {
        "group_id": 0,
        "source": str(stored[0].metadata.source_file),
        "chunk_count": len(ids),
        "total_tokens": 4,
        "namespace": None,
        "previews": [],
        "chunk_ids": ids,
    }
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds")
    await comp.storage.scratch_set("consolidation_groups", json.dumps([group]), expires_at=expires)
    return ids


def _tier_dir(root: Path, scope: str) -> Path:
    path = root / ".memtomem" / ("memories" if scope == "project_shared" else "memories.local")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _summaries(*dirs: Path) -> list[Path]:
    return [p for d in dirs for p in (d / "consolidated").rglob("*.md")]


async def _apply(comp, **kwargs) -> str:
    from memtomem.server.tools import consolidation

    return await consolidation.mem_consolidate_apply(
        group_id=0,
        summary="one summary of both notes",
        ctx=StubCtx(AppContext.from_components(comp)),
        **kwargs,
    )


def _during_the_write(monkeypatch, then) -> list:
    """Run ``then()`` right after the summary is written, before the link step."""
    from memtomem.server.tools import memory_crud

    real = memory_crud._mem_add_core
    seen: list = []

    async def wrapped(*args, **kwargs):
        result, stats = await real(*args, **kwargs)
        assert stats is not None and stats.new_chunk_ids, result
        seen.append(stats.new_chunk_ids[0])
        await then()
        return result, stats

    monkeypatch.setattr(memory_crud, "_mem_add_core", wrapped)
    return seen


class TestTierReadBeforeTheWrite:
    async def test_all_originals_moved_to_project_shared_ask_for_the_confirmation(
        self, bm25_only_components, tmp_path, monkeypatch
    ):
        """The issue's case: a stale ``user`` reading wrote the summary to the user tier."""
        comp, mem_dir = bm25_only_components
        notes = mem_dir / "notes.md"
        await _stage(comp, [_original("note one", notes), _original("note two", notes)])
        proj = tmp_path / "proj"
        shared = _tier_dir(proj, "project_shared")

        with pool_reader_mid_statement(comp.storage, monkeypatch):
            await comp.storage.update_chunks_scope_for_source(
                notes, shared / "notes.md", "project_shared", proj
            )
            out = await _apply(comp)

        assert out.startswith("Error: group 0 sources live in scope='project_shared'."), out
        assert _summaries(mem_dir, shared) == []

    async def test_one_original_moved_is_a_mixed_group(
        self, bm25_only_components, tmp_path, monkeypatch
    ):
        comp, mem_dir = bm25_only_components
        first, second = mem_dir / "first.md", mem_dir / "second.md"
        await _stage(comp, [_original("note one", first), _original("note two", second)])
        proj = tmp_path / "proj"
        local = _tier_dir(proj, "project_local")

        with pool_reader_mid_statement(comp.storage, monkeypatch):
            await comp.storage.update_chunks_scope_for_source(
                second, local / "second.md", "project_local", proj
            )
            out = await _apply(comp)

        assert out.startswith("Error: skipped group 0: mixed memory scopes"), out
        assert _summaries(mem_dir, local) == []


@pytest.fixture
def two_projects(bm25_only_components, tmp_path, monkeypatch):
    """Two registered projects; the duplicate probe is stubbed as in the scope pins."""
    comp, _ = bm25_only_components
    roots = (tmp_path / "proj_a", tmp_path / "proj_b")
    comp.config.indexing.project_memory_dirs = [
        _tier_dir(root, scope) for root in roots for scope in ("project_shared", "project_local")
    ]
    monkeypatch.setattr(
        "memtomem.search.dedup.nearest_stored_neighbours", AsyncMock(return_value=[])
    )
    return roots


class TestTierChangeDuringTheWrite:
    @pytest.mark.parametrize("move", ["user-to-project_shared", "project_local-root-only"])
    async def test_moved_originals_are_not_linked_or_decayed(
        self, bm25_only_components, two_projects, monkeypatch, move
    ):
        comp, mem_dir = bm25_only_components
        storage = comp.storage
        proj_a, proj_b = two_projects
        if move == "user-to-project_shared":
            source = mem_dir / "notes.md"
            scope, root = "user", None
            to_scope, to_root = "project_shared", proj_b
        else:
            source = _tier_dir(proj_a, "project_local") / "notes.md"
            scope, root = "project_local", proj_a
            to_scope, to_root = "project_local", proj_b
        originals = [_original(f"note {i}", source, scope, root) for i in range(2)]
        await _stage(comp, originals)
        await storage.update_importance_scores({str(c.id): 0.8 for c in originals})

        async def migrate() -> None:
            await storage.update_chunks_scope_for_source(
                source, _tier_dir(to_root, to_scope) / "notes.md", to_scope, to_root
            )

        written = _during_the_write(monkeypatch, migrate)
        out = await _apply(comp, keep_originals=False)

        assert out.startswith("Consolidation applied for group 0 (unlinked).\n"), out
        assert f"- Summary chunk id: {written[0]}\n" in out
        warning = out.splitlines()[-1]
        assert warning == (
            "- Warning: the tier judged before the summary was written could not be confirmed "
            "for 2 of the originals (a scope or project root differs, or the original was not "
            f"found then); the summary stays in the '{scope}' tier, and originals were not "
            "linked or decayed."
        )
        assert await storage.get_consolidation_targets([c.id for c in originals]) == {}
        scores = await storage.get_importance_scores([str(c.id) for c in originals])
        assert scores == {str(c.id): pytest.approx(0.8) for c in originals}
        [run] = await storage.maintenance_run_latest(kind="consolidate_apply")
        assert run["status"] == "ok"
        assert run["summary"]["warning"] == "tier_changed"
        assert run["summary"]["unconfirmed"] == 2
        assert run["summary"]["linked"] == 0
        assert run["summary"]["summary_id"] == str(written[0])

    async def test_a_missing_root_filled_with_the_summarys_root_is_not_confirmed(
        self, bm25_only_components, two_projects, monkeypatch
    ):
        """The tier was decided from ``None``; the summary's own root is a different state."""
        comp, _ = bm25_only_components
        proj_a, _ = two_projects
        rooted = _tier_dir(proj_a, "project_local") / "rooted.md"
        rootless = _tier_dir(proj_a, "project_local") / "rootless.md"
        originals = [
            _original("note one", rooted, "project_local", proj_a),
            _original("note two", rootless, "project_local", None),
        ]
        await _stage(comp, originals)

        async def fill_root() -> None:
            await comp.storage.update_chunks_scope_for_source(
                rootless, rootless, "project_local", proj_a
            )

        _during_the_write(monkeypatch, fill_root)
        out = await _apply(comp)

        assert "(unlinked)" in out, out
        assert out.splitlines()[-1] == (
            "- Warning: the tier judged before the summary was written could not be confirmed "
            "for 1 of the originals (a scope or project root differs, or the original was not "
            "found then); the summary stays in the 'project_local' tier, and originals were not "
            "linked or decayed."
        )
        assert await comp.storage.get_consolidation_targets([c.id for c in originals]) == {}

    async def test_an_original_not_found_before_the_write_is_not_linked(
        self, bm25_only_components, monkeypatch
    ):
        """An id the tier was not judged for, stored by the time of the link."""
        comp, mem_dir = bm25_only_components
        notes = mem_dir / "notes.md"
        stored = _original("note one", notes)
        late = _original("note two", notes)
        await _stage(comp, [stored], extra_ids=(late.id,))

        async def store_late() -> None:
            await comp.storage.upsert_chunks([late])

        _during_the_write(monkeypatch, store_late)
        out = await _apply(comp)

        assert "(unlinked)" in out, out
        assert "could not be confirmed for 1 of the originals" in out.splitlines()[-1]
        assert await comp.storage.get_consolidation_targets([stored.id, late.id]) == {}


class TestUnchangedTiersStillLink:
    @pytest.mark.parametrize("scope", ["project_local", "project_shared"])
    async def test_a_project_group_with_a_missing_root_links(
        self, bm25_only_components, two_projects, scope
    ):
        """Pre-flight accepts roots ``{root, None}``; the link step must not read it as a move."""
        comp, _ = bm25_only_components
        proj_a, _ = two_projects
        source = _tier_dir(proj_a, scope) / "notes.md"
        originals = [
            _original("note one", source, scope, proj_a),
            _original("note two", source, scope, None),
        ]
        await _stage(comp, originals)
        stored = await comp.storage.get_chunks_batch([c.id for c in originals])
        assert {c.metadata.project_root for c in stored.values()} == {proj_a, None}

        out = await _apply(comp, confirm_project_shared=scope == "project_shared")

        assert "Originals linked: 2/2" in out, out

    async def test_a_user_group_whose_project_root_changes_links(
        self, bm25_only_components, tmp_path, monkeypatch
    ):
        """A user-tier summary is not placed by project root, so a root change is no move."""
        comp, mem_dir = bm25_only_components
        notes = mem_dir / "notes.md"
        originals = [_original("note one", notes), _original("note two", notes)]
        await _stage(comp, originals)
        elsewhere = tmp_path / "elsewhere"

        async def set_root() -> None:
            await comp.storage.update_chunks_scope_for_source(notes, notes, "user", elsewhere)
            now = await comp.storage.get_chunks_batch([c.id for c in originals])
            assert {(c.metadata.scope, c.metadata.project_root) for c in now.values()} == {
                ("user", elsewhere)
            }
            assert len(now) == 2

        _during_the_write(monkeypatch, set_root)
        out = await _apply(comp)

        assert "Originals linked: 2/2" in out, out
