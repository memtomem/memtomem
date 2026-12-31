"""Tests for ``app_lifespan`` startup + shutdown semantics (#399 Phase 3).

Phase 3 slimmed ``app_lifespan`` to:

* startup = load env, set up logging, allocate webhook manager,
  allocate ``AppContext`` (no ``ensure_initialized`` call, no DB touch);
* shutdown = close webhook then ``ctx.close()`` (which itself stops any
  background loops and closes components ``ensure_initialized`` started).

These tests pin the new shape so a regression — e.g. someone adding a
``ctx.ensure_initialized()`` back into the startup path — fails loudly.
The earlier pre-Phase-3 helper ``_teardown_startup_resources`` is gone;
its order/idempotency invariants now live on ``AppContext.close`` and
are covered in ``test_server_app_context.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest

import memtomem.server as server_mod
from memtomem import config as config_mod
from memtomem.config import Mem2MemConfig
from memtomem.context._atomic import _file_lock, _lock_path_for, observe_lock_contention
from memtomem.server import lifespan as lifespan_mod
from .helpers import set_home


# ── helpers ───────────────────────────────────────────────────────────


class _FakeWebhook:
    def __init__(self, *_args: object, **_kwargs: object) -> None:
        self.close = AsyncMock()


def _enable_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MEMTOMEM_WEBHOOK__ENABLED", "true")
    monkeypatch.setenv("MEMTOMEM_WEBHOOK__URL", "https://example.invalid/hook")


def _stub_webhook_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    import memtomem.server.webhooks as webhooks_mod

    monkeypatch.setattr(webhooks_mod, "WebhookManager", _FakeWebhook)


# ── handshake-only path ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_lifespan_yields_context_without_initializing_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole point of Phase 3: handshake (lifespan enter → exit
    without any tool call) must leave ``_components`` ``None`` so the
    SQLite DB is never opened. A regression where someone adds an
    ``await ctx.ensure_initialized()`` back into the startup path would
    flip this assertion."""
    # Disable webhook so we don't have to mock it for this minimal case.
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__ENABLED", raising=False)
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__URL", raising=False)

    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        assert ctx is not None
        assert ctx._components is None, "lifespan must not eagerly init components"
        assert ctx._watcher is None, "lifespan must not eagerly start watcher"
        assert ctx._scheduler is None
        assert ctx._policy_scheduler is None
        assert ctx._health_watchdog is None


@pytest.mark.asyncio
async def test_handshake_defers_legacy_config_migration_until_initialization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import memtomem.config as config_mod
    import memtomem.server.component_factory as factory_mod

    home = tmp_path / "home"
    config_dir = home / ".memtomem"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    provider_dir = tmp_path / "provider-memory"
    provider_dir.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setattr(config_mod, "_canonical_provider_dirs", lambda: [provider_dir])
    monkeypatch.setenv("MEMTOMEM_WEBHOOK__ENABLED", "false")
    monkeypatch.setenv("MEMTOMEM_WARMUP__ENABLED", "false")

    async def stop_after_migration(*_args, **_kwargs):
        raise RuntimeError("stop after migration")

    monkeypatch.setattr(factory_mod, "create_components", stop_after_migration)

    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        assert config_path.read_text(encoding="utf-8") == "{}"
        ctx.register_server_instance = False
        with pytest.raises(RuntimeError, match="stop after migration"):
            await ctx.ensure_initialized()

        migrated = json.loads(config_path.read_text(encoding="utf-8"))
        assert migrated["indexing"]["auto_discover"] is False
        assert provider_dir.resolve() in {
            Path(value).expanduser().resolve() for value in migrated["indexing"]["memory_dirs"]
        }


@pytest.mark.asyncio
async def test_first_initialization_reloads_fragments_changed_after_handshake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import memtomem.server.component_factory as factory_mod

    home = tmp_path / "home"
    fragment_dir = home / ".memtomem" / "config.d"
    fragment_dir.mkdir(parents=True)
    fragment = fragment_dir / "10-search.json"
    fragment.write_text(json.dumps({"search": {"default_top_k": 11}}), encoding="utf-8")
    set_home(monkeypatch, home)
    monkeypatch.setenv("MEMTOMEM_WEBHOOK__ENABLED", "false")
    monkeypatch.setenv("MEMTOMEM_WARMUP__ENABLED", "false")

    captured: dict[str, object] = {}

    async def stop_after_reload(config, **kwargs):  # type: ignore[no-untyped-def]
        captured["top_k"] = config.search.default_top_k
        captured["load_ambient_config"] = kwargs["load_ambient_config"]
        raise RuntimeError("stop after reload")

    monkeypatch.setattr(factory_mod, "create_components", stop_after_reload)

    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        assert ctx.config.search.default_top_k == 11
        fragment.write_text(json.dumps({"search": {"default_top_k": 37}}), encoding="utf-8")

        ctx.register_server_instance = False
        with pytest.raises(RuntimeError, match="stop after reload"):
            await ctx.ensure_initialized()

        assert ctx.config.search.default_top_k == 37
        assert captured == {"top_k": 37, "load_ambient_config": False}


@pytest.mark.asyncio
async def test_handshake_tolerates_malformed_config_without_rewriting_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    config_dir = home / ".memtomem"
    config_dir.mkdir(parents=True)
    config_path = config_dir / "config.json"
    malformed = "{not-json"
    config_path.write_text(malformed, encoding="utf-8")
    set_home(monkeypatch, home)
    monkeypatch.setenv("MEMTOMEM_WEBHOOK__ENABLED", "false")
    monkeypatch.setenv("MEMTOMEM_WARMUP__ENABLED", "false")

    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        assert ctx._components is None

    assert config_path.read_text(encoding="utf-8") == malformed


# ── shutdown ordering ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_lifespan_closes_webhook_before_ctx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Webhook closes first so outstanding network retries drop before
    the (slower) component teardown — same rationale as the pre-Phase-3
    ``_teardown_startup_resources`` doc."""
    _enable_webhook(monkeypatch)
    _stub_webhook_manager(monkeypatch)

    order: list[str] = []
    captured: dict[str, object] = {}

    async def _record_webhook_close() -> None:
        order.append("webhook")

    async def _record_ctx_close(self) -> None:  # type: ignore[no-untyped-def]
        order.append("ctx")

    # Stub WebhookManager.close to record without doing any work.
    import memtomem.server.webhooks as webhooks_mod

    class _RecordingWebhook:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.close = _record_webhook_close
            captured["webhook"] = self

    monkeypatch.setattr(webhooks_mod, "WebhookManager", _RecordingWebhook)

    # Stub AppContext.close so we don't have to drag in real components.
    import memtomem.server.context as context_mod

    monkeypatch.setattr(context_mod.AppContext, "close", _record_ctx_close)

    async with lifespan_mod.app_lifespan(MagicMock()):
        pass

    assert order == ["webhook", "ctx"], (
        f"webhook must close before ctx (PR #404 rationale); got {order}"
    )


@pytest.mark.asyncio
async def test_lifespan_continues_teardown_after_webhook_close_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If webhook ``close()`` raises ``Exception``, ``ctx.close()`` must
    still run — partial shutdown is worse than a logged failure."""
    _enable_webhook(monkeypatch)

    ctx_closed = False

    async def _bad_webhook_close() -> None:
        raise RuntimeError("webhook close boom")

    async def _record_ctx_close(self) -> None:  # type: ignore[no-untyped-def]
        nonlocal ctx_closed
        ctx_closed = True

    import memtomem.server.webhooks as webhooks_mod

    class _BadWebhook:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.close = _bad_webhook_close

    monkeypatch.setattr(webhooks_mod, "WebhookManager", _BadWebhook)

    import memtomem.server.context as context_mod

    monkeypatch.setattr(context_mod.AppContext, "close", _record_ctx_close)

    async with lifespan_mod.app_lifespan(MagicMock()):
        pass

    assert ctx_closed, "ctx.close must run even if webhook close raised"


@pytest.mark.asyncio
async def test_lifespan_reraises_cancellation_during_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``CancelledError`` from a teardown step must propagate so task
    cancellation is observable — masking it would let shutdown look
    successful when in fact the loop was being torn down out from under
    us. Mirrors PR #406 / `feedback_cancelled_error_except_gap.md`."""
    import asyncio

    _enable_webhook(monkeypatch)

    async def _cancel_webhook_close() -> None:
        raise asyncio.CancelledError()

    import memtomem.server.webhooks as webhooks_mod

    class _CancelWebhook:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.close = _cancel_webhook_close

    monkeypatch.setattr(webhooks_mod, "WebhookManager", _CancelWebhook)

    with pytest.raises(asyncio.CancelledError):
        async with lifespan_mod.app_lifespan(MagicMock()):
            pass


# ── startup-failure path ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_lifespan_cleans_up_webhook_when_appcontext_init_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If ``AppContext()`` raises (very rare — it's allocation-only —
    but possible if dataclass field defaults change), the partially-
    constructed webhook must still be closed before the lifespan
    re-raises. This covers the startup-failure ``except BaseException``
    branch in ``app_lifespan``."""
    _enable_webhook(monkeypatch)

    closed = False

    async def _record_close() -> None:
        nonlocal closed
        closed = True

    import memtomem.server.webhooks as webhooks_mod

    class _RecordingWebhook:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.close = _record_close

    monkeypatch.setattr(webhooks_mod, "WebhookManager", _RecordingWebhook)

    # Force AppContext construction to raise. ``lifespan_mod`` already
    # imported the symbol with ``from .context import AppContext``, so we
    # patch the *binding inside lifespan_mod* — patching the source module
    # would leave the lifespan-local reference pointing at the real class.
    def _boom_init(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("appcontext boom")

    monkeypatch.setattr(lifespan_mod, "AppContext", _boom_init)

    with pytest.raises(RuntimeError, match="appcontext boom"):
        async with lifespan_mod.app_lifespan(MagicMock()):
            pytest.fail("yield should not be reached")

    assert closed, "webhook must be closed when AppContext construction fails"


# ── dotenv loading (#1508) ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_lifespan_invokes_dotenv_loader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Startup must call ``_load_dotenv()`` exactly once. The suite-wide
    conftest fixture no-ops the loader (#1508), so this spy — layered on
    top of that no-op — is the only remaining coverage that the production
    startup path still wires it."""
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__ENABLED", raising=False)
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__URL", raising=False)

    calls: list[None] = []
    monkeypatch.setattr(lifespan_mod, "_load_dotenv", lambda: calls.append(None))

    async with lifespan_mod.app_lifespan(MagicMock()):
        pass

    assert len(calls) == 1, f"_load_dotenv must run once at startup; ran {len(calls)}×"


@pytest.mark.asyncio
async def test_lifespan_under_test_does_not_source_repo_dotenv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end wiring pin for #1508: with the conftest hermeticity
    fixture active, entering the *real* lifespan must leave the bare
    langfuse env absent — even on a dev machine whose repo-root ``.env``
    defines it. Before the fix, this test polluted ``os.environ`` for
    every later test in the run (the four ``test_session_tracing``
    validator failures)."""
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__ENABLED", raising=False)
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__URL", raising=False)

    async with lifespan_mod.app_lifespan(MagicMock()):
        pass

    assert "LANGFUSE_PUBLIC_KEY" not in os.environ
    assert "LANGFUSE_SECRET_KEY" not in os.environ


@pytest.mark.real_dotenv
def test_load_dotenv_does_not_override_existing_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real loader must keep already-exported env vars (python-dotenv's
    ``override=False`` default): a repo-root ``.env`` may *add* to the
    environment but never replace explicit configuration. Marked
    ``real_dotenv`` to opt out of the conftest no-op; the loader resolves
    ``.env`` upward from the source tree, so on a dev machine it may add
    that file's other keys — the snapshot/restore keeps this test from
    becoming the very polluter #1508 fixed."""
    snapshot = dict(os.environ)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "sentinel-keep-me")
    try:
        lifespan_mod._load_dotenv()
        assert os.environ["LANGFUSE_PUBLIC_KEY"] == "sentinel-keep-me"
    finally:
        os.environ.clear()
        os.environ.update(snapshot)


# ── .env: only MEMTOMEM_* keys (#2824) ────────────────────────────────


@pytest.fixture
def dotenv_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Point ``_load_dotenv`` at a scratch ``.env`` and restore ``os.environ``.

    ``find_dotenv`` is patched because the real one starts at the installed
    source file, which in a checkout can reach a developer's repo-root
    ``.env`` (#1508). The loader writes ``os.environ`` directly, so the
    snapshot is restored by hand rather than through ``monkeypatch``.
    """
    import dotenv

    path = tmp_path / ".env"
    find_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_find_dotenv(*args: object, **kwargs: object) -> str:
        find_calls.append((args, kwargs))
        return str(path) if path.exists() else ""

    monkeypatch.setattr(dotenv, "find_dotenv", fake_find_dotenv)
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    snapshot = dict(os.environ)
    try:
        yield path, find_calls
    finally:
        os.environ.clear()
        os.environ.update(snapshot)


_PARITY_ENV = """\
MEMTOMEM_T2824_PLAIN=plain
MEMTOMEM_T2824_EXPORTED=file-value
MEMTOMEM_T2824_REF=${MEMTOMEM_T2824_EXPORTED}
MEMTOMEM_T2824_EMPTY=
MEMTOMEM_T2824_NOVALUE
memtomem_t2824_lower=lower
MEMTOMEM_T2824_UNICODE=é
T2824_UNRELATED=unrelated-secret
MEMTOMEM_T2824_FROM_UNRELATED=${T2824_UNRELATED}
"""


@pytest.mark.real_dotenv
def test_dotenv_applies_the_memtomem_subset_of_load_dotenv(dotenv_file) -> None:
    """Parity pin for the ``DotEnv`` resolver (#2824): python-dotenv is
    capped at the tested minor because ``DotEnv`` is not public API, and
    this is the test a widened range has to pass. Whatever ``load_dotenv()``
    would set for a ``MEMTOMEM_*`` key, ``_load_dotenv`` sets identically —
    interpolation with the exported value first, empty versus missing
    values, a lowercase prefix, a non-ASCII value, and a reference to an
    unrelated key resolved from the same file."""
    from dotenv import load_dotenv

    path, _ = dotenv_file
    path.write_text(_PARITY_ENV, encoding="utf-8")
    os.environ["MEMTOMEM_T2824_EXPORTED"] = "exported-value"
    base = dict(os.environ)

    load_dotenv(path)
    expected = {k: v for k, v in os.environ.items() if k.upper().startswith("MEMTOMEM_T2824_")}
    os.environ.clear()
    os.environ.update(base)

    left_out = lifespan_mod._load_dotenv()
    actual = {k: v for k, v in os.environ.items() if k.upper().startswith("MEMTOMEM_T2824_")}

    assert actual == expected
    assert actual["MEMTOMEM_T2824_REF"] == "exported-value"
    assert actual["MEMTOMEM_T2824_EMPTY"] == ""
    assert "MEMTOMEM_T2824_NOVALUE" not in actual
    assert os.environ.get("memtomem_t2824_lower") == "lower"
    assert actual["MEMTOMEM_T2824_UNICODE"] == "é"
    assert actual["MEMTOMEM_T2824_FROM_UNRELATED"] == "unrelated-secret"
    assert "T2824_UNRELATED" not in os.environ
    assert left_out == ["T2824_UNRELATED"]


@pytest.mark.real_dotenv
def test_dotenv_keeps_exported_values(dotenv_file) -> None:
    path, _ = dotenv_file
    path.write_text("T2824_SHARED=from-file\nMEMTOMEM_T2824_SET=from-file\n", encoding="utf-8")
    os.environ["T2824_SHARED"] = "exported"
    os.environ["MEMTOMEM_T2824_SET"] = "exported"

    lifespan_mod._load_dotenv()

    assert os.environ["T2824_SHARED"] == "exported"
    assert os.environ["MEMTOMEM_T2824_SET"] == "exported"


@pytest.mark.real_dotenv
def test_dotenv_skips_illegal_names_instead_of_raising(dotenv_file) -> None:
    """``load_dotenv()`` set keys one at a time and raised ``ValueError`` on
    a quoted name containing ``=`` — after the earlier keys were already
    set, and out of ``app_lifespan``, which does not catch it. Resolution
    now writes nothing, and an illegal ``MEMTOMEM_*`` name is left out like
    an unrelated key."""
    path, _ = dotenv_file
    path.write_text(
        "MEMTOMEM_T2824_BEFORE=1\n'T2824_BAD=key'=x\n'MEMTOMEM_T2824_EQ=1'=y\nMEMTOMEM_T2824_AFTER=2\n",
        encoding="utf-8",
    )

    left_out = lifespan_mod._load_dotenv()

    assert os.environ["MEMTOMEM_T2824_BEFORE"] == "1"
    assert os.environ["MEMTOMEM_T2824_AFTER"] == "2"
    assert left_out == ["T2824_BAD=key", "MEMTOMEM_T2824_EQ=1"]


@pytest.mark.real_dotenv
@pytest.mark.parametrize(("flag", "loaded"), [("1", False), ("YES", False), ("0", True)])
def test_dotenv_honours_python_dotenv_disabled(dotenv_file, flag: str, loaded: bool) -> None:
    """``PYTHON_DOTENV_DISABLED`` is checked here, not by python-dotenv:
    ``load_dotenv()`` honoured it, but the resolver this loader calls does
    not."""
    path, _ = dotenv_file
    path.write_text("MEMTOMEM_T2824_FLAG=on\n", encoding="utf-8")
    os.environ["PYTHON_DOTENV_DISABLED"] = flag

    lifespan_mod._load_dotenv()

    assert ("MEMTOMEM_T2824_FLAG" in os.environ) is loaded


@pytest.mark.real_dotenv
def test_dotenv_disabled_neither_searches_nor_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The flag stops the loader before it looks for a file, not after reading one.

    The Hermes plugin sets it because the catalog does not list a plugin that reads
    `.env` files; a check placed after ``find_dotenv()`` would still apply nothing,
    which ``test_dotenv_honours_python_dotenv_disabled`` cannot tell apart.
    """
    import dotenv
    import dotenv.main

    def _called(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the .env loader ran with PYTHON_DOTENV_DISABLED set")

    monkeypatch.setattr(dotenv, "find_dotenv", _called)
    monkeypatch.setattr(dotenv.main, "DotEnv", _called)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    assert lifespan_mod._load_dotenv() == []


@pytest.mark.real_dotenv
def test_dotenv_missing_file_is_a_no_op(dotenv_file) -> None:
    before = dict(os.environ)

    assert lifespan_mod._load_dotenv() == []
    assert dict(os.environ) == before


@pytest.mark.real_dotenv
def test_dotenv_search_and_decoding_match_load_dotenv(
    dotenv_file, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``find_dotenv()`` must be called with no arguments: ``usecwd`` left
    false keeps the search starting at the installed package rather than
    the CWD, as ``load_dotenv()``'s did. ``DotEnv`` must get UTF-8 spelled
    out — its own default is the locale encoding, which on macOS is UTF-8
    whatever ``LC_ALL`` says, so only the argument can be pinned here."""
    import dotenv.main

    path, find_calls = dotenv_file
    path.write_text("MEMTOMEM_T2824_X=1\n", encoding="utf-8")
    seen: list[dict[str, object]] = []
    real_dotenv_cls = dotenv.main.DotEnv

    def spy(*args: object, **kwargs: object):
        seen.append(kwargs)
        return real_dotenv_cls(*args, **kwargs)

    monkeypatch.setattr(dotenv.main, "DotEnv", spy)

    lifespan_mod._load_dotenv()

    assert find_calls == [((), {})]
    assert seen == [{"encoding": "utf-8", "interpolate": True, "override": False}]


@pytest.mark.asyncio
async def test_lifespan_logs_left_out_dotenv_names(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The keys a ``.env`` no longer contributes are named once per process,
    so a setup that relied on them (a proxy, a Langfuse key) can see why.
    Every SSE connection enters its own lifespan, so overlapping and later
    entries must not repeat the line. Only names reach the log: the loader
    never returns values."""
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__ENABLED", raising=False)
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__URL", raising=False)
    monkeypatch.setattr(lifespan_mod, "_load_dotenv", lambda: ["HTTPS_PROXY", "OPENAI_API_KEY"])
    monkeypatch.setattr(lifespan_mod, "_setup_logging", lambda: None)
    monkeypatch.setattr(lifespan_mod, "_dotenv_left_out_logged", False)
    caplog.set_level("INFO", logger=lifespan_mod.logger.name)

    async with lifespan_mod.app_lifespan(MagicMock()):
        async with lifespan_mod.app_lifespan(MagicMock()):
            pass
    async with lifespan_mod.app_lifespan(MagicMock()):
        pass

    lines = [r.getMessage() for r in caplog.records if r.name == lifespan_mod.logger.name]
    expected = ".env: applied only MEMTOMEM_* keys; left out 2: HTTPS_PROXY, OPENAI_API_KEY"
    assert lines.count(expected) == 1


# ── static-resource AppContext handle ─────────────────────────────────


# A bound on waits that only end when the code under test cooperates. Never
# reached on a passing run; it turns a stall into a failure.
_COORDINATION_TIMEOUT_S = 30


def _read_context(app: object) -> object:
    """The ``Context`` the SDK hands ``read_resource`` for a request whose
    lifespan context is ``app``."""
    from mcp.server.mcpserver import Context

    request = MagicMock()
    request.lifespan_context = app
    return Context(request_context=request, mcp_server=server_mod.mcp)


def _fake_app(namespaces: list[tuple[str, int]]) -> MagicMock:
    app = MagicMock()
    app.ensure_initialized = AsyncMock()
    app.storage.list_listed_namespaces = AsyncMock(return_value=namespaces)
    return app


async def _read_namespaces(context: object | None) -> list[dict]:
    contents = list(await server_mod.mcp.read_resource("memtomem://namespaces", context))  # type: ignore[arg-type]
    assert len(contents) == 1
    return json.loads(contents[0].content)


@pytest.mark.asyncio
async def test_resource_read_binds_the_requests_app_and_retracts_it() -> None:
    """The 2.0 SDK refuses to inject ``Context`` into a static resource
    handler, so those handlers read the ``AppContext`` through
    ``context._ACTIVE_APP``. ``read_resource`` owns that handle: bound from
    the request for the length of the read, retracted afterwards. The static
    handler resolves it with no ``ctx`` parameter in sight, and opens the
    store once on the way."""
    import memtomem.server.context as context_mod

    app = _fake_app([("work", 3)])
    seen: list[object] = []

    async def list_namespaces() -> list[tuple[str, int]]:
        seen.append(context_mod._active_app())
        return [("work", 3)]

    app.storage.list_listed_namespaces = list_namespaces

    assert context_mod._active_app() is None
    assert await _read_namespaces(_read_context(app)) == [{"namespace": "work", "chunks": 3}]
    assert seen == [app]
    app.ensure_initialized.assert_awaited_once()
    assert context_mod._active_app() is None


@pytest.mark.asyncio
async def test_resource_read_retracts_the_app_when_the_handler_raises() -> None:
    import memtomem.server.context as context_mod
    from mcp.server.mcpserver.exceptions import ResourceError

    app = _fake_app([])
    app.storage.list_listed_namespaces = AsyncMock(side_effect=OSError("disk"))

    with pytest.raises(ResourceError):
        await _read_namespaces(_read_context(app))
    assert context_mod._active_app() is None


@pytest.mark.asyncio
async def test_nested_resource_read_hands_the_outer_app_back() -> None:
    """A read made from inside a handler binds its own app and, on the way
    out, restores the one the outer read is still using."""
    import memtomem.server.context as context_mod

    outer = _fake_app([])
    inner = _fake_app([("inner", 1)])
    seen: dict[str, object] = {}

    async def outer_list_namespaces() -> list[tuple[str, int]]:
        seen["inner_result"] = await _read_namespaces(_read_context(inner))
        seen["outer_after"] = context_mod._active_app()
        return [("outer", 2)]

    outer.storage.list_listed_namespaces = outer_list_namespaces

    assert await _read_namespaces(_read_context(outer)) == [{"namespace": "outer", "chunks": 2}]
    assert seen["inner_result"] == [{"namespace": "inner", "chunks": 1}]
    assert seen["outer_after"] is outer


@pytest.mark.asyncio
async def test_overlapping_resource_reads_do_not_share_the_active_app() -> None:
    """Reads overlap: several on one connection, and over SSE across
    connections that each hold their own ``AppContext``. Each must answer
    from its own, and one finishing must not blank the handle for another
    still running: with a plain module global the second read would clobber
    the first, and its exit would leave the first reading ``None``."""
    import memtomem.server.context as context_mod

    in_first = asyncio.Event()
    release_first = asyncio.Event()
    seen: dict[str, object] = {}

    first = _fake_app([])
    second = _fake_app([("second", 2)])

    async def first_list_namespaces() -> list[tuple[str, int]]:
        in_first.set()
        await release_first.wait()
        # Still this read's own app, after the second read has come and gone.
        seen["first_after"] = context_mod._active_app()
        return [("first", 1)]

    first.storage.list_listed_namespaces = first_list_namespaces

    task = asyncio.create_task(_read_namespaces(_read_context(first)))
    reached = asyncio.create_task(in_first.wait())
    try:
        # Whichever comes first: a read that dies before its handler would
        # otherwise leave this waiting on an event nobody sets. The timeout
        # is for a read that does neither, and for a second read that waits
        # on the first, which is itself waiting to be released below.
        async with asyncio.timeout(_COORDINATION_TIMEOUT_S):
            await asyncio.wait({task, reached}, return_when=asyncio.FIRST_COMPLETED)
            assert not task.done(), task.exception()
            assert await _read_namespaces(_read_context(second)) == [
                {"namespace": "second", "chunks": 2}
            ]
            release_first.set()
            assert await task == [{"namespace": "first", "chunks": 1}]
    finally:
        # Whatever failed above, neither task outlives the test.
        release_first.set()
        reached.cancel()
        task.cancel()
        await asyncio.gather(task, reached, return_exceptions=True)
    assert seen["first_after"] is first
    assert context_mod._active_app() is None


@pytest.mark.asyncio
async def test_task_started_during_a_resource_read_loses_the_app_when_the_read_ends() -> None:
    """A task copies the context variables of the task that starts it, and a
    reset in the parent does not reach the copy. The read that first opens the
    store starts the watcher and the schedulers, which outlive it; they must
    not keep a connection's ``AppContext`` readable."""
    import memtomem.server.context as context_mod
    from mcp.server.mcpserver.exceptions import ResourceError

    app = _fake_app([])
    release = asyncio.Event()
    seen: dict[str, object] = {}
    children: list[asyncio.Task[None]] = []

    async def child() -> None:
        seen["during"] = context_mod._active_app()
        await release.wait()
        seen["after"] = context_mod._active_app()
        with pytest.raises(RuntimeError, match="outside a request"):
            await context_mod._get_active_app_initialized()
        # The inherited value cannot stand in for a request either.
        with pytest.raises(ResourceError):
            await _read_namespaces(None)

    async def list_namespaces() -> list[tuple[str, int]]:
        children.append(asyncio.create_task(child()))
        # Let the child run up to its gate while the read is still open.
        await asyncio.sleep(0)
        return []

    app.storage.list_listed_namespaces = list_namespaces

    try:
        assert await _read_namespaces(_read_context(app)) == []
        assert seen["during"] is app
    finally:
        release.set()
        async with asyncio.timeout(_COORDINATION_TIMEOUT_S):
            await asyncio.gather(*children)
    assert seen["after"] is None


@pytest.mark.asyncio
async def test_lifespan_does_not_publish_the_active_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lifespan's task is not where handlers run (#3374): over stdio the
    SDK starts a handler in the context of the stdin reader, which predates
    the lifespan. A handle published here reaches a caller in this task and
    not a stdio client, which is how the bug stayed green."""
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__ENABLED", raising=False)
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__URL", raising=False)

    import memtomem.server.context as context_mod

    async with lifespan_mod.app_lifespan(MagicMock()):
        assert context_mod._active_app() is None


@pytest.mark.asyncio
async def test_overlapping_lifespans_get_separate_contexts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over SSE the SDK runs the whole lowlevel server — lifespan included —
    once per *connection*, so two clients can hold overlapping lifespans in
    separate tasks. Each gets its own ``AppContext``, which is the one its
    requests carry and a resource read binds."""
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__ENABLED", raising=False)
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__URL", raising=False)

    started = asyncio.Event()
    may_exit = asyncio.Event()
    seen: dict[str, object] = {}

    async def first_connection() -> None:
        async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
            seen["first"] = ctx
            started.set()
            await may_exit.wait()

    task = asyncio.create_task(first_connection())
    try:
        await started.wait()
        async with lifespan_mod.app_lifespan(MagicMock()) as second:
            assert second is not seen["first"]
    finally:
        may_exit.set()
        await task


@pytest.mark.asyncio
async def test_same_server_overlapping_lifespans_share_one_runtime_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSE connections keep session state separate but refcount one runtime."""
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__ENABLED", raising=False)
    monkeypatch.delenv("MEMTOMEM_WEBHOOK__URL", raising=False)
    server = MagicMock()
    close_calls: list[object] = []

    async def record_close(self) -> None:  # type: ignore[no-untyped-def]
        close_calls.append(self)

    import memtomem.server.context as context_mod

    monkeypatch.setattr(context_mod.AppContext, "close", record_close)

    async with lifespan_mod.app_lifespan(server) as first:
        first.current_session_id = "first-session"
        async with lifespan_mod.app_lifespan(server) as second:
            assert second is not first
            assert second._runtime_owner is first
            assert second.config is first.config
            assert second.current_session_id is None
            second.current_session_id = "second-session"
            assert first.current_session_id == "first-session"
        # Disconnecting one SSE client must not stop services still used by
        # the other connection.
        assert close_calls == []

    assert close_calls == [first]


@pytest.mark.asyncio
async def test_static_resource_read_without_a_request_fails_loudly() -> None:
    """Fail loudly rather than hand a static resource a ``None`` app. The
    server wraps what a handler raises, so the message is on the cause."""
    import memtomem.server.context as context_mod
    from mcp.server.mcpserver.exceptions import ResourceError

    assert context_mod._active_app() is None
    with pytest.raises(RuntimeError, match="outside a request"):
        await context_mod._get_active_app_initialized()

    with pytest.raises(ResourceError) as excinfo:
        await _read_namespaces(None)
    assert isinstance(excinfo.value.__cause__, RuntimeError)
    assert "outside a request" in str(excinfo.value.__cause__)


class _RecordingWebhookManager:
    instances: list["_RecordingWebhookManager"] = []

    def __init__(self, config: object, *_args: object, **_kwargs: object) -> None:
        self.config = config
        self.closed = False
        type(self).instances.append(self)

    async def close(self) -> None:
        self.closed = True


def _record_webhook_managers(monkeypatch: pytest.MonkeyPatch) -> list[_RecordingWebhookManager]:
    import memtomem.server.webhooks as webhooks_mod

    _RecordingWebhookManager.instances = []
    monkeypatch.setattr(webhooks_mod, "WebhookManager", _RecordingWebhookManager)
    return _RecordingWebhookManager.instances


def _stop_before_components(monkeypatch: pytest.MonkeyPatch) -> None:
    import memtomem.server.component_factory as factory_mod

    async def stop(config, **_kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("stop after reload")

    monkeypatch.setattr(factory_mod, "create_components", stop)


@pytest.mark.asyncio
async def test_first_initialization_drops_a_webhook_disabled_after_handshake(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Handshake reads config before migration — that staleness is the whole
    reason the migration is deferred. The webhook manager is built from that
    same stale config, so without reconciliation a webhook the user disabled
    between handshake and the first tool call keeps delivering to the endpoint
    they removed."""
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setenv("MEMTOMEM_WARMUP__ENABLED", "false")
    _enable_webhook(monkeypatch)
    managers = _record_webhook_managers(monkeypatch)
    _stop_before_components(monkeypatch)

    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        assert ctx.webhook_manager is managers[0]

        monkeypatch.setenv("MEMTOMEM_WEBHOOK__ENABLED", "false")
        ctx.register_server_instance = False
        with pytest.raises(RuntimeError, match="stop after reload"):
            await ctx.ensure_initialized()

        assert ctx.config.webhook.enabled is False
        assert ctx.webhook_manager is None
        assert managers[0].closed is True


@pytest.mark.asyncio
async def test_first_initialization_repoints_a_webhook_url_and_teardown_follows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The replacement manager is the one teardown has to stop. The lifespan
    caches the handshake-era object, so reading that cache would close the
    stale manager and leave the live one's client open."""
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setenv("MEMTOMEM_WARMUP__ENABLED", "false")
    _enable_webhook(monkeypatch)
    managers = _record_webhook_managers(monkeypatch)
    _stop_before_components(monkeypatch)

    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        monkeypatch.setenv("MEMTOMEM_WEBHOOK__URL", "https://moved.invalid/hook")
        ctx.register_server_instance = False
        with pytest.raises(RuntimeError, match="stop after reload"):
            await ctx.ensure_initialized()

        assert len(managers) == 2
        assert managers[0].closed is True
        assert str(managers[1].config.url) == "https://moved.invalid/hook"
        assert ctx.webhook_manager is managers[1]

    assert managers[1].closed is True, "teardown stopped the stale manager, not the live one"


@pytest.mark.asyncio
async def test_facade_picks_up_the_reconciled_webhook_manager(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A second SSE connection opened before first initialization must not keep
    the handshake-era manager.

    ``from_runtime_owner`` copies ``config`` and ``webhook_manager`` by value.
    The owner replaces both during the deferred config rebuild, so a facade
    that only re-read ``_components`` would go on firing at an endpoint whose
    manager the owner has already closed.
    """
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setenv("MEMTOMEM_WARMUP__ENABLED", "false")
    _enable_webhook(monkeypatch)
    managers = _record_webhook_managers(monkeypatch)
    _stop_before_components(monkeypatch)

    server = MagicMock()
    async with lifespan_mod.app_lifespan(server) as owner:
        async with lifespan_mod.app_lifespan(server) as facade:
            assert facade._runtime_owner is owner
            assert facade.webhook_manager is managers[0]

            monkeypatch.setenv("MEMTOMEM_WEBHOOK__URL", "https://moved.invalid/hook")
            owner.register_server_instance = False
            with pytest.raises(RuntimeError, match="stop after reload"):
                await facade.ensure_initialized()

            assert owner.webhook_manager is managers[1]
            assert facade.webhook_manager is managers[1]
            assert facade.config is owner.config
            assert managers[0].closed is True


@pytest.mark.asyncio
async def test_aborted_initialization_still_reloads_config_on_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An aborted first initialization must not bank a config it never read.

    ``defer_config_migration`` used to be cleared next to the rebuild, but
    everything after it can raise — the webhook close is a cancellation point,
    and so is every component start. The retry then skipped the rebuild, kept
    the config from the aborted attempt, and recorded the *current* signature
    over it, so an edit made in between counted as applied while never being
    read.
    """
    home = tmp_path / "home"
    fragment_dir = home / ".memtomem" / "config.d"
    fragment_dir.mkdir(parents=True)
    fragment = fragment_dir / "10-search.json"
    fragment.write_text(json.dumps({"search": {"default_top_k": 11}}), encoding="utf-8")
    set_home(monkeypatch, home)
    monkeypatch.setenv("MEMTOMEM_WEBHOOK__ENABLED", "false")
    monkeypatch.setenv("MEMTOMEM_WARMUP__ENABLED", "false")

    seen: list[int] = []

    async def stop_after_reload(config, **_kwargs):  # type: ignore[no-untyped-def]
        seen.append(config.search.default_top_k)
        raise RuntimeError("stop after reload")

    import memtomem.server.component_factory as factory_mod

    monkeypatch.setattr(factory_mod, "create_components", stop_after_reload)

    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        ctx.register_server_instance = False
        with pytest.raises(RuntimeError, match="stop after reload"):
            await ctx.ensure_initialized()

        # A config edit lands between the aborted attempt and the retry.
        fragment.write_text(json.dumps({"search": {"default_top_k": 37}}), encoding="utf-8")
        with pytest.raises(RuntimeError, match="stop after reload"):
            await ctx.ensure_initialized()

        assert seen == [11, 37], "the retry reused the aborted attempt's config"
        assert ctx.config.search.default_top_k == 37


# ── the auto_discover migration and a held lock (#4614) ──────────────


@dataclass
class _LegacyHome:
    """A config.json without ``auto_discover``, whose lock another writer can hold."""

    path: Path
    provider: Path
    built: list[Mem2MemConfig]

    @asynccontextmanager
    async def held_lock(self, start: Callable[[], asyncio.Task]) -> AsyncIterator[asyncio.Task]:
        """Hold the lock, start the task, and enter the body once it waits for the lock."""
        waiting = threading.Event()
        with (
            observe_lock_contention(lambda _path: waiting.set()),
            _file_lock(_lock_path_for(self.path)),
        ):
            task = start()
            while not waiting.is_set() and not task.done():
                await asyncio.sleep(0.01)
            assert waiting.is_set()
            assert not task.done(), "the wait for the lock blocked the event loop"
            yield task

    def assert_migrated(self) -> None:
        saved = json.loads(self.path.read_text(encoding="utf-8"))["indexing"]
        assert saved["auto_discover"] is False
        assert Path(saved["memory_dirs"][-1]).expanduser() == self.provider

    def assert_lock_free(self) -> None:
        with _file_lock(_lock_path_for(self.path), timeout=0.1):
            pass


@pytest.fixture
def legacy_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _LegacyHome:
    for name in [name for name in os.environ if name.startswith("MEMTOMEM_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("MEMTOMEM_WARMUP__ENABLED", "false")
    home = tmp_path / "home"
    (home / ".memtomem").mkdir(parents=True)
    set_home(monkeypatch, home)
    provider = tmp_path / "provider"
    provider.mkdir()
    monkeypatch.setattr(config_mod, "_canonical_provider_dirs", lambda: [provider])
    legacy = _LegacyHome(home / ".memtomem" / "config.json", provider, [])
    legacy.path.write_text("{}", encoding="utf-8")

    async def stop_after_load(config: Mem2MemConfig, **_kwargs: object) -> None:
        legacy.built.append(config)
        raise RuntimeError("stop after load")

    import memtomem.server.component_factory as factory_mod

    monkeypatch.setattr(factory_mod, "create_components", stop_after_load)
    return legacy


@pytest.mark.asyncio
async def test_event_loop_runs_while_the_migration_waits_for_the_lock(
    legacy_home: _LegacyHome,
) -> None:
    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        ctx.register_server_instance = False
        # This loop holds the lock, so it is released only if the loop runs.
        async with legacy_home.held_lock(
            lambda: asyncio.create_task(ctx.ensure_initialized())
        ) as task:
            pass
        with pytest.raises(RuntimeError, match="stop after load"):
            await task

        legacy_home.assert_migrated()
        [config] = legacy_home.built
        assert config is ctx.config
        assert config.indexing.auto_discover is False
        assert config.indexing.memory_dirs[-1] == legacy_home.provider


@pytest.mark.asyncio
async def test_edit_during_the_wait_reaches_the_server(legacy_home: _LegacyHome) -> None:
    edited = json.dumps({"indexing": {"read_only_memory_dirs": [str(legacy_home.provider)]}})
    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        ctx.register_server_instance = False
        async with legacy_home.held_lock(
            lambda: asyncio.create_task(ctx.ensure_initialized())
        ) as task:
            legacy_home.path.write_text(edited, encoding="utf-8")
        with pytest.raises(RuntimeError, match="stop after load"):
            await task

        assert legacy_home.path.read_text(encoding="utf-8") == edited
        [config] = legacy_home.built
        assert config.indexing.read_only_memory_dirs == [legacy_home.provider]
        assert legacy_home.provider not in config.indexing.memory_dirs


@pytest.mark.parametrize("cancelled_by", ["task", "anyio scope"])
@pytest.mark.asyncio
async def test_cancel_during_the_wait_settles_the_migration(
    legacy_home: _LegacyHome, cancelled_by: str
) -> None:
    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        ctx.register_server_instance = False
        handshake = ctx.config
        scope = anyio.CancelScope()

        async def initialize() -> None:
            with scope:
                await ctx.ensure_initialized()

        async with legacy_home.held_lock(lambda: asyncio.create_task(initialize())) as task:
            if cancelled_by == "task":
                task.cancel()
            else:
                scope.cancel()
            await asyncio.sleep(0.05)
            assert not task.done(), "the initialization left its writer behind"
        if cancelled_by == "task":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
            assert scope.cancelled_caught

        assert ctx.config is handshake
        assert legacy_home.built == []
        legacy_home.assert_migrated()
        legacy_home.assert_lock_free()

        with pytest.raises(RuntimeError, match="stop after load"):
            await ctx.ensure_initialized()
        [config] = legacy_home.built
        assert Path(config.indexing.memory_dirs[-1]) == legacy_home.provider


@pytest.mark.asyncio
async def test_close_during_the_wait_settles_the_migration(legacy_home: _LegacyHome) -> None:
    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        ctx.register_server_instance = False
        async with legacy_home.held_lock(
            lambda: asyncio.create_task(ctx.wait_initialized())
        ) as waiter:
            closing = asyncio.create_task(ctx.close())
            await asyncio.sleep(0.05)
            assert not closing.done(), "close left the writer behind"
        await closing
        with pytest.raises(RuntimeError, match="the server is closing"):
            await waiter

        assert legacy_home.built == []
        legacy_home.assert_migrated()
        legacy_home.assert_lock_free()


@pytest.mark.parametrize(
    "content", ['{"indexing": {"auto_discover": false}}', "{broken"], ids=["migrated", "malformed"]
)
@pytest.mark.asyncio
async def test_no_migration_does_not_ask_for_the_lock(
    legacy_home: _LegacyHome, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    legacy_home.path.write_text(content, encoding="utf-8")
    persist = MagicMock()
    monkeypatch.setattr("memtomem.server.context._persist_auto_discover_migration", persist)
    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        ctx.register_server_instance = False
        with pytest.raises(RuntimeError, match="stop after load"):
            await ctx.ensure_initialized()

    persist.assert_not_called()
    assert len(legacy_home.built) == 1
    assert legacy_home.path.read_text(encoding="utf-8") == content


@pytest.mark.asyncio
async def test_a_refused_config_is_not_rewritten(
    legacy_home: _LegacyHome, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared daemon refuses a relative path before the migration saves anything."""
    edited = json.dumps({"session_trace": {"jsonl_path": "traces.jsonl"}})
    async with lifespan_mod.app_lifespan(MagicMock()) as ctx:
        ctx.register_server_instance = False
        monkeypatch.setattr(config_mod, "_refuse_relative_paths", True)
        legacy_home.path.write_text(edited, encoding="utf-8")
        with pytest.raises(config_mod.RelativeConfigPathError, match="session_trace.jsonl_path"):
            await ctx.ensure_initialized()

    assert legacy_home.built == []
    assert legacy_home.path.read_text(encoding="utf-8") == edited
