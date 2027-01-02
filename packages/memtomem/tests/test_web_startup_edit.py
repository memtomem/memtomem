"""An edit of the config files saved while the web server starts is kept (#4617).

The real lifespan, store, hot reload and routes run over HTTP. Only the moment
of the edit is controlled, and the file watcher is stubbed.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

import memtomem.config as config_module
import memtomem.config_signature as config_signature
import memtomem.web.app as web_app
from helpers import set_home
from memtomem.server import component_factory

REJECTED_RERANK = {"enabled": False, "min_pool": 100, "max_pool": 10}


class _Home:
    def __init__(self, root: Path) -> None:
        self.path = root / ".memtomem" / "config.json"
        self.fragment = root / ".memtomem" / "config.d" / "search.json"
        self.first, self.added = root / "first", root / "added"
        self.provider = root / ".codex" / "memories"
        for directory in (self.fragment.parent, self.first, self.added, self.provider):
            directory.mkdir(parents=True)

    def write(self, *, migrates: bool = False, **sections: object) -> None:
        data = {
            "embedding": {"provider": "none", "model": "", "dimension": 0},
            "storage": {"sqlite_path": str(self.path.parent / "test.db")},
            "indexing": {"memory_dirs": [str(self.first)], "auto_discover": migrates},
            **sections,
        }
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def disk(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def dirs(self) -> list[Path]:
        return [Path(p).expanduser().resolve() for p in self.disk()["indexing"]["memory_dirs"]]

    def edit_override(self) -> None:
        before = self.path.stat().st_mtime_ns
        data = self.disk()
        data["indexing"]["memory_dirs"].append(str(self.added))
        data["search"] = {"rrf_k": 7}
        self.path.write_text(json.dumps(data), encoding="utf-8")
        _move_mtime(self.path, before)

    def edit_fragment(self) -> None:
        before = self.fragment.stat().st_mtime_ns
        self.fragment.write_text(json.dumps({"search": {"rrf_k": 7}}), encoding="utf-8")
        _move_mtime(self.fragment, before)


def _move_mtime(path: Path, before: int) -> None:
    """Keep a coarse filesystem clock from hiding the edit."""
    os.utime(path, ns=(before + 1_000_000_000, before + 1_000_000_000))


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Home:
    set_home(monkeypatch, tmp_path)
    for name in list(os.environ):
        if name.startswith("MEMTOMEM_"):
            monkeypatch.delenv(name)
    made = _Home(tmp_path)
    made.fragment.write_text(json.dumps({"search": {"rrf_k": 50}}), encoding="utf-8")
    watcher = MagicMock(start=AsyncMock(), stop=AsyncMock(), reconfigure=AsyncMock())
    monkeypatch.setattr("memtomem.indexing.watcher.FileWatcher", lambda *a, **k: watcher)
    return made


def _edit_at(monkeypatch: pytest.MonkeyPatch, moment: str, edit: Callable[[], None]) -> list[str]:
    """Run *edit* right after the config load, or once every component is built."""
    done: list[str] = []

    def run() -> None:
        edit()
        done.append(moment)

    if moment == "after the load":
        real_build = config_signature.build_fresh_config

        def build(**kwargs):
            config = real_build(**kwargs)
            if kwargs.get("migrate") is True:
                run()
            return config

        monkeypatch.setattr(config_signature, "build_fresh_config", build)
    else:
        real_create = component_factory.create_components

        async def create(*args, **kwargs):
            comp = await real_create(*args, **kwargs)
            run()
            return comp

        monkeypatch.setattr(component_factory, "create_components", create)
    return done


@asynccontextmanager
async def _serving():
    app = web_app.create_app(lifespan=None, mode="dev")
    app.state.csrf_enforce = False
    async with web_app._lifespan(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield app, client


MOMENTS = ["after the load", "after create_components"]


@pytest.mark.parametrize("migrates", [False, True], ids=["migrated", "migrates"])
@pytest.mark.parametrize("moment", MOMENTS)
async def test_an_edit_of_config_json_during_startup_is_loaded_and_kept(
    home: _Home, monkeypatch: pytest.MonkeyPatch, moment: str, migrates: bool
) -> None:
    home.write(migrates=migrates)
    done = _edit_at(monkeypatch, moment, home.edit_override)
    async with _serving() as (app, client):
        assert done == [moment]
        # A save as the first request: nothing else gives the edit a chance to load.
        response = await client.post("/api/config/save")
        assert response.status_code == 200, response.text
        assert app.state.config.search.rrf_k == 7

    provider = [home.provider.resolve()] if migrates else []
    assert home.dirs() == [home.first.resolve(), *provider, home.added.resolve()]
    assert home.disk()["search"] == {"rrf_k": 7}


@pytest.mark.parametrize("migrates", [False, True], ids=["migrated", "migrates"])
@pytest.mark.parametrize("moment", MOMENTS)
async def test_an_edit_of_a_fragment_during_startup_is_loaded(
    home: _Home, monkeypatch: pytest.MonkeyPatch, moment: str, migrates: bool
) -> None:
    home.write(migrates=migrates)
    done = _edit_at(monkeypatch, moment, home.edit_fragment)
    async with _serving() as (app, client):
        assert done == [moment]
        assert app.state.config.search.rrf_k == 50
        response = await client.get("/api/config")
        assert response.json()["search"]["rrf_k"] == 7
        response = await client.post("/api/config/save")
        assert response.status_code == 200, response.text

    # The old value was not saved over the fragment's.
    assert "rrf_k" not in home.disk().get("search", {})


@pytest.mark.parametrize("migrates", [False, True], ids=["migrated", "migrates"])
async def test_startup_without_an_edit_causes_no_reload(home: _Home, migrates: bool) -> None:
    """The migration's own write is not an edit.

    A reload is strict, so with a section that startup only reports it would
    fail and block an unrelated save.
    """
    home.write(migrates=migrates, rerank=REJECTED_RERANK)
    async with _serving() as (app, client):
        assert (home.provider.resolve() in home.dirs()) is migrates
        loaded = app.state.config
        response = await client.get("/api/config")
        assert response.json()["config_reload_error"] is None
        response = await client.patch("/api/config?persist=true", json={"search": {"rrf_k": 88}})
        assert response.status_code == 200, response.text
        assert app.state.config is loaded
        assert app.state.search_pipeline._config.rrf_k == 88

    assert home.disk()["rerank"] == REJECTED_RERANK
    assert home.disk()["search"] == {"rrf_k": 88}


def test_a_migrated_config_knows_the_mtime_of_its_own_write(home: _Home) -> None:
    home.write(migrates=True)
    config = config_signature.build_fresh_config(migrate=True)
    assert config._migration_mtime_ns == home.path.stat().st_mtime_ns

    again = config_signature.build_fresh_config(migrate=True)
    assert again._migration_mtime_ns is None


def test_a_migration_that_was_not_saved_records_no_mtime(
    home: _Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    home.write(migrates=True)
    monkeypatch.setattr(config_module, "_atomic_write_json", MagicMock(side_effect=OSError("full")))
    config = config_signature.build_fresh_config(migrate=True)
    assert config.indexing.auto_discover is False
    assert config._migration_mtime_ns is None


def test_the_reported_mtime_is_not_that_of_a_later_edit(
    home: _Home, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_replace = os.replace

    def replace_then_edit(src, dst) -> None:
        real_replace(src, dst)
        _move_mtime(Path(dst), Path(dst).stat().st_mtime_ns)

    monkeypatch.setattr(os, "replace", replace_then_edit)
    written = config_module._atomic_write_json(home.path, {})
    assert written == home.path.stat().st_mtime_ns - 1_000_000_000
