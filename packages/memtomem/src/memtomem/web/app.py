"""FastAPI web application for memtomem Web UI."""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Literal, TypeGuard, get_args

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from memtomem import __version__
from memtomem.web.middleware.csrf import CSRFGuardMiddleware
from memtomem.web.middleware.body_limit import UploadBodyLimitMiddleware
from memtomem.web.middleware.request_log import RequestLogMiddleware
from memtomem.web.static_serving import wrap_static_app
from memtomem.web.routes import (
    chunks,
    client_errors,
    context_agents,
    context_commands,
    context_gateway,
    context_mcp_servers,
    context_mutations,
    context_projects,
    context_skills,
    context_sync_all,
    context_transfer,
    context_versions,
    decay,
    dedup,
    evaluation,
    export,
    fs,
    namespaces,
    namespaces_read,
    procedures,
    quality,
    scratch,
    search,
    search_runs,
    sessions,
    settings_sync,
    sources,
    system,
    tags,
    timeline,
    watchdog,
    wiki,
    wiki_mutations,
)
from memtomem.web.routes._sync_phase import register_sync_phase_error_handler

if TYPE_CHECKING:
    from memtomem._instance_registry import HeldBarrier, RegisteredInstance
    from memtomem.server.component_factory import Components

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).parent / "static"

WebMode = Literal["prod", "dev"]
# Derive the runtime validator from the Literal so adding a future value
# (e.g. "preview") in one place updates both type-checking and runtime
# membership tests — see `feedback_literal_drives_frozenset.md`.
_VALID_WEB_MODES: frozenset[str] = frozenset(get_args(WebMode))


def _is_valid_web_mode(value: str) -> TypeGuard[WebMode]:
    """Narrow ``str`` to ``WebMode`` when ``value`` matches a known mode.

    Lets ``resolve_web_mode_from_env`` return without ``# type: ignore`` —
    membership in the runtime ``_VALID_WEB_MODES`` set is now also a
    type-level narrowing.
    """
    return value in _VALID_WEB_MODES


_WEB_MODE_ENV = "MEMTOMEM_WEB__MODE"

# CSRF enforcement default flipped to True in RFC #787 stage 2. The env var
# is an emergency-rollback hatch — set to ``0``/``false``/``no``/``off`` to
# fall back to observe-only without a code change. Anything else (including
# unset) keeps the default-on behavior.
_CSRF_ENFORCE_ENV = "MEMTOMEM_WEB__CSRF_ENFORCE"
_CSRF_ENFORCE_DISABLED: frozenset[str] = frozenset({"0", "false", "no", "off"})

# Routers that define the polished surface shipped to `uv tool install` users.
# `_DEV_ONLY_ROUTERS` is the opt-in extension mounted only when
# ``mode == "dev"`` — those pages have rougher UX, narrower audiences, or
# are still in flux, so they stay hidden by default until they graduate.
# Edit carefully: these lists are the source of truth; the SPA's
# ``data-ui-tier`` attributes in ``index.html`` must match.
_PROD_ROUTERS: list[ModuleType] = [
    search,
    client_errors,
    chunks,
    sources,
    system,
    tags,
    dedup,
    decay,
    export,
    fs,
    timeline,
    namespaces_read,
    context_gateway,
    context_projects,
    context_skills,
    context_commands,
    context_agents,
    context_mcp_servers,
    context_sync_all,
    context_transfer,
    context_versions,
    settings_sync,
    wiki,
]
_DEV_ONLY_ROUTERS: list[ModuleType] = [
    namespaces,
    search_runs,
    sessions,
    scratch,
    procedures,
    evaluation,
    quality,  # Quality Lab eval cases + replay (#1802 PR-5)
    watchdog,
    context_mutations,
    wiki_mutations,
]


def resolve_csrf_enforce_from_env() -> bool:
    """Return whether the CSRF/Origin/Host guard runs in enforce or observe.

    Default-on: missing or unrecognized values keep enforcement enabled. Only
    the explicit disable tokens in ``_CSRF_ENFORCE_DISABLED`` turn it off, so
    a typo (``MEMTOMEM_WEB__CSRF_ENFORCE=ture``) fails safe rather than
    silently dropping the gate.
    """
    raw = os.environ.get(_CSRF_ENFORCE_ENV, "").strip().lower()
    return raw not in _CSRF_ENFORCE_DISABLED


def resolve_web_mode_from_env(*, strict: bool = False) -> WebMode:
    """Return the web mode from ``MEMTOMEM_WEB__MODE``.

    With ``strict=True`` an invalid value raises ``ValueError`` (used by the
    ``mm web`` CLI, which also enforces mutual exclusion with ``--mode`` /
    ``--dev``). With ``strict=False`` an invalid value falls back to ``prod``
    with a warning — this path is taken when ``uvicorn`` mounts the
    module-level app without going through the CLI (e.g. tests, ASGI hosts).
    """
    raw = os.environ.get(_WEB_MODE_ENV, "").strip().lower()
    if not raw:
        return "prod"
    if _is_valid_web_mode(raw):
        return raw
    if strict:
        raise ValueError(
            f"Invalid {_WEB_MODE_ENV}={raw!r}; expected one of {sorted(_VALID_WEB_MODES)}"
        )
    logger.warning(
        "Ignoring invalid %s=%r; falling back to 'prod'. Valid values: %s",
        _WEB_MODE_ENV,
        raw,
        sorted(_VALID_WEB_MODES),
    )
    return "prod"


def create_app(lifespan=None, mode: WebMode = "prod") -> FastAPI:
    """Factory for creating the FastAPI app (testable without lifespan).

    ``mode`` controls which routers are mounted:

    * ``prod`` (default) — the polished surface only.
    * ``dev`` — adds the routers in ``_DEV_ONLY_ROUTERS`` for maintainers.

    The SPA reads ``GET /api/system/ui-mode`` on boot and filters tabs /
    sections accordingly.
    """
    if mode not in _VALID_WEB_MODES:
        raise ValueError(f"Invalid web mode {mode!r}; expected one of {sorted(_VALID_WEB_MODES)}")

    # docs_url=None disables FastAPI's default ``/docs`` page so we can
    # serve our own ``/api/docs`` Swagger UI, built against the locally
    # vendored ``swagger-ui-dist`` (web/static/vendor/swagger/) instead of
    # the jsdelivr CDN. The redoc default is dropped entirely — it duplicates
    # Swagger's purpose, also pulled from jsdelivr, and nothing in the SPA
    # links to it. Re-introduce it the same way as ``/api/docs`` if a
    # consumer asks for it. The schema lives under ``/api/`` rather than at
    # FastAPI's default ``/openapi.json`` because ``CSRFGuardMiddleware``
    # checks Host and Origin only on that prefix; ``swagger-init.js``
    # fetches it from the same URL.
    app = FastAPI(
        title="memtomem Web UI",
        description="Web UI for memtomem, long-term memory for AI coding agents",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.web_mode = mode
    app.state.startup_state = "not_started"
    app.state.startup_reason_code = None
    # A ``ConfigError`` that failed startup, kept for ``mm web`` to render as
    # the configuration message instead of a generic startup failure (#4013).
    app.state.startup_config_error = None
    # Serializes the file-watcher recovery ``POST /api/embedding-reset``
    # performs (#2188). Created here rather than in the lifespan so that every
    # app has one from construction — two concurrent resets must not both get
    # past the "not started yet" check and call ``start`` twice, which would
    # overwrite the observer and task handles of the first and leave nothing
    # able to stop them. ``asyncio.Lock`` binds to a loop on first use, not
    # here, so building it outside one is fine. The MCP side of the same
    # recovery is already serialized by ``AppContext._init_lock``.
    app.state.file_watcher_resume_lock = asyncio.Lock()

    # Per-process CSRF token (RFC #787). Generated fresh on every
    # ``create_app`` so token rotation is just a restart; never persisted.
    # ``GET /api/session`` exposes this to the SPA, and ``CSRFGuardMiddleware``
    # checks ``X-Memtomem-CSRF`` against it on unsafe ``/api/*`` requests.
    # Operator allow-lists default to empty — populated by the ``mm web`` CLI
    # when ``--trusted-host`` / ``--trusted-origin`` are passed alongside
    # ``--allow-remote-ui``.
    app.state.csrf_token = secrets.token_urlsafe(32)
    app.state.csrf_trusted_hosts = frozenset()
    app.state.csrf_trusted_origins = frozenset()
    # Stage-2 default: enforce. Setting ``MEMTOMEM_WEB__CSRF_ENFORCE`` to one
    # of ``0`` / ``false`` / ``no`` / ``off`` falls back to observe-only for
    # emergency rollback without a code change.
    app.state.csrf_enforce = resolve_csrf_enforce_from_env()

    # Hand-rolled instead of ``fastapi.openapi.docs.get_swagger_ui_html``
    # for two reasons that combine on the same page:
    # * The default helper bakes a Swagger UI bootstrap into an inline
    #   ``<script>`` block, which the locked-down CSP (``script-src
    #   'self'``) blocks. Loading the bootstrap as an external file lets
    #   the policy stay strict instead of growing back to ``'unsafe-inline'``.
    # * The default helper also points the favicon at
    #   ``https://fastapi.tiangolo.com/img/favicon.png`` — an external
    #   image fetch that ``img-src 'self' data:`` would block in the
    #   browser. Reusing the SPA's own ``favicon.svg`` keeps the page
    #   first-party end-to-end.
    _SWAGGER_HTML = (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '  <meta charset="UTF-8" />\n'
        f"  <title>{app.title} — Swagger UI</title>\n"
        '  <link rel="icon" href="/favicon.svg" type="image/svg+xml" />\n'
        '  <link rel="stylesheet" href="/vendor/swagger/swagger-ui.css?v=1" />\n'
        "</head>\n"
        "<body>\n"
        '  <div id="swagger-ui"></div>\n'
        '  <script src="/vendor/swagger/swagger-ui-bundle.js?v=1"></script>\n'
        '  <script src="/vendor/swagger/swagger-init.js?v=2"></script>\n'
        "</body>\n"
        "</html>\n"
    )

    @app.get("/api/docs", include_in_schema=False)
    async def custom_swagger_ui_html() -> HTMLResponse:
        return HTMLResponse(_SWAGGER_HTML)

    for router_mod in _PROD_ROUTERS:
        app.include_router(router_mod.router, prefix="/api")
    if mode == "dev":
        for router_mod in _DEV_ONLY_ROUTERS:
            app.include_router(router_mod.router, prefix="/api")

    # Surface a per-type sync ``SyncPhaseError``'s ``reason_code`` to the client
    # (#1409) — FastAPI's default HTTPException handler would drop it. Path-free
    # string details stay byte-identical; see ``_sync_phase_error_handler``.
    register_sync_phase_error_handler(app)

    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
        import re

        msg = re.sub(r"(?:[A-Za-z]:)?(?:[/\\][\w.\-]+){2,}", "<path>", str(exc))
        return JSONResponse(status_code=400, content={"detail": msg})

    # A project runtime path that is a link inside the project (GHSA-ffh4
    # follow-up): an operational conflict the user resolves by replacing the
    # link. More specific than ``ValueError`` (its base), so this handler is
    # the one Starlette picks. The message carries only the project-relative
    # entry, never where the link points.
    from memtomem.memory_scope import ProjectEntryRelinked

    @app.exception_handler(ProjectEntryRelinked)
    async def project_entry_relinked_handler(
        request: Request, exc: ProjectEntryRelinked
    ) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "entry": exc.entry,
                "reason_code": "project_entry_relinked",
            },
        )

    # A storage-level write-guard refusal (#3352): the same 403 payload the
    # in-route guards return, so the SPA's ``api()`` raises its
    # ``RedactionBlockedError``. Without this handler the ``ValueError`` one
    # above would still refuse, as a 400 the SPA cannot tell apart.
    from memtomem.errors import RedactionBlockedError

    @app.exception_handler(RedactionBlockedError)
    async def redaction_blocked_handler(
        request: Request, exc: RedactionBlockedError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=403,
            content={
                "detail": {
                    "detail": "redaction_blocked",
                    "hits": exc.hits,
                    "surface": exc.surface,
                    # Picks the wording only: true means every hit was a
                    # label rule, not that the text holds no credential.
                    "label_only": exc.label_only,
                }
            },
        )

    # An unusable-but-loadable configuration (e.g. empty
    # ``indexing.memory_dirs``, #1768) is an operational conflict, not an
    # internal defect — surface the field-naming message with 409, matching
    # ``deps.require_configured``, instead of the opaque generic 500.
    from memtomem.errors import ConfigError, Mem2MemError

    @app.exception_handler(ConfigError)
    async def config_error_handler(request: Request, exc: ConfigError) -> JSONResponse:
        import re

        msg = re.sub(r"(?:[A-Za-z]:)?(?:[/\\][\w.\-]+){2,}", "<path>", str(exc))
        return JSONResponse(status_code=409, content={"detail": msg})

    # A looping registered project directory (#3987) is the same kind of
    # conflict. It is a ``RuntimeError``, not a ``ConfigError``, so it needs
    # its own handler; its message names no path.
    from memtomem.errors import ProjectContextUnresolved, ProjectDirUnavailable

    @app.exception_handler(ProjectDirUnavailable)
    async def project_dir_unavailable_handler(
        request: Request, exc: ProjectDirUnavailable
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    # A project-tier search while the server's own directory cannot be
    # resolved (#4050); the message names no path either.
    @app.exception_handler(ProjectContextUnresolved)
    async def project_context_unresolved_handler(
        request: Request, exc: ProjectContextUnresolved
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(KeyError)
    async def key_error_handler(request: Request, exc: KeyError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": "Not found"})

    # No app-wide handler for ``NamespaceResolutionError`` (#2005), on
    # purpose. One was tried and removed: "retry, nothing was changed" is only
    # true where the lookup runs before the write, and a blanket handler
    # cannot know that. ``POST /api/add`` appends and *then* indexes, and it
    # carries no idempotency key — telling that caller to retry duplicates the
    # entry. Every surface therefore states its own post-condition at the call
    # site, where the answer is knowable, and the ones that cannot promise
    # "nothing was changed" say something else.

    @app.exception_handler(Exception)
    async def generic_error_handler(request: Request, exc: Exception) -> JSONResponse:
        # ``RequestLogMiddleware`` set the ID on this request's state; this
        # handler runs outside it (Starlette's outermost error middleware), so
        # the header is added here. The ID lets a user quote the error they
        # saw and find the matching traceback in the log.
        request_id = getattr(request.state, "request_id", None)
        logger.error("Unhandled exception (request_id=%s): %s", request_id, exc, exc_info=True)
        if isinstance(exc, Mem2MemError) and exc.public_message:
            detail = exc.public_message
        else:
            detail = "Internal server error"
        if request_id is None:
            return JSONResponse(status_code=500, content={"detail": detail})
        return JSONResponse(
            status_code=500,
            content={"detail": detail, "request_id": request_id},
            headers={"X-Request-ID": request_id},
        )

    # No CORS middleware: the SPA is served by this app, so every request it
    # makes is same-origin, and no other origin is given a readable response
    # or an answered preflight.
    #
    # CSRF / Origin / Host guard (RFC #787).
    #
    # Order with SecurityHeaders matters: ``add_middleware`` stacks last-added
    # outermost on the request path. We want CSRFGuard *inside*
    # SecurityHeaders so a 403 from the gate still picks up nosniff /
    # frame-options / CSP on its way back to the client.
    # Added before CSRF so Starlette's reverse middleware stacking places the
    # limiter inside the authentication/CSRF boundary.
    app.add_middleware(UploadBodyLimitMiddleware)
    app.add_middleware(CSRFGuardMiddleware)

    class SecurityHeadersMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next) -> Response:
            response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; "
                "connect-src 'self'; "
                "base-uri 'none'; "
                "form-action 'self'; "
                "object-src 'none'; "
                "frame-ancestors 'none'"
            )
            return response

    app.add_middleware(SecurityHeadersMiddleware)
    # Outermost of ours: the ID and timing cover the CSRF / body-limit
    # refusals and the security headers too. Logs locally only; see the
    # module docstring for what a record leaves out.
    app.add_middleware(RequestLogMiddleware)

    _favicon = _STATIC_DIR / "favicon.svg"

    @app.get("/favicon.ico", include_in_schema=False)
    @app.get("/apple-touch-icon.png", include_in_schema=False)
    @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    async def _favicon_fallback() -> FileResponse:
        return FileResponse(_favicon, media_type="image/svg+xml")

    @app.api_route(
        "/api/{path:path}",
        methods=["GET", "POST", "PATCH", "DELETE"],
        include_in_schema=False,
    )
    async def api_not_found() -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": "API endpoint not found"})

    if _STATIC_DIR.exists():
        app.mount(
            "/",
            wrap_static_app(StaticFiles(directory=str(_STATIC_DIR), html=True), mode=mode),
            name="static",
        )

    return app


async def _acquire_lifecycle_barrier_settled() -> HeldBarrier:
    """Shared lifecycle-barrier acquire, offloaded and cancellation-settled.

    The web-lifespan copy of ``AppContext._acquire_lifecycle_barrier``
    (``server/context.py``) and ``reset_cmd._acquire_barrier_settled`` — the
    three are deliberately separate (release polarity and error routing differ
    per caller), so this mirrors their shape rather than sharing a helper. The
    blocking flock wait is forbidden directly on the event loop, and the
    settlement must be :func:`settle_shielded_value`, not
    ``settle_shielded_result`` — that variant swallows worker failures, which
    here would let a ``BarrierTimeout`` vanish and ``mm web`` continue into
    ``create_components`` unbarriered. A handle acquired just as a cancellation
    lands is released and the cancellation re-raised, never dropped on the
    floor as a hold nothing can release.
    """
    from memtomem._instance_registry import HeldBarrier, acquire_server_lifecycle_barrier
    from memtomem._settlement import settle_shielded_value

    future = asyncio.ensure_future(asyncio.to_thread(acquire_server_lifecycle_barrier))
    result, cancelled = await settle_shielded_value(future, what="lifecycle barrier")
    if not isinstance(result, HeldBarrier):
        # Fail closed on a contract change — the settlement helper erases
        # the result type to ``object``.
        raise RuntimeError(f"lifecycle barrier returned {type(result).__name__}, not HeldBarrier")
    if cancelled is not None:
        result.release()
        raise cancelled
    return result


async def _acquire_instance_registration_settled(
    comp: Components,
) -> tuple[RegisteredInstance | None, asyncio.CancelledError | None]:
    """Register this Web UI in the instance registry, cancellation-settled (#2574).

    The web-lifespan copy of ``AppContext._acquire_instance_registration``
    (``server/context.py``). Called only once ``create_components`` has opened
    storage: the schema fence (``storage/schema_peers.py``) reads a live
    registration seen while the stamp is still old as a process that opened the
    file under that stamp, which holds only if registering follows the open.

    ``register_instance`` never raises, so ``settle_shielded_result`` is the
    right settlement here (unlike the barrier's). The cancellation is returned,
    not raised: the caller must store a published handle *before* re-raising,
    or its ``finally`` has nothing to release.
    """
    from memtomem._instance_registry import RegisteredInstance, register_instance
    from memtomem._settlement import settle_shielded_result
    from memtomem.storage.sqlite_helpers import open_storage_identity_path

    db_path = open_storage_identity_path(
        getattr(comp, "storage", None), comp.config.storage.sqlite_path
    )
    if db_path is None:
        return None, None
    future = asyncio.ensure_future(asyncio.to_thread(register_instance, db_path))
    result, cancelled = await settle_shielded_result(future, what="instance registration")
    registration = result if isinstance(result, RegisteredInstance) else None
    return registration, cancelled


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    from memtomem._instance_registry import BarrierTimeout
    from memtomem.indexing.watcher import FileWatcher
    from memtomem.server.background import stop_loop_task
    from memtomem._http_urls import log_request_origins_only
    from memtomem.server.component_factory import close_components, create_components
    from memtomem.web import hot_reload

    # Here, where the server starts, and not in ``main()``: a uvicorn worker
    # imports the app without running ``main()``, and ``mm web`` never calls it.
    log_request_origins_only()
    comp = None
    barrier: HeldBarrier | None = None
    registration: RegisteredInstance | None = None
    watcher: FileWatcher | None = None
    watcher_started = False
    published = False
    failed = False
    body_cancelled = False
    app.state.startup_state = "starting"
    # Storage and the embedder are built once below from whatever config
    # exists now; hot reload swaps settings but not those. A server started
    # before ``mm init`` must therefore be restarted once init has run
    # (``/api/bootstrap`` reports ``restart_required``).
    app.state.started_unconfigured = not (Path.home() / ".memtomem" / "config.json").exists()
    app.state.startup_reason_code = None
    app.state.startup_config_error = None

    try:
        # Take the shared lifecycle barrier BEFORE storage opens, the same
        # ordering AppContext.ensure_initialized uses for the MCP server
        # (#1936), so the exclusive hold of ``mm uninstall`` (#1944) / ``mm
        # reset`` (#1945) excludes a concurrently-starting ``mm web`` instead
        # of racing its under-barrier liveness re-probe (#1952). Fail closed:
        # starting unbarriered would reopen exactly the TOCTOU this closes.
        try:
            barrier = await _acquire_lifecycle_barrier_settled()
        except BarrierTimeout as exc:
            logger.error(
                "A memtomem process is starting or holding the lifecycle barrier (%s). "
                "Refusing to start the Web UI — a destructive command (mm uninstall / "
                "mm reset) may be running. Wait for it to finish, then re-run mm web.",
                exc,
            )
            raise
        except OSError as exc:
            logger.error(
                "The lifecycle barrier could not be used (%s). Refusing to start the "
                "Web UI. Repair the reported path, then retry — this is an "
                "infrastructure failure, not a running process.",
                exc,
            )
            raise

        # Before the load: an edit saved while startup runs must read as a
        # change afterwards, or a later save writes the old values over it.
        signature_at_load = hot_reload.current_signature()
        comp = await create_components()
        # Which embedder class was built. The sync below can change the
        # config's provider, but not the class of an embedder that exists.
        built_provider = comp.config.embedding.provider

        # Advertise this process in the instance registry once storage is open
        # (#2574), as the MCP server does (#1935). Without it a newer release
        # cannot see this Web UI before migrating the schema under it (#2564),
        # and ``mm uninstall`` / ``mm reset`` see it only through ``web.pid``.
        # A failed registration is not fatal (``register_instance`` returns
        # ``None``); the handle is kept before a caught cancellation re-raises
        # so the ``finally`` below can release it.
        registration, registration_cancelled = await _acquire_instance_registration_settled(comp)
        if registration_cancelled is not None:
            raise registration_cancelled

        from memtomem.context.scope_resolver import find_project_root
        from memtomem.embedding.identity import EmbeddingIdentity, same_embedding_model
        from memtomem.search.dedup import DedupScanner

        project_root = find_project_root()

        # Sync config to match DB-stored embedding info (prevents mismatch banner).
        # Skipped when the server entered degraded mode (issue #349) — in the
        # dim=0 / real-provider case the stored "embedding" is NoopEmbedder
        # (provider=none, dim=0), so an auto-sync would silently downgrade the
        # user's configured onnx/bge-m3 to BM25-only and swallow the broken
        # state instead of surfacing it. The banner + ``/api/embedding-reset``
        # flow recovers explicitly; soft-syncing would defeat it.
        stored_info = getattr(comp.storage, "stored_embedding_info", None)
        if stored_info and comp.embedding_broken is None:
            cfg = comp.config.embedding
            if (
                not same_embedding_model(
                    cfg.provider, cfg.model, stored_info.get("provider"), stored_info["model"]
                )
                or cfg.dimension != stored_info["dimension"]
            ):
                logger.info(
                    "Syncing config to DB embedding: %s/%s (%dd)",
                    stored_info["provider"],
                    stored_info["model"],
                    stored_info["dimension"],
                )
                cfg.model = stored_info["model"]
                cfg.dimension = stored_info["dimension"]
                if stored_info.get("provider"):
                    cfg.provider = stored_info["provider"]
                comp.storage.clear_embedding_mismatch()

        # What the live embedder embeds with, for ``POST /api/embedding-reset``
        # to compare with a config hot reload may have replaced (#4326). Taken
        # after the sync, because the embedder reads its model from the config
        # object the sync edits. Before anything is published: it can raise.
        live_embedding = copy.copy(comp.config.embedding)
        live_embedding.provider = built_provider
        live_embedding_identity = EmbeddingIdentity.from_config(live_embedding)
        # Likewise for the LLM client: a reload replaces the config, not the
        # client (#4646).
        live_llm = None if comp.llm is None else copy.copy(comp.config.llm)

        # Ensure memory_dirs exist
        for d in comp.config.indexing.memory_dirs:
            Path(d).expanduser().resolve().mkdir(parents=True, exist_ok=True)

        # P2 cron Phase A footgun: ``mm web`` does not run the schedule
        # dispatcher (HealthWatchdog is wired only in the MCP server lifespan,
        # see server/context.py). Mirror the warning emitted there so users who
        # register schedules against a web-only entry get a loud signal at
        # startup instead of silently null ``last_run_status``.
        if comp.config.scheduler.enabled:
            logger.warning(
                "scheduler.enabled=true but ``mm web`` does not dispatch schedules — "
                "run ``memtomem-server`` (MCP) for the watchdog tick that fires registered jobs"
            )
        if comp.config.policy.enabled:
            logger.warning(
                "policy.enabled=true but ``mm web`` does not run the policy scheduler — "
                "run ``memtomem-server`` (MCP) for the lifespan that starts PolicyScheduler"
            )

        # File watcher: monitors memory_dirs for fs-event-driven re-indexing
        # and runs a one-shot startup backfill so files added while ``mm web``
        # was down (or before the dir was registered) get indexed without the
        # user clicking Reindex.
        #
        # Constructed in every mode and *started* only when the embedding is
        # healthy, exactly as ``server/context.py`` does it. In degraded mode
        # the indexer would crash on the missing chunks_vec table, so the
        # instance sits stopped until ``POST /api/embedding-reset`` clears the
        # mismatch and starts it (#2188). Constructing it only in the healthy
        # branch is what left ``mm web`` with nothing for that reset to start,
        # so auto-indexing stayed off for the life of the process while the
        # MCP server recovered in place (#2181).
        #
        # A stopped watcher is safe to hold: ``reconfigure`` on one with no
        # observer just records the new config, so the memory-dir routes and
        # the hot-reloader keep working and a later start picks up their
        # changes; ``stop`` on one is a no-op.
        watcher = FileWatcher(
            comp.index_engine,
            comp.config.indexing,
            search_pipeline=comp.search_pipeline,
        )
        watcher_started = comp.embedding_broken is None
        if watcher_started:
            await watcher.start()

        # Publish one coherent state only after every startup step succeeded.
        app.state.project_root = project_root
        app.state.config = comp.config
        app.state.storage = comp.storage
        app.state.embedder = comp.embedder
        app.state.live_embedding_identity = live_embedding_identity
        app.state.live_embedding_config = live_embedding
        app.state.live_llm_config = live_llm
        app.state.search_pipeline = comp.search_pipeline
        app.state.index_engine = comp.index_engine
        app.state.dedup_scanner = DedupScanner(comp.storage)
        app.state.summary_regen = None
        app.state.llm = comp.llm
        app.state.file_watcher = watcher
        # Whether the watcher is *running*, which a degraded start leaves
        # ``False``. Tracked rather than re-derived from the live mismatch: the
        # first embedding reset clears that mismatch, so deriving it would
        # claim all is well on a second reset even if the start had failed
        # (#2181). ``FileWatcher`` exposes no running flag of its own.
        app.state.file_watcher_started = watcher_started
        # Set once a failed resume could not be cleaned up, which bars further
        # in-process attempts — see ``WatcherResumer.can_retry``.
        app.state.file_watcher_resume_blocked = False
        hot_reload.initialize_reload_state(app, signature_at_load)
        published = True
        app.state.startup_state = "ready"
        yield
    except BaseException as exc:
        failed = True
        # A cancellation already unwinding through here is the *first* one, and
        # first-cancellation-wins (``_settlement``): the drain below must not
        # overwrite it with a later cancel's message.
        body_cancelled = isinstance(exc, asyncio.CancelledError)
        app.state.startup_state = "failed"
        app.state.startup_reason_code = getattr(exc, "reason_code", "startup_unavailable")
        if not published:
            from memtomem.errors import ConfigError

            if isinstance(exc, ConfigError):
                app.state.startup_config_error = exc
        raise
    finally:
        if watcher is not None:
            try:
                await watcher.stop()
            except BaseException as exc:
                logger.warning("file watcher stop failed: %s", exc)
        # Before ``close_components``: a bulk summary regeneration still in
        # flight would otherwise keep writing through storage that is about to
        # close (#2185).
        regen_task = getattr(app.state, "summary_regen_task", None)
        drain_cancelled: asyncio.CancelledError | None = None
        if regen_task is not None:
            try:
                await stop_loop_task(regen_task)
            except asyncio.CancelledError as exc:
                # A cancellation aimed at this lifespan now propagates out of
                # the drain (#2213). Defer it to the end of teardown rather
                # than letting it skip ``close_components`` and the barrier
                # decision below — bailing out here would leave storage open
                # *and* the barrier held under a shutdown that looked orderly.
                drain_cancelled = exc
        # Also before ``close_components``: an FTS rebuild writes through a
        # *second* writer connection its own worker thread opened, so it is
        # waited out rather than cancelled — cancelling the awaiting task would
        # not stop the thread (#2214).
        fts_settled, fts_cancelled = await hot_reload.settle_fts_rebuild(app)
        if drain_cancelled is None:
            drain_cancelled = fts_cancelled
        # Release the barrier only on a *confirmed* storage close (#1936
        # polarity): an unconfirmed close leaves a possibly-open store, which
        # must keep blocking uninstall until this process exits. Default to
        # unconfirmed — only a ``TeardownResult(storage_closed=True)`` earns a
        # release. ``comp is None`` gives no such confirmation: either the
        # barrier acquire failed (then ``barrier`` is None too, so the release
        # branch is skipped anyway), or ``create_components`` raised — and its
        # rollback closes storage best-effort, discarding any close failure
        # (``component_factory._close_resource``), so the store may still be
        # open in this doomed process. Retaining until exit is the safe
        # ordering: the kernel frees the flock exactly when the process — and
        # thus storage — is gone. Matches ``AppContext.close``'s no-components
        # default.
        # An unsettled FTS rebuild denies that confirmation for the same
        # reason: ``close_components`` can only speak for the connections it
        # owns, and the rebuild's worker holds one it does not.
        storage_closed = False
        if comp is not None:
            teardown = await close_components(comp)
            storage_closed = bool(teardown.storage_closed) and fts_settled
        # The registration follows the barrier's polarity and goes first, as in
        # ``AppContext.close``: a store that may still be open stays advertised
        # until process exit frees the sentinel's flock.
        if registration is not None:
            if storage_closed:
                from memtomem._settlement import settle_shielded_result

                cleanup = asyncio.ensure_future(asyncio.to_thread(registration.cleanup))
                _, cleanup_cancelled = await settle_shielded_result(
                    cleanup, what="instance-registry cleanup"
                )
                if drain_cancelled is None:
                    drain_cancelled = cleanup_cancelled
            else:
                logger.warning(
                    "storage close unconfirmed — retaining instance registration %s "
                    "until process exit",
                    registration.path,
                )
        if barrier is not None:
            if storage_closed:
                barrier.release()
            else:
                logger.warning(
                    "storage close unconfirmed — retaining lifecycle barrier %s until process exit",
                    barrier.path,
                )
        if published:
            for name in (
                "project_root",
                "config",
                "storage",
                "embedder",
                "live_embedding_identity",
                "live_embedding_config",
                "live_llm_config",
                "search_pipeline",
                "index_engine",
                "dedup_scanner",
                "summary_regen",
                "summary_regen_task",
                "fts_rebuild_task",
                "fts_rebuild_pending",
                "llm",
                "file_watcher",
                "file_watcher_started",
                "file_watcher_resume_blocked",
                "config_signature",
                "config_reload_generation",
                "last_reload_error",
            ):
                if hasattr(app.state, name):
                    delattr(app.state, name)
        if not failed:
            app.state.startup_state = "not_started"
            app.state.startup_reason_code = None
        if drain_cancelled is not None and not body_cancelled:
            # Teardown finished; hand the deferred cancellation on, message
            # intact, so the caller still observes a cancelled shutdown. When
            # the body was already cancelled, that earlier exception is still
            # propagating on its own and wins — raising here would replace it.
            raise drain_cancelled


_app_singleton: FastAPI | None = None


def __getattr__(name: str):
    """Lazy module-level ``app`` construction, memoized.

    Only build the default ASGI app when something actually asks for it
    (``uvicorn memtomem.web.app:app``). Avoids a second ``create_app`` call —
    and its ``MEMTOMEM_WEB__MODE`` resolution warning — when the CLI imports
    ``resolve_web_mode_from_env`` or ``create_app`` directly.

    The cached ``_app_singleton`` is critical: ``__getattr__`` runs on every
    attribute access that isn't already in the module ``__dict__``, so
    without memoization two ``from memtomem.web.app import app`` call sites
    would each get a distinct ``FastAPI`` instance with its own routers,
    state, and lifespan handlers.
    """
    global _app_singleton
    if name == "app":
        if _app_singleton is None:
            _app_singleton = create_app(lifespan=_lifespan, mode=resolve_web_mode_from_env())
        return _app_singleton
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Loopback bind hosts safe to expose the unauthenticated SPA on. Mirrors
# ``cli/web.py:_LOOPBACK_BINDS`` (kept local so the ASGI entrypoint does not
# eagerly import the CLI). ``mm web`` is the supported operational entrypoint
# and also threads ``--trusted-host`` / ``--trusted-origin`` into the
# CSRF/Origin/Host allow-list.
_LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def main() -> None:
    """Run the web UI server (direct ``memtomem-web`` ASGI entrypoint).

    Loopback-only by design. ``mm web`` is the supported operational
    entrypoint for any non-loopback bind (RFC #787 / SECURITY.md): it
    threads ``--trusted-host`` / ``--trusted-origin`` into the
    CSRF/Origin/Host allow-list, which this thin console script — serving
    the module-level app singleton — cannot do.
    """
    import argparse
    import sys

    import uvicorn

    parser = argparse.ArgumentParser(description="memtomem Web UI")
    parser.add_argument("--host", default=None, help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default: 8080)")
    args = parser.parse_args()

    host = args.host or os.environ.get("MEMTOMEM_WEB__HOST", "127.0.0.1")
    port = args.port or int(os.environ.get("MEMTOMEM_WEB__PORT", "8080"))

    # ``memtomem-web`` cannot configure the CSRF/Origin/Host allow-list (it
    # serves the module-level app singleton), so a non-loopback bind would
    # expose the unauthenticated SPA while every ``/api/*`` request still
    # 403s on the Host check — a broken, misleading posture. Refuse it and
    # route remote exposure through ``mm web`` or a reverse proxy.
    if host not in _LOOPBACK_BIND_HOSTS:
        sys.stderr.write(
            f"memtomem-web: refusing to bind --host {host}. This entrypoint is "
            f"loopback-only. To expose the Web UI off-loopback use `mm web --host "
            f"{host} --allow-remote-ui --trusted-host <h> --trusted-origin <o>` "
            "(the supported entrypoint), which configures the CSRF/Origin/Host "
            "allow-list, or front a loopback bind with an authenticating reverse "
            "proxy. See https://github.com/memtomem/memtomem/issues/787 .\n"
        )
        raise SystemExit(2)

    uvicorn.run("memtomem.web.app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
