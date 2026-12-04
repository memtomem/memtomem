"""The watcher's unresolved-reindex hold is decided on the writer (#3228).

After a reindex the watcher holds a source whose journaled delete is still
pending. The decision used to read the pending row through the read pool, and a
pool connection with another statement still open keeps a snapshot from before
the reindex released that row: the watcher then held a source that had just
been shown again. ``hold_pending_source`` reads the row under the writer lock,
in the transaction that writes the hold.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from memtomem.indexing.watcher import FileWatcher
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD
from memtomem.storage.sqlite_helpers import norm_path
from test_storage_read_routing import pool_reader_mid_statement

REASON = "watch_reindex_unresolved"
BODY = "## Note\n\nzebraunresolvedword lives here\n"


async def _indexed(comp, path: Path) -> Path:
    path.write_text(BODY, encoding="utf-8")
    stats = await comp.index_engine.index_file(path)
    assert stats.indexed_chunks == 1, stats
    return path


def _writer_rows(storage, path: Path) -> tuple[str | None, bool]:
    """The hold reason and whether a pending row exists, read on the writer."""
    db = storage._get_db()
    key = norm_path(path)
    held = db.execute("SELECT reason FROM held_sources WHERE source_file=?", (key,)).fetchone()
    pending = db.execute("SELECT 1 FROM pending_source_checks WHERE source_file=?", (key,))
    return (held[0] if held else None), pending.fetchone() is not None


def _release_on_writer(storage, path: Path) -> None:
    db = storage._get_db()
    db.execute("DELETE FROM pending_source_checks WHERE source_file=?", (norm_path(path),))
    db.commit()


@contextmanager
def _traced(storage):
    statements: list[str] = []
    db = storage._get_db()
    db.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        db.set_trace_callback(None)


def _index_of(statements: list[str], needle: str) -> int:
    hits = [i for i, s in enumerate(statements) if needle in s]
    assert hits, (needle, statements)
    return hits[0]


# --- the watcher --------------------------------------------------------------


async def test_watcher_does_not_hold_a_source_its_reindex_released_past_a_stale_pool(
    bm25_only_components, monkeypatch
):
    comp, mem_dir = bm25_only_components
    path = await _indexed(comp, mem_dir / "note.md")
    assert comp.storage.queue_source_check_sync(path)
    watcher = FileWatcher(comp.index_engine, comp.config.indexing)

    with pool_reader_mid_statement(comp.storage, monkeypatch):
        await watcher._reindex(path)
        # The precondition of the race: the pool still shows the pending row.
        assert await comp.storage.is_source_pending(path)
        assert _writer_rows(comp.storage, path) == (None, False)

    # BM25 leases a pool reader, so it is asked only once the pin is gone.
    comp.search_pipeline.invalidate_cache()
    assert await comp.storage.bm25_search("zebraunresolvedword")


async def test_watcher_holds_a_source_its_reindex_left_pending(bm25_only_components, monkeypatch):
    comp, mem_dir = bm25_only_components
    path = await _indexed(comp, mem_dir / "note.md")
    assert comp.storage.queue_source_check_sync(path)
    watcher = FileWatcher(comp.index_engine, comp.config.indexing)

    async def failing_index(file_path, *args, **kwargs):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(comp.index_engine, "index_file", failing_index)
    watcher._recheck_wakeup.clear()

    await watcher._reindex(path)

    assert _writer_rows(comp.storage, path) == (REASON, False)
    assert watcher._recheck_wakeup.is_set()


# --- the storage primitive ----------------------------------------------------


async def test_a_release_the_pool_has_not_seen_is_not_held(bm25_only_components, monkeypatch):
    comp, mem_dir = bm25_only_components
    path = await _indexed(comp, mem_dir / "note.md")
    assert comp.storage.queue_source_check_sync(path)

    with pool_reader_mid_statement(comp.storage, monkeypatch):
        _release_on_writer(comp.storage, path)
        assert await comp.storage.is_source_pending(path)
        assert await comp.storage.hold_pending_source(path, REASON) is False
        assert _writer_rows(comp.storage, path) == (None, False)


async def test_a_pending_source_is_held_in_one_locked_transaction(bm25_only_components):
    comp, mem_dir = bm25_only_components
    path = await _indexed(comp, mem_dir / "note.md")
    assert comp.storage.queue_source_check_sync(path)
    before = await comp.storage.source_hold_generation(path)

    with _traced(comp.storage) as statements:
        assert await comp.storage.hold_pending_source(path, REASON) is True

    assert _writer_rows(comp.storage, path) == (REASON, False)
    assert await comp.storage.source_hold_generation(path) > before
    begin = _index_of(statements, "BEGIN IMMEDIATE")
    probe = [
        i
        for i, s in enumerate(statements)
        if i > begin and s.startswith("SELECT 1 FROM pending_source_checks")
    ]
    assert probe, statements
    insert = _index_of(statements, "INSERT OR IGNORE INTO held_sources")
    delete = _index_of(statements, "DELETE FROM pending_source_checks")
    commits = [i for i, s in enumerate(statements) if s == "COMMIT"]
    assert begin < probe[0] < insert < delete < commits[0], statements
    assert len(commits) == 1, statements


async def test_a_release_between_the_probe_and_the_lock_is_not_held(
    bm25_only_components, monkeypatch
):
    comp, mem_dir = bm25_only_components
    path = await _indexed(comp, mem_dir / "note.md")
    assert comp.storage.queue_source_check_sync(path)
    holds = comp.storage._holds
    original = holds._write_guard
    released: list[int] = []

    @contextmanager
    def releasing_guard(db):
        other = sqlite3.connect(str(comp.config.storage.sqlite_path))
        try:
            released.append(
                other.execute(
                    "DELETE FROM pending_source_checks WHERE source_file=?", (norm_path(path),)
                ).rowcount
            )
            other.commit()
        finally:
            other.close()
        with original(db):
            yield

    monkeypatch.setattr(holds, "_write_guard", releasing_guard)

    assert await comp.storage.hold_pending_source(path, REASON) is False

    assert released == [1]
    assert _writer_rows(comp.storage, path) == (None, False)
    assert not comp.storage._get_db().in_transaction


async def test_a_source_with_no_pending_row_takes_no_lock(bm25_only_components):
    comp, mem_dir = bm25_only_components
    path = await _indexed(comp, mem_dir / "note.md")

    with _traced(comp.storage) as statements:
        assert await comp.storage.hold_pending_source(path, REASON) is False

    assert not [s for s in statements if s.startswith("BEGIN")], statements
    assert _writer_rows(comp.storage, path) == (None, False)


async def test_a_higher_ranked_hold_keeps_its_reason_and_takes_the_pending_row(
    bm25_only_components,
):
    comp, mem_dir = bm25_only_components
    path = await _indexed(comp, mem_dir / "note.md")
    assert await comp.storage.hold_source(path, REDACTION_BLOCKED_HOLD)
    assert comp.storage.queue_source_check_sync(path)

    assert await comp.storage.hold_pending_source(path, REASON) is True

    assert _writer_rows(comp.storage, path) == (REDACTION_BLOCKED_HOLD, False)


async def test_inside_an_owned_transaction_it_neither_begins_nor_commits(bm25_only_components):
    comp, mem_dir = bm25_only_components
    path = await _indexed(comp, mem_dir / "note.md")
    assert comp.storage.queue_source_check_sync(path)

    async with comp.storage.transaction():
        with _traced(comp.storage) as statements:
            assert await comp.storage.hold_pending_source(path, REASON) is True
        assert comp.storage._get_db().in_transaction
        assert not [s for s in statements if s.startswith("BEGIN") or s == "COMMIT"], statements

    assert _writer_rows(comp.storage, path) == (REASON, False)
