"""Stats, health, and system bootstrap endpoints, plus sub-router integration.

Path canonicalization invariant: every site in this module that accepts
or returns a ``memory_dir`` path uses ``str(Path(p).expanduser().resolve())``.
The Web UI keys per-row state on the resolved string (see
``static/app.js`` ``_renderMemoryDirGroup``), so reverting any single
site to ``expanduser``-only re-introduces #666 — the per-row stats
badge silently disappears for tilde-prefixed (``~/memories``) or
symlinked-prefix entries (macOS ``/tmp`` → ``/private/tmp``). Mirrored
on the read side at ``memtomem.indexing.engine.memory_dir_stats``.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from memtomem.config import (
    FIELD_CONSTRAINTS,
    MUTABLE_FIELDS,
    MemoryDirKind,
    RerankConfig,
    assign_section_fields,
    build_comparand,
    coerce_and_validate,
    memory_dir_kind,
    save_config_overrides,
    saved_embedding_identity,
)
from memtomem.embedding.runtime import publish_onnx_batch_size
from memtomem.search.reranker.factory import create_reranker
from memtomem.storage.sqlite_helpers import RootMatchCache, fold_path_form, root_relative_path
from memtomem.tools.memory_writer import append_entry
from memtomem.web import hot_reload as _hot_reload
from memtomem.web.deps import (
    get_config,
    get_embedder,
    get_live_embedding_config,
    get_live_llm_config,
    get_search_pipeline,
    get_storage,
)
from memtomem.web.routes import system_config, system_indexing
from memtomem.web.routes._locks import _config_lock
from memtomem.web.routes._writer_wait import (
    WRITER_BUSY_NOTHING_CHANGED_DETAIL,
    writer_busy_as_503,
    writer_transaction,
)
from memtomem.web.routes.system_config import (
    _DENIED_MEMORY_DIR_PARTS,
    _DENIED_MEMORY_DIR_PREFIXES,
    _INTROSPECTABLE_PROVIDERS,
    _LOCALHOST_ADDRS,
    _RERANK_PATCH_FIELDS,
    _ConfigSnapshot,
    _build_config_response,
    _cfg_value,
    _check_reload_block,
    _component_for,
    _declared_default,
    _open_in_file_manager,
    _path_identity_key,
    _require_localhost,
    _resume_watching,
    _resume_watching_locked,
    _validate_reranker_ready,
    add_memory_dir,
    get_builtin_exclude_patterns,
    get_config_defaults,
    get_config_endpoint,
    get_embedding_status,
    get_model_readiness,
    get_privacy_patterns,
    get_privacy_stats,
    memory_dirs_status,
    open_memory_dir,
    patch_config,
    remove_memory_dir,
    reset_embedding,
    save_config,
    validate_memory_dir_path,
)
from memtomem.web.routes.system_indexing import (
    _ADD_PATH_ERROR,
    _ALLOWED_UPLOAD_EXTS,
    _PREVIEW_FILE_CAP,
    _REINDEX_ROOT_NAMESPACE_ERROR,
    _ClosingStreamingResponse,
    _resolve_add_target,
    _revalidate_add_target,
    add_memory,
    index_stream,
    index_stream_get_disabled,
    indexing_active,
    preview_namespace,
    reindex_all,
    trigger_index,
    upload_files,
    uploads_usage,
)
from memtomem.web.schemas.config import (
    ConfigPatchChange,
    ConfigPatchRequest,
    ConfigPatchResponse,
    ConfigResponse,
    InferenceEndpointOut,
    InferenceEndpointsResponse,
)
from memtomem.web.schemas.memory import (
    AddMemoryRequest,
    AddMemoryResponse,
    IndexRequest,
    IndexResponse,
    PreviewNamespaceRequest,
    PreviewNamespaceResponse,
    UploadFileResult,
    UploadResponse,
    UploadUsageResponse,
)
from memtomem.web.schemas.sources import (
    HomeFileTypeCount,
    SourceOut,
    StatsResponse,
)
from memtomem.config import resolve_project_memory_dirs
from memtomem.web.source_visibility import load_source_visibility, stat_file_sizes

__all__ = [
    "AddMemoryRequest",
    "AddMemoryResponse",
    "ConfigPatchChange",
    "ConfigPatchRequest",
    "ConfigPatchResponse",
    "ConfigResponse",
    "FIELD_CONSTRAINTS",
    "IndexRequest",
    "IndexResponse",
    "MUTABLE_FIELDS",
    "PreviewNamespaceRequest",
    "PreviewNamespaceResponse",
    "RerankConfig",
    "UploadFileResult",
    "UploadResponse",
    "UploadUsageResponse",
    "_ADD_PATH_ERROR",
    "_ALLOWED_UPLOAD_EXTS",
    "_ClosingStreamingResponse",
    "_ConfigSnapshot",
    "_DENIED_MEMORY_DIR_PARTS",
    "_DENIED_MEMORY_DIR_PREFIXES",
    "_INTROSPECTABLE_PROVIDERS",
    "_LOCALHOST_ADDRS",
    "_PREVIEW_FILE_CAP",
    "_REINDEX_ROOT_NAMESPACE_ERROR",
    "_RERANK_PATCH_FIELDS",
    "_build_config_response",
    "_cfg_value",
    "_check_reload_block",
    "_component_for",
    "_config_lock",
    "_declared_default",
    "_hot_reload",
    "_open_in_file_manager",
    "_path_identity_key",
    "_require_localhost",
    "_resolve_add_target",
    "_resume_watching",
    "_resume_watching_locked",
    "_revalidate_add_target",
    "_validate_reranker_ready",
    "add_memory",
    "add_memory_dir",
    "append_entry",
    "assign_section_fields",
    "build_comparand",
    "coerce_and_validate",
    "create_reranker",
    "embed_text",
    "get_bootstrap_state",
    "get_builtin_exclude_patterns",
    "get_config_defaults",
    "get_config_endpoint",
    "get_embedding_status",
    "get_model_readiness",
    "get_privacy_patterns",
    "get_privacy_stats",
    "get_session",
    "get_stats",
    "get_ui_mode",
    "health_active",
    "health_liveness",
    "index_stream",
    "index_stream_get_disabled",
    "indexing_active",
    "memory_dirs_status",
    "open_memory_dir",
    "patch_config",
    "preview_namespace",
    "publish_onnx_batch_size",
    "readiness",
    "rebuild_fts",
    "reindex_all",
    "remove_memory_dir",
    "reset_all",
    "reset_embedding",
    "router",
    "save_config",
    "save_config_overrides",
    "saved_embedding_identity",
    "trigger_index",
    "upload_files",
    "uploads_usage",
    "validate_memory_dir_path",
]

logger = logging.getLogger(__name__)

router = APIRouter(tags=["system"])


@router.get(
    "/system/ui-mode",
    dependencies=[Depends(_require_localhost)],
)
async def get_ui_mode(request: Request) -> dict[str, str]:
    """Return the current web UI mode (``prod`` or ``dev``).

    The SPA fetches this on boot to decide which tabs and settings sections
    to render. Falls back to ``prod`` if ``app.state.web_mode`` is missing.

    Localhost-guarded for consistency with other ``system`` endpoints — the
    SPA runs same-origin so this doesn't affect it, but it keeps external
    scanners from fingerprinting which installs are in dev mode.
    """
    mode = getattr(request.app.state, "web_mode", "prod")
    return {"mode": mode}


@router.get("/session")
async def get_session(request: Request) -> dict[str, str]:
    """Return the per-process CSRF token + UI mode for SPA bootstrap.

    The SPA's ``api(...)`` helper calls this once on first unsafe request
    and caches the token, threading ``X-Memtomem-CSRF`` through every
    subsequent ``POST``/``PATCH``/``PUT``/``DELETE``. Token rotation is
    by ``mm web`` restart — there is no in-process rotation surface (RFC
    #787 explicitly out-of-scope).

    Not localhost-guarded at the route layer: ``CSRFGuardMiddleware``
    already covers the Origin / Host checks for every ``/api/*`` request,
    including this one. Adding ``_require_localhost`` here would
    duplicate the Host check and tie the token endpoint to a different
    failure shape than the rest of the gate, making the AST registry's
    "one seam, one surface" assertion harder to keep clean.
    """
    return {
        "csrf": getattr(request.app.state, "csrf_token", ""),
        "mode": getattr(request.app.state, "web_mode", "prod"),
    }


@router.get("/bootstrap")
async def get_bootstrap_state(request: Request) -> dict[str, Any]:
    """Return one state snapshot that drives first-run and recovery UI.

    This route deliberately has no ``require_configured`` dependency: the SPA
    must be able to explain an unconfigured or degraded install instead of
    discovering it through a cascade of unrelated 409/503 responses.
    """
    configured = (Path.home() / ".memtomem" / "config.json").exists()
    startup_state = getattr(request.app.state, "startup_state", "not_started")
    config = getattr(request.app.state, "config", None)
    storage = getattr(request.app.state, "storage", None)

    total_chunks = 0
    total_sources = 0
    if storage is not None:
        try:
            stats = await storage.get_stats()
            total_chunks = int(stats.get("total_chunks", 0))
            total_sources = int(stats.get("total_sources", 0))
        except Exception:
            logger.debug("bootstrap stats unavailable", exc_info=True)

    memory_dirs = []
    project_memory_dirs = []
    read_only_memory_dirs = []
    project_context_root = None
    db_path = None
    mismatch = False
    if config is not None:
        memory_dirs = [str(Path(p).expanduser().resolve()) for p in config.indexing.memory_dirs]
        project_memory_dirs = [
            str(Path(p).expanduser().resolve()) for p in config.indexing.project_memory_dirs
        ]
        read_only_memory_dirs = [
            str(Path(p).expanduser().resolve()) for p in config.indexing.read_only_memory_dirs
        ]
        from memtomem.storage.sqlite_helpers import open_storage_db_path

        db_path = str(open_storage_db_path(storage, config.storage.sqlite_path))
        from memtomem.errors import ProjectDirUnavailable
        from memtomem.runtime.project_context import _resolve_project_context_from_dirs

        # A looping registered directory refuses the lookup (#3987); this
        # snapshot is for diagnosis, so it is still served, with no context.
        try:
            root = _resolve_project_context_from_dirs(config.indexing.project_memory_dirs)
        except ProjectDirUnavailable:
            root = None
        project_context_root = str(root) if root is not None else None
    if storage is not None:
        mismatch = getattr(storage, "embedding_mismatch", None) is not None

    if not configured:
        stage = "unconfigured"
    elif getattr(request.app.state, "started_unconfigured", False):
        # ``mm init`` ran after this server started: its storage and embedder
        # were built without that config, and hot reload does not rebuild them.
        stage = "restart_required"
    elif startup_state != "ready" or storage is None:
        stage = "startup_unavailable"
    elif mismatch:
        stage = "degraded"
    elif total_sources == 0:
        stage = "needs_source"
    else:
        stage = "ready"

    return {
        "stage": stage,
        "configured": configured,
        "startup_state": startup_state,
        "total_chunks": total_chunks,
        "total_sources": total_sources,
        "db_path": db_path,
        "memory_dirs": memory_dirs,
        "project_memory_dirs": project_memory_dirs,
        "read_only_memory_dirs": read_only_memory_dirs,
        "project_context_root": project_context_root,
        "embedding_mismatch": mismatch,
    }


@router.get("/inference-endpoints", response_model=InferenceEndpointsResponse)
async def get_inference_endpoints(
    config=Depends(get_config),
    live_embedding=Depends(get_live_embedding_config),
    live_llm=Depends(get_live_llm_config),
    pipeline=Depends(get_search_pipeline),
) -> InferenceEndpointsResponse:
    """Inference endpoints and whether each sends text off the machine.

    They are the configured ones, except that a remote one in use takes the
    place of its component's: it still gets text, whatever the config says. The
    embedder and the LLM stay in use until a restart (#4646), the reranker
    after a reload that did not complete (#4645).
    """
    from memtomem.config import LLMConfig, RerankConfig
    from memtomem.inference_endpoints import (
        NOT_COVERED,
        describe_inference_endpoints,
        remote_endpoints,
    )

    # The default sections are disabled: they stand for a client that does not exist.
    in_use = remote_endpoints(
        live_embedding, live_llm or LLMConfig(), pipeline.live_rerank_config or RerankConfig()
    )
    configured = describe_inference_endpoints(config.embedding, config.llm, config.rerank)
    by_component = {ep.component: ep for ep in [*configured, *in_use]}
    endpoints = [
        by_component[component]
        for component in ("embedding", "llm", "rerank")
        if component in by_component
    ]
    return InferenceEndpointsResponse(
        endpoints=[
            InferenceEndpointOut(
                component=ep.component,
                provider=ep.provider,
                host=ep.host,
                remote=ep.remote,
                sends=ep.sends,
            )
            for ep in endpoints
        ],
        not_covered=NOT_COVERED,
    )


@router.get("/health")
async def health_liveness() -> dict[str, Any]:
    return {"status": "ok", "checks": {"process": "ok"}}


@router.get("/readiness")
async def readiness(request: Request) -> JSONResponse:
    state = getattr(request.app.state, "startup_state", "not_started")
    ready = state == "ready"
    content: dict[str, Any] = {"ready": ready, "state": state}
    if not ready:
        content["reason_code"] = "startup_unavailable"
    return JSONResponse(
        status_code=200 if ready else 503,
        content=content,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/health", response_model=None)
async def health_active(
    storage: Any = Depends(get_storage),
    embedder: Any = Depends(get_embedder),
) -> dict[str, Any] | JSONResponse:
    checks: dict[str, str] = {}
    try:
        await storage.get_stats()
        checks["storage"] = "ok"
    except Exception:
        logger.warning("Health check failed: storage", exc_info=True)
        checks["storage"] = "error"

    try:
        await embedder.embed_texts(["health check"])
        checks["embedding"] = "ok"
    except Exception:
        logger.warning("Health check failed: embedding", exc_info=True)
        checks["embedding"] = "error"

    all_ok = all(v == "ok" for v in checks.values())
    if all_ok:
        return {"status": "ok", "checks": checks}
    return JSONResponse(
        status_code=503,
        content={"status": "degraded", "checks": checks},
    )


@router.post("/embed", dependencies=[Depends(_require_localhost)])
async def embed_text(request: Request, embedder=Depends(get_embedder)):
    """Return embedding vector for a given text."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    text = body.get("text", "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")
    if len(text) > 5000:
        raise HTTPException(status_code=400, detail="text too long (max 5000 chars)")

    try:
        vectors = await embedder.embed_texts([text])
        return {"embedding": vectors[0]}
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Embedding failed") from exc


@router.post("/reset", dependencies=[Depends(_require_localhost)])
async def reset_all(storage=Depends(get_storage)):
    """Delete ALL data and reinitialize the database. Embedding config preserved."""
    async with writer_transaction(storage):
        deleted = await storage.reset_all()
    total = sum(deleted.values())
    return {
        "ok": True,
        "deleted": deleted,
        "total_deleted": total,
        "message": f"Database reset complete. {total} rows deleted across {len([v for v in deleted.values() if v])} tables.",
    }


@router.post("/fts-rebuild", dependencies=[Depends(_require_localhost)])
async def rebuild_fts(request: Request, storage=Depends(get_storage)):
    """Rebuild the FTS5 full-text index with the configured tokenizer.

    The tokenizer is ``search.tokenizer`` as configured when the rebuild is
    admitted, so this also recovers a config save whose own rebuild was
    refused while another write held the writer (#3193). Normally it is the
    tokenizer already live.
    """
    state = request.app.state
    # The writer wait comes before the rebuild starts (#3182), and so does the
    # switch, so a refusal changes nothing.
    with writer_busy_as_503(WRITER_BUSY_NOTHING_CHANGED_DETAIL):
        count = await storage.rebuild_fts(
            tokenizer=lambda: _hot_reload.configured_fts_tokenizer(state, storage)
        )
    pipeline = getattr(state, "search_pipeline", None)
    if pipeline is not None:
        # Results cached before the rebuild were ranked against the old index.
        pipeline.invalidate_cache()
    # Name the tokenizer the rows were built with, and warn when it is not the
    # one configured: a kiwipiepy rebuild without the extra falls back to
    # unicode61 and otherwise reports success in the same words.
    built = storage.fts_tokenizer_effective
    warning = _hot_reload.fts_rebuild_fallback_warning(storage)
    message = f"FTS index rebuilt with {built} ({count} chunks)."
    return {
        "ok": True,
        "rebuilt_rows": count,
        "tokenizer": built,
        # The UI shows ``message`` as is; ``warning`` only picks the toast kind.
        "message": message if warning is None else f"{message} {warning}",
        "warning": warning,
    }


@router.get("/stats", response_model=StatsResponse)
async def get_stats(
    summary_only: bool = Query(
        False,
        description="Return only the totals and the chunk-size distribution. Skips the "
        "per-source scan, so every home_* field comes back empty.",
    ),
    totals_only: bool = Query(
        False,
        description="Fill only total_chunks, total_sources and stored_chunks: "
        "chunk_size_distribution and every home_* field come back empty. Skips the "
        "per-source scan and the chunk-size distribution, so it reads no chunk content. "
        "Wins over summary_only when both are given.",
    ),
    storage=Depends(get_storage),
    config=Depends(get_config),
) -> StatsResponse:
    from datetime import datetime, timezone

    from memtomem.indexing.engine import norm_dir_prefix

    def _to_datetime(raw: str | None) -> datetime | None:
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed
        except (ValueError, TypeError):
            return None

    # The totals and the histogram count what the Sources tree lists, under its
    # held/pending rule (#3115) and its ``project_local`` tier rule (#3719),
    # from one statement; ``stored_chunks`` is every row, for the Reset panel.
    # The roots are resolved once, for this read and the per-source pass below,
    # as ``load_source_visibility`` resolves them for ``GET /api/sources``.
    project_roots = resolve_project_memory_dirs(config.indexing.project_memory_dirs)
    data = await storage.get_listed_stats(
        distribution=not totals_only, project_local_roots=project_roots
    )
    totals = {
        "total_chunks": data["listed_chunks"],
        "total_sources": data["listed_sources"],
        "stored_chunks": data["stored_chunks"],
    }
    if summary_only or totals_only:
        # The header pill reads only the totals, and it refreshes on every tab
        # switch; the per-source scan below is for the Home dashboard.
        return StatsResponse(**totals, chunk_size_distribution=data["distribution"])

    # Every index root owns its sources, matching ``GET /api/sources`` —
    # a read-only or project root's files are not orphans. (#2522)
    indexed_dirs = sorted(
        (
            (norm_dir_prefix(d), str(Path(d).expanduser().resolve()), memory_dir_kind(d))
            for d in config.indexing.all_index_roots()
        ),
        key=lambda t: -t[0].count(os.sep),
    )

    rows = await storage.get_source_files_with_counts()
    # The Sources tree's rule (held/pending and the ``project_local`` tier), so
    # the Home dashboard lists no source the Sources tab hides (#3109).
    visibility = await load_source_visibility(storage, config, resolved_roots=project_roots)
    memo = RootMatchCache()
    visible_rows: list[
        tuple[
            Path,
            int,
            str | None,
            str | None,
            int,
            int,
            int,
            str | None,
            MemoryDirKind | None,
            str,
        ]
    ] = []
    for p, cnt, last_indexed_iso, ns_csv, avg_tok, min_tok, max_tok in rows:
        hidden_reasons, source_scope = visibility.check(p)
        if hidden_reasons:
            continue

        # Grouped by the stored key, as ``GET /api/sources`` groups it, not by
        # where a since-relinked path points (#2878).
        target = fold_path_form(str(p))
        match = next(
            (
                (dir_path, dir_kind)
                for prefix, dir_path, dir_kind in indexed_dirs
                if root_relative_path(target, prefix, memo=memo)
            ),
            None,
        )

        source_kind: MemoryDirKind | None = None
        memory_dir_str: str | None = None
        if match is None:
            source_kind = None
            memory_dir_str = None
        else:
            owning_dir, source_kind = match
            memory_dir_str = str(owning_dir)

        visible_rows.append(
            (
                p,
                cnt,
                last_indexed_iso,
                ns_csv,
                avg_tok,
                min_tok,
                max_tok,
                memory_dir_str,
                source_kind,
                source_scope,
            )
        )

    file_sizes = (
        await asyncio.to_thread(stat_file_sizes, [row[0] for row in visible_rows])
        if visible_rows
        else []
    )
    all_sources: list[SourceOut] = []
    for (
        p,
        cnt,
        last_indexed_iso,
        ns_csv,
        avg_tok,
        min_tok,
        max_tok,
        memory_dir_str,
        source_kind,
        source_scope,
    ), file_size in zip(visible_rows, file_sizes):
        namespaces = ns_csv.split(",") if ns_csv else ["default"]
        all_sources.append(
            SourceOut(
                path=str(p),
                chunk_count=cnt,
                last_indexed_at=_to_datetime(last_indexed_iso),
                file_size=file_size,
                namespaces=namespaces,
                avg_tokens=avg_tok,
                min_tokens=min_tok,
                max_tokens=max_tok,
                memory_dir=memory_dir_str,
                kind=source_kind,
                target_scope=source_scope,
            )
        )

    file_type_counts: dict[str, int] = {}
    for s in all_sources:
        if not s.path:
            continue
        file_type = s.path.split(".").pop().lower()
        file_type_counts[file_type or "other"] = file_type_counts.get(file_type or "other", 0) + 1

    file_type_distribution = [
        HomeFileTypeCount(file_type=k, count=v)
        for k, v in sorted(file_type_counts.items(), key=lambda item: item[1], reverse=True)
    ]
    total_source_size = sum((s.file_size or 0) for s in all_sources)
    recent_sources = sorted(
        all_sources,
        key=lambda s: s.last_indexed_at or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )

    return StatsResponse(
        **totals,
        chunk_size_distribution=data["distribution"],
        home_sources=all_sources,
        home_recent_sources=recent_sources[:8],
        home_total_source_size=total_source_size,
        home_file_type_distribution=file_type_distribution,
    )


router.include_router(system_config.router)
router.include_router(system_indexing.router)
