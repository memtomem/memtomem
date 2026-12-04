"""``rekey_legacy_source_keys`` on a raw connection: lock, atomicity, generations (#2926).

The behaviour through the real stack is in ``test_legacy_source_keys_reopen.py``.
These call the function directly on a store built by that stack and closed,
so what it leaves can be read from a separate connection.
"""

from __future__ import annotations

import logging
import sqlite3
import unicodedata
from pathlib import Path

import pytest

from helpers import isolate_memtomem_env
from memtomem.config import Mem2MemConfig
from memtomem.server.component_factory import close_components, create_components
from memtomem.storage import legacy_source_keys, sqlite_helpers
from memtomem.storage.legacy_source_keys import RekeyResult, rekey_legacy_source_keys
from memtomem.storage.sqlite_helpers import norm_path


@pytest.fixture
async def legacy_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str, str]:
    """A closed store whose one source sits under its NFD spelling, with a hold."""
    isolate_memtomem_env(monkeypatch)
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir()
    cfg = Mem2MemConfig()
    cfg.storage.sqlite_path = tmp_path / "rekey.db"
    cfg.indexing.memory_dirs = [mem_dir]
    cfg.embedding.dimension = 1024
    cfg.search.enable_dense = False
    path = mem_dir / unicodedata.normalize("NFC", "café.md")
    path.write_text("## Note\n\nrekeyheron lives here\n", encoding="utf-8")
    comp = await create_components(cfg, load_ambient_config=False)
    try:
        assert (await comp.index_engine.index_file(path)).indexed_chunks == 1
        key = norm_path(path)
        legacy = unicodedata.normalize("NFD", key)
        db = comp.storage._get_db()
        db.execute("UPDATE chunks SET source_file=? WHERE source_file=?", (legacy, key))
        db.execute(
            "UPDATE source_index_receipts SET source_file=? WHERE source_file=?", (legacy, key)
        )
        db.execute(
            "INSERT INTO held_sources(source_file, first_seen_at, last_checked_at, reason) "
            "VALUES (?, 't', 't', 'scan_missing')",
            (legacy,),
        )
        db.execute(
            "INSERT INTO source_visibility_generations(source_file, generation) VALUES (?, 3)",
            (legacy,),
        )
        # The folded key has a generation history of its own, which the move
        # must advance rather than restart.
        db.execute(
            "INSERT INTO source_visibility_generations(source_file, generation) VALUES (?, 7)",
            (key,),
        )
        db.commit()
    finally:
        await close_components(comp)
    return Path(cfg.storage.sqlite_path), key, legacy


def _state(db_path: Path, *keys: str) -> dict[str, tuple[int, str | None, int | None]]:
    """Per key: chunk count, hold reason, generation — read on a fresh read-only connection."""
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        out = {}
        for key in keys:
            count = db.execute("SELECT COUNT(*) FROM chunks WHERE source_file=?", (key,)).fetchone()
            reason = db.execute(
                "SELECT reason FROM held_sources WHERE source_file=?", (key,)
            ).fetchone()
            generation = db.execute(
                "SELECT generation FROM source_visibility_generations WHERE source_file=?", (key,)
            ).fetchone()
            out[key] = (
                count[0],
                reason[0] if reason else None,
                generation[0] if generation else None,
            )
        return out
    finally:
        db.close()


def _statements(db: sqlite3.Connection) -> list[str]:
    seen: list[str] = []
    db.set_trace_callback(seen.append)
    return seen


def test_a_move_advances_both_generations_and_keeps_the_old_one(legacy_store) -> None:
    db_path, key, legacy = legacy_store
    db = sqlite3.connect(db_path)
    try:
        assert rekey_legacy_source_keys(db) == RekeyResult(1, 0)
    finally:
        db.close()
    state = _state(db_path, key, legacy)
    assert state[legacy] == (0, None, 4)
    assert state[key] == (1, "scan_missing", 8)


def test_a_second_run_takes_no_lock(legacy_store) -> None:
    db_path, key, legacy = legacy_store
    db = sqlite3.connect(db_path)
    try:
        assert rekey_legacy_source_keys(db) == RekeyResult(1, 0)
        seen = _statements(db)
        assert rekey_legacy_source_keys(db) == RekeyResult(0, 0)
        assert not any("BEGIN" in s for s in seen), seen
    finally:
        db.close()


def test_nothing_runs_where_keys_do_not_fold(legacy_store, monkeypatch) -> None:
    db_path, key, legacy = legacy_store
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", False)
    db = sqlite3.connect(db_path)
    try:
        seen = _statements(db)
        assert rekey_legacy_source_keys(db) == RekeyResult(0, 0)
        assert seen == []
    finally:
        db.close()
    assert _state(db_path, legacy)[legacy][0] == 1


def test_a_held_write_lock_defers_the_move_to_the_next_open(
    legacy_store, caplog: pytest.LogCaptureFixture
) -> None:
    db_path, key, legacy = legacy_store
    other = sqlite3.connect(db_path)
    other.execute("BEGIN IMMEDIATE")
    db = sqlite3.connect(db_path, timeout=0.05)
    try:
        with caplog.at_level(logging.WARNING):
            assert rekey_legacy_source_keys(db) == RekeyResult(0, 0)
        assert any("next start" in r.getMessage() for r in caplog.records)
        assert not db.in_transaction
        other.rollback()
        assert _state(db_path, legacy)[legacy][0] == 1
        assert rekey_legacy_source_keys(db) == RekeyResult(1, 0)
    finally:
        other.close()
        db.close()
    assert _state(db_path, key)[key][0] == 1


def test_a_failure_part_way_leaves_the_store_as_it_was(legacy_store, monkeypatch) -> None:
    db_path, key, legacy = legacy_store
    before = _state(db_path, key, legacy)
    real = legacy_source_keys.SourceHoldOps._bump_source_visibility

    def fail_after_the_rows_moved(db: sqlite3.Connection, source: str) -> None:
        real(db, source)
        raise RuntimeError("injected")

    monkeypatch.setattr(
        legacy_source_keys.SourceHoldOps,
        "_bump_source_visibility",
        staticmethod(fail_after_the_rows_moved),
    )
    db = sqlite3.connect(db_path)
    try:
        with pytest.raises(RuntimeError, match="injected"):
            rekey_legacy_source_keys(db)
        assert not db.in_transaction
    finally:
        db.close()
    assert _state(db_path, key, legacy) == before


class _FailingBegin:
    """A connection whose ``BEGIN IMMEDIATE`` fails with ``error``; the rest passes through."""

    def __init__(self, db: sqlite3.Connection, error: sqlite3.OperationalError) -> None:
        self._db = db
        self._error = error

    def execute(self, sql: str, *args):
        if sql.startswith("BEGIN"):
            raise self._error
        return self._db.execute(sql, *args)

    def __getattr__(self, name: str):
        return getattr(self._db, name)


def test_the_helper_raises_a_failure_to_begin_that_is_not_a_lock(legacy_store) -> None:
    db_path, key, legacy = legacy_store
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR
    db = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            rekey_legacy_source_keys(_FailingBegin(db, error))  # type: ignore[arg-type]
    finally:
        db.close()
    assert _state(db_path, legacy)[legacy][0] == 1
