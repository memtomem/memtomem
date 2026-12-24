"""A tokenizer switch lands only once its FTS rebuild is admitted (#3193).

``rebuild_fts`` waits up to ``WRITER_WAIT_S`` for another task's
``transaction()`` and is refused when the wait runs out. The runtime surfaces
that change ``search.tokenizer`` used to switch the live tokenizer first and
rebuild second, so a refusal left queries tokenized one way over an index built
the other way. Now the switch is part of the admitted rebuild, and its target
is read from the installed config at admission.

These run against a real ``SqliteBackend`` through the real app. Tests marked
"preservation" pass on the code before the fix too; they keep the new design
from regressing an ordering the old one already got right.
"""

from __future__ import annotations

import asyncio
import sqlite3
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

import memtomem.storage.sqlite_backend as backend_mod
import memtomem.web.routes._writer_wait as writer_wait_mod
import memtomem.web.routes.system as system_mod
from helpers import isolate_config_paths
from memtomem.errors import StorageError, TransactionOwnedError
from memtomem.server.tools import status_config
from memtomem.storage import fts_tokenizer
from memtomem.web import hot_reload
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured

from ._writer_overlap import CEILING_S, until_queued

A, B = "unicode61", "kiwipiepy"
_NOTE = "## Alpha\n\nalpha falcon body\n\n## Beta\n\nbeta heron body\n"


class _Token:
    def __init__(self, form: str) -> None:
        self.form = form


class _StubKiwi:
    """Reverses every word, so the index shows which tokenizer built a row."""

    def tokenize(self, text: str) -> list[_Token]:
        return [_Token(word[::-1]) for word in text.split()]


@pytest.fixture
def stub_kiwi(monkeypatch):
    module = types.ModuleType("kiwipiepy")
    module.Kiwi = _StubKiwi  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "kiwipiepy", module)
    monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
    monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)


def _fts_hits(storage, term: str) -> int:
    """Rows of the committed FTS index that hold ``term``, read on a connection of its own."""
    conn = sqlite3.connect(str(storage._config.sqlite_path))
    try:
        return conn.execute(
            "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?", (term,)
        ).fetchone()[0]
    finally:
        conn.close()


class _Owner:
    """Another task that owns the writer until :meth:`finish`."""

    def __init__(self, storage) -> None:
        self._storage = storage
        self.entered, self._release = asyncio.Event(), asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        async with self._storage.transaction():
            self.entered.set()
            await self._release.wait()

    async def start(self) -> _Owner:
        self.task = asyncio.create_task(self._run())
        await asyncio.wait_for(self.entered.wait(), CEILING_S)
        return self

    async def finish(self) -> None:
        self._release.set()
        if self.task is not None:
            await self.task


@pytest.fixture
def short_wait(monkeypatch):
    for mod in (backend_mod, writer_wait_mod):
        monkeypatch.setattr(mod, "WRITER_WAIT_S", 0.05)


@pytest.fixture
async def env(bm25_only_components, tmp_path_factory, monkeypatch):
    comp, mem_dir = bm25_only_components
    isolate_config_paths(monkeypatch, tmp_path_factory.mktemp("config-home"))
    note = mem_dir / "note.md"
    note.write_text(_NOTE, encoding="utf-8")
    await comp.index_engine.index_file(note)
    assert comp.storage.fts_tokenizer == A

    calls = SimpleNamespace(invalidate=0, publish=[])
    real_invalidate = comp.search_pipeline.invalidate_cache

    def invalidate() -> None:
        calls.invalidate += 1
        real_invalidate()

    monkeypatch.setattr(comp.search_pipeline, "invalidate_cache", invalidate)
    monkeypatch.setattr(
        system_mod, "publish_onnx_batch_size", lambda _embedder, n: calls.publish.append(n)
    )

    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.dependency_overrides[require_configured] = lambda: None
    app.state.csrf_enforce = False
    app.state.config_signature = hot_reload.current_signature()
    app.state.last_reload_error = None
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        yield SimpleNamespace(comp=comp, storage=comp.storage, app=app, client=client, calls=calls)
    task = getattr(app.state, "fts_rebuild_task", None)
    if task is not None:
        await asyncio.wait_for(task, CEILING_S)


def _patch(env, tokenizer: str, *, persist: bool, onnx: int | None = None):
    body: dict = {"search": {"tokenizer": tokenizer}}
    if onnx is not None:
        body["embedding"] = {"onnx_batch_size": onnx}
    return env.client.patch(f"/api/config?persist={str(persist).lower()}", json=body)


async def _refused_patch(env, *, persist: bool = False, onnx: int | None = None):
    owner = await _Owner(env.storage).start()
    try:
        return await asyncio.wait_for(_patch(env, B, persist=persist, onnx=onnx), CEILING_S)
    finally:
        await owner.finish()


# -- storage -----------------------------------------------------------------


async def test_a_refused_rebuild_leaves_the_live_tokenizer(env, short_wait):
    owner = await _Owner(env.storage).start()
    try:
        with pytest.raises(TransactionOwnedError):
            await env.storage.rebuild_fts(tokenizer=B)
        assert env.storage.fts_tokenizer == A
    finally:
        await owner.finish()

    assert await env.storage.rebuild_fts(tokenizer=B) >= 1
    assert env.storage.fts_tokenizer == B


async def test_the_target_is_read_when_the_rebuild_is_admitted(env):
    wanted = {"tokenizer": A}
    owner = await _Owner(env.storage).start()
    task = asyncio.ensure_future(env.storage.rebuild_fts(tokenizer=lambda: wanted["tokenizer"]))
    try:
        queued = await until_queued(env.storage, owner, task)
        assert queued
        wanted["tokenizer"] = B
    finally:
        await owner.finish()
    await asyncio.wait_for(task, CEILING_S)
    assert env.storage.fts_tokenizer == B


async def test_a_closing_store_refuses_before_switching(env):
    env.storage._closing = True
    try:
        with pytest.raises(StorageError, match="closing"):
            await env.storage.rebuild_fts(tokenizer=B)
    finally:
        env.storage._closing = False
    assert env.storage.fts_tokenizer == A


# -- PATCH /api/config -------------------------------------------------------


@pytest.mark.parametrize("persist", [False, True])
async def test_a_refused_save_finishes_the_fanout_and_says_what_was_kept(env, short_wait, persist):
    resp = await _refused_patch(env, persist=persist, onnx=12)

    assert resp.status_code == 200, resp.text
    fts = resp.json()["fts_rebuild"]
    assert fts["rebuilt_rows"] is None
    assert fts["tokenizer"] == A
    assert "not rebuilt" in fts["warning"]
    assert f"this server's search still uses {A}" in fts["warning"]
    assert "Use Rebuild FTS (POST /api/fts-rebuild)" in fts["warning"]
    if persist:
        assert "applied (persisted to config.json)" in fts["warning"]
    else:
        assert "applied (runtime only" in fts["warning"]
    assert env.storage.fts_tokenizer == A
    assert env.app.state.config.search.tokenizer == B
    assert env.calls.publish == [12]
    assert env.calls.invalidate >= 1


async def test_a_refused_save_of_a_pruned_value_says_it_was_not_written(env, short_wait):
    resp = await _patch(env, B, persist=True)
    assert resp.status_code == 200, resp.text
    assert env.storage.fts_tokenizer == B
    # Without the korean extra the rows were built as unicode61; name what ran.
    built = env.storage.fts_tokenizer_effective

    owner = await _Owner(env.storage).start()
    try:
        resp = await asyncio.wait_for(_patch(env, A, persist=True), CEILING_S)
    finally:
        await owner.finish()

    assert resp.status_code == 200, resp.text
    warning = resp.json()["fts_rebuild"]["warning"]
    # unicode61 is the default, so the delta writer prunes it rather than storing it.
    assert "not written to config.json" in warning, warning
    assert f"this server's search still uses {built}" in warning
    assert env.storage.fts_tokenizer == B


async def test_a_reranker_swap_that_fails_still_finishes_the_fanout(env, monkeypatch):
    monkeypatch.setattr(system_mod, "create_reranker", lambda _cfg: object())
    monkeypatch.setattr(system_mod, "_validate_reranker_ready", AsyncMock())

    async def fail(*_args, **_kwargs):
        raise RuntimeError("retiring the old reranker failed")

    monkeypatch.setattr(env.comp.search_pipeline, "swap_reranker", fail)

    resp = await env.client.patch(
        "/api/config?persist=false",
        json={"rerank": {"enabled": True}, "embedding": {"onnx_batch_size": 12}},
    )

    assert resp.status_code == 500, resp.text
    assert env.calls.publish == [12]
    assert env.calls.invalidate >= 1


async def test_the_onnx_batch_size_is_published_before_the_rebuild_waits(env):
    """A newer batch size published while the save waits stays the last one published."""
    owner = await _Owner(env.storage).start()
    try:
        save = asyncio.ensure_future(_patch(env, B, persist=False, onnx=12))
        await _until_waiters(env.storage, 1)
        assert env.calls.publish == [12]
        # A reload that lands meanwhile publishes its own value.
        system_mod.publish_onnx_batch_size(None, 24)
    finally:
        await owner.finish()
    resp = await asyncio.wait_for(save, CEILING_S)

    assert resp.status_code == 200, resp.text
    assert env.calls.publish == [12, 24]


async def test_a_rebuild_during_a_save_that_rolls_back_does_not_use_its_tokenizer(env, monkeypatch):
    """A save's tokenizer is not visible to a rebuild before the save commits.

    ``search`` is declared before ``rerank`` on the request model, and the
    reranker validation awaits. A rebuild that ran during that await used to
    read the saved-but-uncommitted tokenizer; when the save then failed and
    rolled the config back, the backend and the index stayed on it.
    """
    validating, release = asyncio.Event(), asyncio.Event()

    async def validate(_reranker) -> None:
        validating.set()
        await release.wait()

    def refuse_save(_config, *_args, **_kwargs):
        raise ValueError("refused for the test")

    monkeypatch.setattr(system_mod, "create_reranker", lambda _cfg: object())
    monkeypatch.setattr(system_mod, "_validate_reranker_ready", validate)
    monkeypatch.setattr(system_mod, "save_config_overrides", refuse_save)

    save = asyncio.ensure_future(
        env.client.patch(
            "/api/config?persist=true",
            json={"search": {"tokenizer": B}, "rerank": {"enabled": True}},
        )
    )
    try:
        await asyncio.wait_for(validating.wait(), CEILING_S)
        rebuilt = await asyncio.wait_for(env.client.post("/api/fts-rebuild"), CEILING_S)
    finally:
        release.set()
    resp = await asyncio.wait_for(save, CEILING_S)

    assert resp.status_code == 400, resp.text
    assert rebuilt.status_code == 200, rebuilt.text
    assert env.app.state.config.search.tokenizer == A
    assert env.storage.fts_tokenizer == A


async def test_a_rebuild_that_fails_after_admission_still_finishes_the_fanout(env, monkeypatch):
    def fail(*_args, **_kwargs):
        raise RuntimeError("tokenize failed")

    monkeypatch.setattr(backend_mod._fts, "tokenize_for_fts", fail)

    resp = await _patch(env, B, persist=False, onnx=12)

    assert resp.status_code == 500, resp.text
    assert env.calls.publish == [12]
    assert env.calls.invalidate >= 1


async def test_a_same_value_save_retries_a_refused_rebuild(env, short_wait, stub_kiwi):
    refused = await _refused_patch(env)
    assert refused.status_code == 200, refused.text
    assert refused.json()["fts_rebuild"]["rebuilt_rows"] is None
    assert env.app.state.config.search.tokenizer == B
    assert env.storage.fts_tokenizer == A
    # The index is still the unicode61 one the live tokenizer matches.
    assert _fts_hits(env.storage, "falcon") >= 1
    assert _fts_hits(env.storage, "noclaf") == 0

    resp = await _patch(env, B, persist=False)

    assert resp.status_code == 200, resp.text
    assert resp.json()["fts_rebuild"]["rebuilt_rows"] >= 1
    assert env.storage.fts_tokenizer == B
    # The retry rebuilt the rows with the (stub) Kiwi tokenizer.
    assert _fts_hits(env.storage, "noclaf") >= 1
    assert _fts_hits(env.storage, "falcon") == 0


async def test_the_rebuild_button_after_a_refused_save_builds_the_configured_tokenizer(
    env, short_wait
):
    refused = await _refused_patch(env)
    assert refused.status_code == 200, refused.text
    assert refused.json()["fts_rebuild"]["rebuilt_rows"] is None
    assert env.storage.fts_tokenizer == A
    env.calls.invalidate = 0

    resp = await env.client.post("/api/fts-rebuild")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rebuilt_rows"] >= 1
    assert body["tokenizer"] == env.storage.fts_tokenizer_effective
    assert env.storage.fts_tokenizer == B
    assert env.calls.invalidate >= 1


# -- mem_config --------------------------------------------------------------


def _install_mcp_app(env, monkeypatch):
    app = SimpleNamespace(
        config=env.comp.config,
        search_pipeline=env.comp.search_pipeline,
        storage=env.storage,
        embedder=SimpleNamespace(config=env.comp.config.embedding),
    )
    monkeypatch.setattr(status_config, "_get_app_initialized", AsyncMock(return_value=app))
    return app


async def test_mem_config_reports_a_refused_rebuild_and_a_rerun_retries(
    env, short_wait, monkeypatch
):
    _install_mcp_app(env, monkeypatch)
    owner = await _Owner(env.storage).start()
    try:
        out = await status_config.mem_config("search.tokenizer", B)
    finally:
        await owner.finish()

    assert out.startswith("Set search.tokenizer"), out
    assert "FTS index not rebuilt" in out
    assert f"this process's search still uses {A}" in out
    assert "runtime only" in out
    assert env.storage.fts_tokenizer == A

    out = await status_config.mem_config("search.tokenizer", B)
    assert "FTS index rebuilt with" in out, out
    assert env.storage.fts_tokenizer == B


async def test_mem_config_invalidates_after_a_rebuild_that_fails_after_admission(env, monkeypatch):
    _install_mcp_app(env, monkeypatch)

    def fail(*_args, **_kwargs):
        raise RuntimeError("tokenize failed")

    monkeypatch.setattr(backend_mod._fts, "tokenize_for_fts", fail)

    out = await status_config.mem_config("search.tokenizer", B)

    assert "tokenize failed" in out, out
    # Once before the rebuild, once after it.
    assert env.calls.invalidate == 2


async def _until_waiters(storage, n: int) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CEILING_S
    while len([w for w in (storage._writer_lock._waiters or ()) if not w.cancelled()]) < n:
        assert loop.time() < deadline, f"fewer than {n} calls queued on the writer"
        await asyncio.sleep(0.005)


async def test_mem_config_names_a_newer_setting_instead_of_calling_its_own_unavailable(
    env, monkeypatch
):
    _install_mcp_app(env, monkeypatch)
    owner = await _Owner(env.storage).start()
    try:
        first = asyncio.ensure_future(status_config.mem_config("search.tokenizer", B))
        await _until_waiters(env.storage, 1)
        second = asyncio.ensure_future(status_config.mem_config("search.tokenizer", A))
        await _until_waiters(env.storage, 2)
    finally:
        await owner.finish()
    out_b = await asyncio.wait_for(first, CEILING_S)
    out_a = await asyncio.wait_for(second, CEILING_S)

    assert "unavailable" not in out_b, out_b
    assert "superseded" in out_b, out_b
    assert f"FTS index rebuilt with {A}" in out_a, out_a
    assert env.storage.fts_tokenizer == A


# -- hot reload --------------------------------------------------------------


def _cfg(env, tokenizer: str, *, top_k_bump: int = 0):
    cfg = env.comp.config.model_copy(deep=True)
    cfg.search.tokenizer = tokenizer
    cfg.search.default_top_k = env.comp.config.search.default_top_k + top_k_bump
    return cfg


async def _reload(env, old, new) -> None:
    """Install ``new`` and run the fanout, as ``reload_if_stale`` does."""
    env.app.state.config = new
    await hot_reload.apply_runtime_config_changes(
        old, new, storage=env.storage, search_pipeline=env.comp.search_pipeline, app=env.app
    )


async def _settle(env) -> None:
    await asyncio.wait_for(env.app.state.fts_rebuild_task, CEILING_S)


async def test_a_refused_reload_rebuild_keeps_the_live_tokenizer_and_a_later_reload_heals_it(
    env, short_wait
):
    old, new = _cfg(env, A), _cfg(env, B)
    owner = await _Owner(env.storage).start()
    try:
        await _reload(env, old, new)
        await _settle(env)
        assert env.storage.fts_tokenizer == A
    finally:
        await owner.finish()

    newer = _cfg(env, B, top_k_bump=1)
    await _reload(env, new, newer)
    await _settle(env)
    assert env.storage.fts_tokenizer == B


async def test_a_reload_pass_invalidates_the_search_cache_when_it_finishes(env, monkeypatch):
    events: list[str] = []
    rebuild = env.storage.rebuild_fts
    invalidate = env.comp.search_pipeline.invalidate_cache

    async def rebuild_and_record(**kwargs):
        count = await rebuild(**kwargs)
        events.append("rebuilt")
        return count

    def invalidate_and_record() -> None:
        events.append("invalidated")
        invalidate()

    monkeypatch.setattr(env.storage, "rebuild_fts", rebuild_and_record)
    monkeypatch.setattr(env.comp.search_pipeline, "invalidate_cache", invalidate_and_record)

    old, new = _cfg(env, A), _cfg(env, B)
    owner = await _Owner(env.storage).start()
    try:
        await _reload(env, old, new)
        queued = await until_queued(env.storage, owner, env.app.state.fts_rebuild_task)
        assert queued
        events.clear()
    finally:
        await owner.finish()
    await _settle(env)

    assert env.storage.fts_tokenizer == B
    # Invalidated once the rebuild has committed, not when it was admitted.
    assert events == ["rebuilt", "invalidated"], events


async def test_an_unrelated_reload_while_a_rebuild_waits_queues_no_extra_pass(env):
    """Preservation."""
    old, new = _cfg(env, A), _cfg(env, B)
    owner = await _Owner(env.storage).start()
    try:
        await _reload(env, old, new)
        queued = await until_queued(env.storage, owner, env.app.state.fts_rebuild_task)
        assert queued
        await _reload(env, new, _cfg(env, B, top_k_bump=1))
        assert env.app.state.fts_rebuild_pending is None
    finally:
        await owner.finish()
    await _settle(env)
    assert env.storage.fts_tokenizer == B


async def test_a_pending_pass_applies_the_config_installed_when_it_is_admitted(env):
    """A pending pass queued for B must not undo a newer save of A."""
    background: list[str] = []
    switch = env.storage.set_fts_tokenizer

    def record(name: str) -> None:
        task = asyncio.current_task()
        if task is not None and task.get_name() == "memtomem-fts-rebuild":
            background.append(name)
        switch(name)

    env.storage.set_fts_tokenizer = record
    cfg_a, cfg_b = _cfg(env, A), _cfg(env, B)
    owner = await _Owner(env.storage).start()
    try:
        await _reload(env, cfg_a, cfg_b)
        queued = await until_queued(env.storage, owner, env.app.state.fts_rebuild_task)
        assert queued
        cfg_a2, cfg_b2 = _cfg(env, A, top_k_bump=1), _cfg(env, B, top_k_bump=2)
        await _reload(env, cfg_b, cfg_a2)
        await _reload(env, cfg_a2, cfg_b2)
        assert env.app.state.fts_rebuild_pending == B
        save = asyncio.ensure_future(_patch(env, A, persist=False))
        await _until_waiters(env.storage, 2)
    finally:
        await owner.finish()
    resp = await asyncio.wait_for(save, CEILING_S)
    await _settle(env)

    assert resp.status_code == 200, resp.text
    # The first pass and the pending one both ran, and each was admitted after
    # the save of A, so each built A rather than the B it was queued for.
    assert background == [A, A]
    assert env.app.state.config.search.tokenizer == A
    assert env.storage.fts_tokenizer == A
