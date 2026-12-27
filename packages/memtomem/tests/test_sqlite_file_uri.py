"""Regression tests for authority-free SQLite file: URIs (#4063)."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path, PureWindowsPath
from unittest.mock import MagicMock
from urllib.parse import unquote, urlsplit

import pytest

from memtomem.cli._db_lock import sqlite_file_uri as cli_sqlite_file_uri
from memtomem.config import IndexingConfig, StorageConfig
from memtomem.indexing import budget_audit, budget_migration
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import sqlite_file_uri


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (PureWindowsPath(r"C:\a\s.db"), r"C:\a\s.db"),
        (PureWindowsPath(r"\\srv\sh\x.db"), r"\\srv\sh\x.db"),
        (PureWindowsPath(r"\\localhost\sh\x.db"), r"\\localhost\sh\x.db"),
        (PureWindowsPath(r"\\?\C:\a\s.db"), r"\\?\C:\a\s.db"),
        (PureWindowsPath(r"\\?\UNC\srv\sh\x.db"), r"\\?\UNC\srv\sh\x.db"),
        (PureWindowsPath(r"\\.\C:\a\s.db"), r"\\.\C:\a\s.db"),
        ("/a/b.db", "/a/b.db"),
        ("//a/b.db", "//a/b.db"),
        ("/a/s #1 %23?&=é.db", "/a/s #1 %23?&=é.db"),
    ],
)
@pytest.mark.parametrize("mode", ["ro", "rw"])
def test_sqlite_file_uri_has_no_authority_and_round_trips(
    target: str | PureWindowsPath, expected: str, mode: str
) -> None:
    """Windows UNC and special spellings must not place a host in the URI authority."""
    uri = sqlite_file_uri(target, mode=mode)
    suffix = f"?mode={mode}"
    assert uri.startswith("file:")
    assert not uri.startswith("file://")
    assert uri.endswith(suffix)
    assert urlsplit(uri).netloc == ""
    assert unquote(uri[len("file:") : -len(suffix)]) == expected


@pytest.mark.parametrize(
    "resolved_target",
    [
        PureWindowsPath(r"\\srv\sh\x.db"),
        PureWindowsPath(r"\\localhost\sh\x.db"),
        PureWindowsPath(r"\\?\UNC\srv\sh\x.db"),
        PureWindowsPath(r"C:\a\s.db"),
    ],
)
def test_cli_sqlite_file_uri_resolves_and_omits_authority(resolved_target: PureWindowsPath) -> None:
    """``cli._db_lock.sqlite_file_uri`` keeps ``.resolve()`` while omitting URI authority."""
    fake_path = MagicMock(spec=Path)
    fake_path.resolve.return_value = resolved_target

    uri = cli_sqlite_file_uri(fake_path, mode="rw")
    fake_path.resolve.assert_called_once_with()
    assert uri.startswith("file:")
    assert not uri.startswith("file://")
    assert uri.endswith("?mode=rw")
    assert urlsplit(uri).netloc == ""
    assert unquote(uri[len("file:") : -len("?mode=rw")]) == str(resolved_target)


def test_cli_sqlite_file_uri_resolves_symlink_and_opens_real_db(tmp_path: Path) -> None:
    """A symlinked DB path resolves before encoding and opens via SQLite URI mode."""
    real_db = tmp_path / "real.db"
    conn = sqlite3.connect(real_db)
    conn.execute("CREATE TABLE items (v TEXT)")
    conn.execute("INSERT INTO items VALUES ('ok')")
    conn.commit()
    conn.close()

    link_db = tmp_path / "link.db"
    try:
        link_db.symlink_to(real_db)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    uri = cli_sqlite_file_uri(link_db, mode="ro")
    assert unquote(uri[len("file:") : -len("?mode=ro")]) == str(real_db.resolve())
    with sqlite3.connect(uri, uri=True) as ro:
        assert ro.execute("SELECT v FROM items").fetchall() == [("ok",)]


def _stub_token_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    class _StubBudget:
        fingerprint = "stub-tokenizer"
        body = 4096
        context = 512
        model = 8192

        def __init__(self, _config: object) -> None:
            pass

        def count(self, text: str, *, special: bool = False) -> int:
            return len(text.split())

    monkeypatch.setattr(budget_audit, "TokenBudget", _StubBudget)
    monkeypatch.setattr(budget_migration, "TokenBudget", _StubBudget)


@pytest.mark.skipif(sys.platform == "win32", reason="'?' is not legal in NTFS filenames")
async def test_audit_and_doctor_open_db_with_uri_delimiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only URI callers open DB filenames containing ``?``, ``#``, spaces, and Unicode."""
    from memtomem.cli.memory_doctor_cmd import (
        _open_readonly_db,
        _read_held_source_paths,
        _read_source_signals,
    )

    _stub_token_budget(monkeypatch)

    db_path = tmp_path / "store #1 ?&=é.db"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(db_path)), dimension=4)
    await backend.initialize()
    await backend.close()

    report = budget_audit.audit(db_path, IndexingConfig(memory_dirs=[]), set())
    assert report["total_chunks"] == 0

    assert _read_source_signals(db_path) == []
    assert _read_held_source_paths(db_path) == set()
    ro = _open_readonly_db(db_path)
    assert ro is not None
    ro.close()


async def test_all_uri_callers_pass_authority_free_uri(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit, budget migration, and doctor readers pass authority-free ``file:`` URIs."""
    from memtomem.cli import memory_doctor_cmd
    from memtomem.config import Mem2MemConfig

    db_path = tmp_path / "store.db"
    backend = SqliteBackend(StorageConfig(sqlite_path=str(db_path)), dimension=4)
    await backend.initialize()
    await backend.close()

    seen_uris: list[str] = []
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        if kwargs.get("uri") and isinstance(database, str):
            seen_uris.append(database)
        return real_connect(database, *args, **kwargs)

    _stub_token_budget(monkeypatch)
    monkeypatch.setattr(budget_audit.sqlite3, "connect", spy_connect)
    monkeypatch.setattr(budget_migration.sqlite3, "connect", spy_connect)
    monkeypatch.setattr(memory_doctor_cmd.sqlite3, "connect", spy_connect)

    cfg = Mem2MemConfig()
    cfg.storage.sqlite_path = db_path
    cfg.indexing.memory_dirs = []

    plan = budget_migration.make_plan(cfg, set())
    assert len(seen_uris) == 2  # audit + make_plan

    seen_uris.clear()
    # Stop apply_plan right after its mode=ro backup by making create_components fail.
    monkeypatch.setattr(
        "memtomem.runtime.components.create_components",
        MagicMock(side_effect=RuntimeError("stop-after-backup")),
    )
    with pytest.raises(RuntimeError, match="stop-after-backup"):
        await budget_migration.apply_plan(cfg, plan, tmp_path / "report.json")
    assert len(seen_uris) == 1

    memory_doctor_cmd._read_source_signals(db_path)
    memory_doctor_cmd._read_held_source_paths(db_path)
    ro = memory_doctor_cmd._open_readonly_db(db_path)
    assert ro is not None
    ro.close()
    memory_doctor_cmd._read_copy_groups(db_path)

    assert len(seen_uris) == 5
    for uri in seen_uris:
        assert uri.startswith("file:")
        assert not uri.startswith("file://")
        assert urlsplit(uri).netloc == ""
        assert uri.endswith("?mode=ro")
