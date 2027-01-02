"""Web surfaces for a rejected config section (#2385 item 3).

Three behaviours, all against a real tmp HOME and the real load path:

* a stale ``embedding.dimension`` now fails a *re-read* loudly — the runtime
  keeps the previous config, the banner explains, and writes are refused;
* the running config's own rejected layers are reported on ``GET /api/config``
  as ``config_load_warnings``, which the reload error does not cover;
* a save that fails while disk is invalid still answers its own HTTP error
  instead of a 500, and leaves a banner behind.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.embedding.identity import EmbeddingIdentity
from memtomem.web import hot_reload as _hot_reload
from memtomem.web.app import create_app

from .helpers import set_home, write_new_revision

STALE_E5: dict[str, Any] = {
    "embedding": {
        "provider": "onnx",
        "model": "intfloat/multilingual-e5-small",
        "dimension": 1024,
    }
}


def _write_config(home: Path, data: dict[str, Any]) -> Path:
    cfg = home / ".memtomem" / "config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    write_new_revision(cfg, json.dumps(data))
    return cfg


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    set_home(monkeypatch, tmp_path)
    for k in list(os.environ):
        if k.startswith("MEMTOMEM_"):
            monkeypatch.delenv(k, raising=False)
    return tmp_path


@pytest.fixture
def app(home: Path):
    application = create_app(lifespan=None, mode="dev")
    application.state.csrf_enforce = False

    storage = AsyncMock()
    storage.rebuild_fts = AsyncMock(return_value=0)
    search_pipeline = AsyncMock()
    search_pipeline.apply_config = MagicMock()  # synchronous on the real pipeline
    search_pipeline.invalidate_cache = MagicMock()
    # No reranker in use. A mock attribute would read as an active remote one,
    # which a reload turns off.
    search_pipeline.live_rerank_config = None

    application.state.storage = storage
    application.state.search_pipeline = search_pipeline
    application.state.index_engine = AsyncMock()
    application.state.embedder = AsyncMock()
    application.state.dedup_scanner = AsyncMock()

    application.state.config = _hot_reload._build_fresh_config()
    application.state.live_embedding_identity = EmbeddingIdentity.from_config(
        application.state.config.embedding
    )
    application.state.config_signature = _hot_reload.current_signature()
    application.state.last_reload_error = None
    return application


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


class TestRejectedSectionOnReRead:
    async def test_stale_dimension_keeps_the_running_config_and_explains(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()

        _write_config(home, STALE_E5)

        resp = await client.get("/api/config")

        assert resp.status_code == 200
        data = resp.json()
        # Not just "some error": the message has to name what to fix, or a
        # green assertion here would also pass on an unrelated refusal (the
        # chunk-budget guard refuses a changed budget on its own).
        error = data["config_reload_error"]
        assert "ConfigError" in error
        assert "[embedding]" in error
        assert "dimension=384" in error
        # The previous config is still what is running.
        assert data["mmr"]["enabled"] is False

    async def test_writes_are_refused_while_the_section_is_rejected(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        _write_config(home, STALE_E5)
        await client.get("/api/config")

        resp = await client.patch("/api/config", json={"search": {"default_top_k": 5}})

        assert resp.status_code == 409, resp.text

    async def test_a_corrected_file_clears_the_banner(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        _write_config(home, STALE_E5)
        assert (await client.get("/api/config")).json()["config_reload_error"] is not None

        _write_config(home, {"mmr": {"enabled": True}})

        data = (await client.get("/api/config")).json()
        assert data["config_reload_error"] is None
        assert data["mmr"]["enabled"] is True


class TestRejectedFragmentOnReRead:
    """The ``config.d`` half of the per-layer outcome the guide states (#3591).

    A rejected ``config.json`` section fails the re-read (the class above). A
    fragment's does not: ``build_fresh_config`` reads fragments tolerantly, so
    the reload goes through and the section becomes a load warning.
    """

    async def test_a_rejected_fragment_section_is_a_warning_and_saves_still_land(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        before = (await client.get("/api/config")).json()
        assert before["search"]["default_top_k"] != 17

        # A valid sibling section in the same fragment is what shows the reload
        # went through: a no-op reload would leave ``default_top_k`` untouched
        # and report no warning.
        fragment = home / ".memtomem" / "config.d" / "10-embedding.json"
        fragment.parent.mkdir(parents=True, exist_ok=True)
        fragment.write_text(json.dumps({**STALE_E5, "search": {"default_top_k": 17}}), "utf-8")

        data = (await client.get("/api/config")).json()

        assert data["config_reload_error"] is None
        assert data["search"]["default_top_k"] == 17
        (warning,) = data["config_load_warnings"]
        assert warning["section"] == "embedding"
        assert warning["path"].endswith("10-embedding.json")
        assert "dimension=384" in warning["error"]
        # The rejected section's values are not applied: the embedding block is
        # what it was before the fragment existed.
        assert data["embedding"] == before["embedding"]

        resp = await client.patch("/api/config?persist=true", json={"search": {"default_top_k": 7}})
        assert resp.status_code == 200, resp.text
        # A 200 can also mean "every field rejected, nothing written", so read
        # the file the save was supposed to change.
        saved = json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))
        assert saved["search"]["default_top_k"] == 7


class TestLoadWarningsOnTheRunningConfig:
    async def test_get_config_reports_the_rejected_layer(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        """Startup is tolerant, so the server *runs* on a config missing the
        section. ``config_reload_error`` says nothing about that — it only
        covers a failed re-read."""
        from memtomem.config_signature import build_fresh_config

        _write_config(home, STALE_E5)
        app.state.config = build_fresh_config(migrate=False, strict_overrides=False)
        app.state.config_signature = _hot_reload.current_signature()

        data = (await client.get("/api/config")).json()

        assert data["config_reload_error"] is None
        (warning,) = data["config_load_warnings"]
        assert warning["section"] == "embedding"
        assert "dimension=384" in warning["error"]
        assert warning["path"].endswith("config.json")
        assert data["embedding"]["provider"] == "none"

    async def test_a_clean_config_reports_no_warnings(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        _write_config(home, {"mmr": {"enabled": True}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()

        data = (await client.get("/api/config")).json()

        assert data["config_load_warnings"] == []

    async def test_an_unrelated_save_keeps_the_section_and_its_warning(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        """A save does not repair a section by dropping it (#4363), so the
        warning stays until the file is fixed.
        """
        from memtomem.config_signature import build_fresh_config

        rejected = {"enabled": False, "min_pool": 100, "max_pool": 10}
        path = _write_config(home, {"rerank": rejected})
        app.state.config = build_fresh_config(migrate=False, strict_overrides=False)
        app.state.config_signature = _hot_reload.current_signature()
        assert (await client.get("/api/config")).json()["config_load_warnings"]

        resp = await client.patch("/api/config?persist=true", json={"search": {"default_top_k": 7}})
        assert resp.status_code == 200, resp.text
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["rerank"] == rejected
        # On the next read too, not just the first.
        for _ in range(2):
            (warning,) = (await client.get("/api/config")).json()["config_load_warnings"]
            assert warning["section"] == "rerank"

        _write_config(home, {**saved, "rerank": {**rejected, "max_pool": 200}})
        assert (await client.get("/api/config")).json()["config_load_warnings"] == []
        # Reranking is disabled in every config here and none is in use.
        app.state.search_pipeline.swap_reranker.assert_not_awaited()

    async def test_a_save_does_not_clear_a_rejection_it_did_not_repair(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        """The counterpart: a save never touches ``config.d``, so a fragment's
        rejection must survive one. Blindly clearing the list would hide it.
        """
        from memtomem.config_signature import build_fresh_config

        fragment = home / ".memtomem" / "config.d" / "10-embedding.json"
        fragment.parent.mkdir(parents=True, exist_ok=True)
        fragment.write_text(json.dumps(STALE_E5), encoding="utf-8")
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = build_fresh_config(migrate=False, strict_overrides=False)
        app.state.config_signature = _hot_reload.current_signature()

        resp = await client.patch("/api/config?persist=true", json={"search": {"default_top_k": 7}})
        assert resp.status_code == 200, resp.text

        (warning,) = (await client.get("/api/config")).json()["config_load_warnings"]
        assert warning["section"] == "embedding"
        assert warning["path"].endswith("10-embedding.json")

    def test_the_field_defaults_to_empty_when_a_response_omits_it(self) -> None:
        """The route always passes the field, so its schema default is not
        exercised by the request tests — but any other producer of a
        ``ConfigResponse`` relies on it being a list, not ``None``."""
        from memtomem.web.schemas.config import ConfigResponse

        first = ConfigResponse.model_construct()
        second = ConfigResponse.model_construct()

        assert first.config_load_warnings == []
        # The field carries a mutable default, so the two instances must not
        # be handed the same list — appending to one would grow the other.
        first.config_load_warnings.append("x")
        assert second.config_load_warnings == []


class TestRollbackWhenDiskIsInvalid:
    """A failed save must still answer its own error.

    The handlers restore their pre-mutation snapshots. A diagnostic re-read
    can itself fail, but must not replace the handler's error or skip cleanup.
    """

    async def test_save_failure_over_invalid_disk_answers_503_not_500(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()

        def _boom(_cfg, **_kwargs):
            raise TimeoutError("lock held by another process")

        monkeypatch.setattr("memtomem.web.routes.system.save_config_overrides", _boom)
        # Disk is invalid at the moment the handler tries to revert, and the
        # signature is pinned so the pre-save reload does not refuse first.
        cfg_path = home / ".memtomem" / "config.json"
        cfg_path.write_text(json.dumps(STALE_E5), encoding="utf-8")
        app.state.config_signature = _hot_reload.current_signature()
        original_config = app.state.config
        original_values = original_config.model_dump()

        resp = await client.patch("/api/config?persist=true", json={"search": {"default_top_k": 5}})

        assert resp.status_code == 503, resp.text
        assert app.state.config is original_config
        assert original_config.model_dump() == original_values

    async def test_a_failed_revert_leaves_a_banner_and_closes_the_gate(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()

        def _boom(_cfg, **_kwargs):
            raise TimeoutError("lock held by another process")

        monkeypatch.setattr("memtomem.web.routes.system.save_config_overrides", _boom)
        cfg_path = home / ".memtomem" / "config.json"
        cfg_path.write_text(json.dumps(STALE_E5), encoding="utf-8")
        app.state.config_signature = _hot_reload.current_signature()
        await client.patch("/api/config?persist=true", json={"search": {"default_top_k": 5}})

        err = _hot_reload.get_reload_error(app)
        assert err is not None and "[embedding]" in err.message
        # And the gate is shut for the next writer.
        again = await client.patch(
            "/api/config?persist=true", json={"search": {"default_top_k": 6}}
        )
        assert again.status_code == 409, again.text

    async def test_a_revision_saved_during_the_failing_diagnostic_is_not_marked_seen(
        self, home: Path, app, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The error must be bound to the revision that was *read*.

        Binding it to whatever is on disk after the failure marks a good
        revision as already-seen, so ``reload_error_is_stale`` never releases
        the banner and writes stay refused until the next edit.
        """
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()

        cfg_path = home / ".memtomem" / "config.json"
        write_new_revision(cfg_path, json.dumps(STALE_E5))

        def _rebuild_then_someone_fixes_it(*, migrate):
            assert migrate is False
            # Another process corrects the file while this read is in flight.
            cfg_path.write_text(json.dumps({"mmr": {"enabled": True}}), encoding="utf-8")
            # Writes can share a clock tick on Windows. Advance from the
            # sampled revision, not from the timestamp reset by this write.
            newer_mtime_ns = read_mtime_ns + 1_000_000_000
            os.utime(cfg_path, ns=(newer_mtime_ns, newer_mtime_ns))
            raise ValueError("Invalid config section [embedding] in config.json")

        # What the read is about to see. Captured here because the rebuild
        # below moves both axes before it fails.
        read_mtime_ns = _hot_reload.get_config_mtime_ns()
        read_signature = _hot_reload.current_signature()

        monkeypatch.setattr(_hot_reload, "_build_fresh_config", _rebuild_then_someone_fixes_it)
        original_signature = app.state.config_signature
        _hot_reload.record_save_failure(app)
        assert app.state.config_signature == original_signature

        err = _hot_reload.get_reload_error(app)
        assert err is not None
        # Each axis separately: ``reload_error_is_stale`` is an OR, so
        # asserting only through it lets one axis regress unnoticed while the
        # other still differs.
        assert err.at_mtime_ns == read_mtime_ns, "the error was bound to a later mtime"
        assert err.at_signature == read_signature, "the error was bound to a later signature"
        assert err.at_mtime_ns != _hot_reload.get_config_mtime_ns()
        assert _hot_reload.reload_error_is_stale(err), (
            "the failure was bound to the corrected revision, so it can never be released"
        )

    async def test_a_revision_saved_during_a_successful_diagnostic_is_still_reloaded(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A successful diagnostic must not mark an unapplied revision seen."""
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()

        cfg_path = home / ".memtomem" / "config.json"
        real_build = _hot_reload._build_fresh_config

        def _rebuild_while_someone_saves(*, migrate):
            assert migrate is False
            built = real_build(migrate=migrate)
            # Another process saves a newer revision during this read.
            write_new_revision(cfg_path, json.dumps({"mmr": {"enabled": True}}))
            return built

        monkeypatch.setattr(_hot_reload, "_build_fresh_config", _rebuild_while_someone_saves)
        original_config = app.state.config
        original_signature = app.state.config_signature
        _hot_reload.record_save_failure(app)
        assert app.state.config is original_config
        assert app.state.config_signature == original_signature
        monkeypatch.setattr(_hot_reload, "_build_fresh_config", real_build)

        # The diagnostic succeeded, so no banner — but the newer revision must
        # still look unseen to the next reader.
        assert _hot_reload.get_reload_error(app) is None
        assert app.state.config.mmr.enabled is False

        data = (await client.get("/api/config")).json()

        assert data["mmr"]["enabled"] is True, (
            "the revision saved during the revert was marked seen and never loaded"
        )


class TestResetRefusesARejectedEmbeddingSection:
    """``POST /api/embedding-reset`` on a config missing its embedding section (#4325).

    The home directory has a space in it: the app-wide ``ConfigError`` handler
    masks only path parts without one, so the message must carry no directory.
    """

    @pytest.fixture
    def home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        spaced = tmp_path / "Team Home"
        spaced.mkdir()
        set_home(monkeypatch, spaced)
        for k in list(os.environ):
            if k.startswith("MEMTOMEM_"):
                monkeypatch.delenv(k, raising=False)
        return spaced

    @staticmethod
    def _start(home: Path, app, layer: str) -> str:
        from memtomem.config_signature import build_fresh_config

        if layer == "config.d":
            fragment = home / ".memtomem" / "config.d" / "10-embedding.json"
            fragment.parent.mkdir(parents=True, exist_ok=True)
            write_new_revision(fragment, json.dumps(STALE_E5))
        else:
            _write_config(home, STALE_E5)
        app.state.config = build_fresh_config(migrate=False, strict_overrides=False)
        app.state.config_signature = _hot_reload.current_signature()
        assert [d.section for d in app.state.config.load_diagnostics] == ["embedding"]
        assert app.state.config.embedding.provider == "none"
        return "config.d/10-embedding.json" if layer == "config.d" else "config.json"

    @pytest.mark.parametrize("layer", ["config.json", "config.d"])
    async def test_the_reset_is_refused(
        self, home: Path, app, client: AsyncClient, layer: str
    ) -> None:
        label = self._start(home, app, layer)

        resp = await client.post("/api/embedding-reset")

        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert f"[embedding] in {label}" in detail
        assert "dimension=384" in detail
        assert "restart `mm web`" in detail
        assert "Team Home" not in detail
        assert "<path>" not in detail
        app.state.storage.reset_embedding_meta.assert_not_awaited()

    async def test_a_save_that_cannot_read_the_fragment_keeps_the_refusal(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The refresh after a save re-reads disk, but the embedding in effect stays.

        The unreadable fragment is recorded as a file of its own (#4336); the
        entry from the load that built the running config is the one kept.
        """
        from memtomem import config as config_module

        self._start(home, app, "config.d")
        real_read = config_module._read_config_file
        real_refresh = _hot_reload._refresh_load_diagnostics
        denied: list[Path] = []

        def _denied(path: Path, **kwargs: Any):
            if path.name == "10-embedding.json":
                denied.append(path)
                return config_module._ConfigFileSnapshot(path, error=PermissionError(13, "denied"))
            return real_read(path, **kwargs)

        def _refresh_denied(application: Any) -> None:
            with monkeypatch.context() as inner:
                inner.setattr(config_module, "_read_config_file", _denied)
                real_refresh(application)

        with monkeypatch.context() as patched:
            patched.setattr(_hot_reload, "_refresh_load_diagnostics", _refresh_denied)
            resp = await client.patch(
                "/api/config?persist=true", json={"search": {"default_top_k": 7}}
            )
            assert resp.status_code == 200, resp.text
        # A 200 can also mean "every field rejected, nothing written".
        saved = json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))
        assert saved["search"]["default_top_k"] == 7
        assert denied
        # Otherwise the read below reloads, and the entry is a new one.
        assert app.state.config_signature == _hot_reload.current_signature()

        (warning,) = (await client.get("/api/config")).json()["config_load_warnings"]
        assert warning["section"] == "embedding"
        assert (await client.post("/api/embedding-reset")).status_code == 409
        app.state.storage.reset_embedding_meta.assert_not_awaited()

    async def test_a_rejection_recorded_while_waiting_for_the_writer_refuses(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A save by another request can record it on this same config object."""
        from memtomem.config_signature import build_fresh_config
        from memtomem.web.routes import system_config

        self._start(home, app, "config.d")
        rejected = list(app.state.config.load_diagnostics)
        app.state.config = build_fresh_config(migrate=False, strict_overrides=False)
        app.state.config._load_diagnostics.clear()

        async def _wait(*_args: Any, **_kwargs: Any) -> None:
            app.state.config._load_diagnostics.extend(rejected)

        monkeypatch.setattr(system_config, "wait_for_writer", _wait)

        resp = await client.post("/api/embedding-reset")

        assert resp.status_code == 409, resp.text
        app.state.storage.reset_embedding_meta.assert_not_awaited()

    async def test_a_config_replaced_while_waiting_for_the_writer_refuses(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A reload by another request installs a new config object instead."""
        from memtomem.web.routes import system_config

        assert app.state.config.load_diagnostics == ()

        async def _wait(*_args: Any, **_kwargs: Any) -> None:
            self._start(home, app, "config.d")

        monkeypatch.setattr(system_config, "wait_for_writer", _wait)

        resp = await client.post("/api/embedding-reset")

        assert resp.status_code == 409, resp.text
        assert "reloaded while the reset waited" in resp.json()["detail"]
        app.state.storage.reset_embedding_meta.assert_not_awaited()

    async def test_a_refresh_that_fails_for_another_reason_lists_the_file_once(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem import config as config_module

        self._start(home, app, "config.d")
        real_message = config_module.validation_error_message
        monkeypatch.setattr(
            config_module, "validation_error_message", lambda exc: "again: " + real_message(exc)
        )

        _hot_reload.commit_writer_signature(app)

        (warning,) = (await client.get("/api/config")).json()["config_load_warnings"]
        assert warning["path"].endswith("10-embedding.json")
        assert not warning["error"].startswith("again: ")

    async def test_a_reload_of_the_fixed_file_allows_the_reset(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        self._start(home, app, "config.d")
        write_new_revision(
            home / ".memtomem" / "config.d" / "10-embedding.json",
            json.dumps({"mmr": {"enabled": True}}),
        )

        data = (await client.get("/api/config")).json()
        assert data["mmr"]["enabled"] is True
        assert data["config_load_warnings"] == []

        resp = await client.post("/api/embedding-reset")

        assert resp.status_code == 200, resp.text
        app.state.storage.reset_embedding_meta.assert_awaited_once()

    @staticmethod
    def _start_unusable(home: Path, app, layer: str, text: str) -> tuple[Path, str]:
        from memtomem.config_signature import build_fresh_config

        name = "config.json" if layer == "config.json" else "config.d/10-bad.json"
        path = home / ".memtomem" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        write_new_revision(path, text)
        app.state.config = build_fresh_config(migrate=False, strict_overrides=False)
        app.state.config_signature = _hot_reload.current_signature()
        assert len(app.state.config.load_diagnostics) == 1
        return path, name

    @pytest.mark.parametrize("layer", ["config.json", "config.d"])
    @pytest.mark.parametrize("text", ['{"embedding": {},}', "[]", '{"embedding": "onnx"}'])
    async def test_an_unusable_file_refuses_and_is_listed(
        self, home: Path, app, client: AsyncClient, layer: str, text: str
    ) -> None:
        """#4336: ``section`` is null when the whole file was unusable."""
        path, name = self._start_unusable(home, app, layer, text)

        (warning,) = (await client.get("/api/config")).json()["config_load_warnings"]
        assert warning["section"] == ("embedding" if "onnx" in text else None)
        assert warning["path"] == str(path)

        resp = await client.post("/api/embedding-reset")

        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert f"{name}: not " in detail
        assert "Team Home" not in detail
        assert "<path>" not in detail
        app.state.storage.reset_embedding_meta.assert_not_awaited()

    async def test_a_clean_refresh_does_not_release_an_unusable_file(
        self, home: Path, app, client: AsyncClient
    ) -> None:
        """The running config was built without the file, whatever disk says now."""
        from memtomem.config_signature import build_fresh_config

        path, _ = self._start_unusable(home, app, "config.d", "[]")
        write_new_revision(path, "{}")
        assert build_fresh_config(migrate=False).load_diagnostics == ()

        _hot_reload.commit_writer_signature(app)

        assert [d.section for d in app.state.config.load_diagnostics] == [None]
        assert (await client.post("/api/embedding-reset")).status_code == 409
        app.state.storage.reset_embedding_meta.assert_not_awaited()

        app.state.config = build_fresh_config(migrate=False)
        assert (await client.post("/api/embedding-reset")).status_code == 200

    @pytest.mark.parametrize(
        ("first", "then"), [("[]", json.dumps(STALE_E5)), (json.dumps(STALE_E5), "[]")]
    )
    async def test_one_file_never_shows_both_kinds(
        self, home: Path, app, first: str, then: str
    ) -> None:
        path, _ = self._start_unusable(home, app, "config.d", first)
        kept = app.state.config.load_diagnostics
        write_new_revision(path, then)

        _hot_reload.commit_writer_signature(app)

        assert app.state.config.load_diagnostics == kept

    async def test_other_sections_and_other_files_are_still_added(self, home: Path, app) -> None:
        path, _ = self._start_unusable(home, app, "config.d", "[]")
        write_new_revision(path, json.dumps({"search": "x"}))
        write_new_revision(path.with_name("20-worse.json"), "{")

        _hot_reload.commit_writer_signature(app)

        assert [(d.section, Path(d.path).name) for d in app.state.config.load_diagnostics] == [
            (None, "10-bad.json"),
            ("search", "10-bad.json"),
            (None, "20-worse.json"),
        ]
