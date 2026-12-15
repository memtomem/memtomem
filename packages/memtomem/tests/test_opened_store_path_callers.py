"""Regression tests for #4061: open-storage callers use the opened DB path.

After ``SqliteBackend.initialize()`` opens a database (possibly from a
relative ``storage.sqlite_path`` or a symlink), a later ``os.chdir`` or
symlink retarget must not send ``HealthWatchdog``, ``mm watchdog``,
instance registration, ``mem_status``, ``/api/bootstrap``, or
``/api/config`` to another directory's file.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from memtomem._instance_registry import store_digest_for
from memtomem.cli import watchdog_cmd
from memtomem.config import HealthWatchdogConfig, Mem2MemConfig, StorageConfig
from memtomem.server.context import AppContext
from memtomem.server.health_store import HealthSnapshot, HealthStore
from memtomem.server.health_watchdog import HealthWatchdog
from memtomem.server.tools import status_config
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import (
    open_storage_db_path,
    open_storage_identity_path,
)
from memtomem.web.app import _acquire_instance_registration_settled, create_app
from memtomem.web.routes.system import get_bootstrap_state
from memtomem.web.routes.system_config import get_config_defaults, get_config_endpoint


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Create ``home`` and ``elsewhere`` dirs and isolate HOME and runtime dir."""
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    fake_home = tmp_path / "user_home"
    runtime_dir = tmp_path / "runtime"
    home.mkdir()
    elsewhere.mkdir()
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("MEMTOMEM_RUNTIME_DIR", str(runtime_dir))
    return home, elsewhere


async def _open_relative_backend(
    home: Path,
    elsewhere: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[SqliteBackend, Mem2MemConfig, Path, Path]:
    """Initialize a relative store in ``home`` and chdir to ``elsewhere``."""
    monkeypatch.chdir(home)
    cfg = Mem2MemConfig()
    cfg.storage.sqlite_path = "rel.db"
    cfg.health_watchdog = HealthWatchdogConfig(enabled=True, heartbeat_interval_seconds=999.0)
    backend = SqliteBackend(cfg.storage, dimension=4)
    await backend.initialize()

    home_db = (home / "rel.db").resolve()
    elsewhere_db = elsewhere / "rel.db"
    elsewhere_db.write_bytes(b"")

    monkeypatch.chdir(elsewhere)
    return backend, cfg, home_db, elsewhere_db


@pytest.mark.asyncio
async def test_store_file_path_tracks_opened_file_across_chdir(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, elsewhere = isolated_env
    backend, _cfg, home_db, _elsewhere_db = await _open_relative_backend(
        home, elsewhere, monkeypatch
    )
    try:
        assert backend.store_file_path == home_db
        assert open_storage_db_path(backend, "rel.db") == home_db
        assert open_storage_identity_path(backend, "rel.db") == home_db
    finally:
        await backend.close()
    assert backend.store_file_path is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink semantics")
@pytest.mark.asyncio
async def test_store_file_path_survives_symlink_retarget(tmp_path: Path) -> None:
    """Identity uses SQLite's ``PRAGMA database_list`` target, not the repointed link."""
    real_a = tmp_path / "a.db"
    real_b = tmp_path / "b.db"
    sqlite3.connect(real_a).close()
    sqlite3.connect(real_b).close()
    link = tmp_path / "store.db"
    link.symlink_to(real_a)

    backend = SqliteBackend(StorageConfig(sqlite_path=str(link)), dimension=4)
    await backend.initialize()
    try:
        link.unlink()
        link.symlink_to(real_b)
        assert backend.db_path == link
        assert backend.store_file_path == real_a.resolve()
        assert open_storage_identity_path(backend, str(link)) == real_a.resolve()
    finally:
        await backend.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names cannot contain ':'")
@pytest.mark.asyncio
async def test_in_memory_store_never_stats_literal_memory_file(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _elsewhere = isolated_env
    monkeypatch.chdir(home)
    (home / ":memory:").write_bytes(b"unrelated")
    cfg = Mem2MemConfig()
    cfg.storage.sqlite_path = ":memory:"
    backend = SqliteBackend(cfg.storage, dimension=4)
    await backend.initialize()
    try:
        assert backend.store_file_path is None
        assert open_storage_db_path(backend, ":memory:") == Path(":memory:")
        assert open_storage_identity_path(backend, ":memory:") is None

        comp = SimpleNamespace(config=cfg, storage=backend)
        ctx = AppContext(config=cfg)
        await ctx._acquire_instance_registration(comp)  # type: ignore[arg-type]
        assert ctx._instance_registration is None

        reg, cancelled = await _acquire_instance_registration_settled(comp)  # type: ignore[arg-type]
        assert reg is None
        assert cancelled is None
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_health_watchdog_opens_the_backends_store_after_chdir(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, elsewhere = isolated_env
    backend, cfg, home_db, elsewhere_db = await _open_relative_backend(home, elsewhere, monkeypatch)
    try:
        fake_app = SimpleNamespace(config=cfg, storage=backend)
        wd = HealthWatchdog(fake_app, cfg.health_watchdog)  # type: ignore[arg-type]
        with patch("memtomem.server.health_watchdog.HEARTBEAT_CHECKS", []):
            await wd.start()
        try:
            assert wd._store is not None
            assert wd._store._db_path == home_db
        finally:
            await wd.stop()
        assert elsewhere_db.read_bytes() == b""
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_watchdog_cli_status_and_history_read_backends_store_after_chdir(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home, elsewhere = isolated_env
    backend, cfg, home_db, elsewhere_db = await _open_relative_backend(home, elsewhere, monkeypatch)
    try:
        store = HealthStore(home_db, max_snapshots=10)
        store.initialize()
        store.record(
            HealthSnapshot(
                tier="heartbeat",
                check_name="sqlite_connectivity",
                value={"ok": 1},
                status="ok",
                created_at=9_999_999_999.0,
            )
        )
        store.close()

        comp = SimpleNamespace(config=cfg, storage=backend)

        @asynccontextmanager
        async def fake_cli_components():
            yield comp

        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_cli_components)
        await watchdog_cmd._watchdog_status(as_json=True)
        status_out = capsys.readouterr().out
        assert "sqlite_connectivity" in status_out

        await watchdog_cmd._watchdog_history("sqlite_connectivity", hours=24.0)
        history_out = capsys.readouterr().out
        assert "History for 'sqlite_connectivity'" in history_out
        assert elsewhere_db.read_bytes() == b""
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_instance_registration_pins_opened_store_digest_after_chdir(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, elsewhere = isolated_env
    backend, cfg, home_db, elsewhere_db = await _open_relative_backend(home, elsewhere, monkeypatch)
    expected_digest = store_digest_for(home_db)
    wrong_digest = store_digest_for(elsewhere_db)
    assert expected_digest is not None
    assert wrong_digest is not None
    assert expected_digest != wrong_digest

    try:
        comp = SimpleNamespace(config=cfg, storage=backend)

        ctx = AppContext(config=cfg)
        await ctx._acquire_instance_registration(comp)  # type: ignore[arg-type]
        assert ctx._instance_registration is not None
        try:
            assert f"-{expected_digest}-" in ctx._instance_registration.path.name
        finally:
            ctx._instance_registration.cleanup()

        web_reg, cancelled = await _acquire_instance_registration_settled(comp)  # type: ignore[arg-type]
        assert cancelled is None
        assert web_reg is not None
        try:
            assert f"-{expected_digest}-" in web_reg.path.name
        finally:
            web_reg.cleanup()
    finally:
        await backend.close()


@pytest.mark.asyncio
async def test_status_and_web_routes_report_opened_store_after_chdir(
    isolated_env: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, elsewhere = isolated_env
    backend, cfg, home_db, _elsewhere_db = await _open_relative_backend(
        home, elsewhere, monkeypatch
    )
    try:
        app_ctx = MagicMock()
        app_ctx.config = cfg
        app_ctx.storage = backend
        app_ctx.bound_project_root = None
        app_ctx._watcher = None

        probed_paths: list[Path] = []

        def spy_collect(db_path: Path) -> None:
            probed_paths.append(db_path)
            return None

        monkeypatch.setattr(status_config, "_collect_concurrent_writers", spy_collect)
        report = await status_config.collect_status_report(app_ctx)
        assert report["config"]["db_path"] == str(home_db)
        assert probed_paths == [home_db]

        web_app = create_app(lifespan=None, mode="prod")
        web_app.state.config = cfg
        web_app.state.storage = backend
        web_app.state.startup_state = "ready"
        req = SimpleNamespace(app=web_app)

        boot = await get_bootstrap_state(req)  # type: ignore[arg-type]
        assert boot["db_path"] == str(home_db)

        conf_resp = await get_config_endpoint(
            req,  # type: ignore[arg-type]
            config=cfg,
            storage=backend,
            search_pipeline=None,
        )
        assert conf_resp.storage.sqlite_path == str(home_db)

        # Unopened comparand defaults keep resolving the configured spelling.
        defaults = await get_config_defaults()
        assert os.path.isabs(defaults.storage.sqlite_path)
    finally:
        await backend.close()
