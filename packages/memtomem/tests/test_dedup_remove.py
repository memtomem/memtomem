"""``mem_dedup_remove``: a duplicate removal checks both members against their files (#3419).

Each member's file and rows must still match its source index receipt, the two must be in
different files, and neither file may have another hard-linked name.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest

from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.server.tools import dedup_decay

BODY = "Alarm is enabled and pages the on-call engineer at night.\n"


def _note(device: str) -> str:
    return f"# {device}\n\n## Alarm\n\n{BODY}"


async def _index(comp, source: Path, **kwargs) -> None:
    stats = await comp.index_engine.index_file(source, **kwargs)
    assert not stats.errors, stats.errors


async def _alarm_chunk(comp, source: Path):
    rows = await comp.storage.list_chunks_by_source(source)
    (chunk,) = [c for c in rows if c.metadata.heading_hierarchy[-1:] == ("## Alarm",)]
    return chunk


@pytest.fixture
async def pair(bm25_only_components):
    """Two files holding the same ``## Alarm`` section, both indexed with a receipt."""
    comp, mem_dir = bm25_only_components
    removed_file, kept_file = mem_dir / "a.md", mem_dir / "b.md"
    removed_file.write_text(_note("Router-X"), encoding="utf-8")
    kept_file.write_text(_note("Router-X"), encoding="utf-8")
    for source in (removed_file, kept_file):
        await _index(comp, source)
    removed = await _alarm_chunk(comp, removed_file)
    kept = await _alarm_chunk(comp, kept_file)
    return comp, removed_file, kept_file, removed, kept


async def _remove(comp, remove_id, keep_id, **kwargs) -> str:
    ctx = StubCtx(AppContext.from_components(comp))
    return await dedup_decay.mem_dedup_remove(str(remove_id), str(keep_id), ctx=ctx, **kwargs)


def _rows(comp):
    return comp.storage._get_db().execute("SELECT * FROM chunks ORDER BY id").fetchall()


def _snapshot(comp, *files: Path):
    return [f.read_bytes() for f in files], _rows(comp)


async def test_both_fresh_removes_the_lines_and_keeps_the_other(pair):
    comp, removed_file, kept_file, removed, kept = pair
    kept_bytes = kept_file.read_bytes()

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Memory deleted from {removed_file}"), result
    assert BODY not in removed_file.read_text(encoding="utf-8")
    assert kept_file.read_bytes() == kept_bytes
    assert await comp.storage.get_chunk(removed.id) is None
    assert await comp.storage.get_chunk(kept.id) is not None


async def test_a_kept_file_edited_since_it_was_indexed_is_refused(pair):
    """#3419's example: the keeper's enclosing heading changed and was not reindexed."""
    comp, removed_file, kept_file, removed, kept = pair
    kept_file.write_text(_note("Router-Y"), encoding="utf-8")
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the kept member's file {kept_file} changed since"), result
    assert "no lines were removed" in result and "mm index" in result
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_the_removed_file_edited_outside_the_span_is_refused(pair):
    comp, removed_file, kept_file, removed, kept = pair
    removed_file.write_text(_note("Router-Z"), encoding="utf-8")
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the removed member's file {removed_file} changed"), result
    assert _snapshot(comp, removed_file, kept_file) == before


async def _assert_refused(comp, removed, kept, reason):
    files = removed.metadata.source_file, kept.metadata.source_file
    before = _snapshot(comp, *files)
    result = await _remove(comp, removed.id, kept.id)
    assert result.startswith("Error:") and "no lines were removed" in result, result
    assert reason in result, result
    assert _snapshot(comp, *files) == before


async def test_after_a_plain_reindex_a_different_heading_is_refused(pair):
    comp, _, kept_file, removed, kept = pair
    kept_file.write_text(_note("Router-Y"), encoding="utf-8")
    await _index(comp, kept_file)
    assert (await comp.storage.get_chunk(kept.id)) is not None
    await _assert_refused(comp, removed, kept, "heading")


@pytest.mark.parametrize(
    ("left", "right", "reason"),
    [
        ("See [[Router-X|router]].", "See [[Router-Y|router]].", "source lines"),
        ("Alarm enabled.", "Alarm disabled.", "content"),
        (
            "---\ndevice: '[[X|router]]'\n---\n## Alarm\n" + BODY,
            "---\ndevice: '[[Y|router]]'\n---\n## Alarm\n" + BODY,
            "frontmatter",
        ),
        (
            "---\ntags: [edge]\n---\n## Alarm\n" + BODY,
            "---\ntags: [core]\n---\n## Alarm\n" + BODY,
            "tags",
        ),
        (
            "---\nvalid_from: 2024-01-01\n---\n## Alarm\n" + BODY,
            "---\nvalid_from: 2025-01-01\n---\n## Alarm\n" + BODY,
            "validity",
        ),
        (
            "---\ndevice: X\n---\n## Alarm\n" + BODY,
            "---\ndevice: Y\n---\n## Alarm\n" + BODY,
            "frontmatter",
        ),
    ],
)
async def test_fresh_but_different_notes_are_refused(bm25_only_components, left, right, reason):
    comp, mem_dir = bm25_only_components
    comp.config.indexing.min_chunk_tokens = 0
    pair = []
    for name, text in [("a.md", left), ("b.md", right)]:
        source = mem_dir / name
        source.write_text(text, encoding="utf-8")
        await _index(comp, source)
        pair.append((await comp.storage.list_chunks_by_source(source))[-1])
    if reason != "content":
        assert pair[0].content_hash == pair[1].content_hash
    await _assert_refused(comp, *pair, reason)


async def test_different_namespaces_are_refused(bm25_only_components):
    comp, mem_dir = bm25_only_components
    pair = []
    for name in ("work", "home"):
        source = mem_dir / f"{name}.md"
        source.write_text(_note("Router-X"), encoding="utf-8")
        await _index(comp, source, namespace=name)
        pair.append(await _alarm_chunk(comp, source))
    await _assert_refused(comp, *pair, "namespace")


async def test_different_retrieval_context_is_refused(pair, monkeypatch):
    from dataclasses import replace

    comp, _, kept_file, removed, kept = pair
    chunk_content = comp.index_engine.chunk_content

    def described(*args, **kwargs):
        chunks = chunk_content(*args, **kwargs)
        for chunk in chunks:
            chunk.metadata = replace(chunk.metadata, retrieval_context="Another device")
        return chunks

    monkeypatch.setattr(comp.index_engine, "chunk_content", described)
    kept_file.write_text("\n" + _note("Router-X"), encoding="utf-8")
    await _index(comp, kept_file)
    kept = await _alarm_chunk(comp, kept_file)
    assert kept.metadata.retrieval_context != removed.metadata.retrieval_context
    await _assert_refused(comp, removed, kept, "retrieval context")


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (f"# Router-X\n\n{BODY}\n## Next\n\nSee the alarm.", "another chunk"),
        (
            "Intro uses [route].\n\n[route]: https://example.com/a\n\n## Next\n\nSee [route].",
            "reference",
        ),
    ],
)
async def test_a_duplicate_that_other_sections_depend_on_is_refused(
    bm25_only_components, text, reason
):
    comp, mem_dir = bm25_only_components
    comp.config.indexing.min_chunk_tokens = 0
    pair = []
    for name in ("a.md", "b.md"):
        source = mem_dir / name
        source.write_text(text, encoding="utf-8")
        await _index(comp, source)
        first, second = await comp.storage.list_chunks_by_source(source)
        assert second.metadata.heading_hierarchy[-1] == "## Next"
        pair.append(first)
    await _assert_refused(comp, *pair, reason)


async def test_code_is_not_a_removable_duplicate(bm25_only_components):
    comp, mem_dir = bm25_only_components
    pair = []
    for name in ("a.py", "b.py"):
        source = mem_dir / name
        source.write_text("def runner(path):\n    return path.read_text()\n", encoding="utf-8")
        await _index(comp, source)
        (chunk,) = await comp.storage.list_chunks_by_source(source)
        pair.append(chunk)
    await _assert_refused(comp, *pair, "Markdown")


async def test_independent_section_can_be_removed_before_a_sibling(bm25_only_components):
    comp, mem_dir = bm25_only_components
    comp.config.indexing.min_chunk_tokens = 0
    removed_file, kept_file = mem_dir / "a.md", mem_dir / "b.md"
    for source in (removed_file, kept_file):
        source.write_text(_note("Router-X") + "\n## Next\n\nUnrelated.\n", encoding="utf-8")
        await _index(comp, source)
    removed, sibling = await comp.storage.list_chunks_by_source(removed_file)
    kept = await _alarm_chunk(comp, kept_file)
    result = await _remove(comp, removed.id, kept.id)
    assert result.startswith("Memory deleted from"), result
    (remaining,) = await comp.storage.list_chunks_by_source(removed_file)
    assert remaining.id == sibling.id
    assert remaining.metadata.heading_hierarchy == sibling.metadata.heading_hierarchy
    assert remaining.metadata.start_line < sibling.metadata.start_line


async def test_missing_receipt_still_requires_reindex(pair):
    comp, removed_file, kept_file, removed, kept = pair
    db = comp.storage._get_db()
    db.execute("DELETE FROM source_index_receipts WHERE source_file=?", (str(kept_file),))
    db.commit()
    before = _snapshot(comp, removed_file, kept_file)

    refused = await _remove(comp, removed.id, kept.id)
    assert refused.startswith(f"Error: the kept member's file {kept_file} has no index receipt")
    assert "mm index" in refused
    assert _snapshot(comp, removed_file, kept_file) == before

    await _index(comp, kept_file)
    assert (await _remove(comp, removed.id, kept.id)).startswith("Memory deleted from")


@pytest.mark.parametrize(
    "mode", ["force", "namespace", "reassign_namespaces", "auto_summarize", "enrich_chunk_context"]
)
async def test_non_reusable_pass_can_certify_a_pair(bm25_only_components, mode):
    comp, mem_dir = bm25_only_components
    removed_file, kept_file = mem_dir / "a.md", mem_dir / "b.md"
    options = {}
    if mode in ("auto_summarize", "enrich_chunk_context"):
        setattr(comp.index_engine._config, mode, True)
    else:
        options[mode] = "work" if mode == "namespace" else True
    for source in (removed_file, kept_file):
        source.write_text(_note("Router-X"), encoding="utf-8")
        await _index(comp, source, **options)
    removed = await _alarm_chunk(comp, removed_file)
    kept = await _alarm_chunk(comp, kept_file)
    result = await _remove(comp, removed.id, kept.id)
    assert result.startswith("Memory deleted from"), result
    assert BODY not in removed_file.read_text(encoding="utf-8")
    assert kept_file.read_text(encoding="utf-8") == _note("Router-X")


async def test_remove_immediately_after_mem_add(bm25_only_components):
    from memtomem.server.tools.memory_crud import mem_add

    comp, mem_dir = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    a, b = mem_dir / "a.md", mem_dir / "b.md"
    for source in (a, b):
        added = await mem_add(BODY, title="Alarm", file=source.name, ctx=ctx)
        assert not added.startswith("Error"), added
    (removed,) = await comp.storage.list_chunks_by_source(a)
    (kept,) = await comp.storage.list_chunks_by_source(b)
    original_a, original_b = a.read_bytes(), b.read_bytes()
    b.write_text("changed", encoding="utf-8")
    assert "changed since" in await _remove(comp, removed.id, kept.id)
    assert a.read_bytes() == original_a
    b.write_bytes(original_b)
    result = await _remove(comp, removed.id, kept.id)
    assert result.startswith("Memory deleted from"), result
    assert BODY.strip() not in a.read_text(encoding="utf-8")
    assert b.read_bytes() == original_b


async def test_an_older_receipt_still_counts_under_auto_summarize(pair):
    comp, _removed_file, _kept_file, removed, kept = pair
    comp.config.indexing.auto_summarize = True

    assert (await _remove(comp, removed.id, kept.id)).startswith("Memory deleted from")


async def test_kept_rows_that_differ_from_the_receipt_are_refused(pair):
    comp, removed_file, kept_file, removed, kept = pair
    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET tags=? WHERE id=?", ('["tampered"]', str(kept.id)))
    db.commit()
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the kept member's file {kept_file} has stored rows"), result
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_a_deleted_kept_file_is_refused(pair):
    comp, removed_file, kept_file, removed, kept = pair
    kept_file.unlink()
    removed_before = removed_file.read_bytes()

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the kept member's file {kept_file} cannot be opened")
    assert removed_file.read_bytes() == removed_before


async def test_a_pair_in_one_file_is_refused_before_any_lock(bm25_only_components, monkeypatch):
    from memtomem.server.tools import memory_crud

    comp, mem_dir = bm25_only_components

    def no_lock(*_args):
        raise AssertionError("the same-file refusal must come before the removal's lock")

    monkeypatch.setattr(memory_crud, "_locked_chunk", no_lock)
    source = mem_dir / "both.md"
    source.write_text(f"## One\n\n{BODY}\n## Two\n\n{BODY}", encoding="utf-8")
    await _index(comp, source)
    first, second = await comp.storage.list_chunks_by_source(source)
    before = _snapshot(comp, source)
    entries = sorted(p.name for p in mem_dir.iterdir())  # the index pass made its sidecar

    result = await _remove(comp, first.id, second.id)

    assert result.startswith(f"Error: both members are in one file ({source})"), result
    assert _snapshot(comp, source) == before
    assert sorted(p.name for p in mem_dir.iterdir()) == entries


@pytest.mark.parametrize("linked", ["removed", "kept"])
async def test_a_hard_linked_member_is_refused(pair, linked):
    comp, removed_file, kept_file, removed, kept = pair
    target = removed_file if linked == "removed" else kept_file
    try:
        os.link(target, target.with_name("alias.md"))
    except OSError as exc:  # a filesystem without hard links
        pytest.skip(f"no hard links here: {exc}")
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the {linked} member's file {target} has another hard-linked")
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_a_held_keeper_is_refused(pair):
    comp, removed_file, kept_file, removed, kept = pair
    assert await comp.storage.hold_source(kept_file, "test")
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the kept member's file {kept_file} is held"), result
    assert "Clear the hold first" in result
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_an_out_of_boundary_keeper_reads_as_not_found(pair, monkeypatch):
    comp, removed_file, kept_file, removed, kept = pair
    monkeypatch.setattr(dedup_decay, "in_boundary", lambda chunk, _b: chunk.id != kept.id)
    before = _snapshot(comp, removed_file, kept_file)

    assert await _remove(comp, removed.id, kept.id) == f"Error: chunk {kept.id} not found."
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_ids(pair):
    comp, _removed_file, _kept_file, removed, kept = pair
    assert "same chunk" in await _remove(comp, removed.id, removed.id)
    assert (await _remove(comp, "nope", kept.id)).startswith("Error: invalid chunk ID format")
    missing = uuid4()
    assert await _remove(comp, removed.id, missing) == f"Error: chunk {missing} not found."


@pytest.mark.parametrize(
    "change", ["file", "reindexed", "rows", "held", "missing", "replaced", "hardlink", "receipt"]
)
async def test_a_keeper_changed_after_the_check_rolls_back_the_removal(pair, monkeypatch, change):
    """Even a new, valid receipt must not approve a different keeper (#3425)."""
    from memtomem.indexing.source_receipt import receipt_as_stored

    comp, removed_file, kept_file, removed, kept = pair
    db = comp.storage._get_db()
    original = removed_file.read_bytes()
    receipt = receipt_as_stored(db, str(removed.metadata.source_file))
    check = dedup_decay._check_pair

    async def check_then_change(*args):
        checked = await check(*args)
        if change == "rows":
            db.execute("UPDATE chunks SET tags=? WHERE id=?", ('["changed"]', str(kept.id)))
            db.commit()
        elif change == "hardlink":
            try:
                os.link(kept_file, kept_file.with_suffix(".link"))
            except OSError as exc:
                pytest.skip(f"no hard links here: {exc}")
        elif change == "receipt":
            db.execute(
                "DELETE FROM source_index_receipts WHERE source_file=?",
                (str(kept.metadata.source_file),),
            )
            db.commit()
        elif change == "held":
            assert await comp.storage.hold_source(kept_file, "test")
        elif change == "missing":
            kept_file.unlink()
        elif change == "replaced":
            kept_file.rename(kept_file.with_suffix(".old"))
            kept_file.write_bytes(original)
        else:
            kept_file.write_text(_note("Router-Y"), encoding="utf-8")
            if change == "reindexed":
                await _index(comp, kept_file)
                assert await comp.storage.get_chunk(kept.id) is not None
        return checked

    monkeypatch.setattr(dedup_decay, "_check_pair", check_then_change)

    result = await _remove(comp, removed.id, kept.id)

    assert "rolled back" in result and "kept member" in result, result
    assert removed_file.read_bytes() == original
    assert receipt is not None
    assert await comp.storage.get_chunk(removed.id) is not None
    assert receipt_as_stored(db, str(removed.metadata.source_file)) == receipt
    if change in ("file", "reindexed"):
        assert "Router-Y" in kept_file.read_text(encoding="utf-8")
    elif change == "rows":
        assert (await comp.storage.get_chunk(kept.id)).metadata.tags == ("changed",)
    elif change == "missing":
        assert not kept_file.exists()


@pytest.mark.parametrize("failure", ["busy", "cancelled", "replacement"])
async def test_recheck_failure_after_the_write(pair, monkeypatch, failure):
    """A retry is safe only if the restore found the file it rewrote."""
    from memtomem.errors import TransactionOwnedError

    comp, removed_file, kept_file, removed, kept = pair
    before = _snapshot(comp, removed_file, kept_file)
    transaction = comp.storage.transaction
    interrupted = False

    def interrupt_recheck(*args, **kwargs):
        nonlocal interrupted
        if not interrupted and BODY not in removed_file.read_text(encoding="utf-8"):
            interrupted = True
            if failure == "cancelled":
                raise asyncio.CancelledError("during recheck")
            if failure == "replacement":
                removed_file.rename(removed_file.with_suffix(".old"))
                removed_file.write_text("Replacement", encoding="utf-8")
            raise TransactionOwnedError("busy")
        return transaction(*args, **kwargs)

    monkeypatch.setattr(comp.storage, "transaction", interrupt_recheck)
    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError, match="during recheck"):
            await _remove(comp, removed.id, kept.id)
    else:
        result = await _remove(comp, removed.id, kept.id)
        if failure == "replacement":
            assert result.startswith("Error: delete failed") and "was replaced" in result
            assert removed_file.read_text(encoding="utf-8") == "Replacement"
            return
        assert result.startswith("Error (retryable): ") and "kept member" in result, result
    assert interrupted
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_a_kept_key_that_became_a_symlink_is_refused(pair, tmp_path):
    """Read through the link the bytes still match; the key no longer names the indexed file."""
    comp, removed_file, kept_file, removed, kept = pair
    elsewhere = tmp_path / "elsewhere.md"
    kept_file.rename(elsewhere)
    try:
        kept_file.symlink_to(elsewhere)
    except OSError as exc:  # no symlink privilege (Windows)
        pytest.skip(f"no symlinks here: {exc}")
    removed_before = removed_file.read_bytes()

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the kept member's file {kept_file} now resolves"), result
    assert removed_file.read_bytes() == removed_before


async def test_a_keeper_leaving_the_boundary_during_the_check_reads_as_not_found(pair, monkeypatch):
    """The final fetch on the writer is screened too, not only the earlier ones."""
    comp, removed_file, kept_file, removed, kept = pair
    seen = []

    def screen(chunk, _boundary):
        if chunk.id != kept.id:
            return True
        seen.append(chunk.id)
        return len(seen) < 3  # the tool's probe, the precheck's fetch, then the final one

    monkeypatch.setattr(dedup_decay, "in_boundary", screen)
    before = _snapshot(comp, removed_file, kept_file)

    assert await _remove(comp, removed.id, kept.id) == f"Error: chunk {kept.id} not found."
    assert len(seen) == 3
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_a_filesystem_without_file_identity_is_refused(pair, monkeypatch):
    comp, removed_file, kept_file, removed, kept = pair
    real = dedup_decay.read_stored_source

    def no_identity(key):
        read = real(key)
        return {**read, "inode": 0} if isinstance(read, dict) else read

    monkeypatch.setattr(dedup_decay, "read_stored_source", no_identity)
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the removed member's file {removed_file} is on a filesystem")
    assert _snapshot(comp, removed_file, kept_file) == before


@pytest.mark.parametrize("kind", ["fifo", "directory"])
async def test_a_kept_path_that_is_no_longer_a_regular_file_is_refused(pair, kind):
    comp, removed_file, kept_file, removed, kept = pair
    kept_file.unlink()
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("no FIFOs here")
        os.mkfifo(kept_file)  # a blocking open would hang here, with no writer
    else:
        kept_file.mkdir()
    removed_before = removed_file.read_bytes()

    result = await _remove(comp, removed.id, kept.id)

    # Windows refuses ``os.open`` on a directory itself, before ``fstat`` can say what it is.
    reasons = ["is not a regular file"]
    if kind == "directory" and os.name == "nt":
        reasons.append("cannot be opened (PermissionError)")
    assert any(
        result.startswith(f"Error: the kept member's file {kept_file} {reason}")
        for reason in reasons
    ), result
    assert removed_file.read_bytes() == removed_before


async def test_a_file_larger_than_the_indexer_reads_is_refused(pair, monkeypatch):
    from memtomem.indexing import engine

    comp, removed_file, kept_file, removed, kept = pair
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 8)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the removed member's file {removed_file} is larger")


async def test_the_hash_matches_what_the_indexer_hashed(bm25_only_components):
    """CRLF line ends and an invalid byte: the read decodes as ``index_file`` does."""
    from memtomem.indexing.engine import read_stored_source
    from memtomem.indexing.source_receipt import receipt_as_stored

    comp, mem_dir = bm25_only_components
    source = mem_dir / "crlf.md"
    source.write_bytes(_note("Router-X").replace("\n", "\r\n").encode() + b"tail \xff\r\n")
    await _index(comp, source)
    key = str((await comp.storage.list_chunks_by_source(source))[0].metadata.source_file)

    receipt = receipt_as_stored(comp.storage._get_db(), key)
    read = read_stored_source(key)

    assert receipt is not None and isinstance(read, dict)
    assert read["content_hash"] == receipt[0]


async def test_a_pending_keeper_is_refused(pair):
    comp, removed_file, kept_file, removed, kept = pair
    assert comp.storage.queue_source_check_sync(kept_file)
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the kept member's file {kept_file} is held"), result
    assert "Clear the hold first" in result
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_a_hold_committed_past_an_open_pool_statement_is_seen(pair, monkeypatch):
    from test_storage_read_routing import pool_reader_mid_statement

    comp, removed_file, kept_file, removed, kept = pair
    before = _snapshot(comp, removed_file, kept_file)
    with pool_reader_mid_statement(comp.storage, monkeypatch):
        assert await comp.storage.hold_source(kept_file, "test")
        result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the kept member's file {kept_file} is held"), result
    assert "Clear the hold first" in result
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_two_names_with_one_identity_are_one_file(pair, monkeypatch):
    """Equal nonzero identities under different lock keys, one link each: refused."""
    comp, removed_file, kept_file, removed, kept = pair
    real = dedup_decay.read_stored_source

    def same_identity(key):
        read = real(key)
        assert isinstance(read, dict)
        return {**read, "device": 7, "inode": 11, "links": 1}

    monkeypatch.setattr(dedup_decay, "read_stored_source", same_identity)
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith("Error: mem_dedup_remove refused: the store holds"), result
    assert "under two spellings of its path" in result
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_a_legacy_nfd_key_does_not_find_its_nfc_receipt(bm25_only_components):
    """The receipt is read by the key as stored; a normalized lookup would find it."""
    import unicodedata

    comp, mem_dir = bm25_only_components
    removed_file, kept_file = mem_dir / "a.md", mem_dir / "café.md"
    for source in (removed_file, kept_file):
        source.write_text(_note("Router-X"), encoding="utf-8")
        await _index(comp, source)
    removed = await _alarm_chunk(comp, removed_file)
    kept = await _alarm_chunk(comp, kept_file)
    nfc_key = str(kept.metadata.source_file)
    nfd_key = unicodedata.normalize("NFD", nfc_key)
    assert nfd_key != nfc_key
    if not Path(nfd_key).exists():  # a filesystem that does not fold Unicode forms
        Path(nfd_key).write_bytes(kept_file.read_bytes())
    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET source_file=? WHERE source_file=?", (nfd_key, nfc_key))
    db.commit()
    assert db.execute(
        "SELECT 1 FROM source_index_receipts WHERE source_file=?", (nfc_key,)
    ).fetchone()
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith(f"Error: the kept member's file {nfd_key} has no index receipt")
    assert _snapshot(comp, removed_file, kept_file) == before


def test_an_oversized_file_is_refused_before_it_is_read(tmp_path, monkeypatch):
    from memtomem.indexing import engine

    source = tmp_path / "big.md"
    source.write_text("x" * 64, encoding="utf-8")
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 8)

    def no_read(*_args):
        raise AssertionError("an oversized file is refused from its fstat size, unread")

    monkeypatch.setattr(engine.os, "read", no_read)

    assert engine.read_stored_source(str(source)) == "is larger than the indexer reads"


async def test_a_busy_writer_is_a_retryable_refusal_worded_for_this_tool(pair, monkeypatch):
    from memtomem.errors import StorageError

    comp, removed_file, kept_file, removed, kept = pair
    real_transaction = comp.storage.transaction

    def busy_transaction(*args, **kwargs):
        if kwargs.get("wait") is not None and dedup_busy["armed"]:
            raise StorageError("database is locked")
        return real_transaction(*args, **kwargs)

    dedup_busy = {"armed": False}
    real_check = dedup_decay._check_pair

    async def armed_check(*args):
        dedup_busy["armed"] = True
        try:
            return await real_check(*args)
        finally:
            dedup_busy["armed"] = False

    monkeypatch.setattr(comp.storage, "transaction", busy_transaction)
    monkeypatch.setattr(dedup_decay, "_check_pair", armed_check)
    monkeypatch.setattr(dedup_decay, "is_writer_busy", lambda _exc: True)
    before = _snapshot(comp, removed_file, kept_file)

    result = await _remove(comp, removed.id, kept.id)

    assert result.startswith("Error (retryable): "), result
    assert "writer is busy; no lines were removed" in result, result
    assert _snapshot(comp, removed_file, kept_file) == before


async def test_one_file_under_two_stored_spellings_gets_the_twin_remedy(bm25_only_components):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    # The parent directory respelled, as test_source_twin_rewrite.py builds its twins.
    twin = str(mem_dir.parent / mem_dir.name.upper() / source.name)
    source.write_text(_note("Router-X"), encoding="utf-8")
    if not Path(twin).exists():
        pytest.skip("a case-sensitive filesystem: the two spellings are two files")
    await _index(comp, source)
    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET source_file=? WHERE source_file=?", (twin, str(source)))
    db.commit()
    await _index(comp, source, force=True)

    def alarm_id(key: str) -> str:
        # By the exact stored key: a lookup by path folds the two spellings on Windows.
        row = db.execute(
            "SELECT id FROM chunks WHERE source_file=? AND content LIKE ?",
            (key, "Alarm is enabled%"),
        ).fetchone()
        assert row is not None, key
        return row[0]

    original_id, other_id = alarm_id(str(source)), alarm_id(twin)
    assert original_id != other_id
    before = _snapshot(comp, source)

    result = await _remove(comp, original_id, other_id)

    assert result.startswith("Error: mem_dedup_remove refused: the store holds note.md"), result
    assert _snapshot(comp, source) == before


async def test_the_files_are_read_inside_the_writer_transaction(pair, monkeypatch):
    """One moment: no commit can land between the file reads and the row reads."""
    comp, _removed_file, _kept_file, removed, kept = pair
    real = dedup_decay._read_members
    owners = []

    def recording(keys):
        owners.append(comp.storage._transaction_owner)
        return real(keys)

    monkeypatch.setattr(dedup_decay, "_read_members", recording)

    assert (await _remove(comp, removed.id, kept.id)).startswith("Memory deleted from")
    assert len(owners) == 2 and all(owner is not None for owner in owners)


def test_case_variants_are_one_file_only_when_the_filesystem_says_so(tmp_path):
    """The lock key folds case; on a case-sensitive volume ``A.md`` and ``a.md`` are two."""
    from memtomem.models import Chunk, ChunkMetadata

    def chunk(path: Path) -> Chunk:
        return Chunk(content="x", metadata=ChunkMetadata(source_file=path))

    upper, lower = tmp_path / "A.md", tmp_path / "a.md"  # neither exists: no identity
    assert not dedup_decay._one_file(chunk(upper), chunk(lower))
    lower.write_text("x", encoding="utf-8")
    assert dedup_decay._one_file(chunk(lower), chunk(lower))
    assert dedup_decay._one_file(chunk(upper), chunk(lower)) is upper.exists()


async def test_distinct_case_variant_files_are_not_refused_as_one(bm25_only_components):
    comp, mem_dir = bm25_only_components
    removed_file, kept_file = mem_dir / "a.md", mem_dir / "A.md"
    removed_file.write_text(_note("Router-X"), encoding="utf-8")
    if kept_file.exists():
        pytest.skip("a case-insensitive filesystem: the two spellings are one file")
    kept_file.write_text(_note("Router-X"), encoding="utf-8")
    for source in (removed_file, kept_file):
        await _index(comp, source)
    removed = await _alarm_chunk(comp, removed_file)
    kept = await _alarm_chunk(comp, kept_file)

    assert (await _remove(comp, removed.id, kept.id)).startswith("Memory deleted from")


async def test_check_only_receipt_cannot_skip_the_next_pass(pair):
    from memtomem.indexing.source_receipt import reusable

    comp, a, _, _, _ = pair
    db = comp.storage._get_db()

    def receipt():
        return db.execute(
            "SELECT source_hash, policy FROM source_index_receipts WHERE source_file=?",
            (str(a),),
        ).fetchone()

    source_hash, policy = receipt()
    assert policy
    await _index(comp, a, force=True)
    assert tuple(receipt()) == (source_hash, "")
    for candidate in (policy, ""):
        assert reusable(db, str(a), source_hash, candidate, comp.embedder.dimension) is None
    await _index(comp, a)
    assert tuple(receipt()) == (source_hash, policy)


async def _web_remove(comp, removed, kept, **options):
    from httpx import ASGITransport, AsyncClient

    from memtomem.web.app import create_app

    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config", "embedder"):
        setattr(app.state, name, getattr(comp, name))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        return await client.post(
            "/api/dedup/remove", json={"remove_id": str(removed), "keep_id": str(kept), **options}
        )


def _set_embedding_mismatch(comp, monkeypatch, *, changed_while_open=False):
    mismatch = {
        "stored": {"model": "old"},
        "configured": {"model": "new"},
        "changed_while_open": changed_while_open,
    }
    monkeypatch.setattr(type(comp.storage), "embedding_mismatch", property(lambda _: mismatch))


@pytest.mark.parametrize("surface", ["web", "mcp"])
@pytest.mark.parametrize("changed_while_open", [False, True])
async def test_embedding_mismatch_refuses_before_rewrite(
    pair, monkeypatch, surface, changed_while_open
):
    from unittest.mock import Mock

    from memtomem.tools import memory_writer

    comp, a, b, removed, kept = pair
    before = _snapshot(comp, a, b)
    _set_embedding_mismatch(comp, monkeypatch, changed_while_open=changed_while_open)
    rewrite = Mock(wraps=memory_writer.remove_lines)
    monkeypatch.setattr(memory_writer, "remove_lines", rewrite)

    if surface == "web":
        response = await _web_remove(comp, removed.id, kept.id)
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert "embedding" in detail.lower() and str(a.parent) not in detail
    else:
        detail = await _remove(comp, removed.id, kept.id)
        assert detail.startswith("Error:") and "embedding" in detail.lower(), detail
    assert "reset" not in detail.lower() and "apply-current" not in detail
    rewrite.assert_not_called()
    assert _snapshot(comp, a, b) == before


@pytest.mark.parametrize("failure", ["errors", "no_work", "late_mismatch", "withheld"])
async def test_web_removal_rolls_back_if_the_row_survives(pair, monkeypatch, failure):
    from memtomem.models import IndexingStats
    from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD

    comp, a, b, removed, kept = pair
    before = _snapshot(comp, a, b)
    index = comp.index_engine.index_file
    row_hidden = False

    async def skip_rewrite_index(*args, **kwargs):
        nonlocal row_hidden
        if failure == "late_mismatch":
            # The real indexer now refuses both the rewrite and the rollback pass.
            _set_embedding_mismatch(comp, monkeypatch)
        elif kwargs.get("written_source"):
            if failure == "withheld":
                await comp.storage.hold_source(a, REDACTION_BLOCKED_HOLD)
                row_hidden = (
                    await comp.storage.get_chunk(removed.id, exclude_withheld=True) is None
                    and await comp.storage.get_chunk(removed.id) is not None
                )
            errors = () if failure == "no_work" else (f"internal error at {a}",)
            return IndexingStats(0, 0, 0, 0, 0, 0.0, errors=errors)
        return await index(*args, **kwargs)

    monkeypatch.setattr(comp.index_engine, "index_file", skip_rewrite_index)
    response = await _web_remove(comp, removed.id, kept.id)
    if failure == "withheld":
        # A failed assertion inside index_file would itself trigger rollback.
        assert row_hidden
    assert response.status_code == (500 if failure == "late_mismatch" else 409), response.text
    detail = response.json()["detail"]
    assert str(a.parent) not in detail and "internal error" not in detail
    assert ("index" if failure == "late_mismatch" else "rolled back") in detail
    assert BODY.strip() not in detail
    assert _snapshot(comp, a, b) == before


@pytest.fixture
async def twin_sections(bm25_only_components):
    """``a.md`` holds the section twice, each a chunk of its own; ``b.md`` holds it once."""
    comp, mem_dir = bm25_only_components
    comp.config.indexing.min_chunk_tokens = 0
    a, b = mem_dir / "a.md", mem_dir / "b.md"
    other = "## Other\n\nDoor is closed.\n"
    a.write_text(f"## Alarm\n\n{BODY}\n## Alarm\n\n{BODY}\n{other}", encoding="utf-8")
    b.write_text(f"## Alarm\n\n{BODY}\n{other}", encoding="utf-8")
    for source in (a, b):
        await _index(comp, source)
    rows = await comp.storage.list_chunks_by_source(a)
    twins = [c for c in rows if c.metadata.heading_hierarchy[-1:] == ("## Alarm",)]
    assert len(twins) == 2 and twins[0].content_hash == twins[1].content_hash
    return comp, a, b, twins, await _alarm_chunk(comp, b)


@pytest.mark.parametrize("which", [0, 1])
async def test_one_of_two_equal_sections_can_be_removed(twin_sections, which):
    """The section left behind may take over the removed row's ID."""
    comp, a, b, twins, kept = twin_sections
    kept_bytes = b.read_bytes()

    result = await _remove(comp, twins[which].id, kept.id)

    assert result.startswith(f"Memory deleted from {a}"), result
    assert a.read_text(encoding="utf-8").count(BODY) == 1
    assert (await _alarm_chunk(comp, a)).content_hash == kept.content_hash
    assert b.read_bytes() == kept_bytes


async def test_equal_sections_still_roll_back_when_nothing_was_indexed(twin_sections, monkeypatch):
    from memtomem.models import IndexingStats

    comp, a, b, twins, kept = twin_sections
    before = _snapshot(comp, a, b)
    index = comp.index_engine.index_file

    async def no_work(*args, **kwargs):
        if kwargs.get("written_source"):
            return IndexingStats(0, 0, 0, 0, 0, 0.0)
        return await index(*args, **kwargs)

    monkeypatch.setattr(comp.index_engine, "index_file", no_work)
    result = await _remove(comp, twins[0].id, kept.id)
    assert result.startswith("Error:") and "still in the index" in result, result
    assert _snapshot(comp, a, b) == before


@pytest.mark.parametrize("surface", ["web", "mcp"])
@pytest.mark.parametrize("when", ["scope_check", "before_write", "in_index", "after_index"])
async def test_busy_writer_during_a_checked_removal_is_retryable(pair, monkeypatch, surface, when):
    from memtomem.errors import TransactionOwnedError
    from memtomem.server.tools import memory_crud

    comp, a, b, removed, kept = pair
    before = _snapshot(comp, a, b)
    index, source_rows = comp.index_engine.index_file, memory_crud._source_rows
    reads = refused = 0

    def owned(*args, **kwargs):
        nonlocal refused
        refused += 1
        raise TransactionOwnedError("busy")

    async def rows(app, chunk):
        nonlocal reads
        reads += 1
        if when == ("before_write" if reads == 1 else "after_index"):
            owned()
        return await source_rows(app, chunk)

    async def index_file(*args, **kwargs):
        if when != "in_index" or not kwargs.get("written_source"):
            return await index(*args, **kwargs)
        # Only this pass meets the held writer; the rollback pass finds it free.
        with monkeypatch.context() as patch:
            patch.setattr(comp.storage, "transaction", owned)
            return await index(*args, **kwargs)

    async def refusal(*args, **kwargs):
        owned()

    if when == "scope_check":
        monkeypatch.setattr(comp.index_engine, "rewrite_refusal", refusal)
    monkeypatch.setattr(memory_crud, "_source_rows", rows)
    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    if surface == "web":
        response = await _web_remove(comp, removed.id, kept.id)
        assert response.status_code == 503, response.text
        assert "scan for duplicates again" in response.json()["detail"]
    else:
        result = await _remove(comp, removed.id, kept.id)
        assert result.startswith("Error (retryable): "), result
        unwritten = when in ("scope_check", "before_write")
        expected = "nothing was changed" if unwritten else "rolled back"
        assert expected in result, result
    assert refused == 1
    if when == "after_index":
        # The rollback's index pass stores the restored section under a new ID.
        assert _snapshot(comp, a, b)[0] == before[0]
        assert (await _alarm_chunk(comp, a)).content_hash == removed.content_hash
    else:
        assert _snapshot(comp, a, b) == before


async def test_web_removal_warns_when_index_reports_errors_after_deleting_row(pair, monkeypatch):
    from dataclasses import replace

    comp, a, b, removed, kept = pair
    index = comp.index_engine.index_file

    async def with_errors(*args, **kwargs):
        stats = await index(*args, **kwargs)
        return replace(stats, errors=(f"internal error at {a}",))

    monkeypatch.setattr(comp.index_engine, "index_file", with_errors)
    response = await _web_remove(comp, removed.id, kept.id)
    assert response.status_code == 200, response.text
    assert response.json()["deleted"] == 1
    warning = response.json()["warning"]
    assert warning and "index" in warning.lower()
    assert str(a.parent) not in warning and "internal error" not in warning
    assert BODY not in a.read_text(encoding="utf-8") and BODY in b.read_text(encoding="utf-8")
    assert await comp.storage.get_chunk(removed.id) is None
    assert await comp.storage.get_chunk(kept.id) is not None


async def test_web_removal_survives_reindex(pair):
    comp, a, b, removed, kept = pair
    await _index(comp, a, force=True, ingress_guarded=True)
    before = b.read_bytes()
    response = await _web_remove(comp, removed.id, kept.id)
    assert response.status_code == 200, response.text
    assert response.json()["deleted"] == 1
    assert response.json()["warning"] is None
    assert BODY not in a.read_text(encoding="utf-8")
    assert b.read_bytes() == before
    await _index(comp, a)
    assert await comp.storage.get_chunk(removed.id) is None
    assert await comp.storage.get_chunk(kept.id) is not None


@pytest.mark.parametrize(
    "problem", ["stale", "missing", "missing_keeper", "rows", "same", "unknown", "unknown_removed"]
)
async def test_web_refusal_never_deletes_an_index_row(pair, problem):
    comp, a, b, removed, kept = pair
    remove_id, keep_id = removed.id, kept.id
    expected = 409
    if problem == "stale":
        b.write_text(_note("Router-Y"), encoding="utf-8")
    elif problem == "missing":
        a.unlink()
    elif problem == "missing_keeper":
        b.unlink()
    elif problem == "rows":
        db = comp.storage._get_db()
        db.execute("UPDATE chunks SET tags=? WHERE id=?", ('["changed"]', str(kept.id)))
        db.commit()
    elif problem == "same":
        keep_id = removed.id
        expected = 422
    elif problem == "unknown":
        keep_id = uuid4()
        expected = 404
    elif problem == "unknown_removed":
        remove_id = uuid4()
        expected = 404
    files = [f for f in (a, b) if f.exists()]
    before = _snapshot(comp, *files)
    response = await _web_remove(comp, remove_id, keep_id)
    assert response.status_code == expected, response.text
    detail = response.json()["detail"]
    if expected == 404:
        assert detail == "Chunk not found"
    if problem in ("stale", "rows"):
        assert "Reindex" in detail
    assert str(a.parent) not in detail
    assert "mem_dedup" not in detail and "mm index" not in detail
    assert _snapshot(comp, *files) == before


async def test_web_locked_source_is_retryable(pair, monkeypatch):
    from memtomem.context._atomic import _lock_path_for, async_file_lock
    from memtomem.web.routes._errors import MEMORY_FILE_LOCKED_DETAIL

    comp, a, b, removed, kept = pair
    before = _snapshot(comp, a, b)
    monkeypatch.setattr("memtomem.context._atomic._CRUD_SIDECAR_LOCK_BUDGET_S", 0.2)
    async with async_file_lock(_lock_path_for(a.resolve()), timeout=5.0):
        response = await _web_remove(comp, removed.id, kept.id)
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == MEMORY_FILE_LOCKED_DETAIL
    assert _snapshot(comp, a, b) == before


async def test_web_retryable_error_hides_internal_details(pair, monkeypatch):
    from memtomem.errors import RetryableError

    comp, a, b, removed, kept = pair
    before = _snapshot(comp, a, b)

    async def busy(*args):
        raise RetryableError(f"internal detail {b}")

    monkeypatch.setattr(dedup_decay, "_check_pair", busy)
    response = await _web_remove(comp, removed.id, kept.id)
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert "try again" in detail
    assert str(a.parent) not in detail and "internal detail" not in detail
    assert _snapshot(comp, a, b) == before


async def test_web_removal_returns_all_notices_without_mcp_bullets(pair, monkeypatch):
    from dataclasses import replace

    from memtomem.indexing.scope_guard import scope_held_notice
    from memtomem.source_provenance import relinked_after_write_notice

    comp, a, _, removed, kept = pair
    index = comp.index_engine.index_file

    async def with_notices(*args, **kwargs):
        stats = await index(*args, **kwargs)
        return replace(stats, relinked_files=1, scope_held=True)

    monkeypatch.setattr(comp.index_engine, "index_file", with_notices)
    response = await _web_remove(comp, removed.id, kept.id)
    assert response.status_code == 200, response.text
    assert response.json()["warning"].splitlines() == [
        relinked_after_write_notice("delete", str(a)),
        scope_held_notice("delete"),
    ]
    assert str(a) not in response.json()["warning"]


@pytest.mark.parametrize("rollback_fails", [False, True])
async def test_web_removal_rechecks_the_keeper_and_rolls_back(pair, monkeypatch, rollback_fails):
    from memtomem.server.tools import memory_crud
    from memtomem.tools.memory_writer import RestoreOutcome

    if rollback_fails:
        monkeypatch.setattr(
            memory_crud, "restore_pre_image_quietly", lambda *_: RestoreOutcome.failed
        )

    comp, a, b, removed, kept = pair
    original = _snapshot(comp, a)
    check = dedup_decay._check_pair

    async def change_after_check(*args):
        recheck = await check(*args)
        b.write_text(_note("Router-Y"), encoding="utf-8")
        return recheck

    monkeypatch.setattr(dedup_decay, "_check_pair", change_after_check)
    response = await _web_remove(comp, removed.id, kept.id)
    assert response.status_code == (500 if rollback_fails else 409), response.text
    detail = response.json()["detail"]
    assert str(a.parent) not in detail and "mem_dedup" not in detail
    if rollback_fails:
        assert "rollback failed" in detail
        assert BODY not in a.read_text(encoding="utf-8")
    else:
        assert "rolled back" in detail
        assert _snapshot(comp, a) == original
    assert b.read_text(encoding="utf-8") == _note("Router-Y")


async def test_web_requires_a_visible_project_and_explicit_consent(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, _ = bm25_only_components
    project = tmp_path / "project"
    shared = project / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    (project / ".git").mkdir()
    comp.config.indexing.project_memory_dirs = [shared]
    a, b = shared / "a.md", shared / "b.md"
    for source in (a, b):
        source.write_text(_note("Router-X"), encoding="utf-8")
        await _index(comp, source)
    removed = await _alarm_chunk(comp, a)
    kept = await _alarm_chunk(comp, b)
    assert removed.metadata.scope == "project_shared"
    before = _snapshot(comp, a, b)
    monkeypatch.chdir(tmp_path)
    hidden = await _web_remove(comp, removed.id, kept.id, confirm_project_shared=True)
    assert hidden.status_code == 404, hidden.text
    assert hidden.json()["detail"] == "Chunk not found"
    monkeypatch.chdir(project)
    refused = await _web_remove(comp, removed.id, kept.id)
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["detail"] == "blocked_project_shared"
    assert "confirm_project_shared=True" not in refused.json()["detail"]["message"]
    assert _snapshot(comp, a, b) == before
    confirmations = []
    monkeypatch.setattr(
        "memtomem.privacy.emit_project_shared_confirmation",
        lambda **kwargs: confirmations.append(kwargs),
    )
    confirmed = await _web_remove(comp, removed.id, kept.id, confirm_project_shared=True)
    assert confirmed.status_code == 200, confirmed.text
    assert [c["mechanism"] for c in confirmations] == ["request"]
    assert confirmations[0]["surface"] == "web_api_dedup_remove"
    assert BODY not in a.read_text(encoding="utf-8")
    assert b.read_text(encoding="utf-8") == _note("Router-X")


@pytest.mark.parametrize("surface", ["web", "mcp"])
async def test_busy_writer_with_an_unconfirmed_rollback_is_not_retryable(
    pair, monkeypatch, surface
):
    """A rollback pass can index nothing and report no error (#3168), so it is not proof."""
    from dataclasses import replace

    from memtomem.errors import TransactionOwnedError

    comp, a, b, removed, kept = pair
    before = _snapshot(comp, a, b)
    index = comp.index_engine.index_file
    passes = 0

    async def index_file(*args, **kwargs):
        nonlocal passes
        passes += 1
        if passes == 1:
            raise TransactionOwnedError("busy")
        return replace(await index(*args, **kwargs), current_files=0)

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    if surface == "web":
        response = await _web_remove(comp, removed.id, kept.id)
        assert response.status_code == 500, response.text
        assert "index may be out of date" in response.json()["detail"]
    else:
        result = await _remove(comp, removed.id, kept.id)
        assert result.startswith("Error: the source file was restored, but the index"), result
    assert passes == 2
    assert _snapshot(comp, a, b) == before


async def test_another_failure_with_a_failed_rollback_pass_asks_for_a_reindex(pair, monkeypatch):
    comp, a, b, removed, kept = pair
    before = _snapshot(comp, a, b)

    async def index_file(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    result = await _remove(comp, removed.id, kept.id)
    assert result.startswith("Error: the source file was restored, but the index"), result
    assert _snapshot(comp, a, b) == before
