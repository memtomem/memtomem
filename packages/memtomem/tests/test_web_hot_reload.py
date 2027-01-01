"""End-to-end tests for web config hot-reload.

These tests use a real ``~/.memtomem/config.json`` layout under a tmp HOME
rather than the FakeConfig-based fixture in ``test_web_routes.py``, because
hot-reload swaps ``app.state.config`` for a real :class:`Mem2MemConfig`
instance built via the canonical load path.

Covers (numbering matches ``project_web_hot_reload_bridge.md`` test plan):

1. read-through reload on stale GET /api/config
2. PATCH re-reads before merge (survives external edit)
3. All 4 write handlers honor reload
4. config.d fragment change detected
5. invalid JSON → 200 with config_reload_error + stale config preserved
6. after fix → GET clears the error
7. tokenizer change via reload triggers fanout (FTS rebuild + cache invalidate)
8. concurrent PATCH + disk edit: lock serialisation
9. V2 (issue #268): GET's lock-free reload yields to a concurrent writer's
   signature bump via compare-and-swap
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.web import hot_reload as _hot_reload
from memtomem.web.app import create_app
from .helpers import init_git_repo, set_home, write_new_revision


# ---------------------------------------------------------------------------
# Fixture: real HOME, real config.json, lightweight component mocks
# ---------------------------------------------------------------------------


def _write_config(home: Path, data: dict[str, Any]) -> Path:
    cfg = home / ".memtomem" / "config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    write_new_revision(cfg, json.dumps(data))
    return cfg


def _write_fragment(home: Path, name: str, data: dict[str, Any]) -> Path:
    frag = home / ".memtomem" / "config.d" / name
    frag.parent.mkdir(parents=True, exist_ok=True)
    write_new_revision(frag, json.dumps(data))
    return frag


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    set_home(monkeypatch, tmp_path)
    # pydantic-settings reads env; clear any memtomem env vars that may leak
    # from the developer shell and make the test non-hermetic.
    for k in list(os.environ):
        if k.startswith("MEMTOMEM_"):
            monkeypatch.delenv(k, raising=False)
    return tmp_path


@pytest.fixture
def app(home: Path):
    application = create_app(lifespan=None, mode="dev")
    # `home` clears all MEMTOMEM_* env vars for pydantic-settings hermeticity,
    # which also wipes the conftest's autouse `MEMTOMEM_WEB__CSRF_ENFORCE=0`.
    # Hot-reload tests don't thread CSRF tokens, so set the flag directly.
    application.state.csrf_enforce = False

    # Minimal component mocks — hot-reload path doesn't touch storage/embedder
    # in the read-through case, but some write handlers pass them through.
    storage = AsyncMock()
    storage.rebuild_fts = AsyncMock(return_value=0)
    storage.set_fts_tokenizer = MagicMock()  # synchronous on the real backend
    search_pipeline = AsyncMock()
    search_pipeline.apply_config = MagicMock()  # synchronous on the real pipeline
    search_pipeline.invalidate_cache = MagicMock()
    # No reranker in use. A mock attribute would read as an active remote one,
    # which a reload turns off.
    search_pipeline.live_rerank_config = None
    index_engine = AsyncMock()
    embedder = AsyncMock()

    application.state.storage = storage
    application.state.search_pipeline = search_pipeline
    application.state.index_engine = index_engine
    application.state.embedder = embedder
    application.state.dedup_scanner = AsyncMock()

    # Start with a real Mem2MemConfig built from whatever the tmp HOME
    # currently contains, and pin the signature so no reload fires until the
    # test mutates disk.
    application.state.config = _hot_reload._build_fresh_config()
    application.state.config_signature = _hot_reload.current_signature()
    application.state.last_reload_error = None

    return application


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture(params=[False, True], ids=["no-indexing", "explicit-auto-discover"])
def legacy_external_edit(request, home: Path, app) -> Path:
    """Replace a loaded file with legacy JSON after startup (#2419)."""
    cfg = _write_config(home, {"indexing": {"auto_discover": False}})
    app.state.config = _hot_reload._build_fresh_config()
    _hot_reload.initialize_reload_state(app)
    previous_mtime = cfg.stat().st_mtime_ns
    # A real provider dir makes accidental discovery observable in memory too.
    (home / ".codex" / "memories").mkdir(parents=True)
    data = {"embedding": {"provider": "none"}, "search": {"default_top_k": 17}}
    if request.param:
        data["indexing"] = {"auto_discover": True, "memory_dirs": ["~/notes"]}
    cfg.write_text(json.dumps(data), encoding="utf-8")
    # Derive from the sampled old revision, not the post-write clock tick.
    newer_mtime = previous_mtime + 1_000_000_000
    os.utime(cfg, ns=(newer_mtime, newer_mtime))
    return cfg


async def test_get_reload_does_not_migrate_legacy_config(
    legacy_external_edit: Path, app, client: AsyncClient
):
    cfg = legacy_external_edit
    before = cfg.read_bytes()
    mtime = cfg.stat().st_mtime_ns

    response = await client.get("/api/config")

    assert response.status_code == 200, response.text
    assert response.json()["search"]["default_top_k"] == 17
    assert response.json()["config_reload_error"] is None
    assert cfg.read_bytes() == before
    assert cfg.stat().st_mtime_ns == mtime
    assert not cfg.with_name(".config.json.lock").exists()
    assert app.state.config.indexing.auto_discover is True
    provider = cfg.parent.parent / ".codex" / "memories"
    assert provider not in [p.expanduser() for p in app.state.config.indexing.all_index_roots()]
    assert app.state.index_engine._config is app.state.config.indexing
    assert app.state.config_signature == _hot_reload.current_signature()
    loaded = app.state.config
    # Identical disk state must not trigger another build, validation or swap.
    with patch.object(
        _hot_reload, "_build_fresh_config", wraps=_hot_reload._build_fresh_config
    ) as build:
        response = await client.get("/api/config")
    assert response.status_code == 200
    build.assert_not_called()
    assert app.state.config is loaded


@pytest.mark.parametrize("persist", [False, True], ids=["runtime-only", "persist"])
async def test_patch_reload_does_not_migrate_legacy_config(
    legacy_external_edit: Path, app, client: AsyncClient, persist: bool
):
    cfg = legacy_external_edit
    before = cfg.read_bytes()
    mtime = cfg.stat().st_mtime_ns

    response = await client.patch(
        "/api/config",
        params={"persist": str(persist).lower()},
        json={"search": {"default_top_k": 23}},
    )

    assert response.status_code == 200, response.text
    assert app.state.config.search.default_top_k == 23
    assert app.state.config.indexing.auto_discover is True
    if persist:
        saved = json.loads(cfg.read_text(encoding="utf-8"))
        assert saved["search"]["default_top_k"] == 23
        # Saves omit values equal to defaults, including auto_discover=True.
        # Neither the effective flag nor the roots may be migrated.
        indexing = saved.get("indexing", {})
        assert indexing.get("auto_discover", True) is True
        # The save names another field, so the roots keep the file's own
        # spelling: on Windows a rewrite would change the separators.
        expected_dirs = json.loads(before).get("indexing", {}).get("memory_dirs")
        assert indexing.get("memory_dirs") == expected_dirs
    else:
        assert cfg.read_bytes() == before
        assert cfg.stat().st_mtime_ns == mtime
        assert not cfg.with_name(".config.json.lock").exists()


def test_two_writes_in_one_clock_tick_get_different_signatures(
    home: Path, monkeypatch: pytest.MonkeyPatch
):
    """Every test here needs its second write to look newer than its first (#4190)."""
    tick_ns = 1_700_000_000_000_000_000
    real_write_text = Path.write_text

    def _write_at_tick(self: Path, *args: Any, **kwargs: Any) -> int:
        written = real_write_text(self, *args, **kwargs)
        os.utime(self, ns=(tick_ns, tick_ns))
        return written

    monkeypatch.setattr(Path, "write_text", _write_at_tick)

    cfg = _write_config(home, {"mmr": {"enabled": False}})
    first_mtime_ns = cfg.stat().st_mtime_ns
    first_signature = _hot_reload.current_signature()

    _write_config(home, {"mmr": {"enabled": True}})

    assert cfg.stat().st_mtime_ns > first_mtime_ns
    assert _hot_reload.current_signature() != first_signature


# ---------------------------------------------------------------------------
# Test 1 — read-through reload on stale GET
# ---------------------------------------------------------------------------


async def test_get_config_picks_up_external_disk_edit(home: Path, app, client: AsyncClient):
    _write_config(home, {"mmr": {"enabled": False}})
    # Re-sync signature now that we wrote the initial file.
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    resp = await client.get("/api/config")
    assert resp.status_code == 200
    assert resp.json()["mmr"]["enabled"] is False

    _write_config(home, {"mmr": {"enabled": True}})

    resp = await client.get("/api/config")
    assert resp.status_code == 200
    data = resp.json()
    assert data["mmr"]["enabled"] is True
    assert data["config_mtime_ns"] > 0
    assert data["config_reload_error"] is None


async def test_external_watcher_backend_edit_replaces_live_observer(
    home: Path, app, client: AsyncClient
):
    from memtomem.indexing import watcher as watcher_module
    from memtomem.indexing.watcher import FileWatcher

    _write_config(home, {"indexing": {"watcher_backend": "native"}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    watcher = FileWatcher(app.state.index_engine, app.state.config.indexing)
    old_observer = MagicMock(name="native_observer")
    watcher._observer = old_observer
    watcher._observer_backend = "native"
    watcher._handler = MagicMock()
    app.state.file_watcher = watcher

    replacement = MagicMock(name="polling_observer")
    _write_config(home, {"indexing": {"watcher_backend": "polling"}})

    with patch.object(watcher_module, "_create_observer", return_value=replacement):
        response = await client.get("/api/config")

    assert response.status_code == 200
    assert app.state.config.indexing.watcher_backend == "polling"
    assert watcher._observer is replacement
    assert watcher._observer_backend == "polling"
    replacement.start.assert_called_once_with()
    old_observer.stop.assert_called_once_with()
    old_observer.join.assert_called_once_with()


async def test_external_poll_interval_edit_waits_for_the_next_observer_build(
    home: Path, app, client: AsyncClient
):
    from memtomem.indexing import watcher as watcher_module
    from memtomem.indexing.watcher import FileWatcher

    _write_config(home, {"indexing": {"watcher_backend": "native"}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    watcher = FileWatcher(app.state.index_engine, app.state.config.indexing)
    old_observer = MagicMock(name="native_observer")
    watcher._observer = old_observer
    watcher._observer_backend = "native"
    watcher._handler = MagicMock()
    app.state.file_watcher = watcher

    replacement = MagicMock(name="polling_observer")
    with patch.object(watcher_module, "_create_observer", return_value=replacement) as create:
        _write_config(
            home, {"indexing": {"watcher_backend": "native", "watcher_poll_interval_ms": 2000}}
        )
        response = await client.get("/api/config")

        assert response.status_code == 200
        assert response.json()["config_reload_error"] is None
        create.assert_not_called()
        assert watcher._observer is old_observer
        assert watcher._config.watcher_poll_interval_ms == 2000

        _write_config(
            home, {"indexing": {"watcher_backend": "polling", "watcher_poll_interval_ms": 2000}}
        )
        response = await client.get("/api/config")

    assert response.status_code == 200
    (built_from,) = create.call_args.args
    assert built_from.watcher_poll_interval_ms == 2000
    assert watcher._observer is replacement


def _watch_with(app, watcher_config) -> Any:
    """Attach a running watcher to *app*, with a mock observer and a real handler."""
    from memtomem.indexing.watcher import FileWatcher

    watcher = FileWatcher(app.state.index_engine, watcher_config)
    watcher._observer = MagicMock(name="observer")
    watcher._observer_backend = "native"
    watcher._handler = watcher._make_handler(asyncio.get_running_loop())
    app.state.file_watcher = watcher
    return watcher


@pytest.mark.parametrize("persist", ["true", "false"])
@pytest.mark.parametrize(
    ("before", "after", "new_file"),
    [([".md"], [".md", ".go"], "main.go"), ([], [".md"], "note.md")],
    ids=["addition", "empty to non-empty"],
)
async def test_patch_supported_extensions_reaches_the_watcher(
    home: Path, app, client: AsyncClient, before, after, new_file: str, persist: str
):
    _write_config(home, {"indexing": {"watcher_backend": "native", "supported_extensions": before}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()
    watcher = _watch_with(app, app.state.config.indexing)

    watcher._handler._enqueue(str(home / new_file))
    await asyncio.sleep(0)
    assert watcher._queue.empty()

    resp = await client.patch(
        f"/api/config?persist={persist}", json={"indexing": {"supported_extensions": after}}
    )
    assert resp.status_code == 200, resp.text

    watcher._handler._enqueue(str(home / new_file))
    await asyncio.sleep(0)
    assert watcher._queue.get_nowait() == home / new_file


async def test_patch_to_an_empty_fragment_list_removes_the_extension_override(
    home: Path, app, client: AsyncClient
):
    """Reset on a field whose fragment value is ``[]`` sends that ``[]`` (#4110)."""
    _write_fragment(home, "extensions.json", {"indexing": {"supported_extensions": []}})
    cfg = _write_config(
        home, {"indexing": {"supported_extensions": [".md"], "max_chunk_tokens": 700}}
    )
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()
    defaults = (await client.get("/api/config/defaults")).json()["indexing"]
    assert defaults["supported_extensions"] == []

    resp = await client.patch(
        "/api/config?persist=true",
        json={"indexing": {"supported_extensions": defaults["supported_extensions"]}},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["rejected"] == []
    saved = json.loads(cfg.read_text(encoding="utf-8"))["indexing"]
    assert "supported_extensions" not in saved
    assert saved["max_chunk_tokens"] == 700
    assert app.state.config.indexing.supported_extensions == frozenset()


@pytest.mark.parametrize(
    ("fragment", "persist"),
    [([".go"], "true"), (None, "true"), ([], "false")],
    ids=["other fragment value", "no fragment", "not saved"],
)
async def test_patch_still_rejects_a_new_empty_extension_list(
    home: Path, app, client: AsyncClient, fragment: list[str] | None, persist: str
):
    if fragment is not None:
        _write_fragment(home, "extensions.json", {"indexing": {"supported_extensions": fragment}})
    cfg = _write_config(home, {"indexing": {"supported_extensions": [".md"]}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    resp = await client.patch(
        f"/api/config?persist={persist}", json={"indexing": {"supported_extensions": []}}
    )

    assert resp.json()["rejected"] == [
        "indexing.supported_extensions: at least one extension is required"
    ]
    saved = json.loads(cfg.read_text(encoding="utf-8"))["indexing"]
    assert saved["supported_extensions"] == [".md"]
    assert app.state.config.indexing.supported_extensions == {".md"}


async def test_patch_keeps_the_watcher_on_a_config_reloaded_during_the_rebuild(
    home: Path, app, client: AsyncClient
):
    watcher = _watch_with(app, app.state.config.indexing)

    async def external_edit_then_read(**_kwargs) -> int:
        _write_config(
            home,
            {
                "indexing": {"watcher_backend": "native", "supported_extensions": [".rs"]},
                "search": {"tokenizer": "kiwipiepy"},
            },
        )
        assert (await client.get("/api/config")).status_code == 200
        return 0

    app.state.storage.rebuild_fts = AsyncMock(side_effect=external_edit_then_read)
    app.state.storage.fts_tokenizer_effective = "kiwipiepy"
    app.state.storage.fts_tokenizer = "kiwipiepy"

    resp = await client.patch(
        "/api/config?persist=true",
        json={
            "indexing": {"supported_extensions": [".md", ".go"]},
            "search": {"tokenizer": "kiwipiepy"},
        },
    )
    assert resp.status_code == 200, resp.text
    app.state.storage.rebuild_fts.assert_awaited_once()
    assert app.state.config.indexing.supported_extensions == {".rs"}

    for name in ("main.go", "lib.rs"):
        watcher._handler._enqueue(str(home / name))
    await asyncio.sleep(0)
    assert watcher._queue.get_nowait() == home / "lib.rs"
    assert watcher._queue.empty()


@pytest.mark.parametrize(
    ("persist", "advice"),
    [
        ("true", "Retry or restart mm web."),
        ("false", "Send the same change again. It was not saved, so restarting mm web drops it."),
    ],
)
async def test_patch_supported_extensions_reports_a_watcher_failure_and_retries(
    home: Path, app, client: AsyncClient, persist: str, advice: str
):
    watcher = MagicMock(reconfigure=AsyncMock(side_effect=OSError("observer failed")))
    app.state.file_watcher = watcher

    async def patch_extensions():
        return await client.patch(
            f"/api/config?persist={persist}",
            json={"indexing": {"supported_extensions": [".md", ".go"]}},
        )

    resp = await patch_extensions()
    assert resp.status_code == 503
    assert resp.json()["detail"] == (
        "indexing.supported_extensions was applied, but the file watcher could not be updated. "
        + advice
    )
    assert app.state.config.indexing.supported_extensions == {".md", ".go"}
    if persist == "true":
        saved = json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))
        assert sorted(saved["indexing"]["supported_extensions"]) == [".go", ".md"]
    app.state.search_pipeline.invalidate_cache.assert_called_once_with()

    watcher.reconfigure.side_effect = None
    resp = await patch_extensions()
    assert resp.status_code == 200, resp.text
    assert watcher.reconfigure.await_count == 2


async def test_patch_leaves_the_watcher_alone_when_extensions_do_not_change(
    home: Path, app, client: AsyncClient
):
    watcher = MagicMock(reconfigure=AsyncMock())
    app.state.file_watcher = watcher

    resp = await client.patch("/api/config", json={"indexing": {"max_chunk_tokens": 384}})

    assert resp.status_code == 200
    watcher.reconfigure.assert_not_awaited()


async def test_mem_init_tier_reaches_running_web_on_config_read(
    home: Path, app, client: AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """``mm mem init`` tells the user a running ``mm web`` picks the new tier
    up the next time its page loads: ``settings-config.js`` calls
    GET /api/config at module load. No restart is involved."""
    from click.testing import CliRunner

    from memtomem.cli.mem_cmd import mem

    watcher = MagicMock(name="watcher")
    watcher.reconfigure = AsyncMock()
    app.state.file_watcher = watcher

    project = tmp_path / "proj"
    init_git_repo(monkeypatch, project)
    monkeypatch.chdir(project)
    result = CliRunner().invoke(mem, ["init"])
    assert result.exit_code == 0, result.output
    tier = (project / ".memtomem" / "memories.local").resolve()

    resp = await client.get("/api/config")

    assert resp.status_code == 200
    live = app.state.config.indexing
    assert tier in {Path(p).expanduser().resolve() for p in live.project_memory_dirs}
    watcher.reconfigure.assert_awaited_once_with(live)
    assert app.state.index_engine._config is live


def test_every_page_load_reads_the_config():
    """The other half of the ``mm mem init`` note: the single-page UI loads
    ``settings-config.js``, whose module-level ``fetchServerConfig()`` sends
    GET /api/config. If either side moves, the note's "next time its page
    loads" stops being true."""
    import re

    import memtomem.web as web_pkg

    static = Path(web_pkg.__file__).parent / "static"
    index = (static / "index.html").read_text(encoding="utf-8")
    assert re.search(r'<script src="/settings-config\.js(\?v=\d+)?"></script>', index)
    script = (static / "settings-config.js").read_text(encoding="utf-8")
    assert re.search(r"^fetchServerConfig\(\);$", script, re.MULTILINE)
    assert (
        "api('GET', '/api/config')" in script.split("async function fetchServerConfig()")[1][:200]
    )


# ---------------------------------------------------------------------------
# Test 2 — PATCH re-reads before merge
# ---------------------------------------------------------------------------


async def test_patch_preserves_external_edit(home: Path, app, client: AsyncClient):
    _write_config(home, {"mmr": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    # External (CLI-like) edit mutates mmr.enabled while the server is running.
    _write_config(home, {"mmr": {"enabled": True}})

    # UI-side PATCH touches a different field — must merge, not overwrite.
    resp = await client.patch(
        "/api/config", params={"persist": "true"}, json={"search": {"default_top_k": 42}}
    )
    assert resp.status_code == 200, resp.text

    on_disk = json.loads((home / ".memtomem" / "config.json").read_text())
    assert on_disk.get("mmr", {}).get("enabled") is True  # CLI edit preserved
    assert on_disk.get("search", {}).get("default_top_k") == 42  # UI edit applied


# ---------------------------------------------------------------------------
# Test 3 — all 4 write handlers honor reload
# ---------------------------------------------------------------------------


async def test_save_endpoint_reloads_before_write(home: Path, app, client: AsyncClient):
    _write_config(home, {"mmr": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    _write_config(home, {"mmr": {"enabled": True}, "search": {"default_top_k": 77}})

    resp = await client.post("/api/config/save")
    assert resp.status_code == 200

    on_disk = json.loads((home / ".memtomem" / "config.json").read_text())
    assert on_disk.get("mmr", {}).get("enabled") is True
    assert on_disk.get("search", {}).get("default_top_k") == 77


async def test_memory_dirs_add_reloads_before_write(
    home: Path, app, client: AsyncClient, tmp_path: Path
):
    # Seed one memory_dir so removal is still possible later.
    first = tmp_path / "first"
    first.mkdir()
    _write_config(home, {"indexing": {"memory_dirs": [str(first)]}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    # External edit flips mmr on between server startup and this handler.
    _write_config(
        home,
        {"indexing": {"memory_dirs": [str(first)]}, "mmr": {"enabled": True}},
    )

    second = tmp_path / "second"
    # ``auto_index=False`` keeps the test focused on the reload-before-write
    # contract; the default flipped to ``True`` so an omitted flag would also
    # exercise ``index_path`` against an unconfigured AsyncMock and obscure
    # this test's actual assertion (external ``mmr`` edit survives).
    resp = await client.post(
        "/api/memory-dirs/add",
        json={"path": str(second), "auto_index": False},
    )
    assert resp.status_code == 200, resp.text

    from memtomem.config import _portable_path_str

    on_disk = json.loads((home / ".memtomem" / "config.json").read_text())
    # External mmr edit survived the memory-dirs write.
    assert on_disk.get("mmr", {}).get("enabled") is True
    assert _portable_path_str(str(second.resolve())) in on_disk.get("indexing", {}).get(
        "memory_dirs", []
    )


async def test_memory_dirs_remove_reloads_before_write(
    home: Path, app, client: AsyncClient, tmp_path: Path
):
    first = tmp_path / "first"
    first.mkdir()
    second = tmp_path / "second"
    second.mkdir()
    _write_config(
        home,
        {"indexing": {"memory_dirs": [str(first), str(second)]}},
    )
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    _write_config(
        home,
        {
            "indexing": {"memory_dirs": [str(first), str(second)]},
            "mmr": {"enabled": True},
        },
    )

    resp = await client.post("/api/memory-dirs/remove", json={"path": str(second)})
    assert resp.status_code == 200, resp.text

    on_disk = json.loads((home / ".memtomem" / "config.json").read_text())
    assert on_disk.get("mmr", {}).get("enabled") is True
    remaining = on_disk.get("indexing", {}).get("memory_dirs", [])
    assert str(second.resolve()) not in remaining


# ---------------------------------------------------------------------------
# Persist-lock timeout rollback (#1567): save_config_overrides can now raise
# TimeoutError when another process holds the cross-process config lock. The
# write handlers mutate app.state.config before persisting, so on timeout they
# must revert runtime to disk state — otherwise the 503 the client sees would
# be a lie (a runtime-only change that "failed").
# ---------------------------------------------------------------------------


async def test_config_patch_persist_timeout_reverts_runtime(home: Path, app, client: AsyncClient):
    _write_config(home, {"search": {"default_top_k": 5}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    with patch(
        "memtomem.web.routes.system.save_config_overrides",
        side_effect=TimeoutError("locked"),
    ):
        resp = await client.patch(
            "/api/config?persist=true", json={"search": {"default_top_k": 20}}
        )

    assert resp.status_code == 503, resp.text
    # Runtime reverted to the on-disk value, not the attempted 20.
    assert app.state.config.search.default_top_k == 5
    on_disk = json.loads((home / ".memtomem" / "config.json").read_text())
    assert on_disk["search"]["default_top_k"] == 5


async def test_onnx_batch_persist_timeout_does_not_change_live_embedder(
    home: Path, app, client: AsyncClient
):
    _write_config(home, {"embedding": {"onnx_batch_size": 8}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    class StubEmbedder:
        def __init__(self) -> None:
            self.batch_size = 8

        def set_onnx_batch_size(self, value: int) -> None:
            self.batch_size = value

    embedder = StubEmbedder()
    app.state.embedder = embedder
    with patch(
        "memtomem.web.routes.system.save_config_overrides",
        side_effect=TimeoutError("locked"),
    ):
        resp = await client.patch(
            "/api/config?persist=true", json={"embedding": {"onnx_batch_size": 64}}
        )

    assert resp.status_code == 503
    assert embedder.batch_size == 8
    assert app.state.config.embedding.onnx_batch_size == 8


async def test_memory_dirs_add_persist_timeout_reverts_runtime(
    home: Path, app, client: AsyncClient, tmp_path: Path
):
    first = tmp_path / "first"
    first.mkdir()
    _write_config(home, {"indexing": {"memory_dirs": [str(first)]}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    second = tmp_path / "second"
    second.mkdir()
    with patch(
        "memtomem.web.routes.system.save_config_overrides",
        side_effect=TimeoutError("locked"),
    ):
        resp = await client.post(
            "/api/memory-dirs/add", json={"path": str(second), "auto_index": False}
        )

    assert resp.status_code == 503, resp.text
    # The unpersisted append was reverted — runtime holds only the disk dir.
    assert len(app.state.config.indexing.memory_dirs) == 1
    on_disk = json.loads((home / ".memtomem" / "config.json").read_text())
    assert len(on_disk["indexing"]["memory_dirs"]) == 1


async def test_memory_dirs_remove_persist_timeout_reverts_runtime(
    home: Path, app, client: AsyncClient, tmp_path: Path
):
    first = tmp_path / "first"
    first.mkdir()
    second = tmp_path / "second"
    second.mkdir()
    _write_config(home, {"indexing": {"memory_dirs": [str(first), str(second)]}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    with patch(
        "memtomem.web.routes.system.save_config_overrides",
        side_effect=TimeoutError("locked"),
    ):
        resp = await client.post("/api/memory-dirs/remove", json={"path": str(second)})

    assert resp.status_code == 503, resp.text
    # The unpersisted removal was reverted — runtime still holds both dirs.
    assert len(app.state.config.indexing.memory_dirs) == 2
    on_disk = json.loads((home / ".memtomem" / "config.json").read_text())
    assert len(on_disk["indexing"]["memory_dirs"]) == 2


async def test_config_patch_persist_timeout_skips_tokenizer_fanout(
    home: Path, app, client: AsyncClient
):
    # Persist runs BEFORE the tokenizer/FTS fanout, so a persist timeout must
    # leave the backend's tokenizer and FTS index untouched — not just the
    # config field (#1567). Otherwise search would run on a tokenizer the user
    # was told was not saved.
    _write_config(home, {"search": {"tokenizer": "unicode61"}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    with patch(
        "memtomem.web.routes.system.save_config_overrides",
        side_effect=TimeoutError("locked"),
    ):
        resp = await client.patch(
            "/api/config?persist=true", json={"search": {"tokenizer": "kiwipiepy"}}
        )

    assert resp.status_code == 503, resp.text
    # No fanout: the backend's tokenizer never switched, FTS never rebuilt.
    app.state.storage.set_fts_tokenizer.assert_not_called()
    app.state.storage.rebuild_fts.assert_not_called()
    # Config reverted to the on-disk tokenizer.
    assert app.state.config.search.tokenizer == "unicode61"


async def test_config_patch_persist_timeout_skips_reranker_install(
    home: Path, app, client: AsyncClient
):
    # The reranker swap close()s the old instance during install, so it cannot
    # be undone. It must therefore run only AFTER a successful persist; a
    # persist timeout must leave the live pipeline reranker untouched and close
    # the validated-but-uninstalled candidate (#1567).
    _write_config(home, {"rerank": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()
    app.state.search_pipeline._reranker = None
    app.state.search_pipeline._rerank_config = None

    class StubReranker:
        def __init__(self):
            self.closed = False

        async def close(self):
            self.closed = True

    candidate = StubReranker()
    with (
        patch("memtomem.web.routes.system.create_reranker", return_value=candidate),
        patch(
            "memtomem.web.routes.system._validate_reranker_ready",
            new_callable=AsyncMock,
        ),
        patch(
            "memtomem.web.routes.system.save_config_overrides",
            side_effect=TimeoutError("locked"),
        ),
    ):
        resp = await client.patch("/api/config?persist=true", json={"rerank": {"enabled": True}})

    assert resp.status_code == 503, resp.text
    # Live pipeline untouched; the candidate reranker was discarded (closed).
    assert app.state.search_pipeline._reranker is None
    assert candidate.closed is True
    # Config reverted — rerank still disabled on disk.
    assert app.state.config.rerank.enabled is False


# ---------------------------------------------------------------------------
# Test 4 — fragment stale signature
# ---------------------------------------------------------------------------


async def test_fragment_change_detected(home: Path, app, client: AsyncClient):
    _write_config(home, {})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    # Write a new fragment after startup — fragments participate in the
    # composite signature, so this must trigger a reload on the next GET.
    _write_fragment(home, "99-test.json", {"mmr": {"enabled": True}})

    resp = await client.get("/api/config")
    assert resp.status_code == 200
    assert resp.json()["mmr"]["enabled"] is True


# ---------------------------------------------------------------------------
# Test 5 — invalid JSON fallback
# ---------------------------------------------------------------------------


async def test_invalid_json_surfaces_error_but_keeps_stale_config(
    home: Path, app, client: AsyncClient
):
    _write_config(home, {"mmr": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    cfg_path = home / ".memtomem" / "config.json"
    write_new_revision(cfg_path, '{"search":')  # truncated JSON

    resp = await client.get("/api/config")
    assert resp.status_code == 200
    data = resp.json()
    assert data["config_reload_error"] is not None
    assert "JSONDecodeError" in data["config_reload_error"] or "JSON" in data["config_reload_error"]
    # Stale mmr.enabled=False is preserved.
    assert data["mmr"]["enabled"] is False


async def test_non_json_structural_error_also_surfaces(home: Path, app, client: AsyncClient):
    """JSON parses but the shape is wrong (root is a list, not a dict).

    Covers the non-``JSONDecodeError`` failure mode of ``_build_fresh_config``:
    the loader's ``section_obj = getattr(config, section_name)`` over a
    non-dict payload raises ``AttributeError``, which ``reload_if_stale``
    catches via the bare ``except Exception`` and converts into a
    ``ReloadError``. Regression guard against narrowing that except
    clause back to ``(OSError, JSONDecodeError)``.
    """
    _write_config(home, {"mmr": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    cfg_path = home / ".memtomem" / "config.json"
    write_new_revision(cfg_path, '["not", "a", "dict"]')  # valid JSON, wrong shape

    resp = await client.get("/api/config")
    assert resp.status_code == 200
    data = resp.json()
    assert data["config_reload_error"] is not None
    # Stale value preserved.
    assert data["mmr"]["enabled"] is False


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"search":', "config.json is not valid JSON"),
        ("[]", "config.json must be a JSON object"),
        (
            json.dumps(
                {
                    "embedding": {
                        "provider": "onnx",
                        "model": "intfloat/multilingual-e5-small",
                        "dimension": 1024,
                    }
                }
            ),
            "[embedding] in config.json",
        ),
    ],
    ids=["truncated", "not-an-object", "rejected-section"],
)
async def test_reload_error_names_the_file_without_its_directory(
    home: Path, app, client: AsyncClient, text: str, expected: str
):
    """#4365: the banner and the 409 must not show where config.json is."""
    _write_config(home, {"mmr": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()
    write_new_revision(home / ".memtomem" / "config.json", text)

    error = (await client.get("/api/config")).json()["config_reload_error"]
    resp = await client.patch("/api/config", json={"search": {"default_top_k": 5}})

    assert resp.status_code == 409, resp.text
    for shown in (error, resp.json()["detail"]):
        assert expected in shown
        assert str(home) not in shown
        assert ".memtomem" not in shown
    assert "mm init --fresh" in resp.json()["detail"]


def test_reload_error_message_names_a_fragment_without_its_directory(home: Path):
    fragment = home / ".memtomem" / "config.d" / "10-local.json"

    message = _hot_reload._reload_error_message(ValueError(f"Invalid section in {fragment}: bad"))

    assert message == "ValueError: Invalid section in config.d/10-local.json: bad"


@pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="mode 000 must refuse a read",
)
async def test_restored_permissions_release_the_refusal(home: Path, app, client: AsyncClient):
    """chmod moves no mtime, so the file has to be tried again (#4365)."""
    cfg_path = _write_config(home, {"mmr": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()
    _write_config(home, {"mmr": {"enabled": True}})
    cfg_path.chmod(0)
    try:
        error = (await client.get("/api/config")).json()["config_reload_error"]
        refused = await client.patch("/api/config", json={"search": {"default_top_k": 5}})
    finally:
        cfg_path.chmod(0o600)

    assert "config.json could not be read" in error
    assert str(home) not in error
    assert refused.status_code == 409, refused.text
    assert "Restore read access" in refused.json()["detail"]
    assert "mm init" not in refused.json()["detail"]

    # What the file holds is loaded, not only the refusal lifted: a save from
    # the config that never saw it would write over it.
    data = (await client.get("/api/config")).json()
    assert data["config_reload_error"] is None
    assert data["mmr"]["enabled"] is True


async def test_patch_refused_while_disk_is_broken(home: Path, app, client: AsyncClient):
    _write_config(home, {"mmr": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    cfg_path = home / ".memtomem" / "config.json"
    write_new_revision(cfg_path, '{"search":')

    # Prime the error via a GET first.
    await client.get("/api/config")

    resp = await client.patch("/api/config", json={"search": {"default_top_k": 5}})
    assert resp.status_code == 409, resp.text
    assert "invalid" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Test 6 — recovery after fix
# ---------------------------------------------------------------------------


async def test_reload_error_clears_after_fix(home: Path, app, client: AsyncClient):
    _write_config(home, {"mmr": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    cfg_path = home / ".memtomem" / "config.json"
    write_new_revision(cfg_path, '{"search":')
    bad_resp = await client.get("/api/config")
    assert bad_resp.json()["config_reload_error"] is not None

    # Fix the file.
    _write_config(home, {"mmr": {"enabled": True}})

    good_resp = await client.get("/api/config")
    assert good_resp.status_code == 200
    data = good_resp.json()
    assert data["config_reload_error"] is None
    assert data["mmr"]["enabled"] is True


# ---------------------------------------------------------------------------
# Test 7 — tokenizer fanout on reload
# ---------------------------------------------------------------------------


async def test_tokenizer_change_via_reload_triggers_fanout(home: Path, app, client: AsyncClient):
    _write_config(home, {"search": {"tokenizer": "unicode61"}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    # Reset call counters that may have been bumped during fixture warm-up.
    app.state.storage.rebuild_fts.reset_mock()
    app.state.search_pipeline.invalidate_cache.reset_mock()

    _write_config(home, {"search": {"tokenizer": "kiwipiepy"}})

    resp = await client.get("/api/config")
    assert resp.status_code == 200

    # Cache invalidation is sync; wait a tick for the scheduled rebuild.
    await asyncio.sleep(0.05)

    app.state.search_pipeline.invalidate_cache.assert_called()
    app.state.storage.rebuild_fts.assert_awaited()


# ---------------------------------------------------------------------------
# Test 8 — lock serialisation under concurrent PATCH + disk edit
# ---------------------------------------------------------------------------


async def test_concurrent_patches_are_serialised_by_lock(
    home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Two concurrent PATCH requests must execute serially under ``_config_lock``.

    Without the lock, both writers would interleave inside the same
    read-merge-write region and the second writer's merge would see a
    pre-first-write snapshot. We prove serialisation by wrapping
    ``save_config_overrides`` to record (enter, exit) timestamps and
    asserting ``writer_1.exit <= writer_2.enter`` — i.e., no overlap.
    """
    _write_config(home, {"search": {"default_top_k": 10}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    spans: list[tuple[str, float, float]] = []

    import memtomem.web.routes.system as _sys_routes

    real_save = _sys_routes.save_config_overrides

    call_counter = {"n": 0}

    def instrumented_save(cfg, *args, **kwargs):
        call_counter["n"] += 1
        label = f"writer_{call_counter['n']}"
        enter = time.perf_counter()
        # Hold the lock long enough that a concurrent request would
        # visibly overlap if serialisation were broken. 50ms is well
        # above any scheduler jitter but still keeps the test fast.
        time.sleep(0.05)
        real_save(cfg, *args, **kwargs)
        exit_t = time.perf_counter()
        spans.append((label, enter, exit_t))

    monkeypatch.setattr(_sys_routes, "save_config_overrides", instrumented_save)

    async def do_patch(value: int) -> int:
        resp = await client.patch(
            "/api/config",
            params={"persist": "true"},
            json={"search": {"default_top_k": value}},
        )
        return resp.status_code

    status1, status2 = await asyncio.gather(do_patch(42), do_patch(99))
    assert status1 == 200 and status2 == 200

    # Both writers ran.
    assert len(spans) == 2, spans

    # Sort by enter time; the earlier writer must fully exit before the
    # later one enters. Tolerance covers scheduler clock skew.
    spans.sort(key=lambda s: s[1])
    (_, _, first_exit), (_, second_enter, _) = spans
    assert first_exit <= second_enter + 1e-3, (
        f"writers overlapped: first exited at {first_exit}, second entered at {second_enter}"
    )

    # And the second-merged value (whichever PATCH won scheduling) must
    # be reflected on disk — proving the late writer didn't silently
    # clobber the early one with stale state.
    on_disk = json.loads((home / ".memtomem" / "config.json").read_text())
    assert on_disk["search"]["default_top_k"] in (42, 99)


# ---------------------------------------------------------------------------
# Test 9 — V2: GET's lock-free reload must not overwrite a writer's bump
# ---------------------------------------------------------------------------


async def test_reload_if_stale_cas_yields_to_concurrent_writer_bump(
    home: Path, monkeypatch: pytest.MonkeyPatch
):
    """Issue #268: the lock-free reader path had a race where its trailing
    ``app.state.config = new_cfg; _set_last_signature(sig)`` could overwrite
    a writer's commit that landed while ``_build_fresh_config`` was running.
    The writer's view is at least as fresh, so we yield.

    Proof: hook ``_build_fresh_config`` so that *between* its call and its
    return, a simulated writer updates ``app.state.config_signature``.
    Without CAS, ``reload_if_stale`` would then assign the reader-side
    cfg + reset the signature to the older ``sig`` it observed at entry,
    clobbering the writer's bump. With CAS, it detects the advance and
    returns ``False`` with no state mutation.

    Direct unit-level construction (no HTTP / no asyncio) keeps the race
    window deterministic: the writer "lands" exactly where the reader
    would race it, regardless of scheduler quirks.
    """
    from fastapi import FastAPI

    app = FastAPI()
    _write_config(home, {"mmr": {"enabled": False}, "search": {"default_top_k": 10}})

    # Baseline reader-visible state.
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()
    app.state.last_reload_error = None

    sig_before = app.state.config_signature
    cfg_before = app.state.config

    # External disk edit bumps current_signature() past sig_before. This
    # is what triggers reload_if_stale to enter its rebuild branch at all.
    _write_config(home, {"mmr": {"enabled": True}, "search": {"default_top_k": 10}})

    # Simulate "a writer committed inside _config_lock while we were
    # inside _build_fresh_config" by mutating app.state.config_signature
    # from *within* the wrapped build call. When reload_if_stale returns
    # from this call, it will find _get_last_signature(app) != last and
    # must bail out without swapping.
    real_build = _hot_reload._build_fresh_config
    writer_sig = None

    def build_and_interleave_writer(*, migrate: bool):
        nonlocal writer_sig
        assert migrate is False
        # Do one more disk touch so commit_writer_signature picks up a
        # signature strictly newer than anything the reader saw.
        _write_config(home, {"mmr": {"enabled": True}, "search": {"default_top_k": 99}})
        _hot_reload.commit_writer_signature(app)
        writer_sig = app.state.config_signature
        return real_build(migrate=migrate)

    monkeypatch.setattr(_hot_reload, "_build_fresh_config", build_and_interleave_writer)

    swapped = await _hot_reload.reload_if_stale(app)

    # CAS must have fired: no swap happened.
    assert swapped is False
    assert app.state.config_signature == writer_sig, (
        "writer's signature was overwritten by the reader's tail"
    )
    assert app.state.config is cfg_before, "writer's config view was clobbered"
    # And of course the writer's signature must differ from what the
    # reader saw at entry — otherwise there was no race to defend against.
    assert writer_sig != sig_before


# ---------------------------------------------------------------------------
# Test 10 — V2 error-branch mirror CAS (issue #273)
# ---------------------------------------------------------------------------


async def test_reload_if_stale_error_branch_cas_yields_to_concurrent_writer_bump(
    home: Path, monkeypatch: pytest.MonkeyPatch
):
    """Issue #273: the lock-free reader's *error* branch had the same
    structural race as the success branch (#268 / #269). If
    ``_build_fresh_config`` raises after a writer landed its
    ``commit_writer_signature`` bump, the pre-fix code would overwrite the
    writer's signature with the older ``sig`` observed at entry, forcing a
    spurious re-reload on the next GET from identical disk state.

    Proof: hook ``_build_fresh_config`` so that *between* its call and its
    raise, a simulated writer updates ``app.state.config_signature``.
    Without CAS, the error branch would assign the reader-side ``sig``,
    clobbering the writer's bump. With CAS, it detects the advance and
    returns ``False`` leaving writer_sig intact.

    Direct unit-level construction (no HTTP / no asyncio) keeps the race
    window deterministic — same rationale as Test 9.
    """
    from fastapi import FastAPI

    app = FastAPI()
    _write_config(home, {"mmr": {"enabled": False}, "search": {"default_top_k": 10}})

    # Baseline reader-visible state.
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()
    app.state.last_reload_error = None

    sig_before = app.state.config_signature

    # External disk edit bumps current_signature() past sig_before so
    # reload_if_stale enters the rebuild branch.
    _write_config(home, {"mmr": {"enabled": True}, "search": {"default_top_k": 10}})

    # Simulate "writer committed inside _config_lock while we were inside
    # _build_fresh_config" — then raise so we land in the error branch.
    writer_sig: _hot_reload.Signature | None = None

    def build_and_interleave_writer_then_raise(*, migrate: bool) -> Any:
        nonlocal writer_sig
        assert migrate is False
        _write_config(home, {"mmr": {"enabled": True}, "search": {"default_top_k": 99}})
        _hot_reload.commit_writer_signature(app)
        writer_sig = app.state.config_signature
        raise ValueError("simulated build failure")

    monkeypatch.setattr(_hot_reload, "_build_fresh_config", build_and_interleave_writer_then_raise)

    swapped = await _hot_reload.reload_if_stale(app)

    # Error branch fires but CAS guard leaves writer's signature intact.
    assert swapped is False
    assert app.state.config_signature == writer_sig, (
        "writer's signature was overwritten by the reader's error-branch tail"
    )
    # The reader legitimately hit a build failure, so the banner is set.
    # It will self-clear on the next GET once disk mtime differs from
    # err.at_mtime_ns (see the signature-match branch of reload_if_stale).
    err = _hot_reload.get_reload_error(app)
    assert err is not None
    assert "simulated build failure" in err.message
    # And the writer's signature must differ from what the reader observed
    # at entry — otherwise there was no race to defend against.
    assert writer_sig != sig_before


# ---------------------------------------------------------------------------
# Unit tests for the helper itself
# ---------------------------------------------------------------------------


class TestSignature:
    def test_no_config_yields_stable_signature(self, home: Path):
        sig1 = _hot_reload.current_signature()
        sig2 = _hot_reload.current_signature()
        assert sig1 == sig2

    def test_signature_changes_on_config_write(self, home: Path):
        sig_before = _hot_reload.current_signature()
        _write_config(home, {"mmr": {"enabled": True}})
        sig_after = _hot_reload.current_signature()
        assert sig_before != sig_after

    def test_signature_changes_on_fragment_add(self, home: Path):
        sig_before = _hot_reload.current_signature()
        _write_fragment(home, "00.json", {})
        sig_after = _hot_reload.current_signature()
        assert sig_before != sig_after


class TestReloadIfStale:
    async def test_no_change_returns_false(self, home: Path):
        app = create_app(lifespan=None, mode="dev")
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        assert await _hot_reload.reload_if_stale(app) is False

    async def test_change_swaps_config(self, home: Path):
        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None
        assert app.state.config.mmr.enabled is False

        _write_config(home, {"mmr": {"enabled": True}})
        assert await _hot_reload.reload_if_stale(app) is True
        assert app.state.config.mmr.enabled is True

    async def test_broken_disk_keeps_old_config(self, home: Path):
        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None
        old = app.state.config

        cfg_path = home / ".memtomem" / "config.json"
        write_new_revision(cfg_path, '{"search":')

        assert await _hot_reload.reload_if_stale(app) is False
        assert app.state.config is old
        err = _hot_reload.get_reload_error(app)
        assert err is not None
        assert err.at_mtime_ns == _hot_reload.get_config_mtime_ns()


class TestBudgetValidationRunsOffTheLoop:
    """``validate_budget_configuration`` must not run on the event loop.

    With an E5 profile selected it builds a ``TokenBudget``, and
    ``resolve_tokenizer`` reaches ``hf_hub_download`` — a cold cache turns
    every reload into a network round-trip on the loop thread. The witness is
    the recorded thread ident, so each test also asserts the patched callable
    actually ran: an assertion that only compares idents passes vacuously when
    the call site is removed.
    """

    @staticmethod
    def _thread_recorder(record: list[int], *, raises: BaseException | None = None):
        def _validate(*_args: object, **_kwargs: object) -> None:
            record.append(threading.get_ident())
            if raises is not None:
                raise raises

        return _validate

    async def test_reload_if_stale_validates_in_a_worker_thread(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.chunking.bounded as bounded

        record: list[int] = []
        monkeypatch.setattr(bounded, "validate_budget_configuration", self._thread_recorder(record))

        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        _write_config(home, {"mmr": {"enabled": True}})
        loop_thread = threading.get_ident()

        assert await _hot_reload.reload_if_stale(app) is True

        assert record, "validate_budget_configuration was never called"
        assert loop_thread not in record, "budget validation ran on the event loop thread"

    async def test_reload_if_stale_keeps_config_when_the_worker_raises(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.chunking.bounded as bounded

        record: list[int] = []
        monkeypatch.setattr(
            bounded,
            "validate_budget_configuration",
            self._thread_recorder(record, raises=ValueError("budget boom")),
        )

        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None
        old = app.state.config

        _write_config(home, {"mmr": {"enabled": True}})
        loop_thread = threading.get_ident()

        assert await _hot_reload.reload_if_stale(app) is False

        assert record, "validate_budget_configuration was never called"
        assert loop_thread not in record
        # Offloading must not change the failure contract: same config object,
        # same ReloadError shape, same mtime binding as an in-loop raise.
        assert app.state.config is old
        err = _hot_reload.get_reload_error(app)
        assert err is not None
        assert err.message == "ValueError: budget boom"
        assert err.at_mtime_ns == _hot_reload.get_config_mtime_ns()

    async def test_apply_runtime_config_changes_propagates_and_skips_fanout(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The post-commit validation stays inline, and still gates the fanout.

        It sits outside ``reload_if_stale``'s ``except``, so a failure has to
        reach the caller rather than being folded into a ``ReloadError`` — and
        nothing downstream may run against the budget that just failed.
        """
        import memtomem.chunking.bounded as bounded

        record: list[int] = []
        monkeypatch.setattr(
            bounded,
            "validate_budget_configuration",
            self._thread_recorder(record, raises=ValueError("budget boom")),
        )

        old = MagicMock()
        old.search.tokenizer = "unicode61"
        new = MagicMock()
        new.search.tokenizer = "kiwi"
        storage = AsyncMock()
        search_pipeline = MagicMock()
        loop_thread = threading.get_ident()

        with pytest.raises(ValueError, match="budget boom"):
            await _hot_reload.apply_runtime_config_changes(
                old, new, storage=storage, search_pipeline=search_pipeline
            )

        assert record, "validate_budget_configuration was never called"
        # Inline is the contract here, not an oversight: the fanout below must
        # reach the runtime without yielding. Offloading this call would keep
        # every assertion below green, so the thread is the witness.
        assert record == [loop_thread], "post-commit validation left the event loop"
        storage.configure_chunk_budget.assert_not_called()
        storage.rebuild_fts.assert_not_called()
        search_pipeline.invalidate_cache.assert_not_called()


class TestOffloadedValidationSupersession:
    """The offloaded validation adds a suspension point where there was none.

    Before the ``to_thread`` move, ``reload_if_stale``'s ``try`` block and the
    head of ``apply_runtime_config_changes`` ran without yielding, so no other
    reload could interleave. These pin what must stay true now that one can.
    """

    async def test_superseded_failure_self_clears_on_the_next_read(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A concurrent reload fixed the file and won; our failure is stale.

        The error branch still raises the banner — that contract is #273's, and
        ``test_reload_if_stale_error_branch_cas_yields_to_concurrent_writer_bump``
        pins it. What must hold is that the banner is bound to the state *this*
        attempt read, so the very next reload releases it instead of refusing
        writes (``_check_reload_block`` → HTTP 409) against a config that is
        already loaded and valid.
        """
        import memtomem.chunking.bounded as bounded

        entered = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def _validate(*_args: object, **_kwargs: object) -> None:
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                assert release.wait(10), "test deadlock: release was never set"
                raise ValueError("stale attempt")

        monkeypatch.setattr(bounded, "validate_budget_configuration", _validate)

        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        # Attempt A starts against this edit and parks on the worker thread.
        _write_config(home, {"mmr": {"enabled": True}})
        task_a = asyncio.create_task(_hot_reload.reload_if_stale(app))
        try:
            assert await asyncio.to_thread(entered.wait, 10), "A never reached validation"

            # Attempt B sees a further edit, validates cleanly, and commits.
            _write_config(home, {"mmr": {"enabled": True}, "search": {"default_top_k": 7}})
            assert await _hot_reload.reload_if_stale(app) is True
            assert app.state.config.search.default_top_k == 7
        finally:
            # Unblock the worker even if an assertion above failed, so the
            # failure is what surfaces rather than a 10s hang and a task that
            # is still running when the loop closes.
            release.set()
            assert await task_a is False
        assert len(calls) == 2, "both attempts must have reached validation"

        # A's banner is up, but bound to the file A read — not B's correction.
        err = _hot_reload.get_reload_error(app)
        assert err is not None
        assert err.at_mtime_ns != _hot_reload.get_config_mtime_ns()

        # The next read releases the stale banner without reloading B's
        # already-applied configuration: a reload no longer migrates disk.
        assert await _hot_reload.reload_if_stale(app) is False
        assert _hot_reload.get_reload_error(app) is None
        assert app.state.config.search.default_top_k == 7

    async def test_older_failure_does_not_replace_a_newer_ones_banner(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Two overlapping failures: the newer one owns the banner.

        If the older attempt overwrote it, its error would be released as
        stale on the very next read — the mtime it recorded is not the one on
        disk — and the write gate would open on a layer set that never
        validated. Saving then overwrites the broken file, which is the
        recovery trail ``_check_reload_block`` is there to protect.
        """
        from fastapi import HTTPException

        from memtomem.web.routes.system import _check_reload_block

        import memtomem.chunking.bounded as bounded

        entered = threading.Event()
        release = threading.Event()
        seen: list[str] = []

        def _validate(config: object, *_args: object, **_kwargs: object) -> None:
            which = "old" if getattr(config.search, "default_top_k", None) == 3 else "new"
            seen.append(which)
            if which == "old":
                entered.set()
                assert release.wait(10), "test deadlock: release was never set"
                raise ValueError("older failure")
            raise ValueError("newer failure")

        monkeypatch.setattr(bounded, "validate_budget_configuration", _validate)

        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"search": {"default_top_k": 1}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        # A reads this edit and parks on the worker thread.
        _write_config(home, {"search": {"default_top_k": 3}})
        task_a = asyncio.create_task(_hot_reload.reload_if_stale(app))
        try:
            assert await asyncio.to_thread(entered.wait, 10), "A never reached validation"

            # B reads a further, still-broken edit and fails first.
            _write_config(home, {"search": {"default_top_k": 4}})
            assert await _hot_reload.reload_if_stale(app) is False
            newer = _hot_reload.get_reload_error(app)
            assert newer is not None and newer.message == "ValueError: newer failure"
        finally:
            # See the sibling handshake: release unconditionally so a failed
            # assertion is not masked by a hung worker.
            release.set()
            assert await task_a is False
        assert "old" in seen and "new" in seen, seen

        # B's banner survives A's later failure, and the disk it describes is
        # still broken — so it is not released, and writes stay refused.
        err = _hot_reload.get_reload_error(app)
        assert err is not None
        assert err.message == "ValueError: newer failure"
        assert _hot_reload.reload_error_is_stale(err) is False

        # A follow-up read may re-attempt and raise its own banner; what must
        # never happen is the older attempt's message standing here, because
        # that one *would* be released and would open the gate.
        assert await _hot_reload.reload_if_stale(app) is False
        current = _hot_reload.get_reload_error(app)
        assert current is not None
        assert current.message == "ValueError: newer failure"
        with pytest.raises(HTTPException) as excinfo:
            _check_reload_block(SimpleNamespace(app=app))  # type: ignore[arg-type]
        assert excinfo.value.status_code == 409

    async def test_failure_binds_to_the_attempted_mtime_not_the_current_one(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The file was corrected while validation ran; the next read must retry.

        ``reload_if_stale`` clears a recorded error only when its
        ``at_mtime_ns`` differs from what is on disk. Stamping the error with
        the mtime read *after* the correction makes the two equal, and the
        error never clears.
        """
        import memtomem.chunking.bounded as bounded

        cfg_path = home / ".memtomem" / "config.json"

        def _validate(*_args: object, **_kwargs: object) -> None:
            # Stand in for an editor saving a fix while we are on the worker.
            _write_config(home, {"mmr": {"enabled": True}, "search": {"default_top_k": 9}})
            raise ValueError("boom")

        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        _write_config(home, {"mmr": {"enabled": True}})
        monkeypatch.setattr(bounded, "validate_budget_configuration", _validate)

        assert await _hot_reload.reload_if_stale(app) is False

        err = _hot_reload.get_reload_error(app)
        assert err is not None
        assert err.at_mtime_ns != _hot_reload.get_config_mtime_ns(), (
            "error bound to the corrected file — it can never clear"
        )
        assert cfg_path.exists()

    @pytest.mark.skipif(
        os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
        reason="mode 000 must refuse a read",
    )
    async def test_restored_permission_get_does_not_overwrite_concurrent_runtime_patch(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        """#4448: chmod leaves the signature unchanged, so the generation CAS must catch it."""
        import memtomem.chunking.bounded as bounded

        cfg_path = _write_config(home, {"search": {"default_top_k": 12}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        _write_config(home, {"search": {"default_top_k": 14}})
        cfg_path.chmod(0)
        try:
            err_resp = await client.get("/api/config")
            assert err_resp.status_code == 200
            assert err_resp.json()["config_reload_error"] is not None
        finally:
            cfg_path.chmod(0o600)

        entered = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def _validate(*_args: object, **_kwargs: object) -> None:
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                assert release.wait(10), "test deadlock: release was never set"

        monkeypatch.setattr(bounded, "validate_budget_configuration", _validate)

        get_task = asyncio.create_task(client.get("/api/config"))
        try:
            assert await asyncio.to_thread(entered.wait, 10), "GET never reached validation"

            patch_resp = await client.patch(
                "/api/config?persist=false",
                json={"search": {"default_top_k": 17}},
            )
            assert patch_resp.status_code == 200, patch_resp.text
            assert app.state.config.search.default_top_k == 17
        finally:
            release.set()
            get_resp = await get_task

        assert get_resp.status_code == 200
        assert len(calls) == 3  # GET reload + PATCH reload + PATCH apply_runtime_config_changes
        assert _hot_reload.get_reload_error(app) is None
        assert app.state.config.search.default_top_k == 17

    @pytest.mark.skipif(
        os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
        reason="mode 000 must refuse a read",
    )
    async def test_superseded_permission_recovery_failure_is_dropped(
        self, home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        """A slower recovery that fails after another already succeeded must not re-raise 409."""
        import memtomem.chunking.bounded as bounded

        cfg_path = _write_config(home, {"search": {"default_top_k": 12}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        _write_config(home, {"search": {"default_top_k": 14}})
        cfg_path.chmod(0)
        try:
            assert (await client.get("/api/config")).json()["config_reload_error"] is not None
        finally:
            cfg_path.chmod(0o600)

        entered = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def _validate(*_args: object, **_kwargs: object) -> None:
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                assert release.wait(10), "test deadlock: release was never set"
                raise ValueError("stale recovery failure")

        monkeypatch.setattr(bounded, "validate_budget_configuration", _validate)

        get_task = asyncio.create_task(_hot_reload.reload_if_stale(app))
        try:
            assert await asyncio.to_thread(entered.wait, 10), "A never reached validation"

            patch_resp = await client.patch(
                "/api/config?persist=false",
                json={"search": {"default_top_k": 17}},
            )
            assert patch_resp.status_code == 200, patch_resp.text
        finally:
            release.set()
            assert await get_task is False

        assert len(calls) == 3  # task reload + PATCH reload + PATCH apply_runtime_config_changes
        assert _hot_reload.get_reload_error(app) is None
        assert app.state.config.search.default_top_k == 17

    @pytest.mark.skipif(
        os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
        reason="mode 000 must refuse a read",
    )
    async def test_superseded_permission_recovery_yields_to_newer_failure(
        self, home: Path, app, monkeypatch: pytest.MonkeyPatch
    ):
        """A slower recovery that succeeds must not overwrite a newer failure."""
        import memtomem.chunking.bounded as bounded

        cfg_path = _write_config(home, {"search": {"default_top_k": 12}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        _write_config(home, {"search": {"default_top_k": 14}})
        cfg_path.chmod(0)
        try:
            assert await _hot_reload.reload_if_stale(app) is False
            assert _hot_reload.get_reload_error(app) is not None
        finally:
            cfg_path.chmod(0o600)

        entered = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def _validate(*_args: object, **_kwargs: object) -> None:
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                assert release.wait(10), "test deadlock: release was never set"
                return
            raise ValueError("newer recovery failure")

        monkeypatch.setattr(bounded, "validate_budget_configuration", _validate)

        task_a = asyncio.create_task(_hot_reload.reload_if_stale(app))
        try:
            assert await asyncio.to_thread(entered.wait, 10), "A never reached validation"
            assert await _hot_reload.reload_if_stale(app) is False
            newer = _hot_reload.get_reload_error(app)
            assert newer is not None and newer.message == "ValueError: newer recovery failure"
        finally:
            release.set()
            assert await task_a is False

        assert len(calls) == 2
        current = _hot_reload.get_reload_error(app)
        assert current is not None
        assert current.message == "ValueError: newer recovery failure"
        assert app.state.config.search.default_top_k == 12

    @pytest.mark.parametrize("newest_is_valid", [True, False])
    @pytest.mark.parametrize("save", [False, True])
    async def test_an_older_failure_does_not_supersede_a_newer_reload(
        self,
        home: Path,
        app,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
        newest_is_valid: bool,
        save: bool,
    ):
        """Three reloads overlap: 11 fails after 12 is installed and while 13 is checked.

        The late error is still shown, but it says nothing about 13. Dropping that
        reload let the save write 12 over it (#4448).
        """
        import memtomem.chunking.bounded as bounded

        cfg_path = _write_config(home, {"search": {"default_top_k": 10}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        failures = {11: "older", 13: None if newest_is_valid else "newest"}
        entered = {top_k: threading.Event() for top_k in failures}
        release = {top_k: threading.Event() for top_k in failures}

        def _validate(cfg, *_args: object, **_kwargs: object) -> None:
            top_k = cfg.search.default_top_k
            if top_k not in failures or entered[top_k].is_set():
                return
            entered[top_k].set()
            assert release[top_k].wait(10), "test deadlock: release was never set"
            if failures[top_k] is not None:
                raise ValueError(failures[top_k])

        monkeypatch.setattr(bounded, "validate_budget_configuration", _validate)

        tasks = []
        try:
            _write_config(home, {"search": {"default_top_k": 11}})
            older = asyncio.create_task(_hot_reload.reload_if_stale(app))
            tasks.append(older)
            assert await asyncio.to_thread(entered[11].wait, 10)

            _write_config(home, {"search": {"default_top_k": 12}})
            assert await _hot_reload.reload_if_stale(app) is True

            _write_config(home, {"search": {"default_top_k": 13}})
            newest = asyncio.create_task(
                client.post("/api/config/save") if save else _hot_reload.reload_if_stale(app)
            )
            tasks.append(newest)
            assert await asyncio.to_thread(entered[13].wait, 10)

            release[11].set()
            assert await older is False
            late = _hot_reload.get_reload_error(app)
            assert late is not None and late.message == "ValueError: older"
            release[13].set()
            result = await newest
        finally:
            for event in release.values():
                event.set()
            await asyncio.gather(*tasks, return_exceptions=True)

        if save:
            assert result.status_code == (200 if newest_is_valid else 409), result.text
        else:
            assert result is newest_is_valid
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["search"]["default_top_k"] == 13
        assert app.state.config.search.default_top_k == (13 if newest_is_valid else 12)
        error = _hot_reload.get_reload_error(app)
        assert (error and error.message) == (None if newest_is_valid else "ValueError: newest")


class TestReloadErrorReleaseIsCompositeAware:
    """A banner must be released by a fix in *any* layer the reload reads.

    ``at_mtime_ns`` describes ``config.json``. A correction made in a
    ``config.d`` fragment leaves that mtime alone, so an error keyed on it
    outlives the problem — and ``_check_reload_block`` keeps answering 409.
    Reachable only because the offloaded validation lets a second reload commit
    the corrected layer set while the first attempt is still failing.
    """

    async def test_fragment_only_correction_releases_the_banner(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.chunking.bounded as bounded

        frag_dir = home / ".memtomem" / "config.d"
        frag_dir.mkdir(parents=True, exist_ok=True)
        frag = frag_dir / "10-local.json"

        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"mmr": {"enabled": False}})
        write_new_revision(frag, json.dumps({"search": {"default_top_k": 5}}))
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()
        app.state.last_reload_error = None

        override_mtime_before = _hot_reload.get_config_mtime_ns()

        # An attempt against a fragment edit fails.
        write_new_revision(frag, json.dumps({"search": {"default_top_k": 6}}))
        monkeypatch.setattr(
            bounded,
            "validate_budget_configuration",
            lambda *a, **k: (_ for _ in ()).throw(ValueError("bad fragment")),
        )
        assert await _hot_reload.reload_if_stale(app) is False
        err = _hot_reload.get_reload_error(app)
        assert err is not None

        # The fragment is corrected. config.json never moved.
        monkeypatch.setattr(bounded, "validate_budget_configuration", lambda *a, **k: None)
        write_new_revision(frag, json.dumps({"search": {"default_top_k": 7}}))
        assert _hot_reload.get_config_mtime_ns() == override_mtime_before, (
            "fixture no longer exercises the fragment-only path"
        )

        # Pin the state the stuck case produced: signature already matches, so
        # the release branch — not a rebuild — is what has to let go.
        _hot_reload._set_last_signature(app, _hot_reload.current_signature())
        assert _hot_reload.reload_error_is_stale(err) is True
        assert await _hot_reload.reload_if_stale(app) is False
        assert _hot_reload.get_reload_error(app) is None

    async def test_write_gate_and_release_branch_agree(self, home: Path):
        """Both consumers read the same predicate, so neither can strand the UI."""
        from fastapi import HTTPException

        from memtomem.web.routes.system import _check_reload_block

        app = create_app(lifespan=None, mode="dev")
        _write_config(home, {"mmr": {"enabled": False}})
        app.state.config = _hot_reload._build_fresh_config()
        app.state.config_signature = _hot_reload.current_signature()

        live = _hot_reload.ReloadError(
            message="boom",
            at_mtime_ns=_hot_reload.get_config_mtime_ns(),
            timestamp=time.time(),
            at_signature=_hot_reload.current_signature(),
        )
        app.state.last_reload_error = live
        assert _hot_reload.reload_error_is_stale(live) is False
        request = SimpleNamespace(app=app)
        with pytest.raises(HTTPException) as excinfo:
            _check_reload_block(request)  # type: ignore[arg-type]
        assert excinfo.value.status_code == 409

        # The disagreement case, which is the one that stranded the UI: a
        # fragment correction leaves config.json's mtime alone, so a write gate
        # reading mtime only still refuses while the release branch lets go.
        frag_dir = home / ".memtomem" / "config.d"
        frag_dir.mkdir(parents=True, exist_ok=True)
        frag = frag_dir / "10-local.json"
        write_new_revision(frag, json.dumps({"search": {"default_top_k": 7}}))
        assert live.at_mtime_ns == _hot_reload.get_config_mtime_ns(), (
            "fixture no longer exercises the fragment-only path"
        )

        assert _hot_reload.reload_error_is_stale(live) is True
        _check_reload_block(request)  # type: ignore[arg-type]  # must not raise

        # An error with no recorded signature keeps the pre-existing behaviour:
        # mtime alone decides.
        legacy = _hot_reload.ReloadError(
            message="boom",
            at_mtime_ns=_hot_reload.get_config_mtime_ns(),
            timestamp=time.time(),
        )
        assert legacy.at_signature is None
        assert _hot_reload.reload_error_is_stale(legacy) is False


class TestApplyRuntimeConfigChanges:
    def _cfg(self, *, rerank_enabled: bool, provider: str = "fastembed"):
        return SimpleNamespace(
            search=SimpleNamespace(tokenizer="unicode61"),
            rerank=SimpleNamespace(
                enabled=rerank_enabled,
                provider=provider,
                model="Xenova/ms-marco-MiniLM-L-6-v2",
                api_key="",
                oversample=2.0,
                min_pool=20,
                max_pool=200,
                timeout_s=30.0,
            ),
        )

    @staticmethod
    def _make_pipeline(*, reranker: object | None = None, rerank_config: object | None = None):
        """A real SearchPipeline: ``_sync_reranker`` swaps via
        ``SearchPipeline.swap_reranker`` (#1777), so a SimpleNamespace fake
        no longer satisfies the surface it drives."""
        from memtomem.config import SearchConfig
        from memtomem.search.pipeline import SearchPipeline

        pipeline = SearchPipeline(
            storage=AsyncMock(),
            embedder=AsyncMock(),
            config=SearchConfig(enable_bm25=True, enable_dense=False),
            reranker=reranker,
            rerank_config=rerank_config,
        )
        pipeline.invalidate_cache = MagicMock()  # type: ignore[method-assign]
        return pipeline

    async def test_tokenizer_change_rebuilds_with_the_new_tokenizer(self):
        """The switch is the rebuild's, made once it is admitted (#3193)."""
        old = MagicMock()
        old.search.tokenizer = "unicode61"
        new = MagicMock()
        new.search.tokenizer = "kiwi"

        storage = AsyncMock()
        storage.set_fts_tokenizer = MagicMock()
        storage.rebuild_fts = AsyncMock(return_value=5)
        search_pipeline = MagicMock()

        await _hot_reload.apply_runtime_config_changes(
            old, new, storage=storage, search_pipeline=search_pipeline
        )
        # Give the scheduled rebuild a chance to run.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        storage.set_fts_tokenizer.assert_not_called()
        storage.rebuild_fts.assert_awaited_once_with(tokenizer="kiwi")
        search_pipeline.invalidate_cache.assert_called_once()

    async def test_no_tokenizer_change_skips_fts_rebuild(self):
        old = MagicMock()
        old.search.tokenizer = "unicode61"
        new = MagicMock()
        new.search.tokenizer = "unicode61"

        storage = AsyncMock()
        storage.rebuild_fts = AsyncMock(return_value=0)
        search_pipeline = MagicMock()

        await _hot_reload.apply_runtime_config_changes(
            old, new, storage=storage, search_pipeline=search_pipeline
        )

        storage.rebuild_fts.assert_not_called()
        search_pipeline.invalidate_cache.assert_called_once()

    async def test_rerank_change_rebuilds_live_pipeline_reranker(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.search.reranker.factory as factory

        old = self._cfg(rerank_enabled=False)
        new = self._cfg(rerank_enabled=True)
        reranker = object()
        monkeypatch.setattr(factory, "create_reranker", lambda cfg: reranker)
        search_pipeline = self._make_pipeline()

        await _hot_reload.apply_runtime_config_changes(old, new, search_pipeline=search_pipeline)

        assert search_pipeline._reranker is reranker
        assert search_pipeline._rerank_config is new.rerank
        search_pipeline.invalidate_cache.assert_called_once()

    async def test_rerank_disable_clears_live_pipeline_reranker(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.search.reranker.factory as factory

        class StubReranker:
            def __init__(self):
                self.closed = False

            async def close(self):
                self.closed = True

        old = self._cfg(rerank_enabled=True)
        new = self._cfg(rerank_enabled=False)
        old_reranker = StubReranker()
        monkeypatch.setattr(factory, "create_reranker", lambda cfg: None)
        search_pipeline = self._make_pipeline(reranker=old_reranker, rerank_config=old.rerank)

        await _hot_reload.apply_runtime_config_changes(old, new, search_pipeline=search_pipeline)

        assert search_pipeline._reranker is None
        assert search_pipeline._rerank_config is None
        assert old_reranker.closed is True
        search_pipeline.invalidate_cache.assert_called_once()

    async def test_rerank_disk_edit_lazy_load_failure_keeps_previous(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Disk hot-reload mirrors the PATCH path: a reranker that can't
        load (e.g. missing fastembed dep) leaves the previous live
        instance in place instead of silently breaking search."""
        import memtomem.search.reranker.factory as factory

        class BrokenReranker:
            def __init__(self):
                self.closed = False

            def _get_model(self):
                raise ImportError("fastembed is required")

            async def close(self):
                self.closed = True

        class PrevReranker:
            def __init__(self):
                self.closed = False

            async def close(self):
                self.closed = True

        broken = BrokenReranker()
        previous = PrevReranker()
        old = self._cfg(rerank_enabled=False)
        new = self._cfg(rerank_enabled=True)
        monkeypatch.setattr(factory, "create_reranker", lambda cfg: broken)
        search_pipeline = self._make_pipeline(reranker=previous)

        await _hot_reload.apply_runtime_config_changes(old, new, search_pipeline=search_pipeline)

        assert search_pipeline._reranker is previous
        assert previous.closed is False
        search_pipeline.invalidate_cache.assert_called_once()

    async def test_rerank_disk_edit_factory_failure_keeps_previous(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A factory that raises mid-disk-reload leaves state untouched."""
        import memtomem.search.reranker.factory as factory

        class PrevReranker:
            def __init__(self):
                self.closed = False

            async def close(self):
                self.closed = True

        previous = PrevReranker()
        old = self._cfg(rerank_enabled=False)
        new = self._cfg(rerank_enabled=True)

        def _boom(cfg):
            raise RuntimeError("factory exploded")

        monkeypatch.setattr(factory, "create_reranker", _boom)
        search_pipeline = self._make_pipeline(reranker=previous)

        await _hot_reload.apply_runtime_config_changes(old, new, search_pipeline=search_pipeline)

        assert search_pipeline._reranker is previous
        assert previous.closed is False
        search_pipeline.invalidate_cache.assert_called_once()

    async def test_rerank_disk_edit_lazy_load_runs_off_event_loop_thread(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.search.reranker.factory as factory

        class LazyReranker:
            def _get_model(self):
                load_thread_ids.append(threading.get_ident())
                return object()

        load_thread_ids: list[int] = []
        old = self._cfg(rerank_enabled=False)
        new = self._cfg(rerank_enabled=True)
        monkeypatch.setattr(factory, "create_reranker", lambda cfg: LazyReranker())
        search_pipeline = self._make_pipeline()

        event_loop_thread_id = threading.get_ident()
        await _hot_reload.apply_runtime_config_changes(old, new, search_pipeline=search_pipeline)

        assert load_thread_ids
        assert load_thread_ids[0] != event_loop_thread_id

    async def test_rerank_disk_edit_drops_stale_install_if_config_drifts(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """While ``_get_model`` runs on a worker thread, a concurrent
        PATCH can overwrite ``app.state.config``. When the disk-side load
        returns, its candidate snapshot is no longer current — the guard
        at ``_sync_reranker`` must discard the loaded instance (and
        ``close()`` it) instead of clobbering the live pipeline.
        """
        import memtomem.search.reranker.factory as factory

        app = create_app(lifespan=None, mode="dev")
        old = self._cfg(rerank_enabled=False)
        new = self._cfg(rerank_enabled=True)
        drifted = self._cfg(rerank_enabled=True, provider="other-provider")
        app.state.config = new

        class DriftingReranker:
            def __init__(self):
                self.closed = False

            def _get_model(self):
                # Simulate a concurrent PATCH landing during the
                # ``asyncio.to_thread`` window — by the time the load
                # completes, ``app.state.config`` no longer matches the
                # snapshot the disk reload captured.
                app.state.config = drifted

            async def close(self):
                self.closed = True

        loaded = DriftingReranker()
        monkeypatch.setattr(factory, "create_reranker", lambda cfg: loaded)
        previous = SimpleNamespace()
        search_pipeline = self._make_pipeline(reranker=previous)

        await _hot_reload.apply_runtime_config_changes(
            old, new, search_pipeline=search_pipeline, app=app
        )

        assert search_pipeline._reranker is previous
        assert loaded.closed is True
        search_pipeline.invalidate_cache.assert_called_once()

    async def test_rerank_hot_reload_defers_close_while_search_in_flight(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """#1777: the real disk hot-reload flow must not close a reranker an
        in-flight search still leases — the swapped-out instance survives
        through Stage 3b of that search and closes exactly once afterwards.
        """
        import memtomem.search.reranker.factory as factory

        class CloseAwareReranker:
            def __init__(self):
                self.rerank_calls = 0
                self.close_calls = 0

            async def rerank(self, query, results, top_k):
                if self.close_calls:
                    raise AssertionError("rerank() called after close()")
                self.rerank_calls += 1
                return list(reversed(results))[:top_k]

            async def close(self):
                self.close_calls += 1

        from uuid import uuid4

        from memtomem.models import Chunk, ChunkMetadata, SearchResult

        fused_input = [
            SearchResult(
                chunk=Chunk(
                    content=f"chunk{i}",
                    metadata=ChunkMetadata(source_file=Path(f"/tmp/chunk{i}.md")),
                    id=uuid4(),
                    embedding=[],
                ),
                score=1.0 / (i + 1),
                rank=i + 1,
                source="fused",
            )
            for i in range(20)
        ]

        old = self._cfg(rerank_enabled=True)
        new = self._cfg(rerank_enabled=False)
        old_reranker = CloseAwareReranker()
        monkeypatch.setattr(factory, "create_reranker", lambda cfg: None)
        search_pipeline = self._make_pipeline(reranker=old_reranker, rerank_config=old.rerank)

        release = asyncio.Event()

        async def blocked_bm25(*args, **kwargs):
            await release.wait()
            return fused_input

        storage = search_pipeline._storage
        storage.bm25_search = AsyncMock(side_effect=blocked_bm25)
        storage.dense_search = AsyncMock(return_value=[])
        storage.increment_access = AsyncMock()
        storage.save_query_history = AsyncMock()
        storage.get_access_counts = AsyncMock(return_value={})
        storage.get_embeddings_for_chunks = AsyncMock(return_value={})
        storage.get_importance_scores = AsyncMock(return_value={})
        storage.count_chunks_by_ns_prefix = AsyncMock(return_value=0)

        search_task = asyncio.create_task(search_pipeline.search("anything", top_k=10))
        await asyncio.sleep(0)  # let the search reach the blocked retrieval

        await _hot_reload.apply_runtime_config_changes(old, new, search_pipeline=search_pipeline)

        assert search_pipeline._reranker is None  # new generation published
        assert old_reranker.close_calls == 0  # leased: close deferred

        release.set()
        results, _ = await search_task

        # The in-flight search finished Stage 3b on the live old instance.
        assert old_reranker.rerank_calls == 1
        assert [r.chunk.id for r in results] == [r.chunk.id for r in reversed(fused_input)][:10]

        if search_pipeline._bg_tasks:
            await asyncio.gather(*search_pipeline._bg_tasks)
        assert old_reranker.close_calls == 1


class TestScheduleFtsRebuildCoalescing:
    """Singleton + coalescing for back-to-back tokenizer changes (issue #278).

    These tests exercise ``_schedule_fts_rebuild`` directly so we can gate
    the "in flight" window with an ``asyncio.Event``; using the public
    ``apply_runtime_config_changes`` would still reach the same code path
    but leaves less room to pin timing.
    """

    def _make_app(self):
        from types import SimpleNamespace

        return SimpleNamespace(state=SimpleNamespace())

    async def test_back_to_back_calls_coalesce_into_one_pending(self):
        """Calls that land while a rebuild is in flight collapse into a single
        follow-up rebuild using the most recent tokenizer (not one per call).
        """
        gate = asyncio.Event()
        call_tokenizers: list[str] = []

        async def _slow_rebuild(*, tokenizer=None):
            # Snapshot "who ran" by reading the task-local state via the
            # follow-up tokenizer the scheduler passes into _run_one. We
            # can't intercept the argument directly (closure), so we use the
            # number of calls as a proxy and assert pending transitions.
            call_tokenizers.append("running")
            await gate.wait()
            return 0

        storage = AsyncMock()
        storage.rebuild_fts = _slow_rebuild

        app = self._make_app()

        # First call → starts a real task (gated).
        await _hot_reload._schedule_fts_rebuild(storage, "unicode61", app=app)
        await asyncio.sleep(0)  # let task start + enter wait()

        first_task = app.state.fts_rebuild_task
        assert first_task is not None
        assert not first_task.done()

        # Second call lands while first is in flight → should coalesce.
        await _hot_reload._schedule_fts_rebuild(storage, "kiwipiepy", app=app)
        assert app.state.fts_rebuild_task is first_task, "must not replace in-flight task"
        assert app.state.fts_rebuild_pending == "kiwipiepy"

        # Third call also coalesces — overwriting pending with the latest.
        await _hot_reload._schedule_fts_rebuild(storage, "unicode61", app=app)
        assert app.state.fts_rebuild_task is first_task
        assert app.state.fts_rebuild_pending == "unicode61"

        # Release the gate — the first rebuild completes, then the coalesced
        # follow-up runs once, then the loop exits.
        gate.set()
        await asyncio.wait_for(first_task, timeout=1.0)

        # Exactly two rebuild passes: the original + one coalesced.
        assert len(call_tokenizers) == 2, call_tokenizers
        assert app.state.fts_rebuild_pending is None

    async def test_rebuilds_do_not_run_in_parallel(self):
        """Even with many rapid calls, rebuild intervals never overlap."""
        intervals: list[tuple[float, float]] = []

        async def _rebuild(*, tokenizer=None):
            start = asyncio.get_event_loop().time()
            # Tiny sleep to make overlap detectable if it were to happen.
            await asyncio.sleep(0.02)
            intervals.append((start, asyncio.get_event_loop().time()))
            return 0

        storage = AsyncMock()
        storage.rebuild_fts = _rebuild

        app = self._make_app()

        for tok in ("a", "b", "c", "d"):
            await _hot_reload._schedule_fts_rebuild(storage, tok, app=app)
            await asyncio.sleep(0)

        # Wait for the running task chain to complete.
        task = app.state.fts_rebuild_task
        assert task is not None
        await asyncio.wait_for(task, timeout=2.0)

        # No overlap: each interval ends before the next begins.
        intervals.sort()
        for (s1, e1), (s2, _e2) in zip(intervals, intervals[1:]):
            assert e1 <= s2, f"overlap: {(s1, e1)} vs {(s2, _e2)}"
        # At most 2 rebuilds: the first + one coalesced follow-up covering
        # everything queued after it (not one per call).
        assert len(intervals) <= 2

    async def test_finished_task_allows_new_rebuild(self):
        """After the prior rebuild task is done, a new call starts a fresh one."""
        count = 0

        async def _rebuild(*, tokenizer=None):
            nonlocal count
            count += 1
            return 0

        storage = AsyncMock()
        storage.rebuild_fts = _rebuild

        app = self._make_app()

        await _hot_reload._schedule_fts_rebuild(storage, "a", app=app)
        await asyncio.wait_for(app.state.fts_rebuild_task, timeout=1.0)
        assert count == 1
        first_task = app.state.fts_rebuild_task

        await _hot_reload._schedule_fts_rebuild(storage, "b", app=app)
        await asyncio.wait_for(app.state.fts_rebuild_task, timeout=1.0)
        assert count == 2
        assert app.state.fts_rebuild_task is not first_task

    async def test_settle_treats_a_cancelled_rebuild_as_unsettled(self):
        """Cancellation ends the task but not its worker thread (#2214).

        ``rebuild_fts`` runs in ``asyncio.to_thread`` through a connection the
        worker opened itself, so a cancelled task is precisely the state that
        must *not* be reported as settled — reporting it would release the
        lifecycle barrier over a store still being written.
        """
        app = self._make_app()

        async def _rebuild() -> None:
            await asyncio.Event().wait()

        task = asyncio.create_task(_rebuild())
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        app.state.fts_rebuild_task = task

        settled, cancelled = await _hot_reload.settle_fts_rebuild(app)
        assert settled is False, "a cancelled rebuild is not a settled one"
        assert cancelled is None

    async def test_settle_returns_true_when_the_rebuild_finished(self):
        app = self._make_app()

        async def _rebuild() -> None:
            return None

        task = asyncio.create_task(_rebuild())
        await task
        app.state.fts_rebuild_task = task

        assert await _hot_reload.settle_fts_rebuild(app) == (True, None)

    async def test_settle_times_out_without_cancelling_the_rebuild(self):
        """On expiry the rebuild is left alone — cancelling it would not stop
        the worker thread, and the caller downgrades the close instead."""
        app = self._make_app()
        started = asyncio.Event()

        async def _rebuild() -> None:
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(_rebuild())
        await started.wait()
        app.state.fts_rebuild_task = task
        try:
            settled, cancelled = await _hot_reload.settle_fts_rebuild(app, timeout=0.01)
            assert settled is False
            assert cancelled is None
            assert not task.cancelled(), "settling must wait, never cancel"
            assert not task.done()
        finally:
            task.cancel()

    async def test_call_without_app_runs_inline(self):
        """No app means no handle to settle at shutdown, so it runs inline (#2214).

        The rebuild's worker thread opens its own writer connection, so a
        background task nobody can await would keep writing through a closing
        store. Without an ``app`` the caller's own await is the settlement —
        each call has finished by the time it returns.
        """
        calls = []
        finished = []

        async def _rebuild(*, tokenizer=None):
            calls.append(1)
            await asyncio.sleep(0)  # a real rebuild yields; make that visible
            finished.append(1)
            return 0

        storage = AsyncMock()
        storage.rebuild_fts = _rebuild

        await _hot_reload._schedule_fts_rebuild(storage, "x")
        assert finished == [1], "the rebuild must be complete when the call returns"
        await _hot_reload._schedule_fts_rebuild(storage, "y")

        # Still no coalescing on this path: both requested rebuilds run.
        assert len(calls) == 2
        assert not _hot_reload.__dict__.get("_BG_TASKS"), "no untracked task set should remain"


# ---------------------------------------------------------------------------
# Mutex guard: the lock rename must keep the public name stable for other
# call sites that may import it. Regression guard against silent drift.
# ---------------------------------------------------------------------------


def test_system_module_exposes_renamed_lock():
    from memtomem.web.routes import system

    assert hasattr(system, "_config_lock")
    # The old name is intentionally removed — fail loudly if someone
    # re-adds an alias pointing at the same lock (splits guarantees).
    assert not hasattr(system, "_config_patch_lock")


# ---------------------------------------------------------------------------
# Issue #3994 — PATCH rerank validation vs concurrent GET /api/config reload
# ---------------------------------------------------------------------------


def _make_fake_reranker_factory():
    """Return a ``(factory, created)`` pair tracking closed reranker stubs."""
    created: list[SimpleNamespace] = []

    def fake_create_reranker(_cfg):
        inst = SimpleNamespace(closed=False)

        async def _close():
            inst.closed = True

        inst.close = _close
        created.append(inst)
        return inst

    return fake_create_reranker, created


async def test_patch_rerank_retries_when_get_reloads_config_during_validation(
    home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """A GET /api/config reload during reranker validation must not leave
    PATCH mutating, reporting, and saving the stale pre-reload config object.
    """
    import memtomem.web.routes.system as _sys_routes

    _write_config(home, {"search": {"default_top_k": 10}, "rerank": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    fake_create_reranker, created = _make_fake_reranker_factory()
    calls = 0

    async def fake_validate(_reranker):
        nonlocal calls
        calls += 1
        if calls == 1:
            _write_config(home, {"search": {"default_top_k": 42}, "rerank": {"enabled": False}})
            get_resp = await client.get("/api/config")
            assert get_resp.status_code == 200

    monkeypatch.setattr(_sys_routes, "create_reranker", fake_create_reranker)
    monkeypatch.setattr(_sys_routes, "_validate_reranker_ready", fake_validate)

    resp = await client.patch("/api/config?persist=true", json={"rerank": {"enabled": True}})
    assert resp.status_code == 200, resp.text

    assert calls == 2
    assert len(created) == 2
    assert created[0].closed is True
    assert created[1].closed is False

    assert app.state.config.search.default_top_k == 42
    assert app.state.config.rerank.enabled is True
    on_disk = json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))
    assert on_disk["search"]["default_top_k"] == 42
    assert on_disk["rerank"]["enabled"] is True

    app.state.search_pipeline.swap_reranker.assert_awaited_once()
    swapped_reranker = app.state.search_pipeline.swap_reranker.call_args.args[0]
    assert swapped_reranker is created[1]


async def test_patch_rerank_refuses_when_disk_breaks_during_validation(
    home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """If a concurrent GET records a reload error while PATCH is awaiting
    reranker validation, PATCH must refuse with 409 rather than overwrite the
    broken file on disk.
    """
    import memtomem.web.routes.system as _sys_routes

    cfg_path = _write_config(home, {"search": {"default_top_k": 10}, "rerank": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    fake_create_reranker, created = _make_fake_reranker_factory()

    async def fake_validate(_reranker):
        write_new_revision(cfg_path, '{"search":')
        get_resp = await client.get("/api/config")
        assert get_resp.status_code == 200
        assert get_resp.json()["config_reload_error"] is not None

    monkeypatch.setattr(_sys_routes, "create_reranker", fake_create_reranker)
    monkeypatch.setattr(_sys_routes, "_validate_reranker_ready", fake_validate)

    resp = await client.patch("/api/config?persist=true", json={"rerank": {"enabled": True}})
    assert resp.status_code == 409, resp.text
    assert len(created) == 1
    assert created[0].closed is True
    assert cfg_path.read_text(encoding="utf-8") == '{"search":'
    assert app.state.config.rerank.enabled is False


async def test_patch_rerank_retries_after_validation_failure_when_config_reloaded(
    home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """If rerank validation fails after a concurrent GET swapped app.state.config,
    PATCH retries on the live config instead of applying remaining sections to
    the stale object.
    """
    import memtomem.web.routes.system as _sys_routes

    _write_config(home, {"search": {"default_top_k": 10}, "rerank": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    fake_create_reranker, created = _make_fake_reranker_factory()
    calls = 0

    async def fake_validate(_reranker):
        nonlocal calls
        calls += 1
        if calls == 1:
            _write_config(home, {"search": {"default_top_k": 77}, "rerank": {"enabled": False}})
            assert (await client.get("/api/config")).status_code == 200
            raise RuntimeError("transient load failure")

    monkeypatch.setattr(_sys_routes, "create_reranker", fake_create_reranker)
    monkeypatch.setattr(_sys_routes, "_validate_reranker_ready", fake_validate)

    resp = await client.patch(
        "/api/config?persist=true",
        json={"rerank": {"enabled": True}, "search": {"default_top_k": 25}},
    )
    assert resp.status_code == 200, resp.text

    assert calls == 2
    assert created[0].closed is True
    assert created[1].closed is False

    applied_by_field = {item["field"]: item for item in resp.json()["applied"]}
    assert applied_by_field["search.default_top_k"]["old_value"] == "77"
    assert applied_by_field["search.default_top_k"]["new_value"] == "25"
    assert app.state.config.search.default_top_k == 25
    assert app.state.config.rerank.enabled is True


async def test_patch_rerank_returns_409_when_config_keeps_reloading_past_retry_limit(
    home: Path, app, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """Bounded retries prevent spinning forever if disk keeps reloading."""
    import memtomem.web.routes.system as _sys_routes
    from memtomem.web.routes.system_config import _MAX_PATCH_RELOAD_ATTEMPTS

    _write_config(home, {"search": {"default_top_k": 10}, "rerank": {"enabled": False}})
    app.state.config = _hot_reload._build_fresh_config()
    app.state.config_signature = _hot_reload.current_signature()

    fake_create_reranker, created = _make_fake_reranker_factory()
    calls = 0

    async def fake_validate(_reranker):
        nonlocal calls
        calls += 1
        _write_config(
            home,
            {"search": {"default_top_k": 10 + calls}, "rerank": {"enabled": False}},
        )
        assert (await client.get("/api/config")).status_code == 200

    monkeypatch.setattr(_sys_routes, "create_reranker", fake_create_reranker)
    monkeypatch.setattr(_sys_routes, "_validate_reranker_ready", fake_validate)

    resp = await client.patch("/api/config?persist=true", json={"rerank": {"enabled": True}})
    assert resp.status_code == 409, resp.text
    assert calls == _MAX_PATCH_RELOAD_ATTEMPTS
    assert len(created) == _MAX_PATCH_RELOAD_ATTEMPTS
    assert all(inst.closed for inst in created)
    assert app.state.config.search.default_top_k == 10 + _MAX_PATCH_RELOAD_ATTEMPTS
    assert app.state.config.rerank.enabled is False


# Silence "imported but unused" for ``time`` and ``pytest`` on trimmed runs.
_ = (time, pytest)
