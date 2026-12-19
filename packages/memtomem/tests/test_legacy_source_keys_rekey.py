"""``rekey_legacy_source_keys`` on a raw connection: lock, atomicity, generations (#2926).

The behaviour through the real stack is in ``test_legacy_source_keys_reopen.py``.
These call the function directly on a store built by that stack and closed,
so what it leaves can be read from a separate connection.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import unicodedata
from pathlib import Path
from types import SimpleNamespace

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


def _insert_extra_legacy_source(db: sqlite3.Connection, new_legacy: str) -> None:
    """Duplicate a single-chunk source under *new_legacy* for multi-source probe tests."""
    cols = [r[1] for r in db.execute("PRAGMA table_info(chunks)")]
    row = list(db.execute(f"SELECT {', '.join(cols)} FROM chunks LIMIT 1").fetchone())
    idx = {name: i for i, name in enumerate(cols)}
    suffix = abs(hash(new_legacy)) % 10**12
    row[idx["id"]] = f"00000000-0000-0000-0000-{suffix:012d}"
    row[idx["source_file"]] = new_legacy
    row[idx["content_hash"]] = f"{row[idx['content_hash']]}-{suffix}"
    marks = ", ".join("?" for _ in cols)
    db.execute(f"INSERT INTO chunks({', '.join(cols)}) VALUES ({marks})", row)
    db.commit()


def test_distinct_lstat_identities_skip_move_and_warn(
    legacy_store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db_path, key, legacy = legacy_store
    real_lstat = os.lstat

    def fake_lstat(path: str | bytes | os.PathLike[str], *args, **kwargs):
        if str(path) == legacy:
            return SimpleNamespace(st_dev=1, st_ino=101)
        if str(path) == key:
            return SimpleNamespace(st_dev=1, st_ino=202)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(legacy_source_keys.os, "lstat", fake_lstat)
    db = sqlite3.connect(db_path)
    try:
        with caplog.at_level(logging.WARNING):
            assert rekey_legacy_source_keys(db) == RekeyResult(0, 1)
        assert "1 source(s) stored under a legacy key" in caplog.text
    finally:
        db.close()
    assert _state(db_path, key, legacy)[legacy][0] == 1
    assert _state(db_path, key, legacy)[key][0] == 0


def test_missing_folded_path_when_legacy_exists_skips_move_and_warn(
    legacy_store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db_path, key, legacy = legacy_store
    real_lstat = os.lstat

    def fake_lstat(path: str | bytes | os.PathLike[str], *args, **kwargs):
        if str(path) == legacy:
            return SimpleNamespace(st_dev=1, st_ino=101)
        if str(path) == key:
            raise FileNotFoundError(path)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(legacy_source_keys.os, "lstat", fake_lstat)
    db = sqlite3.connect(db_path)
    try:
        with caplog.at_level(logging.WARNING):
            assert rekey_legacy_source_keys(db) == RekeyResult(0, 1)
        assert "1 source(s) stored under a legacy key" in caplog.text
    finally:
        db.close()
    assert _state(db_path, legacy)[legacy][0] == 1


@pytest.mark.parametrize(
    ("legacy_res", "folded_res"),
    [
        (SimpleNamespace(st_dev=1, st_ino=0), SimpleNamespace(st_dev=1, st_ino=0)),
        (SimpleNamespace(st_dev=1, st_ino=101), SimpleNamespace(st_dev=1, st_ino=0)),
        (PermissionError("denied"), SimpleNamespace(st_dev=1, st_ino=101)),
        (SimpleNamespace(st_dev=1, st_ino=101), OSError("I/O error")),
    ],
)
def test_zero_inode_or_oserror_on_lstat_fails_closed(
    legacy_store, monkeypatch: pytest.MonkeyPatch, legacy_res, folded_res
) -> None:
    db_path, key, legacy = legacy_store
    real_lstat = os.lstat

    def fake_lstat(path: str | bytes | os.PathLike[str], *args, **kwargs):
        if str(path) == legacy:
            if isinstance(legacy_res, BaseException):
                raise legacy_res
            return legacy_res
        if str(path) == key:
            if isinstance(folded_res, BaseException):
                raise folded_res
            return folded_res
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(legacy_source_keys.os, "lstat", fake_lstat)
    db = sqlite3.connect(db_path)
    try:
        assert rekey_legacy_source_keys(db) == RekeyResult(0, 1)
    finally:
        db.close()
    assert _state(db_path, legacy)[legacy][0] == 1


def test_absent_legacy_path_still_moves(legacy_store, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path, key, legacy = legacy_store
    real_lstat = os.lstat

    def fake_lstat(path: str | bytes | os.PathLike[str], *args, **kwargs):
        if str(path) in (legacy, key):
            raise FileNotFoundError(path)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(legacy_source_keys.os, "lstat", fake_lstat)
    db = sqlite3.connect(db_path)
    try:
        assert rekey_legacy_source_keys(db) == RekeyResult(1, 0)
    finally:
        db.close()
    assert _state(db_path, key, legacy)[key][0] == 1
    assert _state(db_path, key, legacy)[legacy][0] == 0


def test_stalled_probe_times_out_and_probes_next_source(
    legacy_store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db_path, key, legacy = legacy_store
    second = tmp_path / "memories" / unicodedata.normalize("NFC", "naïve.md")
    second.write_text("## Note\n\nsecond\n", encoding="utf-8")
    second_key = norm_path(second)
    second_legacy = unicodedata.normalize("NFD", second_key)

    db = sqlite3.connect(db_path)
    _insert_extra_legacy_source(db, second_legacy)

    release = threading.Event()
    monkeypatch.setattr(legacy_source_keys, "_PROBE_TIMEOUT_S", 0.05)
    real_lstat = os.lstat

    def stalling_lstat(path: str | bytes | os.PathLike[str], *args, **kwargs):
        if str(path) == legacy:
            release.wait(10)
            return SimpleNamespace(st_dev=1, st_ino=101)
        if str(path) in (second_legacy, second_key):
            return SimpleNamespace(st_dev=1, st_ino=303)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(legacy_source_keys.os, "lstat", stalling_lstat)
    try:
        with caplog.at_level(logging.WARNING):
            result = rekey_legacy_source_keys(db)
        assert result == RekeyResult(1, 1)
        assert "timed out" in caplog.text
        assert _state(db_path, key, legacy)[legacy][0] == 1
        assert _state(db_path, second_key, second_legacy)[second_key][0] == 1
    finally:
        release.set()
        db.close()
        with legacy_source_keys._stalled_probes_lock:
            threads = list(legacy_source_keys._stalled_probes)
        for t in threads:
            t.join(timeout=2)
        with legacy_source_keys._stalled_probes_lock:
            legacy_source_keys._prune_stalled_probes_locked()


def test_probe_exception_in_thread_fails_closed_without_excepthook(
    legacy_store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db_path, key, legacy = legacy_store
    raised: list[BaseException] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: raised.append(args.exc_value))

    def boom(_legacy: str, _folded: str) -> bool:
        raise RuntimeError("mount exploded")

    monkeypatch.setattr(legacy_source_keys, "_same_file_or_absent_legacy", boom)
    db = sqlite3.connect(db_path)
    try:
        with caplog.at_level(logging.WARNING):
            assert rekey_legacy_source_keys(db) == RekeyResult(0, 1)
        assert raised == []
        assert "Legacy source-key probe failed" in caplog.text
    finally:
        db.close()
    assert _state(db_path, legacy)[legacy][0] == 1


def test_unstartable_probe_thread_fails_closed_without_crashing(
    legacy_store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db_path, key, legacy = legacy_store

    class Unstartable(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(
        legacy_source_keys,
        "threading",
        SimpleNamespace(Thread=Unstartable, Lock=threading.Lock),
    )
    db = sqlite3.connect(db_path)
    try:
        with caplog.at_level(logging.WARNING):
            assert rekey_legacy_source_keys(db) == RekeyResult(0, 1)
        assert "Could not start legacy source-key probe" in caplog.text
    finally:
        db.close()
    assert _state(db_path, legacy)[legacy][0] == 1


def test_stalled_probe_budget_caps_threads(
    legacy_store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db_path, key, legacy = legacy_store
    db = sqlite3.connect(db_path)
    for name in ("naïve.md", "résumé.md"):
        p = tmp_path / "memories" / unicodedata.normalize("NFC", name)
        p.write_text("## Note\n\nx\n", encoding="utf-8")
        k = norm_path(p)
        _insert_extra_legacy_source(db, unicodedata.normalize("NFD", k))

    release = threading.Event()
    monkeypatch.setattr(legacy_source_keys, "_PROBE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(legacy_source_keys, "_MAX_STALLED_PROBES", 2)
    monkeypatch.setattr(legacy_source_keys.os, "lstat", lambda *_a, **_kw: release.wait(10))
    try:
        with caplog.at_level(logging.WARNING):
            assert rekey_legacy_source_keys(db) == RekeyResult(0, 3)
        with legacy_source_keys._stalled_probes_lock:
            assert len(legacy_source_keys._stalled_probes) == 2
        assert "probes stalled; skipping remaining" in caplog.text
    finally:
        release.set()
        db.close()
        with legacy_source_keys._stalled_probes_lock:
            threads = list(legacy_source_keys._stalled_probes)
        for t in threads:
            t.join(timeout=2)
        with legacy_source_keys._stalled_probes_lock:
            legacy_source_keys._prune_stalled_probes_locked()


def test_stalled_probe_does_not_hold_up_process_exit(legacy_store) -> None:
    db_path, key, legacy = legacy_store
    script = textwrap.dedent(
        """
        import sqlite3
        import threading
        from memtomem.storage import legacy_source_keys, sqlite_helpers

        sqlite_helpers.FOLDS_UNICODE_FORMS = True
        legacy_source_keys._PROBE_TIMEOUT_S = 0.05
        legacy_source_keys.os.lstat = lambda *_a, **_kw: threading.Event().wait()

        db = sqlite3.connect(DB_PATH)
        try:
            res = legacy_source_keys.rekey_legacy_source_keys(db)
        finally:
            db.close()
        assert res == legacy_source_keys.RekeyResult(0, 1), res
        print("exited")
        """
    ).replace("DB_PATH", repr(str(db_path)))
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "exited"
