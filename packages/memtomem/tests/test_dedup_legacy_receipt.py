"""``mem_dedup_remove`` and the index pass refuse a receipt written before #4001 (#4002).

Before #4001 a receipt could be filed under another source's key, certifying that
source's rows for this pass's bytes. Such a row stays in ``source_index_receipts``
after the upgrade, and a peer process still running the old code keeps writing rows
the same way. Every legacy receipt here is planted with the old writer's literal
four-column ``INSERT OR REPLACE``, so the refusal tests run to their deletion
assertions on code that does not know the ``keyed_by_pass`` column.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import sqlite_vec

from helpers import StubCtx
from memtomem.indexing import source_receipt
from memtomem.indexing.engine import read_stored_source
from memtomem.indexing.source_receipt import state_as_stored
from memtomem.server.context import AppContext
from memtomem.server.tools import dedup_decay
from memtomem.storage.sqlite_meta import MetaManager
from memtomem.storage.sqlite_schema import create_tables

UNMARKED = "has an index receipt from a version that did not mark its receipts"
BODY = "Alarm is enabled and pages the on-call engineer at night.\n"
OTHER = "Alarm is disabled during the maintenance window only.\n"

# The writer ``source_receipt.record`` used before #4002, byte for byte.
_OLD_WRITER = """INSERT OR REPLACE INTO source_index_receipts
            (source_file, source_hash, policy, state_hash) VALUES (?, ?, ?, ?)"""


def _note(device: str, body: str = BODY) -> str:
    return f"# {device}\n\n## Alarm\n\n{body}"


async def _index(comp, source: Path) -> None:
    stats = await comp.index_engine.index_file(source)
    assert not stats.errors, stats.errors


async def _alarm_chunk(comp, source: Path):
    rows = await comp.storage.list_chunks_by_source(source)
    (chunk,) = [c for c in rows if c.metadata.heading_hierarchy[-1:] == ("## Alarm",)]
    return chunk


async def _remove(comp, remove_id, keep_id) -> str:
    ctx = StubCtx(AppContext.from_components(comp))
    return await dedup_decay.mem_dedup_remove(str(remove_id), str(keep_id), ctx=ctx)


def _receipt_row(comp, key: str):
    return (
        comp.storage._get_db()
        .execute(
            "SELECT source_hash, policy, state_hash FROM source_index_receipts WHERE source_file=?",
            (key,),
        )
        .fetchone()
    )


def _marker(comp, key: str):
    return (
        comp.storage._get_db()
        .execute("SELECT keyed_by_pass FROM source_index_receipts WHERE source_file=?", (key,))
        .fetchone()
    )


def _plant_legacy(comp, key: str, source_hash: str, policy: str, state_hash: str) -> None:
    db = comp.storage._get_db()
    db.execute(_OLD_WRITER, (key, source_hash, policy, state_hash))
    db.commit()


async def _pair(comp, mem_dir: Path):
    removed_file, kept_file = mem_dir / "a.md", mem_dir / "b.md"
    for source in (removed_file, kept_file):
        source.write_text(_note("Router-X"), encoding="utf-8")
        await _index(comp, source)
    removed = await _alarm_chunk(comp, removed_file)
    kept = await _alarm_chunk(comp, kept_file)
    return removed_file, kept_file, removed, kept


async def test_a_legacy_receipt_on_a_true_duplicate_is_refused_until_a_plain_reindex(
    bm25_only_components,
):
    """The old writer replaces a marked receipt with an unmarked one, hashes unchanged."""
    comp, mem_dir = bm25_only_components
    removed_file, kept_file, removed, kept = await _pair(comp, mem_dir)
    key = str(kept.metadata.source_file)
    _plant_legacy(comp, key, *_receipt_row(comp, key))
    before = [removed_file.read_bytes(), kept_file.read_bytes()]

    refused = await _remove(comp, removed.id, kept.id)

    assert [removed_file.read_bytes(), kept_file.read_bytes()] == before, refused
    assert refused.startswith(f"Error: the kept member's file {key} {UNMARKED}"), refused
    assert "mm index" in refused
    assert _marker(comp, key) == (None,)

    await _index(comp, kept_file)
    assert _marker(comp, key) == (1,)
    assert (await _remove(comp, removed.id, kept.id)).startswith("Memory deleted from")
    assert BODY not in removed_file.read_text(encoding="utf-8")
    assert kept_file.read_bytes() == before[1]


async def test_a_misfiled_receipt_on_stale_rows_cannot_remove_the_last_copy(
    bm25_only_components,
):
    """#4002's harm: the keeper's file now holds other bytes, and a pre-#4001 receipt names
    those bytes while certifying the keeper's stale rows. Without the mark the check
    passes both hashes and deletes the only text still on disk."""
    comp, mem_dir = bm25_only_components
    removed_file, kept_file, removed, kept = await _pair(comp, mem_dir)
    key = str(kept.metadata.source_file)
    kept_file.write_text(_note("Router-X", OTHER), encoding="utf-8")
    read = read_stored_source(key)
    assert isinstance(read, dict)
    db = comp.storage._get_db()
    stale = state_as_stored(db, key, comp.index_engine._embedder.dimension)
    assert stale is not None
    _plant_legacy(comp, key, read["content_hash"], "pre-4001", stale[0])
    before = [removed_file.read_bytes(), kept_file.read_bytes()]

    refused = await _remove(comp, removed.id, kept.id)

    assert [removed_file.read_bytes(), kept_file.read_bytes()] == before, refused
    assert refused.startswith(f"Error: the kept member's file {key} {UNMARKED}"), refused

    # A plain pass re-chunks the keeper: the stale chunk is retired, so the old pair
    # can no longer be removed against text that is gone.
    await _index(comp, kept_file)
    assert _marker(comp, key) == (1,)
    assert await comp.storage.get_chunk(kept.id) is None
    assert (await _remove(comp, removed.id, kept.id)) == f"Error: chunk {kept.id} not found."
    assert removed_file.read_bytes() == before[0]


async def test_a_legacy_receipt_matching_the_current_policy_is_not_reused(
    bm25_only_components, monkeypatch
):
    """With an unavailable source fingerprint a legacy receipt can carry the current
    policy. The pass must re-record it rather than return on the receipt."""
    comp, mem_dir = bm25_only_components
    source = mem_dir / "a.md"
    source.write_text(_note("Router-X"), encoding="utf-8")
    await _index(comp, source)
    key = str((await comp.storage.list_chunks_by_source(source))[0].metadata.source_file)
    _plant_legacy(comp, key, *_receipt_row(comp, key))
    recorded: list[str] = []
    real_record = source_receipt.record

    def _spy(db, source_key, *args):
        recorded.append(source_key)
        return real_record(db, source_key, *args)

    monkeypatch.setattr(source_receipt, "record", _spy)

    await _index(comp, source)

    assert recorded == [key]
    assert _marker(comp, key) == (1,)


def _connect(path: Path, **kwargs) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=30, **kwargs)
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    db.enable_load_extension(False)
    return db


def _create(db: sqlite3.Connection) -> None:
    create_tables(
        db, MetaManager(lambda: db), dimension=0, embedding_provider="none", embedding_model=""
    )


def test_two_processes_adding_the_column_at_once_both_open(tmp_path: Path) -> None:
    """A store one migration behind: both openers reach the ALTER together."""
    path = tmp_path / "store.db"
    db = _connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    _create(db)
    # Rebuild the receipt table as every earlier version created it, whatever the
    # code under test created, so the store is one migration behind on both.
    db.executescript(f"""
        DROP TABLE source_index_receipts;
        CREATE TABLE source_index_receipts (
            source_file TEXT PRIMARY KEY, source_hash TEXT NOT NULL,
            policy TEXT NOT NULL, state_hash TEXT NOT NULL
        );
        {_OLD_WRITER.replace("(?, ?, ?, ?)", "('/notes/a.md', 's', 'p', 't')")};
    """)
    db.close()

    barrier = threading.Barrier(2, timeout=30)
    arrived: list[bool] = []

    class _MeetAtTheAlter(sqlite3.Connection):
        def execute(self, sql, *args):  # type: ignore[override]
            if " ".join(sql.split()).upper().startswith("ALTER TABLE SOURCE_INDEX_RECEIPTS"):
                arrived.append(True)
                barrier.wait()
            return super().execute(sql, *args)

    errors: list[BaseException] = []
    opened: list[bool] = []

    def _open() -> None:
        try:
            conn = _connect(path, factory=_MeetAtTheAlter, check_same_thread=False)
            try:
                _create(conn)
            finally:
                conn.close()
            opened.append(True)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    # Daemon threads: one stuck behind a lock must fail this test, not hang the run.
    threads = [threading.Thread(target=_open, daemon=True) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert not any(t.is_alive() for t in threads), "an opener did not finish"
    assert errors == []
    assert arrived == [True, True], "the openers did not meet at the ALTER"
    assert opened == [True, True]
    db = _connect(path)
    rows = db.execute(
        "SELECT source_file, source_hash, policy, state_hash, keyed_by_pass"
        " FROM source_index_receipts"
    ).fetchall()
    db.close()
    assert rows == [("/notes/a.md", "s", "p", "t", None)]
