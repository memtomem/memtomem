"""The settings-sync routes read the settings tiers off the event loop.

``GET /api/settings-sync`` (#3680) compares the canonical and target hooks,
checks the other tiers for duplicates and, since #2644, probes every tier for a
settings file no check could read. The sync POSTs (#3781), the settings phase of
``/context/sync-all`` included, scan the other tiers for duplicates before they
merge. Run on the loop thread, a tier on a slow mount could hold every other
request to the server behind it.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.context import _abandon, _host_homes
from memtomem.context.settings import CANONICAL_SETTINGS_FILE
from memtomem.web.app import create_app
from memtomem.web.routes import settings_sync

from .helpers import set_home

_READERS = ("_compare_hooks", "detect_duplicate_tiers", "find_unscanned_settings_files")

#: The whole report for this fixture: a canonical hook and no target file, so
#: no ``error`` key.
_RESPONSE_KEYS = {
    "canonical_path",
    "target_path",
    "canonical_mtime_ns",
    "target_mtime_ns",
    "hooks",
    "target_hooks",
    "matcher_warnings",
    "status",
    "target_scope",
    "duplicate_tier_warnings",
    "unscanned_settings",
}


@pytest.fixture
def project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    set_home(monkeypatch, home)
    root = tmp_path / "project"
    (root / ".git").mkdir(parents=True)
    (root / ".claude").mkdir()
    hooks = {
        "PostToolUse": [
            {
                "matcher": "Edit|Write",
                "hooks": [{"type": "command", "command": "mm session start", "timeout": 5000}],
            }
        ]
    }
    canonical = root / CANONICAL_SETTINGS_FILE
    canonical.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
    return root


@pytest.fixture
async def client(project_root: Path):
    from memtomem.config import Mem2MemConfig

    app = create_app(lifespan=None, mode="dev")
    app.state.project_root = project_root
    app.state.storage = AsyncMock()
    app.state.config = Mem2MemConfig()
    app.state.search_pipeline = None
    app.state.index_engine = None
    app.state.embedder = None
    app.state.dedup_scanner = None
    app.state.last_reload_error = None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def _on_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@pytest.mark.parametrize("route", ["/api/settings-sync", "/api/context/settings"])
@pytest.mark.parametrize("target_scope", ["project_shared", "user"])
async def test_get_reads_settings_off_the_event_loop(
    client, monkeypatch: pytest.MonkeyPatch, route: str, target_scope: str
) -> None:
    seen: dict[str, list[tuple[bool, int]]] = {name: [] for name in _READERS}

    def _record(name: str):
        real = getattr(settings_sync, name)

        def wrapper(*args, **kwargs):
            seen[name].append((_on_loop(), threading.get_ident()))
            return real(*args, **kwargs)

        return wrapper

    for name in _READERS:
        monkeypatch.setattr(settings_sync, name, _record(name))
    loop_thread = threading.get_ident()

    response = await client.get(f"{route}?target_scope={target_scope}")

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["target_scope"] == target_scope
    assert set(data) == _RESPONSE_KEYS, data
    assert data["status"] == "out_of_sync", data
    for name in _READERS:
        assert seen[name], f"{name} was never called"
        for on_loop, ident in seen[name]:
            assert not on_loop, f"{name} ran on the event loop"
            assert ident != loop_thread, f"{name} ran on the request loop's thread"


@pytest.mark.parametrize(
    "route",
    ["/api/settings-sync", "/api/context/settings/sync", "/api/context/sync-all"],
)
async def test_post_scans_duplicate_tiers_off_the_event_loop(
    client, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    events: list[str] = []
    scans: list[tuple[bool, int]] = []
    pins: dict[str, _host_homes.HostHomes | None] = {}
    abandon: dict[str, object] = {}
    real_scan = settings_sync.detect_duplicate_tiers
    real_generate = settings_sync.generate_all_settings

    def _scan(*args, **kwargs):
        scans.append((_on_loop(), threading.get_ident()))
        pins["scan"] = _host_homes._pinned_homes.get()
        abandon["scan"] = _abandon._sync_abandoned.get()
        found = real_scan(*args, **kwargs)
        events.append("scan returned")
        return found

    def _generate(*args, **kwargs):
        events.append("engine entered")
        pins["engine"] = _host_homes._pinned_homes.get()
        abandon["engine"] = _abandon._sync_abandoned.get()
        return real_generate(*args, **kwargs)

    monkeypatch.setattr(settings_sync, "detect_duplicate_tiers", _scan)
    monkeypatch.setattr(settings_sync, "generate_all_settings", _generate)
    loop_thread = threading.get_ident()

    response = await client.post(route)

    assert response.status_code == 200, response.text
    data = response.json()
    if route.endswith("/sync-all"):
        (settings,) = [phase for phase in data["phases"] if phase["type"] == "settings"]
        assert settings["status"] == "ok", settings
    else:
        assert "duplicate_tier_warnings" in data, data
    # The warning describes the state before this request's write (ADR-0010 §4).
    assert events == ["scan returned", "engine entered"]
    ((on_loop, ident),) = scans
    assert not on_loop, "detect_duplicate_tiers ran on the event loop"
    assert ident != loop_thread, "detect_duplicate_tiers ran on the request loop's thread"
    # Both hand-offs sit inside one host-home pin and one abandonment scope.
    assert pins["scan"] is not None
    assert pins["scan"] is pins["engine"]
    assert abandon["scan"] is not None
    assert abandon["scan"] is abandon["engine"]


async def test_cancel_during_the_duplicate_scan_dispatches_no_engine(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that gives up mid-scan must not have the merge run behind it.

    The scan is a hand-off of its own, awaited before the merge is dispatched,
    so cancelling the caller while the scan is pending (the route's
    ``asyncio.timeout`` cancels the same way) dispatches nothing more, even
    once the scan finishes. No thread runs: ``asyncio.to_thread`` is replaced
    by one that records what it was given and holds the scan on an
    ``asyncio.Event``. A single callable that scanned and then merged, a scan
    back on the loop, or work shielded from the caller's cancellation submits
    something other than the scan alone.
    """
    submitted: list[object] = []
    scan_pending = asyncio.Event()
    release_scan = asyncio.Event()

    def _scan(*args, **kwargs):
        return []

    def _engine(*args, **kwargs):
        return {}

    async def _held_to_thread(func, /, *args, **kwargs):
        submitted.append(func)
        if func is _scan:
            scan_pending.set()
            await release_scan.wait()
        return func(*args, **kwargs)

    monkeypatch.setattr(settings_sync, "detect_duplicate_tiers", _scan)
    monkeypatch.setattr(settings_sync, "generate_all_settings", _engine)
    monkeypatch.setattr(asyncio, "to_thread", _held_to_thread)

    task = asyncio.create_task(settings_sync._sync_settings_core(project_root, "project_shared"))
    await asyncio.wait_for(scan_pending.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Let anything that outlived the caller run to completion before judging.
    release_scan.set()
    for _ in range(20):
        await asyncio.sleep(0)

    assert submitted == [_scan]
