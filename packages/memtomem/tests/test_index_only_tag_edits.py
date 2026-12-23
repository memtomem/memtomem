"""What an ordinary re-index does to tags that were changed only in the index.

``mm tags rename|merge|delete``, ``mem_auto_tag`` and the Web UI tag editor
write the ``tags`` column and leave the file alone. The file is what a
re-index reads, so these drive the real engine against real BM25-only storage
and read the stored ``tags`` column back per entry, before and after.

Every experiment starts from the same control: a second ordinary pass over the
unchanged file reuses the receipt and does not chunk at all. Where an
experiment then leaves the file alone, a pass that chunks is caused by the tag
change. The others edit the file as well, and show what the pass that edit
causes does to the tags.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock
from uuid import UUID

import pytest

from memtomem.cli.memory_doctor_cmd import _gather_reports
from memtomem.services import tag_management as tag_svc

_DEPLOY = "deploy-needle " + "The deploy pipeline uses blue-green with a five minute bake. " * 12
_ONCALL = "oncall-needle " + "The on-call rotation hands over every Monday at nine UTC. " * 12
_MORE = " One more sentence."


def _entry(title: str, body: str, tags: list[str] | None) -> str:
    """One entry in the shape ``tools/memory_writer`` emits."""
    tag_line = f"\n> tags: {json.dumps(tags)}" if tags else ""
    return f"\n## {title}\n\n> created: 2026-12-01T00:00:00+00:00{tag_line}\n\n{body.strip()}\n"


def _rows(comp, needle: str) -> list[tuple[str, str, list[str], list[str]]]:
    return [
        (chunk_id, content, json.loads(tags), json.loads(headings))
        for chunk_id, content, tags, headings in comp.storage._get_db().execute(
            "SELECT id, content, tags, heading_hierarchy FROM chunks"
        )
        if needle in content
    ]


def _stored(comp, needle: str) -> tuple[str, list[str]]:
    """``(chunk id, tags as stored, in stored order)`` of the one chunk holding ``needle``."""
    rows = _rows(comp, needle)
    assert len(rows) == 1, f"{needle!r} is held by {len(rows)} chunks; the test proves nothing"
    return rows[0][0], rows[0][2]


def _row_exists(comp, chunk_id: str) -> bool:
    row = comp.storage._get_db().execute("SELECT 1 FROM chunks WHERE id = ?", (chunk_id,))
    return row.fetchone() is not None


def _stale_items(comp, mem_dir: Path) -> list[tuple[str, str]]:
    """``(check, file)`` for each file either staleness check lists for ``mem_dir``."""
    reports = [
        r for r in _gather_reports(config=comp.config, inspect_dirs=[mem_dir]) if r.path[0] != "("
    ]
    assert len(reports) == 1
    return [
        (f.check, item)
        for f in reports[0].findings
        if f.check in ("stale_index", "stale_index_blocked")
        for item in f.items
    ]


async def _index_then_pass_the_control(comp, mem_dir: Path, monkeypatch) -> Mock:
    """Index ``mem_dir``, then show an unchanged pass reuses the receipt.

    Returns the spy wrapped around the engine's ``chunk_content``, not yet called.
    """
    first = await comp.index_engine.index_path(mem_dir)
    assert not first.errors
    assert first.total_files == 1 and first.indexed_chunks > 0, first
    chunker = Mock(wraps=comp.index_engine.chunk_content)
    monkeypatch.setattr(comp.index_engine, "chunk_content", chunker)
    second = await comp.index_engine.index_path(mem_dir)
    assert not second.errors
    # The same file was seen again and all of its chunks were skipped, none written.
    assert (second.total_files, second.indexed_chunks, second.skipped_chunks) == (
        1,
        0,
        first.indexed_chunks,
    ), second
    chunker.assert_not_called()
    return chunker


@pytest.fixture
async def indexed(bm25_only_components, monkeypatch):
    """Two tagged entries, indexed, with the receipt-reuse control already passed.

    Yields ``(comp, mem_dir, note, chunker)``; ``chunker`` wraps the engine's
    ``chunk_content`` and has not been called.
    """
    comp, mem_dir = bm25_only_components
    note = mem_dir / "note.md"
    note.write_text(
        _entry("Deploy", _DEPLOY, ["alpha"]) + _entry("Oncall", _ONCALL, ["beta"]),
        encoding="utf-8",
    )
    chunker = await _index_then_pass_the_control(comp, mem_dir, monkeypatch)
    assert _stored(comp, "deploy-needle")[0] != _stored(comp, "oncall-needle")[0]
    assert _stored(comp, "deploy-needle")[1] == ["alpha"]
    assert _stored(comp, "oncall-needle")[1] == ["beta"]
    assert _stale_items(comp, mem_dir) == []
    return comp, mem_dir, note, chunker


async def _rename_alpha_to_gamma(comp) -> str:
    """Rename in the index and return the entry's chunk id, having seen the new tag stored."""
    deploy_id = _stored(comp, "deploy-needle")[0]
    result = await tag_svc.rename_tag(comp.storage, "alpha", "gamma")
    assert result.affected_chunks == 1
    assert _stored(comp, "deploy-needle") == (deploy_id, ["gamma"])
    return deploy_id


@pytest.mark.asyncio
async def test_a_tag_renamed_in_the_index_is_replaced_by_the_next_pass(indexed):
    comp, mem_dir, note, chunker = indexed
    before = note.read_bytes()

    deploy_id = await _rename_alpha_to_gamma(comp)
    assert note.read_bytes() == before
    # The doctor lists the file as stale although nothing on disk moved.
    assert _stale_items(comp, mem_dir) == [("stale_index", "note.md")]

    assert not (await comp.index_engine.index_path(mem_dir)).errors
    chunker.assert_called_once()
    assert _stored(comp, "deploy-needle") == (deploy_id, ["alpha"])
    assert _stored(comp, "oncall-needle")[1] == ["beta"]
    assert _stale_items(comp, mem_dir) == []


@pytest.mark.asyncio
async def test_a_rename_undone_in_the_index_is_not_listed(indexed):
    """The doctor compares what is stored now, so a change that was undone leaves no finding."""
    comp, mem_dir, _note, _chunker = indexed
    deploy_id = await _rename_alpha_to_gamma(comp)
    assert _stale_items(comp, mem_dir) == [("stale_index", "note.md")]

    result = await tag_svc.rename_tag(comp.storage, "gamma", "alpha")
    assert result.affected_chunks == 1
    assert _stored(comp, "deploy-needle") == (deploy_id, ["alpha"])
    assert _stale_items(comp, mem_dir) == []


@pytest.mark.asyncio
async def test_tags_set_on_an_untagged_section_are_cleared_by_the_next_pass(
    bm25_only_components, monkeypatch
):
    """The auto-tag path: ``set_chunk_tags`` on a section whose file holds no tags line."""
    comp, mem_dir = bm25_only_components
    (mem_dir / "hand.md").write_text(f"## Handwritten\n\n{_DEPLOY}\n", encoding="utf-8")
    chunker = await _index_then_pass_the_control(comp, mem_dir, monkeypatch)
    chunk_id, tags = _stored(comp, "deploy-needle")
    assert tags == []

    assert await comp.storage.set_chunk_tags(UUID(chunk_id), ["auto"])
    assert _stored(comp, "deploy-needle") == (chunk_id, ["auto"])

    assert not (await comp.index_engine.index_path(mem_dir)).errors
    chunker.assert_called_once()
    assert _stored(comp, "deploy-needle") == (chunk_id, [])


@pytest.mark.asyncio
async def test_a_heading_edit_carries_the_file_tags_onto_the_reused_chunk(indexed):
    """Same body under a renamed heading: the chunk id is reused and upserted."""
    comp, mem_dir, note, chunker = indexed
    deploy_id = await _rename_alpha_to_gamma(comp)

    note.write_text(
        _entry("Deploy v2", _DEPLOY, ["alpha"]) + _entry("Oncall", _ONCALL, ["beta"]),
        encoding="utf-8",
    )
    assert not (await comp.index_engine.index_path(mem_dir)).errors
    chunker.assert_called_once()
    assert _stored(comp, "deploy-needle") == (deploy_id, ["alpha"])
    assert _rows(comp, "deploy-needle")[0][3] == ["## Deploy v2"]


@pytest.mark.asyncio
async def test_a_body_edit_replaces_the_chunk_and_its_index_tags(indexed):
    """An edited body is a new chunk: the row that held the index tags is deleted."""
    comp, mem_dir, note, chunker = indexed
    deploy_id = await _rename_alpha_to_gamma(comp)
    assert _MORE not in _rows(comp, "deploy-needle")[0][1]

    note.write_text(
        _entry("Deploy", _DEPLOY + _MORE, ["alpha"]) + _entry("Oncall", _ONCALL, ["beta"]),
        encoding="utf-8",
    )
    assert not (await comp.index_engine.index_path(mem_dir)).errors
    chunker.assert_called_once()
    new_id, tags = _stored(comp, "deploy-needle")
    assert new_id != deploy_id
    assert not _row_exists(comp, deploy_id)
    assert _MORE in _rows(comp, "deploy-needle")[0][1]
    assert tags == ["alpha"]


@pytest.mark.asyncio
async def test_a_reordered_tag_list_is_left_as_stored(bm25_only_components, monkeypatch):
    """The counterexample: tags compare as a set, so an order change alone is no difference.

    The pass below writes another section of the file and leaves this entry's row as stored.
    """
    comp, mem_dir = bm25_only_components
    note = mem_dir / "note.md"
    note.write_text(
        _entry("Deploy", _DEPLOY, ["alpha", "beta"]) + _entry("Oncall", _ONCALL, ["beta"]),
        encoding="utf-8",
    )
    chunker = await _index_then_pass_the_control(comp, mem_dir, monkeypatch)
    deploy_id, tags = _stored(comp, "deploy-needle")
    assert tags == ["alpha", "beta"]

    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET tags = ? WHERE id = ?", ('["beta", "alpha"]', deploy_id))
    db.commit()
    assert _stored(comp, "deploy-needle") == (deploy_id, ["beta", "alpha"])
    assert _stale_items(comp, mem_dir) == []

    # Another section of the same file changes, so the pass does chunk the file
    # and writes that section; the reordered entry is in the same pass.
    assert _MORE not in _rows(comp, "oncall-needle")[0][1]
    note.write_text(
        _entry("Deploy", _DEPLOY, ["alpha", "beta"]) + _entry("Oncall", _ONCALL + _MORE, ["beta"]),
        encoding="utf-8",
    )
    assert not (await comp.index_engine.index_path(mem_dir)).errors
    chunker.assert_called_once()
    assert _MORE in _rows(comp, "oncall-needle")[0][1]
    assert _stored(comp, "deploy-needle") == (deploy_id, ["beta", "alpha"])
