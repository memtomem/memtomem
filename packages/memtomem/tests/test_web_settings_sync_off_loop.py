"""``GET /api/settings-sync`` reads the settings tiers off the event loop (#3680).

The route compares the canonical and target hooks, checks the other tiers for
duplicates and, since #2644, probes every tier for a settings file no check
could read. Run on the loop thread, a tier on a slow mount could hold every
other request to the server behind it.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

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
