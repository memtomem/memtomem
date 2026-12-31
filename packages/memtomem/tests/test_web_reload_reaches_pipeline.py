"""Search settings of a reloaded config reach the live search pipeline (#4622).

The real lifespan, index, pipeline and hot reload run on a keyword-only store.
Settings are read and changed over HTTP; searches call the live pipeline
directly. Only the file watcher is stubbed.
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

import memtomem.web.app as web_app
from helpers import set_home
from memtomem.server import component_factory
from memtomem.web import hot_reload

SHARED = {"search": "_config", "decay": "_decay_config", "mmr": "_mmr_config"}
KEPT = {
    "access": "_access_config",
    "query_expansion": "_expansion_config",
    "importance": "_importance_config",
    "entity_boost": "_entity_boost_config",
    "context_window": "_context_window_config",
    "session_summary": "_session_summary_config",
}


class _Server:
    def __init__(self, root: Path, watcher: MagicMock) -> None:
        self.path = root / ".memtomem" / "config.json"
        self.notes = root / "notes"
        self.watcher = watcher
        self.path.parent.mkdir()
        self.notes.mkdir()
        for i in range(12):
            text = f"# Note {i}\n\nzebra fact number {i} with enough words to stay a chunk\n"
            (self.notes / f"n{i}.md").write_text(text, encoding="utf-8")
        self._mtime = 0

    def write(self, **sections: object) -> None:
        """Replace the file, as another process would."""
        data = {
            "embedding": {"provider": "none", "model": "", "dimension": 0},
            "storage": {"sqlite_path": str(self.path.parent / "test.db")},
            "indexing": {"memory_dirs": [str(self.notes)], "auto_discover": False},
            **sections,
        }
        self.path.write_text(json.dumps(data), encoding="utf-8")
        # Keep a coarse filesystem clock from hiding the edit.
        self._mtime = max(self._mtime + 1_000_000_000, self.path.stat().st_mtime_ns)
        os.utime(self.path, ns=(self._mtime, self._mtime))


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Server:
    set_home(monkeypatch, tmp_path)
    for name in list(os.environ):
        if name.startswith("MEMTOMEM_"):
            monkeypatch.delenv(name)
    watcher = MagicMock(start=AsyncMock(), stop=AsyncMock(), reconfigure=AsyncMock())
    monkeypatch.setattr("memtomem.indexing.watcher.FileWatcher", lambda *a, **k: watcher)
    return _Server(tmp_path, watcher)


@asynccontextmanager
async def _serving(server: _Server):
    app = web_app.create_app(lifespan=None, mode="dev")
    app.state.csrf_enforce = False
    async with web_app._lifespan(app):
        await app.state.index_engine.index_path(server.notes)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield app, client


async def _hits(app) -> int:
    results, _stats = await app.state.search_pipeline.search("zebra")
    return len(results)


def _assert_shared(app) -> None:
    for section, attribute in SHARED.items():
        held = getattr(app.state.search_pipeline, attribute)
        assert held is getattr(app.state.config, section), section


async def test_an_outside_edit_and_a_patch_after_it_change_the_search(server: _Server) -> None:
    server.write()
    async with _serving(server) as (app, client):
        assert await _hits(app) == 10
        await client.patch("/api/config", json={"search": {"default_top_k": 5}})
        assert await _hits(app) == 5

        server.write(search={"default_top_k": 3})
        await client.get("/api/config")
        assert await _hits(app) == 3

        response = await client.patch("/api/config", json={"search": {"default_top_k": 7}})
        assert response.status_code == 200, response.text
        assert await _hits(app) == 7


async def test_a_reload_replaces_only_the_sections_it_is_meant_to(server: _Server) -> None:
    server.write()
    async with _serving(server) as (app, client):
        pipeline = app.state.search_pipeline
        kept = {attribute: getattr(pipeline, attribute) for attribute in KEPT.values()}
        # Its setter would replace the entry that running searches lease.
        rerank_entry = pipeline._rerank_entry

        server.write(
            search={"cache_ttl": 5.0},
            decay={"enabled": True},
            mmr={"enabled": True},
            access={"enabled": True},
        )
        await client.get("/api/config")

        assert app.state.config.access.enabled is True
        _assert_shared(app)
        assert pipeline._cache_ttl == 5.0
        for attribute, section in kept.items():
            assert getattr(pipeline, attribute) is section, attribute
        assert pipeline._rerank_entry is rerank_entry


async def test_a_reload_drops_cached_results_without_the_fanout(server: _Server) -> None:
    server.write()
    async with _serving(server) as (app, _client):
        pipeline = app.state.search_pipeline
        await pipeline.search("zebra")
        _results, stats = await pipeline.search("zebra")
        assert stats.cache_hit is True

        # Not part of the cache key, so only the invalidation can drop the entry.
        server.write(search={"system_namespace_prefixes": ["hidden:"]})
        assert await hot_reload.reload_if_stale(app) is True
        _results, stats = await pipeline.search("zebra")
        assert stats.cache_hit is False


async def test_overlapping_reloads_leave_the_pipeline_on_the_installed_config(
    server: _Server,
) -> None:
    server.write()
    async with _serving(server) as (app, _client):
        waiting, release = asyncio.Event(), asyncio.Event()

        async def reconfigure(_config) -> None:
            if not waiting.is_set():
                waiting.set()
                await release.wait()

        server.watcher.reconfigure = reconfigure
        server.write(search={"default_top_k": 3})
        first = asyncio.create_task(hot_reload.reload_if_stale(app))
        await asyncio.wait_for(waiting.wait(), 10)
        # The first reload still waits, and the pipeline already follows it.
        assert await _hits(app) == 3

        server.write(search={"default_top_k": 4})
        assert await hot_reload.reload_if_stale(app) is True
        release.set()
        await first

        _assert_shared(app)
        assert await _hits(app) == 4


async def test_an_edit_during_startup_reaches_the_pipeline(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.write()
    real_create = component_factory.create_components

    async def create(*args, **kwargs):
        comp = await real_create(*args, **kwargs)
        server.write(search={"default_top_k": 3})
        return comp

    monkeypatch.setattr(component_factory, "create_components", create)
    async with _serving(server) as (app, client):
        await client.get("/api/config")
        assert await _hits(app) == 3
