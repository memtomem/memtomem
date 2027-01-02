"""A config reload brings the live reranker and ONNX batch size in line (#4624).

The real lifespan, index, pipeline and hot reload run on a keyword-only store.
Only the file watcher and the reranker factory are stubbed: the factory
returns rerankers that count their calls, loads and closes, and it records
whether a reranker was in use at the moment it was called.

The last part covers what ``GET /api/config``, the inference endpoint list and
the model readiness report about the reranker in use, and the last two also about
the embedder and the LLM client, which a reload does not replace (#4646).

``GET /api/config`` catches what a reload raises, so a test that needs to know
how a reload ended awaits ``reload_if_stale`` itself.

Every gate, blocked load and task a test starts goes through ``_Server``, which
releases and settles them before the lifespan ends: the pipeline's shutdown
waits for a close that a test left blocked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from collections.abc import Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import memtomem.search.reranker.factory as reranker_factory
import memtomem.web.app as web_app
from helpers import set_home
from memtomem.config import RerankConfig, SearchConfig
from memtomem.inference_endpoints import rerank_provider_is_local
from memtomem.search.pipeline import SearchPipeline
from memtomem.web import hot_reload

COHERE = {"enabled": True, "provider": "cohere", "model": "remote-1", "api_key": "k1"}
LOCAL = {"enabled": True, "provider": "fastembed", "model": "local-1"}
OFF = {"enabled": False}
WAIT_S = 10


class _Reranker:
    """A remote reranker: nothing to load."""

    def __init__(self, config: RerankConfig) -> None:
        self.config = config
        self.calls = 0
        self.closes = 0
        self.hold: asyncio.Event | None = None
        self.holding = asyncio.Event()
        self.close_gate: asyncio.Event | None = None
        self.closing = asyncio.Event()

    async def rerank(self, query, results, top_k):
        self.calls += 1
        if self.hold is not None:
            self.holding.set()
            await self.hold.wait()
        return results[:top_k]

    async def close(self) -> None:
        self.closing.set()
        if self.close_gate is not None:
            await self.close_gate.wait()
        self.closes += 1


class _Load:
    """A model load on a worker thread that waits until the test lets it go."""

    def __init__(self, *, then_raise: bool = False) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.left = threading.Event()
        self.timed_out = False
        self._then_raise = then_raise

    def __call__(self) -> None:
        self.started.set()
        try:
            if not self.release.wait(WAIT_S):
                self.timed_out = True
                raise TimeoutError("the test never released the load")
            if self._then_raise:
                raise ImportError("model boom")
        finally:
            self.left.set()

    async def wait_started(self) -> None:
        assert await asyncio.to_thread(self.started.wait, WAIT_S)

    async def finish(self) -> None:
        """Let the load go, wait for its thread to leave, and check it was not the timeout."""
        self.release.set()
        assert await asyncio.to_thread(self.left.wait, WAIT_S)
        assert not self.timed_out


class _LocalReranker(_Reranker):
    """A local reranker: the reload loads its model on a worker thread."""

    def __init__(self, config: RerankConfig, load: Any) -> None:
        super().__init__(config)
        self.loads = 0
        self._load = load

    def _get_model(self) -> None:
        self.loads += 1
        if self._load is not None:
            self._load()


class _Factory:
    """Stands in for ``create_reranker``."""

    def __init__(self) -> None:
        self.pipeline: SearchPipeline | None = None
        self.models: list[str] = []
        self.saw_active: list[bool | None] = []
        self.built: list[_Reranker] = []
        self.loads: dict[str, Any] = {}
        self.refused: set[str] = set()
        self.empty: set[str] = set()

    def __call__(self, config: RerankConfig) -> _Reranker | None:
        if not config.enabled:
            return None
        self.models.append(config.model)
        self.saw_active.append(None if self.pipeline is None else self.pipeline.rerank_active)
        if config.model in self.refused:
            raise RuntimeError("factory boom")
        if config.model in self.empty:
            return None
        reranker: _Reranker
        if rerank_provider_is_local(config.provider):
            reranker = _LocalReranker(config, self.loads.get(config.model))
        else:
            reranker = _Reranker(config)
        self.built.append(reranker)
        return reranker

    def last(self, model: str) -> _Reranker:
        (*_, reranker) = [r for r in self.built if r.config.model == model]
        return reranker


class _Server:
    def __init__(self, root: Path, watcher: MagicMock, factory: _Factory) -> None:
        self.path = root / ".memtomem" / "config.json"
        self.notes = root / "notes"
        self.watcher = watcher
        self.factory = factory
        self.path.parent.mkdir()
        self.notes.mkdir()
        for i in range(12):
            text = f"# Note {i}\n\nzebra fact number {i} with enough words to stay a chunk\n"
            (self.notes / f"n{i}.md").write_text(text, encoding="utf-8")
        self._mtime = 0
        self._gates: list[asyncio.Event] = []
        self._loads: list[_Load] = []
        self._tasks: list[asyncio.Task[Any]] = []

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

    def gate(self) -> asyncio.Event:
        gate = asyncio.Event()
        self._gates.append(gate)
        return gate

    def blocked_load(self, model: str, *, then_raise: bool = False) -> _Load:
        load = _Load(then_raise=then_raise)
        self._loads.append(load)
        self.factory.loads[model] = load
        return load

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.append(task)
        return task

    async def settle(self) -> None:
        """Release what a test still holds, so that a failed test ends instead of hanging."""
        for gate in self._gates:
            gate.set()
        for load in self._loads:
            load.release.set()
        for task in self._tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for load in self._loads:
            if load.started.is_set():
                await asyncio.to_thread(load.left.wait, WAIT_S)

    def fail_watcher_once(self) -> list[int]:
        calls: list[int] = []

        async def reconfigure(_config) -> None:
            calls.append(1)
            if len(calls) == 1:
                raise OSError("watcher boom")

        self.watcher.reconfigure = reconfigure
        return calls

    def gate_watcher_once(self) -> tuple[asyncio.Event, asyncio.Event]:
        waiting, release = asyncio.Event(), self.gate()

        async def reconfigure(_config) -> None:
            if not waiting.is_set():
                waiting.set()
                await release.wait()

        self.watcher.reconfigure = reconfigure
        return waiting, release


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Server:
    set_home(monkeypatch, tmp_path)
    for name in list(os.environ):
        if name.startswith("MEMTOMEM_"):
            monkeypatch.delenv(name)
    watcher = MagicMock(start=AsyncMock(), stop=AsyncMock(), reconfigure=AsyncMock())
    monkeypatch.setattr("memtomem.indexing.watcher.FileWatcher", lambda *a, **k: watcher)
    factory = _Factory()
    monkeypatch.setattr(reranker_factory, "create_reranker", factory)
    return _Server(tmp_path, watcher, factory)


@asynccontextmanager
async def _serving(server: _Server, *, index: bool = True):
    app = web_app.create_app(lifespan=None, mode="dev")
    app.state.csrf_enforce = False
    async with web_app._lifespan(app):
        server.factory.pipeline = app.state.search_pipeline
        if index:
            await app.state.index_engine.index_path(server.notes)
        try:
            yield app
        finally:
            await server.settle()


async def _reload(app) -> bool:
    return await hot_reload.reload_if_stale(
        app, storage=app.state.storage, search_pipeline=app.state.search_pipeline
    )


async def _search(app, query: str) -> int:
    """Search with a query not used before in the test, so no cached result answers."""
    results, _stats = await app.state.search_pipeline.search(query)
    return len(results)


def _live(app) -> Any:
    pipeline = app.state.search_pipeline
    return pipeline._reranker if pipeline.rerank_active else None


async def _settle() -> None:
    """Let the tasks that a swap or a lease release scheduled run."""
    for _ in range(5):
        await asyncio.sleep(0)


def _refuse() -> None:
    raise ImportError("model boom")


class _Embedder:
    def __init__(self, batch: int) -> None:
        self.batch = batch

    def set_onnx_batch_size(self, value: int) -> None:
        self.batch = value


def _embedding(batch: int) -> dict[str, object]:
    return {"provider": "none", "model": "", "dimension": 0, "onnx_batch_size": batch}


# -- a failed watcher update, then the retry --------------------------------


async def test_a_reranker_turned_off_is_off_after_the_retry(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        first = _live(app)
        assert first is not None
        signature = app.state.config_signature
        calls = server.fail_watcher_once()

        server.write(rerank={**COHERE, **OFF})
        with pytest.raises(OSError, match="watcher boom"):
            await _reload(app)
        # The failed attempt installed the config and nothing else.
        assert app.state.config.rerank.enabled is False
        assert app.state.config_signature == signature
        assert _live(app) is first
        assert calls == [1]

        assert await _reload(app) is True
        assert _live(app) is None
        await _search(app, "zebra")
        assert first.calls == 0
        assert first.closes == 1


async def test_a_changed_model_is_live_after_the_retry(server: _Server) -> None:
    server.write(rerank=LOCAL)
    async with _serving(server) as app:
        first = _live(app)
        signature = app.state.config_signature
        calls = server.fail_watcher_once()

        server.write(rerank={**LOCAL, "model": "local-2"})
        with pytest.raises(OSError, match="watcher boom"):
            await _reload(app)
        assert app.state.config.rerank.model == "local-2"
        assert app.state.config_signature == signature
        assert _live(app) is first
        assert calls == [1]

        assert await _reload(app) is True
        assert _live(app) is server.factory.last("local-2")
        assert first.closes == 1


async def test_a_changed_batch_size_is_live_after_the_retry(server: _Server) -> None:
    server.write(embedding=_embedding(8))
    async with _serving(server) as app:
        embedder = app.state.embedder = _Embedder(8)
        signature = app.state.config_signature
        calls = server.fail_watcher_once()

        server.write(embedding=_embedding(16))
        with pytest.raises(OSError, match="watcher boom"):
            await _reload(app)
        assert app.state.config.embedding.onnx_batch_size == 16
        assert app.state.config_signature == signature
        assert embedder.batch == 8
        assert calls == [1]

        assert await _reload(app) is True
        assert embedder.batch == 16


async def test_a_reload_that_ran_late_keeps_the_newer_batch_size(server: _Server) -> None:
    server.write(embedding=_embedding(8))
    async with _serving(server) as app:
        embedder = app.state.embedder = _Embedder(8)
        waiting, release = server.gate_watcher_once()

        server.write(embedding=_embedding(16))
        first = server.spawn(_reload(app))
        await asyncio.wait_for(waiting.wait(), WAIT_S)
        server.write(embedding=_embedding(32))
        assert await _reload(app) is True
        assert embedder.batch == 32

        release.set()
        assert await first is True
        assert embedder.batch == 32


# -- a remote reranker goes first --------------------------------------------


async def test_a_remote_reranker_is_off_while_its_replacement_loads(server: _Server) -> None:
    server.write(rerank=COHERE)
    load = server.blocked_load("local-1")
    async with _serving(server) as app:
        remote = _live(app)

        server.write(rerank=LOCAL)
        reload = server.spawn(_reload(app))
        await load.wait_started()

        assert _live(app) is None
        await _search(app, "zebra")
        assert remote.calls == 0
        assert remote.closes == 1
        assert server.factory.saw_active[-1] is False

        await load.finish()
        assert await reload is True
        assert _live(app) is server.factory.last("local-1")


async def test_a_remote_reranker_stays_off_when_the_replacement_cannot_load(
    server: _Server,
) -> None:
    server.write(rerank=COHERE)
    server.factory.loads["local-1"] = _refuse
    async with _serving(server) as app:
        remote = _live(app)

        server.write(rerank=LOCAL)
        assert await _reload(app) is True

        candidate = server.factory.last("local-1")
        assert candidate.loads == 1
        assert candidate.closes == 1
        assert remote.closes == 1
        assert _live(app) is None

        # A config that loads is installed from the off state.
        server.write(rerank={**LOCAL, "model": "local-2"})
        assert await _reload(app) is True
        assert _live(app) is server.factory.last("local-2")


async def test_a_remote_reranker_is_off_before_the_factory_runs(server: _Server) -> None:
    server.write(rerank=COHERE)
    server.factory.refused.add("local-1")
    async with _serving(server) as app:
        remote = _live(app)
        built = len(server.factory.built)

        server.write(rerank=LOCAL)
        assert await _reload(app) is True

        assert server.factory.models.count("local-1") == 1
        assert server.factory.saw_active[-1] is False
        assert len(server.factory.built) == built
        assert remote.closes == 1
        assert _live(app) is None


async def test_a_cancelled_reload_leaves_the_remote_reranker_off(server: _Server) -> None:
    server.write(rerank=COHERE)
    load = server.blocked_load("local-1")
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        reload = server.spawn(_reload(app))
        await load.wait_started()

        reload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reload
        assert _live(app) is None

        await load.finish()
        assert _live(app) is None


async def test_a_search_that_starts_during_the_load_skips_a_leased_remote_reranker(
    server: _Server,
) -> None:
    server.write(rerank=COHERE)
    load = server.blocked_load("local-1")
    async with _serving(server) as app:
        remote = _live(app)
        remote.hold = server.gate()
        held = server.spawn(_search(app, "zebra"))
        await asyncio.wait_for(remote.holding.wait(), WAIT_S)

        server.write(rerank=LOCAL)
        reload = server.spawn(_reload(app))
        await load.wait_started()

        # The first search still holds the remote reranker; a new one gets none.
        assert _live(app) is None
        await _search(app, "fact")
        assert remote.calls == 1
        assert remote.closes == 0

        await load.finish()
        assert await reload is True
        assert _live(app) is server.factory.last("local-1")
        assert remote.closes == 0

        remote.hold.set()
        await held
        await _settle()
        assert remote.closes == 1


async def test_another_remote_setting_replaces_the_instance(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        remote = _live(app)

        server.write(rerank={**COHERE, "model": "remote-2"})
        assert await _reload(app) is True

        assert _live(app) is server.factory.last("remote-2")
        assert remote.closes == 1
        assert server.factory.saw_active[-1] is False


async def test_a_changed_api_key_replaces_the_instance(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        remote = _live(app)

        server.write(rerank={**COHERE, "api_key": "k2"})
        assert await _reload(app) is True

        assert _live(app) is not remote
        assert _live(app).config.api_key == "k2"
        assert remote.closes == 1


# -- one load per change ------------------------------------------------------


@pytest.mark.parametrize("first", [COHERE, {**LOCAL, "model": "local-0"}], ids=["remote", "local"])
async def test_unrelated_edits_during_a_load_start_no_second_one(
    server: _Server, first: dict[str, object]
) -> None:
    server.write(rerank=first)
    load = server.blocked_load("local-1")
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        reload = server.spawn(_reload(app))
        await load.wait_started()

        for top_k in (3, 4, 5):
            server.write(rerank=LOCAL, search={"default_top_k": top_k})
            # A reload that took the change on again would wait for its own load.
            assert await asyncio.wait_for(_reload(app), WAIT_S / 2) is True
        assert server.factory.models.count("local-1") == 1

        await load.finish()
        assert await reload is True
        candidate = server.factory.last("local-1")
        assert _live(app) is candidate
        assert candidate.loads == 1
        assert candidate.closes == 0
        assert await _search(app, "zebra") == 5


async def _swap_without_reload(
    app, factory: _Factory, rerank: dict[str, object]
) -> _Reranker | None:
    """Change the installed config and the live reranker together, without a reload.

    These are the steps of the PATCH route. That route accepts only
    ``enabled`` and the pool sizes; this helper can set up other states too.
    """
    section = RerankConfig(**rerank)
    reranker = factory(section)
    app.state.config.rerank = section
    await app.state.search_pipeline.swap_reranker(reranker, section if reranker else None)
    return reranker


async def test_a_remote_reranker_swapped_in_during_a_load_is_turned_off_by_the_next_edit(
    server: _Server,
) -> None:
    server.write(rerank={**LOCAL, "model": "local-0"})
    load = server.blocked_load("local-1")
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        first = server.spawn(_reload(app))
        await load.wait_started()
        remote = await _swap_without_reload(app, server.factory, COHERE)
        assert remote is not None and _live(app) is remote

        again = server.blocked_load("local-1")
        server.write(rerank=LOCAL, search={"default_top_k": 3})
        second = server.spawn(_reload(app))
        await again.wait_started()
        assert _live(app) is None
        assert remote.closes == 1

        await load.finish()
        await again.finish()
        assert await first is True
        assert await second is True
        assert _live(app).config.model == "local-1"


@pytest.mark.parametrize("how", ["saved", "failed_reload"])
async def test_a_stuck_load_does_not_block_its_settings(server: _Server, how: str) -> None:
    """Reranking is turned off without a reload that reaches the reranker, then on again."""
    server.write(rerank={**LOCAL, "model": "local-0"})
    stuck = server.blocked_load("local-1")
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        server.spawn(_reload(app))
        await stuck.wait_started()
        if how == "saved":
            await _swap_without_reload(app, server.factory, {**LOCAL, **OFF})
        else:
            server.fail_watcher_once()
            server.write(rerank={**LOCAL, **OFF})
            with pytest.raises(OSError, match="watcher boom"):
                await _reload(app)

        server.factory.loads.clear()
        server.write(rerank=LOCAL, search={"default_top_k": 3})
        assert await asyncio.wait_for(_reload(app), WAIT_S / 2) is True
        assert _live(app) is server.factory.last("local-1")
        assert server.factory.models.count("local-1") == 2


async def test_an_unrelated_edit_during_the_remote_close_builds_nothing_more(
    server: _Server,
) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        remote = _live(app)
        remote.close_gate = server.gate()
        server.write(rerank=LOCAL)
        first = server.spawn(_reload(app))
        await asyncio.wait_for(remote.closing.wait(), WAIT_S)

        server.write(rerank=LOCAL, search={"default_top_k": 3})
        assert await _reload(app) is True
        remote.close_gate.set()
        assert await first is True
        assert server.factory.models.count("local-1") == 1
        assert _live(app) is server.factory.last("local-1")


async def test_a_remote_change_cancelled_during_the_close_waits_for_a_rerank_edit(
    server: _Server,
) -> None:
    changed = {**COHERE, "model": "remote-2"}
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        remote = _live(app)
        remote.close_gate = server.gate()
        server.write(rerank=changed)
        reload = server.spawn(_reload(app))
        await asyncio.wait_for(remote.closing.wait(), WAIT_S)
        reload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reload
        assert _live(app) is None
        remote.close_gate.set()

        server.write(rerank=changed, search={"default_top_k": 3})
        assert await _reload(app) is True
        assert _live(app) is None

        server.write(rerank={**changed, "api_key": "k2"})
        assert await _reload(app) is True
        assert _live(app) is server.factory.last("remote-2")


async def test_turning_the_reranker_off_and_on_starts_a_new_load(server: _Server) -> None:
    """A load that never ends must not keep its settings from being loaded again."""
    server.write(rerank={**LOCAL, **OFF})
    stuck = server.blocked_load("local-1")
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        first = server.spawn(_reload(app))
        await stuck.wait_started()
        server.write(rerank={**LOCAL, **OFF})
        assert await _reload(app) is True

        again = server.blocked_load("local-1")
        server.write(rerank=LOCAL)
        second = server.spawn(_reload(app))
        await again.wait_started()

        # The end of the superseded load does not hand the change out again.
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        server.write(rerank=LOCAL, search={"default_top_k": 3})
        assert await asyncio.wait_for(_reload(app), WAIT_S / 2) is True
        assert server.factory.models.count("local-1") == 2

        await again.finish()
        assert await second is True
        assert _live(app) is server.factory.last("local-1")


async def test_a_cancelled_load_is_not_started_again_by_an_older_reload(server: _Server) -> None:
    """Two reloads of one edit: the load of the second is cancelled while the first still waits."""
    server.write(rerank={**LOCAL, "model": "local-0"})
    async with _serving(server) as app:
        waiting, release = server.gate_watcher_once()
        load = server.blocked_load("local-1")
        server.write(rerank=LOCAL)
        first = server.spawn(_reload(app))
        await asyncio.wait_for(waiting.wait(), WAIT_S)
        second = server.spawn(_reload(app))
        await load.wait_started()
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second

        release.set()
        assert await asyncio.wait_for(first, WAIT_S / 2) is True
        assert server.factory.models.count("local-1") == 1


async def test_reranking_can_be_turned_off_in_settings_after_a_failed_load(
    server: _Server,
) -> None:
    """A save reloads a changed file first; that must not load the failed model again."""
    server.write(rerank={**LOCAL, "model": "local-0"})
    server.factory.loads["local-1"] = _refuse
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        assert await _reload(app) is True
        assert _live(app) is not None

        server.blocked_load("local-1")
        server.write(rerank=LOCAL, search={"default_top_k": 3})
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            save = client.patch("/api/config", json={"rerank": {"enabled": False}})
            response = await asyncio.wait_for(save, WAIT_S / 2)

        assert response.status_code == 200
        assert [change["field"] for change in response.json()["applied"]] == ["rerank.enabled"]
        assert _live(app) is None
        assert server.factory.models.count("local-1") == 1


# -- a local reranker stays ---------------------------------------------------


async def test_a_local_reranker_stays_while_and_after_a_failed_load(server: _Server) -> None:
    server.write(rerank=LOCAL)
    load = server.blocked_load("local-2", then_raise=True)
    async with _serving(server) as app:
        local = _live(app)

        server.write(rerank={**LOCAL, "model": "local-2"})
        reload = server.spawn(_reload(app))
        await load.wait_started()
        assert _live(app) is local

        await load.finish()
        assert await reload is True
        candidate = server.factory.last("local-2")
        assert candidate.loads == 1
        assert candidate.closes == 1
        assert _live(app) is local
        assert local.closes == 0

        # An unrelated edit takes effect and does not load the model again.
        server.factory.loads.clear()
        server.write(rerank={**LOCAL, "model": "local-2"}, search={"default_top_k": 3})
        assert await _reload(app) is True
        assert await _search(app, "zebra") == 3
        assert server.factory.models.count("local-2") == 1
        assert _live(app) is local

        # An edit of the rerank settings does.
        server.write(rerank={**LOCAL, "model": "local-2", "min_pool": 25})
        assert await _reload(app) is True
        assert _live(app) is server.factory.last("local-2")


async def test_a_leased_local_reranker_is_closed_when_the_search_ends(server: _Server) -> None:
    server.write(rerank=LOCAL)
    async with _serving(server) as app:
        local = _live(app)
        local.hold = server.gate()
        held = server.spawn(_search(app, "zebra"))
        await asyncio.wait_for(local.holding.wait(), WAIT_S)

        server.write(rerank={**LOCAL, "model": "local-2"})
        assert await _reload(app) is True
        assert _live(app) is server.factory.last("local-2")
        assert local.closes == 0

        local.hold.set()
        await held
        await _settle()
        assert local.closes == 1


# -- calls that are no longer current -----------------------------------------


async def test_a_reload_that_ran_late_turns_nothing_off(server: _Server) -> None:
    server.write()
    async with _serving(server) as app:
        waiting, release = server.gate_watcher_once()

        server.write(rerank=LOCAL)
        first = server.spawn(_reload(app))
        await asyncio.wait_for(waiting.wait(), WAIT_S)
        server.write(rerank=COHERE)
        assert await _reload(app) is True
        remote = _live(app)
        assert remote is server.factory.last("remote-1")

        release.set()
        assert await first is True
        assert _live(app) is remote
        assert remote.closes == 0
        assert "local-1" not in server.factory.models


async def test_a_reload_superseded_during_the_close_builds_nothing(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        remote = _live(app)
        remote.close_gate = server.gate()

        server.write(rerank=LOCAL)
        first = server.spawn(_reload(app))
        await asyncio.wait_for(remote.closing.wait(), WAIT_S)
        server.write(rerank={**LOCAL, **OFF})
        assert await _reload(app) is True

        remote.close_gate.set()
        assert await first is True
        assert _live(app) is None
        assert "local-1" not in server.factory.models


async def test_an_unrelated_edit_keeps_the_reranker(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        remote = _live(app)
        built = len(server.factory.models)

        server.write(rerank=COHERE, search={"default_top_k": 3})
        assert await _reload(app) is True

        assert await _search(app, "zebra") == 3
        assert _live(app) is remote
        assert remote.closes == 0
        assert len(server.factory.models) == built


# -- units ---------------------------------------------------------------------


def _config(**rerank: object) -> SimpleNamespace:
    return SimpleNamespace(
        search=SimpleNamespace(tokenizer="unicode61"), rerank=RerankConfig(**rerank)
    )


def _pipeline(reranker: _Reranker | None = None) -> SearchPipeline:
    return SearchPipeline(
        storage=AsyncMock(),
        embedder=AsyncMock(),
        config=SearchConfig(enable_bm25=True, enable_dense=False),
        reranker=reranker,
        rerank_config=None if reranker is None else reranker.config,
    )


@pytest.mark.parametrize("wanted", [OFF, LOCAL], ids=["off", "on"])
async def test_an_entry_paired_with_a_disabled_config_is_replaced(
    monkeypatch: pytest.MonkeyPatch, wanted: dict[str, object]
) -> None:
    factory = _Factory()
    monkeypatch.setattr(reranker_factory, "create_reranker", factory)
    stray = _Reranker(RerankConfig(enabled=False))
    pipeline = _pipeline(stray)
    assert pipeline.rerank_active

    new = _config(**wanted)
    await hot_reload.apply_runtime_config_changes(new, new, search_pipeline=pipeline)
    await _settle()

    assert stray.closes == 1
    if wanted is OFF:
        assert not pipeline.rerank_active
    else:
        assert pipeline._reranker is factory.last("local-1")


async def test_the_install_uses_the_section_read_on_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A PATCH replaces ``config.rerank`` on the same config object while a load runs."""
    factory = _Factory()
    monkeypatch.setattr(reranker_factory, "create_reranker", factory)
    pipeline = _pipeline()
    new = _config(**LOCAL)
    section = new.rerank
    factory.loads["local-1"] = lambda: setattr(new, "rerank", RerankConfig(enabled=False))

    await hot_reload.apply_runtime_config_changes(new, new, search_pipeline=pipeline)

    assert pipeline._reranker is factory.last("local-1")
    assert pipeline.live_rerank_config is section


@pytest.mark.parametrize("previous", [COHERE, LOCAL], ids=["remote", "local"])
async def test_a_factory_that_returns_nothing_is_logged_as_a_failed_build(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    previous: dict[str, object],
) -> None:
    factory = _Factory()
    factory.empty.add("local-2")
    monkeypatch.setattr(reranker_factory, "create_reranker", factory)
    in_use = _Reranker(RerankConfig(**previous))
    pipeline = _pipeline(in_use)

    new = _config(**{**LOCAL, "model": "local-2"})
    with caplog.at_level(logging.ERROR, logger=hot_reload.logger.name):
        await hot_reload.apply_runtime_config_changes(new, new, search_pipeline=pipeline)
    await _settle()

    assert factory.models == ["local-2"]
    (record,) = caplog.records
    if previous is COHERE:
        assert not pipeline.rerank_active
        assert in_use.closes == 1
        assert "reranking is off" in record.getMessage()
    else:
        assert pipeline._reranker is in_use
        assert in_use.closes == 0
        assert "fastembed reranker (local-1) stays in use" in record.getMessage()


def test_a_log_line_escapes_the_names_from_the_config() -> None:
    in_use = _Reranker(RerankConfig(**{**LOCAL, "model": "m\nERROR forged"}))

    said = hot_reload._reranker_in_use(_pipeline(in_use))

    assert said == "the fastembed reranker (m\\nERROR forged) stays in use"


@pytest.mark.parametrize(
    ("provider", "local"),
    [("local", True), ("fastembed", True), ("FastEmbed", True), ("cohere", False), ("new", False)],
)
def test_only_known_local_providers_count_as_local(provider: str, local: bool) -> None:
    assert rerank_provider_is_local(provider) is local


# -- what GET /api/config says about the reranker in use (#4642) ---------------

OFF_LIVE = {"active": False, "provider": None, "model": None}
LOCAL_LIVE = {"active": True, "provider": "fastembed", "model": "local-1"}
REMOTE_LIVE = {"active": True, "provider": "cohere", "model": "remote-1"}


def _client(app) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app)
    return httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1")


async def _get_config(app) -> dict[str, Any]:
    async with _client(app) as client:
        response = await client.get("/api/config")
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize(("previous", "live"), [(COHERE, OFF_LIVE), (LOCAL, LOCAL_LIVE)])
async def test_the_config_response_reports_a_failed_load(
    server: _Server, previous: dict[str, object], live: dict[str, object]
) -> None:
    server.write(rerank=previous)
    server.factory.loads["local-2"] = _refuse
    async with _serving(server) as app:
        server.write(rerank={**LOCAL, "model": "local-2"})
        data = await _get_config(app)

        assert (data["rerank"]["enabled"], data["rerank"]["model"]) == (True, "local-2")
        assert data["config_rerank_live"] == {"matches_config": False, **live}


async def test_the_config_response_follows_a_load(server: _Server) -> None:
    server.write(rerank=COHERE)
    load = server.blocked_load("local-1")
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        first = server.spawn(_get_config(app))
        await load.wait_started()

        during = await asyncio.wait_for(_get_config(app), WAIT_S / 2)
        assert during["rerank"]["provider"] == "fastembed"
        assert during["config_rerank_live"] == {"matches_config": False, **OFF_LIVE}

        await load.finish()
        assert (await first)["config_rerank_live"] == {"matches_config": True, **LOCAL_LIVE}
        assert (await _get_config(app))["config_rerank_live"] == {
            "matches_config": True,
            **LOCAL_LIVE,
        }


@pytest.mark.parametrize(("rerank", "live"), [(COHERE, REMOTE_LIVE), ({**COHERE, **OFF}, OFF_LIVE)])
async def test_the_config_response_reports_a_match(
    server: _Server, rerank: dict[str, object], live: dict[str, object]
) -> None:
    server.write(rerank=rerank)
    async with _serving(server) as app:
        data = await _get_config(app)
        assert data["config_rerank_live"] == {"matches_config": True, **live}


async def test_the_config_response_reports_another_key_without_the_keys(server: _Server) -> None:
    old, new = "old-key-sentinel", "new-key-sentinel"
    server.write(rerank={**LOCAL, "api_key": old})
    async with _serving(server) as app:
        assert app.state.search_pipeline.live_rerank_config.api_key == old
        server.factory.loads["local-1"] = _refuse
        server.write(rerank={**LOCAL, "api_key": new})
        data = await _get_config(app)

        assert app.state.config.rerank.api_key == new
        assert data["config_rerank_live"] == {"matches_config": False, **LOCAL_LIVE}
        assert old not in json.dumps(data) and new not in json.dumps(data)


async def test_the_config_response_reports_a_reranker_that_should_be_off(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        server.fail_watcher_once()
        server.write(rerank={**COHERE, **OFF})
        data = await _get_config(app)
        assert data["rerank"]["enabled"] is False
        assert data["config_rerank_live"] == {"matches_config": False, **REMOTE_LIVE}

        data = await _get_config(app)
        assert data["config_rerank_live"] == {"matches_config": True, **OFF_LIVE}


@pytest.mark.parametrize("persist", ["true", "false"])
async def test_the_config_response_follows_a_save(server: _Server, persist: str) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        async with _client(app) as client:
            response = await client.patch(
                f"/api/config?persist={persist}", json={"rerank": {"enabled": False}}
            )
        assert [change["field"] for change in response.json()["applied"]] == ["rerank.enabled"]

        data = await _get_config(app)
        assert data["rerank"]["enabled"] is False
        assert data["config_rerank_live"] == {"matches_config": True, **OFF_LIVE}


async def test_a_config_kept_after_a_broken_edit_is_what_the_report_compares(
    server: _Server,
) -> None:
    server.write(rerank=LOCAL)
    async with _serving(server) as app:
        server.write(rerank={**LOCAL, **OFF})
        stat = server.path.stat()
        server.path.write_text("{", encoding="utf-8")
        os.utime(server.path, ns=(stat.st_mtime_ns, stat.st_mtime_ns))
        data = await _get_config(app)

        assert data["config_reload_error"] is not None
        assert data["rerank"]["enabled"] is True
        assert data["config_rerank_live"] == {"matches_config": True, **LOCAL_LIVE}


async def test_a_superseded_load_reports_the_newest_config(server: _Server) -> None:
    server.write(rerank=COHERE)
    load = server.blocked_load("local-1")
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        first = server.spawn(_get_config(app))
        await load.wait_started()
        server.write(rerank={**LOCAL, "model": "local-2"})
        newest = {"matches_config": True, **LOCAL_LIVE, "model": "local-2"}
        second = await asyncio.wait_for(_get_config(app), WAIT_S / 2)
        assert second["config_rerank_live"] == newest

        await load.finish()
        data = await first
        assert data["rerank"]["model"] == "local-2"
        assert data["config_rerank_live"] == newest


async def test_the_default_config_describes_no_running_reranker(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        async with _client(app) as client:
            data = (await client.get("/api/config/defaults")).json()
        assert "config_rerank_live" in data
        assert data["config_rerank_live"] is None


async def _get(app, path: str) -> dict[str, Any]:
    async with _client(app) as client:
        response = await client.get(path)
    assert response.status_code == 200
    return response.json()


async def _endpoints(app) -> list[tuple[str, str, bool]]:
    data = await _get(app, "/api/inference-endpoints")
    return [(e["component"], e["provider"], e["remote"]) for e in data["endpoints"]]


async def _readiness(app) -> tuple[str, str, str | None]:
    reranker = (await _get(app, "/api/system/model-readiness"))["reranker"]
    return reranker["state"], reranker["provider"], reranker["model"]


COHERE_ENDPOINT = ("rerank", "cohere", True)


@pytest.mark.parametrize(
    ("previous", "wanted"),
    [
        (COHERE, {**COHERE, **OFF}),
        (COHERE, LOCAL),
        (COHERE, {**COHERE, "provider": "unknown"}),
        (LOCAL, COHERE),
    ],
    ids=["turned-off", "to-local", "to-unknown", "from-local"],
)
async def test_the_endpoint_list_has_a_remote_reranker_in_use_or_configured(
    server: _Server, previous: dict[str, object], wanted: dict[str, object]
) -> None:
    server.write(rerank=previous)
    async with _serving(server) as app:
        server.fail_watcher_once()
        server.write(rerank=wanted)
        await _get_config(app)

        assert app.state.config.rerank.provider == wanted["provider"]
        assert app.state.config.rerank.enabled is wanted["enabled"]
        assert app.state.search_pipeline.live_rerank_config.provider == previous["provider"]
        assert await _endpoints(app) == [COHERE_ENDPOINT]


async def test_the_endpoint_list_follows_a_completed_reload(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        assert await _endpoints(app) == [COHERE_ENDPOINT]
        server.write(rerank={**COHERE, **OFF})
        await _get_config(app)
        assert await _endpoints(app) == []


async def test_readiness_names_the_loaded_model_after_a_failed_load(server: _Server) -> None:
    server.write(rerank=LOCAL)
    server.factory.loads["local-2"] = _refuse
    async with _serving(server) as app:
        app.state.search_pipeline._reranker._model = object()
        assert await _readiness(app) == ("ready", "fastembed", "local-1")
        server.write(rerank={**LOCAL, "model": "local-2"})
        await _get_config(app)

        assert app.state.config.rerank.model == "local-2"
        candidate = server.factory.last("local-2")
        assert (candidate.loads, candidate.closes) == (1, 1)
        assert await _readiness(app) == ("ready", "fastembed", "local-1")


@pytest.mark.parametrize("wanted", [{**LOCAL, **OFF}, COHERE], ids=["turned-off", "to-remote"])
async def test_readiness_describes_a_local_reranker_that_should_be_gone(
    server: _Server, wanted: dict[str, object]
) -> None:
    server.write(rerank=LOCAL)
    async with _serving(server) as app:
        app.state.search_pipeline._reranker._model = object()
        server.fail_watcher_once()
        server.write(rerank=wanted)
        await _get_config(app)

        section = app.state.config.rerank
        assert {key: getattr(section, key) for key in wanted} == wanted
        assert await _readiness(app) == ("ready", "fastembed", "local-1")


async def test_readiness_describes_a_remote_reranker_that_should_be_gone(server: _Server) -> None:
    server.write(rerank=COHERE)
    async with _serving(server) as app:
        server.fail_watcher_once()
        server.write(rerank=LOCAL)
        await _get_config(app)

        assert app.state.config.rerank.provider == "fastembed"
        assert await _readiness(app) == ("skipped", "cohere", "remote-1")


async def test_readiness_skips_a_configured_reranker_that_is_not_in_use(server: _Server) -> None:
    server.write(rerank=COHERE)
    server.factory.loads["local-1"] = _refuse
    async with _serving(server) as app:
        server.write(rerank=LOCAL)
        await _get_config(app)

        candidate = server.factory.last("local-1")
        assert (candidate.loads, candidate.closes) == (1, 1)
        assert app.state.search_pipeline.live_rerank_config is None
        assert await _readiness(app) == ("skipped", "fastembed", "local-1")


# -- the embedder and the LLM client, which stay until a restart (#4646) ------

NO_EMBEDDER = {"provider": "none", "model": "", "dimension": 0}
EMBEDDER_A = {
    "provider": "openai",
    "model": "m-a",
    "dimension": 8,
    "base_url": "https://emb-a.example",
}
EMBEDDER_B = {**EMBEDDER_A, "base_url": "https://emb-b.example"}
LOCAL_EMBEDDER = {"provider": "ollama", "model": "m-l", "dimension": 8}
LLM_A = {"enabled": True, "provider": "openai", "base_url": "https://llm-a.example"}
LLM_B = {**LLM_A, "base_url": "https://llm-b.example"}
LOCAL_LLM = {"enabled": True, "provider": "ollama", "base_url": "http://localhost:11434"}
MINILM = {"provider": "onnx", "model": "all-MiniLM-L6-v2", "dimension": 384}
BGE = {"provider": "onnx", "model": "bge-small-en-v1.5", "dimension": 384}

AT_EMBEDDER_A = ("embedding", "openai", "emb-a.example", True)
AT_LLM_A = ("llm", "openai", "llm-a.example", True)


@pytest.fixture
def no_requests(monkeypatch: pytest.MonkeyPatch):
    """Fail a test whose real clients send something."""
    sent: list[str] = []

    async def refuse(_self, request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        raise httpx.ConnectError("no network in this test")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    yield
    assert sent == []


async def _edit(app, server: _Server, **sections: object) -> None:
    """Edit the file and reload it, and check that the new config was installed."""
    before = app.state.config
    clients = app.state.embedder, app.state.llm
    server.write(**sections)
    await _get_config(app)
    assert app.state.config is not before
    for name, section in sections.items():
        installed = getattr(app.state.config, name)
        assert {key: getattr(installed, key) for key in section} == section
    assert (app.state.embedder, app.state.llm) == clients


async def _hosts(app) -> list[tuple[str, str, str, bool]]:
    data = await _get(app, "/api/inference-endpoints")
    return [(e["component"], e["provider"], e["host"], e["remote"]) for e in data["endpoints"]]


@pytest.mark.parametrize(
    ("started", "edited", "listed"),
    [
        ({"embedding": EMBEDDER_A}, {"embedding": NO_EMBEDDER}, [AT_EMBEDDER_A]),
        ({"embedding": EMBEDDER_A}, {"embedding": EMBEDDER_B}, [AT_EMBEDDER_A]),
        ({"embedding": EMBEDDER_A}, {"embedding": LOCAL_EMBEDDER}, [AT_EMBEDDER_A]),
        ({"llm": LLM_A}, {"llm": {**LLM_A, **OFF}}, [AT_LLM_A]),
        ({"llm": LLM_A}, {"llm": LLM_B}, [AT_LLM_A]),
        ({"llm": LLM_A}, {"llm": LOCAL_LLM}, [AT_LLM_A]),
        (
            {"embedding": EMBEDDER_A, "llm": LLM_A},
            {"embedding": NO_EMBEDDER, "llm": {**LLM_A, **OFF}},
            [AT_EMBEDDER_A, AT_LLM_A],
        ),
        # Nothing remote in use: the list keeps what the config asks for.
        ({"embedding": NO_EMBEDDER}, {"embedding": EMBEDDER_A}, [AT_EMBEDDER_A]),
        ({"embedding": LOCAL_EMBEDDER}, {"embedding": EMBEDDER_A}, [AT_EMBEDDER_A]),
        ({"llm": {**LLM_A, **OFF}}, {"llm": LLM_A}, [AT_LLM_A]),
        ({"llm": LOCAL_LLM}, {"llm": LLM_A}, [AT_LLM_A]),
        # In use and configured: one entry each.
        (
            {"embedding": EMBEDDER_A, "llm": LLM_A},
            {"embedding": EMBEDDER_A, "llm": LLM_A},
            [AT_EMBEDDER_A, AT_LLM_A],
        ),
    ],
    ids=[
        "embedder-off",
        "embedder-moved",
        "embedder-to-local",
        "llm-off",
        "llm-moved",
        "llm-to-local",
        "both-off",
        "embedder-on",
        "embedder-from-local",
        "llm-on",
        "llm-from-local",
        "unchanged",
    ],
)
async def test_the_endpoint_list_has_a_remote_client_in_use_or_configured(
    server: _Server,
    no_requests: None,
    started: dict[str, object],
    edited: dict[str, object],
    listed: list[tuple[str, str, str, bool]],
) -> None:
    server.write(**started)
    async with _serving(server, index=False) as app:
        await _edit(app, server, **edited)
        assert await _hosts(app) == listed


@pytest.mark.parametrize(
    ("started", "edited"),
    [(MINILM, BGE), (MINILM, NO_EMBEDDER), ({**MINILM, "provider": "ONNX"}, MINILM)],
    ids=["other-model", "off", "other-case"],
)
async def test_readiness_names_the_embedding_model_in_use(
    server: _Server,
    no_requests: None,
    monkeypatch: pytest.MonkeyPatch,
    started: dict[str, object],
    edited: dict[str, object],
) -> None:
    server.write(embedding=started)
    async with _serving(server, index=False) as app:
        with monkeypatch.context() as loaded:
            loaded.setattr(app.state.embedder, "_model", object())
            await _edit(app, server, embedding=edited)
            component = (await _get(app, "/api/system/model-readiness"))["embedder"]
    got = component["state"], component["provider"], component["model"]
    assert got == ("ready", "onnx", "all-MiniLM-L6-v2")


async def test_readiness_names_no_model_for_keyword_search(server: _Server) -> None:
    server.write(embedding={**NO_EMBEDDER, "model": "left-over"})
    async with _serving(server, index=False) as app:
        assert app.state.live_embedding_config.model == "left-over"
        component = (await _get(app, "/api/system/model-readiness"))["embedder"]
    assert (component["state"], component["provider"], component["model"]) == (
        "skipped",
        "none",
        None,
    )
