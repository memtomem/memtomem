"""Markdown section coordinates survive splitting, indexing and exchange (#3003)."""

from pathlib import Path

import pytest

from memtomem.chunking.markdown import MarkdownChunker
from memtomem.indexing.engine import _merge_short_chunks
from memtomem.storage.sqlite_schema import create_tables
from memtomem.tools.bundle_format import BUNDLE_VERSION, BundleValidationError, validate_records
from memtomem.tools.export_import import _dict_to_chunk, _export_chunk_record


def test_long_section_shares_its_heading_line_across_splits():
    text = "# Notes\n## Decision\n" + ("some facts " * 110 + "\n\n") * 6
    chunks = MarkdownChunker().chunk_file(Path("notes.md"), text)
    assert len({c.metadata.start_line for c in chunks}) > 1
    assert {c.metadata.section_start_line for c in chunks} == {2}

    packed = _merge_short_chunks(chunks, min_tokens=128, max_tokens=512, target_tokens=384)
    assert {c.metadata.section_start_line for c in packed} == {2}


def test_packed_siblings_have_no_single_section():
    chunks = MarkdownChunker().chunk_file(Path("notes.md"), "# Root\n## A\nOne\n## B\nTwo")
    (packed,) = _merge_short_chunks(chunks, min_tokens=128)
    assert packed.metadata.section_start_line is None


def test_short_siblings_pack_between_repeated_parent_headings():
    siblings = "".join(f"## S{i}\nItem {i}\n" for i in range(8))
    text = f"# Log\nFirst\n{siblings}# Log\nLast\n"
    chunks = MarkdownChunker().chunk_file(Path("notes.md"), text)

    first, middle, last = _merge_short_chunks(chunks, min_tokens=128)

    assert (first.content, first.metadata.section_start_line) == ("First", 1)
    assert middle.metadata.heading_hierarchy == ("# Log",)
    assert middle.metadata.section_start_line is None
    assert middle.content.split("\n\n") == siblings.splitlines()
    assert (last.content, last.metadata.section_start_line) == ("Last", 19)


def test_bundle_preserves_section_and_accepts_older_records():
    (chunk,) = MarkdownChunker().chunk_file(Path("notes.md"), "# Notes\n## Decision\nAllow")
    record = _export_chunk_record(chunk)
    validate_records([record], [], BUNDLE_VERSION)
    assert _dict_to_chunk(record)[0].metadata.section_start_line == 2
    del record["section_start_line"]
    validate_records([record], [], BUNDLE_VERSION)
    assert _dict_to_chunk(record)[0].metadata.section_start_line is None
    for bad in (True, 0, -1, "2", 2**63):
        with pytest.raises(BundleValidationError, match="section_start_line"):
            validate_records([{**record, "section_start_line": bad}], [], BUNDLE_VERSION)


@pytest.mark.parametrize("between", ["", "## Empty\n", "## Other\nPending\n"])
async def test_repeated_paths_survive_short_chunk_packing(bm25_only_components, between):
    comp, directory = bm25_only_components
    path = directory / "notes.md"
    path.write_text(f"# Notes\n## Decision\nAllow\n{between}## Decision\nDeny\n", encoding="utf-8")
    stats = await comp.index_engine.index_file(path)
    assert not stats.errors
    chunks = await comp.storage.list_chunks_by_source(path)
    assert [
        (c.content, c.metadata.section_start_line)
        for c in chunks
        if c.metadata.heading_hierarchy == ("# Notes", "## Decision")
    ] == [("Allow", 2), ("Deny", 4 + between.count("\n"))]


async def test_incremental_update_backfills_then_moves_unchanged_body(bm25_only_components):
    comp, directory = bm25_only_components
    path = directory / "notes.md"
    source = "## Decision\nAllow\n"
    path.write_text(source, encoding="utf-8")
    await comp.index_engine.index_file(path)
    storage = comp.storage
    (original,) = await storage.list_chunks_by_source(path)

    # Simulate the previous schema. Even with a matching policy and file hash,
    # a receipt must not certify a row whose coordinate has gone missing.
    db = storage._get_db()
    assert db.execute("SELECT COUNT(*) FROM source_index_receipts").fetchone()[0] == 1
    db.execute("ALTER TABLE chunks DROP COLUMN section_start_line")
    create_tables(db, storage._meta, 1024, "none", "")
    db.commit()
    # Opening a store reads the column order; the restored column is the last now.
    storage._chunk_column_positions = {
        row[1]: row[0] for row in db.execute("PRAGMA table_info(chunks)")
    }
    (legacy,) = await storage.list_chunks_by_source(path)
    assert legacy.metadata.section_start_line is None

    for text, line in [(source, 1), ("## Decision\nWait\n" + source, 3)]:
        path.write_text(text, encoding="utf-8")
        stats = await comp.index_engine.index_file(path)
        assert not stats.errors
        stored = await storage.get_chunk(original.id)
        assert stored.content == "Allow"
        assert stored.metadata.section_start_line == line

    path.write_text("## Decision\nWait\n## Decision\nDeny\n", encoding="utf-8")
    await comp.index_engine.index_file(path)
    _, edited = await storage.list_chunks_by_source(path)
    assert edited.content == "Deny"
    assert edited.metadata.section_start_line == 3
