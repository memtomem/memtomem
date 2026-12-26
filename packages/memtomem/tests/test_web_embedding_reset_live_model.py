"""``POST /api/embedding-reset`` refuses when the config is not what embeds (#4326).

Hot reload replaces ``app.state.config`` but keeps the embedder built at
startup. A reset that stamped the reloaded config would record a model the
server is not using, and every later re-index would store the old model's
vectors under the new model's name with no mismatch reported.

These run the real lifespan, store, hot reload and routes over HTTP. Only the
embedder is faked (each model gives its own vector, nothing is downloaded), and
the file watcher is stubbed.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import struct
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

import memtomem.web.app as web_app
from helpers import isolate_config_paths, make_chunk, set_home
from memtomem.config import StorageConfig
from memtomem.embedding.factory import create_embedder as real_create_embedder
from memtomem.embedding.identity import EmbeddingIdentity
from memtomem.errors import EmbeddingPolicyChangedError
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.web import hot_reload
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured

from ._writer_overlap import CEILING_S, until_queued

DIM = 8
OLLAMA_A = {"provider": "ollama", "model": "model-a", "dimension": DIM}
OLLAMA_B = {"provider": "ollama", "model": "model-b", "dimension": DIM}
ONNX = {"provider": "onnx", "model": "bge-m3", "dimension": DIM}
# The two models of the report: different vectors, one dimension.
MINILM_L6 = "all-MiniLM-L6-v2"
MINILM_L12 = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


def _vector(model: str, dimension: int) -> list[float]:
    """A unit vector whose axis is the model's: one axis per model name."""
    vector = [0.0] * dimension
    vector[sum(model.encode()) % dimension] = 1.0
    return vector


def _stored_vector(model: str) -> bytes:
    return struct.pack(f"<{DIM}f", *_vector(model, DIM))


class _FakeEmbedder:
    """Reads the model from the config it was built with, as the real ones do."""

    def __init__(self, config) -> None:
        self._config = config

    @property
    def dimension(self) -> int:
        return self._config.dimension

    @property
    def model_name(self) -> str:
        return self._config.model

    async def embed_texts(self, texts, *, on_progress=None):
        return [_vector(self._config.model, self._config.dimension) for _ in texts]

    async def embed_query(self, query):
        return _vector(self._config.model, self._config.dimension)

    async def close(self) -> None:
        pass


def _create_embedder(config):
    if config.provider.lower() == "none":
        return real_create_embedder(config)
    return _FakeEmbedder(config)


class _Site:
    """One isolated install: its config file, store and notes."""

    def __init__(self, tmp_path, config_home) -> None:
        self.db = tmp_path / "store.db"
        self.notes = tmp_path / "notes"
        self.notes.mkdir()
        self.note = self.notes / "note.md"
        self.note.write_text("## Alpha\n\nalpha falcon body\n", encoding="utf-8")
        self._config = config_home / "config.json"
        self._writes = 0

    def configure(self, embedding: dict, **sections) -> None:
        body = {
            "storage": {"sqlite_path": str(self.db)},
            "indexing": {"memory_dirs": [str(self.notes)]},
            "embedding": embedding,
            **sections,
        }
        self._config.write_text(json.dumps(body), encoding="utf-8")
        # Two writes inside one clock tick must still look like an edit.
        self._writes += 1
        stamp = 1_700_000_000_000_000_000 + self._writes * 1_000_000_000
        os.utime(self._config, ns=(stamp, stamp))

    @asynccontextmanager
    async def serve(self):
        app = create_app(lifespan=None, mode="dev")
        app.dependency_overrides[require_configured] = lambda: None
        async with web_app._lifespan(app):
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            headers = {"X-Memtomem-CSRF": app.state.csrf_token}
            async with AsyncClient(
                transport=transport, base_url="http://127.0.0.1", headers=headers
            ) as client:
                yield SimpleNamespace(app=app, client=client, storage=app.state.storage)


@pytest.fixture
def site(tmp_path, tmp_path_factory, monkeypatch):
    home = tmp_path_factory.mktemp("home")
    set_home(monkeypatch, home)
    config_home = isolate_config_paths(monkeypatch, home / ".memtomem")
    monkeypatch.setattr("memtomem.runtime.components.create_embedder", _create_embedder)
    watcher = MagicMock(observer_error=None)
    watcher.start, watcher.stop, watcher.reconfigure = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr("memtomem.indexing.watcher.FileWatcher", lambda *_a, **_kw: watcher)
    return _Site(tmp_path, config_home)


async def _index(server, site) -> None:
    stats = await server.app.state.index_engine.index_file(site.note, force=True)
    assert not stats.errors


def _vectors(server) -> list[bytes]:
    db = server.storage._get_db()
    return [row[0] for row in db.execute("SELECT embedding FROM chunks_vec")]


def _stamp(server) -> tuple[str, str, int, str]:
    info = server.storage.stored_embedding_info
    return info["provider"], info["model"], info["dimension"], info["policy_fingerprint"]


async def _reload(server) -> None:
    """Reload as the UI does, and check that the edit was installed."""
    before = server.app.state.config
    resp = await server.client.get("/api/config")
    assert resp.status_code == 200, resp.text
    assert resp.json()["config_reload_error"] is None
    assert server.app.state.config is not before


async def _assert_refused(server, *, stamp, vectors) -> str:
    resp = await server.client.post("/api/embedding-reset")
    assert (resp.status_code, _stamp(server), _vectors(server)) == (409, stamp, vectors), resp.text
    detail = resp.json()["detail"]
    assert "nothing was changed" in detail
    assert "Restart `mm web`" in detail
    return detail


async def test_a_reset_after_a_live_model_change_is_refused_until_the_restart(site) -> None:
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
        old_vectors, old_stamp = _vectors(server), _stamp(server)
        assert old_vectors and set(old_vectors) == {_stored_vector("model-a")}
        assert old_stamp[:3] == ("ollama", "model-a", DIM)

        site.configure(OLLAMA_B)
        await _reload(server)
        assert server.app.state.config.embedding.model == "model-b"
        assert server.app.state.embedder.model_name == "model-a"

        detail = await _assert_refused(server, stamp=old_stamp, vectors=old_vectors)
        assert "now selects ollama/model-b (8d)" in detail
        assert "still embeds with ollama/model-a (8d)" in detail

    # The remedy the refusal names: the restarted server embeds with the new
    # model, reports the mismatch, and its reset is accepted.
    async with site.serve() as server:
        status = (await server.client.get("/api/embedding-status")).json()
        assert status["has_mismatch"] is True
        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == 200, resp.text
        assert _vectors(server) == []
        await _index(server, site)
        assert _stamp(server)[:3] == ("ollama", "model-b", DIM)
        assert _vectors(server) == [_stored_vector("model-b")] * len(old_vectors)


async def test_a_reset_to_a_local_model_whose_file_is_gone_keeps_the_vectors(
    site, tmp_path, monkeypatch
) -> None:
    """Nothing could re-embed what the reset would delete."""
    pytest.importorskip("tokenizers")
    from .test_memtomem_small import _write_model

    model = _write_model(tmp_path / "model", monkeypatch)
    site.configure(
        {"provider": "onnx", "model": "memtomem-embed-small", "onnx_artifact_path": str(model)}
    )
    async with site.serve() as server:
        await _index(server, site)
        stamp, vectors = _stamp(server), _vectors(server)
        assert vectors
        (model / "model.onnx").unlink()
        resp = await server.client.post("/api/embedding-reset")
        assert (resp.status_code, _stamp(server), _vectors(server)) == (409, stamp, vectors)
        assert "has no model.onnx" in resp.json()["detail"]


@pytest.mark.parametrize(
    ("start", "edited", "names"),
    [
        (OLLAMA_A, {**OLLAMA_A, "provider": "openai"}, "openai/model-a (8d)"),
        (OLLAMA_A, {**OLLAMA_A, "dimension": 16}, "ollama/model-a (16d)"),
        (
            {**ONNX, "max_sequence_tokens": 1024},
            {**ONNX, "max_sequence_tokens": 512},
            "different embedding settings (such as max_sequence_tokens)",
        ),
        (
            {**ONNX, "max_sequence_tokens": 1024},
            {**ONNX, "model": "BAAI/bge-m3", "max_sequence_tokens": 512},
            "different embedding settings (such as max_sequence_tokens)",
        ),
        (
            {**ONNX, "model": MINILM_L6},
            {**ONNX, "model": MINILM_L12},
            f"onnx/{MINILM_L12} (8d), but this server still embeds with onnx/{MINILM_L6} (8d)",
        ),
    ],
    ids=["provider", "dimension", "policy", "policy-and-alias", "onnx-model"],
)
async def test_each_part_of_the_identity_is_compared(site, start, edited, names) -> None:
    site.configure(start)
    async with site.serve() as server:
        await _index(server, site)
        stamp, vectors = _stamp(server), _vectors(server)
        assert vectors
        site.configure(edited)
        await _reload(server)
        assert names in await _assert_refused(server, stamp=stamp, vectors=vectors)


@pytest.mark.parametrize(
    "edited",
    [
        {**ONNX, "model": "BAAI/bge-m3"},
        {**ONNX, "provider": "ONNX"},
        {**ONNX, "onnx_batch_size": 2},
    ],
    ids=["alias", "provider-case", "batch-size"],
)
async def test_an_edit_that_keeps_the_vector_space_can_be_reset(site, edited) -> None:
    site.configure(ONNX)
    async with site.serve() as server:
        await _index(server, site)
        site.configure(edited)
        await _reload(server)
        embedding = server.app.state.config.embedding
        assert {key: getattr(embedding, key) for key in edited} == edited
        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == 200, resp.text
        assert _vectors(server) == []
        assert _stamp(server)[:3] == (edited["provider"], edited["model"], DIM)


@pytest.mark.parametrize(
    ("field", "value"),
    [("provider", "openai"), ("model", "b"), ("dimension", 16), ("policy_fingerprint", "q")],
)
def test_one_differing_field_is_enough(field, value) -> None:
    """Over HTTP a provider change also changes the policy, which hides one check."""
    live = EmbeddingIdentity("ollama", "a", DIM, "p")
    assert live.same_vectors_as(replace(live))
    assert not replace(live, **{field: value}).same_vectors_as(live)


async def test_leaving_bm25_only_mode_needs_the_restart_too(site) -> None:
    site.configure({"provider": "none", "model": "", "dimension": 0})
    async with site.serve() as server:
        await _index(server, site)
        stamp = _stamp(server)
        site.configure(OLLAMA_A)
        await _reload(server)
        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == 409, resp.text
        assert _stamp(server) == stamp
        assert (
            "now selects ollama/model-a (8d), but this server still embeds with none (BM25-only)."
        ) in resp.json()["detail"]


async def test_a_reload_during_the_writer_wait_is_seen(site) -> None:
    """The config the request started with still matched the embedder."""
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
        stamp, vectors = _stamp(server), _vectors(server)
        entered, release = asyncio.Event(), asyncio.Event()

        async def _own() -> None:
            async with server.storage.transaction():
                entered.set()
                await release.wait()

        owner = SimpleNamespace(task=asyncio.create_task(_own()), entered=entered)
        try:
            await asyncio.wait_for(entered.wait(), CEILING_S)
            reset = asyncio.create_task(server.client.post("/api/embedding-reset"))
            queued = await until_queued(server.storage, owner, reset)
            site.configure(OLLAMA_B)
            assert await hot_reload.reload_if_stale(server.app)
        finally:
            release.set()
            await owner.task
        assert queued
        resp = await asyncio.wait_for(reset, CEILING_S)
        assert (resp.status_code, _stamp(server), _vectors(server)) == (409, stamp, vectors)
        assert "reloaded while the reset waited" in resp.json()["detail"]
        # Resetting again, as that refusal says, is compared with the new config.
        await _assert_refused(server, stamp=stamp, vectors=vectors)


async def test_a_provider_adopted_from_the_store_is_not_the_embedders(site, monkeypatch) -> None:
    """Startup copies the store's identity into the config the embedder reads.

    That moves the model the embedder uses, but not its class: another process
    that resets the store to another provider while this server starts leaves an
    Ollama embedder behind a config that says OpenAI.
    """
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)

    real_register = web_app._acquire_instance_registration_settled

    async def _reset_elsewhere_first(comp):
        other = SqliteBackend(
            StorageConfig(sqlite_path=site.db),
            dimension=DIM,
            embedding_provider="openai",
            embedding_model="model-b",
        )
        await other.initialize()
        await other.reset_embedding_meta(
            dimension=DIM, provider="openai", model="model-b", policy_fingerprint="openai:v1"
        )
        await other.close()
        return await real_register(comp)

    monkeypatch.setattr(web_app, "_acquire_instance_registration_settled", _reset_elsewhere_first)
    async with site.serve() as server:
        assert server.app.state.config.embedding.provider == "openai"
        assert server.app.state.embedder.model_name == "model-b"
        detail = await _assert_refused(
            server, stamp=("openai", "model-b", DIM, "openai:v1"), vectors=[]
        )
        assert "still embeds with ollama/model-b (8d)" in detail

        # The config now names what the embedder really runs, yet the store was
        # restamped by another process after this server opened it (#4465), so
        # resetting here is still refused until restart.
        site.configure(OLLAMA_B)
        await _reload(server)
        resp = await server.client.post("/api/embedding-reset")
        assert (resp.status_code, _stamp(server), _vectors(server)) == (
            409,
            ("openai", "model-b", DIM, "openai:v1"),
            [],
        ), resp.text
        assert "nothing was changed" in resp.json()["detail"]
        assert "restart this process" in resp.json()["detail"]

    monkeypatch.setattr(web_app, "_acquire_instance_registration_settled", real_register)
    async with site.serve() as server:
        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == 200, resp.text
        assert _stamp(server) == ("ollama", "model-b", DIM, "ollama:v1")


async def test_a_reset_that_respells_the_provider_leaves_search_working(site, monkeypatch) -> None:
    """The reset accepts another case of the provider's name; so must the searches after it."""
    from memtomem.embedding import factory

    monkeypatch.setattr(factory, "_build_embedder", lambda config, _artifact: _FakeEmbedder(config))
    monkeypatch.setattr("memtomem.runtime.components.create_embedder", factory.create_embedder)
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
        site.configure({**OLLAMA_A, "provider": "Ollama"})
        await _reload(server)
        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == 200, resp.text
        assert _stamp(server)[0] == "Ollama"
        await _index(server, site)

        stats = (await server.client.get("/api/search?q=falcon")).json()["retrieval_stats"]
        assert stats["dense_suppressed_mismatch"] is False
        assert stats["dense_candidates"] == 1


async def test_a_bm25_only_server_is_not_refused_over_a_leftover_model_name(site) -> None:
    """Resetting to ``none`` keeps the old model row, and startup copies it.

    A reload then restores the configured empty name. Neither names anything
    that embeds, and a restart would copy the leftover again.
    """
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)

    none = {"provider": "none", "model": "", "dimension": 0}
    site.configure(none)
    async with site.serve() as server:
        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == 200, resp.text

    async with site.serve() as server:
        assert server.app.state.config.embedding.model == "model-a"
        site.configure(none, search={"default_top_k": 7})
        await _reload(server)
        assert server.app.state.config.search.default_top_k == 7
        assert server.app.state.config.embedding.model == ""
        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == 200, resp.text


async def test_a_server_that_published_no_live_identity_does_not_reset(site) -> None:
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
        stamp, vectors = _stamp(server), _vectors(server)
        del server.app.state.live_embedding_identity
        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == 503, resp.text
        assert (_stamp(server), _vectors(server)) == (stamp, vectors)


async def test_a_failed_identity_read_publishes_no_component(site, monkeypatch) -> None:
    def _unreadable(_config):
        raise ValueError("ONNX artifact manifest is unreadable")

    monkeypatch.setattr(EmbeddingIdentity, "from_config", _unreadable)
    site.configure(OLLAMA_A)
    app = create_app(lifespan=None, mode="dev")
    with pytest.raises(ValueError, match="manifest is unreadable"):
        async with web_app._lifespan(app):
            pytest.fail("the lifespan must not start")
    assert app.state.startup_state == "failed"
    for name in ("config", "storage", "embedder", "index_engine", "live_embedding_identity"):
        assert not hasattr(app.state, name), name


@pytest.mark.parametrize("provider", ["openai", "ollama"], ids=["other-provider", "same-provider"])
async def test_a_real_provider_without_a_model_is_refused(site, provider: str) -> None:
    """``POST /api/embedding-reset`` refuses a real provider with empty model (#4335)."""
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
        old_stamp, old_vectors = _stamp(server), _vectors(server)
        assert old_vectors

    site.configure({"provider": provider, "model": "", "dimension": DIM})
    async with site.serve() as server:
        status = (await server.client.get("/api/embedding-status")).json()
        assert status["has_mismatch"] is True
        assert status["model_mismatch"] is True
        # The banner names this instead of offering the reset refused below (#4354).
        assert status["missing_setting"] == "embedding.model"
        assert status["changed_while_open"] is False

        resp = await server.client.post("/api/embedding-reset")
        assert (resp.status_code, _stamp(server), _vectors(server)) == (
            409,
            old_stamp,
            old_vectors,
        ), resp.text
        detail = resp.json()["detail"]
        assert "no vectors were deleted" in detail
        assert "embedding.model" in detail
        assert provider in detail
        assert "restart `mm web`" in detail


async def test_a_stamp_that_changed_under_the_server_is_reported(site) -> None:
    """The banner reads it to name a restart and to offer no reset (#4444)."""
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
        status = (await server.client.get("/api/embedding-status")).json()
        assert (status["has_mismatch"], status.get("changed_while_open")) == (False, False)

        # Another process restamps the store; this server finds out on its next write.
        with sqlite3.connect(site.db) as db:
            db.execute("UPDATE _memtomem_meta SET value='model-b' WHERE key='embedding_model'")
        with pytest.raises(EmbeddingPolicyChangedError):
            await server.storage.upsert_chunks(
                [make_chunk("late", embedding=_vector("model-a", DIM), source="late.md")]
            )

        status = (await server.client.get("/api/embedding-status")).json()
        assert status["has_mismatch"] is True
        assert status["changed_while_open"] is True
        assert status["missing_setting"] is None
        assert (status["stored"]["model"], status["configured"]["model"]) == ("model-b", "model-a")


EMPTY = {**OLLAMA_A, "model": ""}
BROKEN = {"embedding": "invalid"}
#: What each reason leaves in ``GET /api/embedding-status`` when it is absent.
NO_REASON = {"missing_setting": None, "rejected_config": [], "restart_required": False}


def _fragment(site, content: dict) -> None:
    folder = site._config.parent / "config.d"
    folder.mkdir(exist_ok=True)
    path = folder / "20.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    # As in ``configure``: two writes inside one clock tick must look like an edit.
    site._writes += 1
    stamp = 1_700_000_000_000_000_000 + site._writes * 1_000_000_000
    os.utime(path, ns=(stamp, stamp))


async def _index_error(server, site) -> str:
    site.note.write_text(site.note.read_text(encoding="utf-8") + "\nmore\n", encoding="utf-8")
    stats = await server.app.state.index_engine.index_file(site.note, force=True)
    (error,) = stats.errors
    return error


@pytest.mark.parametrize(
    "started, reloaded, reasons",
    [
        pytest.param(OLLAMA_B, None, {}, id="unchanged"),
        pytest.param(
            OLLAMA_B,
            EMPTY,
            {"missing_setting": "embedding.model", "restart_required": True},
            id="to-no-model",
        ),
        pytest.param(EMPTY, OLLAMA_B, {"restart_required": True}, id="from-no-model"),
        pytest.param(OLLAMA_B, OLLAMA_A, {"restart_required": True}, id="back-to-the-stored"),
    ],
)
async def test_the_status_gives_a_reason_exactly_when_the_reset_is_refused(
    site, started: dict, reloaded: dict | None, reasons: dict
) -> None:
    """Both judge the live config, not the one the store was opened with (#4458)."""
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
    site.configure(started)
    async with site.serve() as server:
        if reloaded is not None:
            site.configure(reloaded)
            await _reload(server)
        status = (await server.client.get("/api/embedding-status")).json()
        assert status["has_mismatch"] is True
        assert {key: status[key] for key in NO_REASON} == NO_REASON | reasons

        resp = await server.client.post("/api/embedding-reset")
        assert resp.status_code == (409 if reasons else 200), resp.text


@pytest.mark.parametrize("model", [OLLAMA_B, EMPTY], ids=["model", "no-model"])
async def test_advice_names_a_config_file_that_could_not_be_used(site, model: dict) -> None:
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
    site.configure(model)
    _fragment(site, {"embedding": {"batch_size": -17}})
    async with site.serve() as server:
        status = (await server.client.get("/api/embedding-status")).json()
        assert status["rejected_config"] == ["config.d/20.json"]
        error = await _index_error(server, site)
        assert "config.d/20.json" in error
        assert "apply-current" not in error
        # The reason quotes the value; the file name is enough here.
        assert "-17" not in error
        assert (await server.client.post("/api/embedding-reset")).status_code == 409


async def test_advice_follows_a_config_file_that_breaks_or_is_repaired(site) -> None:
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
    site.configure(OLLAMA_B)
    async with site.serve() as server:
        assert "apply-current" in await _index_error(server, site)

        _fragment(site, BROKEN)
        await _reload(server)
        error = await _index_error(server, site)
        assert "config.d/20.json" in error and "apply-current" not in error

        _fragment(site, {})
        await _reload(server)
        error = await _index_error(server, site)
        assert "apply-current" in error and "config.d" not in error
        status = (await server.client.get("/api/embedding-status")).json()
        assert {key: status[key] for key in NO_REASON} == NO_REASON
        assert (await server.client.post("/api/embedding-reset")).status_code == 200


async def test_advice_names_a_file_found_broken_by_a_save(site) -> None:
    """A save banks the new signature, so no reload replaces the config after it."""
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
    site.configure(OLLAMA_B)
    async with site.serve() as server:
        _fragment(site, BROKEN)
        hot_reload.commit_writer_signature(server.app)
        error = await _index_error(server, site)
        assert "config.d/20.json" in error and "apply-current" not in error


async def test_the_status_reads_the_config_after_its_last_wait(site, monkeypatch) -> None:
    from memtomem.web.routes import system_config

    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
    site.configure(OLLAMA_B)
    async with site.serve() as server:
        real = system_config.embedding_vector_count

        async def reload_meanwhile(storage):
            count = await real(storage)
            config = server.app.state.config.model_copy(deep=True)
            config.embedding.model = ""
            server.app.state.config = config
            return count

        monkeypatch.setattr(system_config, "embedding_vector_count", reload_meanwhile)
        status = (await server.client.get("/api/embedding-status")).json()
        assert status["missing_setting"] == "embedding.model"


async def test_a_mismatch_cleared_during_the_status_is_not_reported(site, monkeypatch) -> None:
    from memtomem.web.routes import system_config

    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
    site.configure(OLLAMA_B)
    async with site.serve() as server:
        real = system_config.embedding_vector_count

        async def reset_meanwhile(storage):
            count = await real(storage)
            storage.clear_embedding_mismatch()
            return count

        monkeypatch.setattr(system_config, "embedding_vector_count", reset_meanwhile)
        status = (await server.client.get("/api/embedding-status")).json()
        assert (status["has_mismatch"], status["stored"]) == (False, None)


@pytest.mark.parametrize(
    "error", [ValueError("no manifest"), RuntimeError("Symlink loop"), OSError("denied")], ids=repr
)
async def test_an_unreadable_identity_does_not_fail_the_status(site, monkeypatch, error) -> None:
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
    site.configure(OLLAMA_B)
    async with site.serve() as server:

        def unreadable(config):
            raise error

        monkeypatch.setattr(EmbeddingIdentity, "from_config", unreadable)
        resp = await server.client.get("/api/embedding-status")
        assert (resp.status_code, resp.json()["restart_required"]) == (200, False)


async def _peer_reset_and_reindex(site, embedding: dict, policy: str) -> None:
    """Reset the store and re-index a vector from a separate backend process."""
    other = SqliteBackend(
        StorageConfig(sqlite_path=site.db),
        dimension=embedding["dimension"],
        embedding_provider=embedding["provider"],
        embedding_model=embedding["model"],
        embedding_policy_fingerprint=policy,
    )
    await other.initialize()
    try:
        await other.reset_embedding_meta(
            dimension=embedding["dimension"],
            provider=embedding["provider"],
            model=embedding["model"],
            policy_fingerprint=policy,
        )
        await other.upsert_chunks(
            [
                make_chunk(
                    "peer note",
                    embedding=_vector(embedding["model"], embedding["dimension"]),
                    source=str(site.note),
                )
            ]
        )
    finally:
        await other.close()


@pytest.mark.parametrize("recorded", [False, True], ids=["search-only", "after-refused-write"])
async def test_a_reset_from_a_server_older_than_the_last_reset_is_refused(
    site, recorded: bool
) -> None:
    """``POST /api/embedding-reset`` refuses when another process restamped the store (#4465)."""
    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)
        await _peer_reset_and_reindex(site, OLLAMA_B, "ollama:v1")
        if recorded:
            with pytest.raises(EmbeddingPolicyChangedError):
                await server.storage.upsert_chunks(
                    [make_chunk("late", embedding=_vector("model-a", DIM), source="late.md")]
                )
        else:
            # A process that only searched has no mismatch recorded yet.
            assert server.storage.embedding_mismatch is None
            search_resp = await server.client.get("/api/search?q=peer")
            assert search_resp.status_code == 200
            assert server.storage.embedding_mismatch is None

        expected_vectors = _vectors(server)
        assert expected_vectors == [_stored_vector("model-b")]
        resp = await server.client.post("/api/embedding-reset")
        assert (resp.status_code, _stamp(server), _vectors(server)) == (
            409,
            ("ollama", "model-b", DIM, "ollama:v1"),
            expected_vectors,
        ), resp.text
        detail = resp.json()["detail"]
        assert "nothing was changed" in detail
        assert "restart this process" in detail


async def test_a_peer_reset_while_waiting_for_the_writer_is_refused(site, monkeypatch) -> None:
    """Even after ``wait_for_writer``, the check under ``BEGIN IMMEDIATE`` sees the peer reset."""
    from memtomem.web.routes import system_config

    site.configure(OLLAMA_A)
    async with site.serve() as server:
        await _index(server, site)

        async def _peer_during_wait(*_args, **_kwargs) -> None:
            await _peer_reset_and_reindex(site, OLLAMA_B, "ollama:v1")

        monkeypatch.setattr(system_config, "wait_for_writer", _peer_during_wait)
        resp = await server.client.post("/api/embedding-reset")
        assert (resp.status_code, _stamp(server), _vectors(server)) == (
            409,
            ("ollama", "model-b", DIM, "ollama:v1"),
            [_stored_vector("model-b")],
        ), resp.text
        assert "nothing was changed" in resp.json()["detail"]
        assert "restart this process" in resp.json()["detail"]
