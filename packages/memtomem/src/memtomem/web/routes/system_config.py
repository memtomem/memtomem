"""Configuration, memory-dir management, and model/embedding readiness endpoints."""

from __future__ import annotations

import asyncio as _asyncio
import copy
import logging
import os
import subprocess
import sys
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from memtomem._runtime_paths import scrub_text
from memtomem.config import (
    FIELD_CONSTRAINTS,
    MUTABLE_FIELDS,
    RerankConfig,
    assign_section_fields,
    build_comparand,
    coerce_and_validate,
    env_bindings_for,
    environment_without_indexing_fields,
    memory_dir_kind,
    persistence_suffix,
    rejected_embedding_files,
    rejected_section_error,
    rejected_sections,
    UnusableConfigFileError,
    save_config_overrides,
    saved_embedding_identity,
)
from memtomem.config_signature import _build_config
from memtomem.embedding.identity import (
    EmbeddingIdentity,
    bind_embedding_identity,
    embedding_reset_counts,
    embedding_vector_count,
    missing_identity_setting,
    store_has_nothing_to_reset,
)
from memtomem.embedding.runtime import publish_onnx_batch_size
from memtomem.errors import (
    ConfigError,
    EmbeddingPolicyChangedError,
    RetryableError,
    TransactionOwnedError,
)
from memtomem.search.reranker.factory import create_reranker, load_reranker
from memtomem.secret_masking import mask_secrets
from memtomem.storage.base import WRITER_WAIT_S
from memtomem.storage.sqlite_helpers import (
    RootMatchCache,
    fold_path_form,
    norm_path,
    resolve_path,
    resolved_spelling,
    roots_overlap,
)
from memtomem.web import hot_reload as _hot_reload
from memtomem.web.deps import (
    get_config,
    get_embedder,
    get_index_engine,
    get_live_embedding_config,
    get_live_embedding_identity,
    get_search_pipeline,
    get_storage,
    require_configured,
)
from memtomem.web.routes._locks import _config_lock
from memtomem.web.routes._writer_wait import (
    WRITER_BUSY_NOTHING_CHANGED_DETAIL,
    WRITER_BUSY_READ_DETAIL,
    wait_for_writer,
)
from memtomem.web.schemas.config import (
    BuiltinExcludePatternsResponse,
    ConfigDecayOut,
    ConfigEmbeddingOut,
    ConfigFtsRebuildSummary,
    ConfigIndexingOut,
    ConfigLoadWarningOut,
    ConfigMMROut,
    ConfigNamespaceOut,
    ConfigPatchChange,
    ConfigPatchRequest,
    ConfigPatchResponse,
    ConfigRerankLiveOut,
    ConfigRerankOut,
    ConfigResponse,
    ConfigSearchOut,
    ConfigStorageOut,
    EmbeddingConfigInfo,
    EmbeddingCoverage,
    EmbeddingResetResponse,
    EmbeddingStatusResponse,
    ModelComponent,
    ModelComponentState,
    ModelReadinessResponse,
    PrivacyPatternEntry,
    PrivacyPatternsResponse,
    PrivacyStatsResponse,
)

logger = logging.getLogger("memtomem.web.routes.system")

#: Seconds ``memory-dirs/remove`` allows the sweep and watcher update after the
#: config save, on a deadline of their own (#3181).
_POST_SAVE_BUDGET_S = 60.0

_LOCALHOST_ADDRS = {"127.0.0.1", "::1", "localhost"}


def _sys():
    """Return ``memtomem.web.routes.system`` for runtime monkeypatch compatibility."""
    import memtomem.web.routes.system as _sys_mod

    return _sys_mod


class _ConfigSnapshot:
    """Undo this request's config edits without replacing shared sections.

    Capture after the writer's reload, before its first mutation. Components
    can retain the section (or memory_dirs list) itself, so replacing only
    app.state.config would leave them holding the rejected values. Retain the
    original objects as well as deep copies of the fields we may change.
    """

    def __init__(self, config: Any, fields: Mapping[str, Iterable[str]]) -> None:
        self._config = config
        self._config_fields_set = copy.copy(getattr(config, "__pydantic_fields_set__", None))
        self._sections: dict[str, tuple[Any, dict[str, tuple[Any, Any]], set[str] | None]] = {}
        for name, keys in fields.items():
            section = getattr(config, name, None)
            if section is None:
                continue
            values = {}
            for key in keys:
                if hasattr(section, key):
                    original = getattr(section, key)
                    values[key] = (original, copy.deepcopy(original))
            if not values:
                # A rejected/read-only section has nothing to undo. Recording
                # it would make restore() assign even non-field attributes.
                continue
            self._sections[name] = (
                section,
                values,
                copy.copy(getattr(section, "__pydantic_fields_set__", None)),
            )

    def restore(self) -> None:
        # No await and no disk read: restoration must finish before cleanup
        # can yield or a diagnostic read can fail. Do not assign app.state
        # here; a lock-free reader may have installed a newer config meanwhile.
        for name, (section, values, fields_set) in self._sections.items():
            for key, (original, saved) in values.items():
                if isinstance(original, list):
                    original[:] = saved
                elif isinstance(original, dict):
                    original.clear()
                    original.update(saved)
                setattr(section, key, original)
            if fields_set is not None:
                section.__pydantic_fields_set__.clear()
                section.__pydantic_fields_set__.update(fields_set)
            # The rerank handler replaces a section instead of mutating it.
            setattr(self._config, name, section)
        if self._config_fields_set is not None:
            self._config.__pydantic_fields_set__.clear()
            self._config.__pydantic_fields_set__.update(self._config_fields_set)


def _reload_error_advice(err: _hot_reload.ReloadError) -> str:
    if err.unreadable_path is not None:
        # `mm init` cannot back up a file it may not read, so it stops too.
        return "Restore read access to the file before saving from the UI."
    return "Fix it (or run `mm init --fresh`) before saving from the UI."


def _check_reload_block(request: Request) -> None:
    """Reject writes while a reload error is live for the current disk state.

    Writing would call :func:`save_config_overrides`, overwriting the broken
    disk file and destroying any recovery trail. User must fix disk first
    (``mm init --fresh``, a manual edit, or the file's permissions).
    """
    hr = getattr(_sys(), "_hot_reload", _hot_reload)
    err = hr.get_reload_error(request.app)
    if err is None:
        return
    if hr.reload_error_is_stale(err):
        # Disk was fixed since the error was recorded — the override file, or a
        # ``config.d`` fragment, which moves the composite signature without
        # touching that file's mtime. Let the next reload attempt clear it.
        return
    raise HTTPException(
        status_code=409,
        detail=f"Config file invalid on disk: {err.message}. {_reload_error_advice(err)}",
    )


def _record_save_failure(request: Request, hr: Any, exc: Exception) -> None:
    """Record the disk state after a failed save, unless the save judged it.

    :class:`UnusableConfigFileError` already names the problem and every save
    checks the file again, so a stored reload error would add nothing.
    """
    if not isinstance(exc, UnusableConfigFileError):
        hr.record_save_failure(request.app)


def _raise_if_unusable(exc: Exception) -> None:
    if isinstance(exc, UnusableConfigFileError):
        raise HTTPException(409, detail=f"{exc}.") from exc


def _require_localhost(request: Request) -> None:
    """Block non-localhost access to sensitive endpoints."""
    client = request.client
    if client and client.host not in _LOCALHOST_ADDRS:
        raise HTTPException(status_code=403, detail="This endpoint is restricted to localhost")


async def _validate_reranker_ready(reranker: object | None) -> None:
    """Force lazy local rerankers to load before enabling them at runtime.

    Reaches into the reranker's private ``_get_model`` to drive the lazy
    load eagerly, so a missing dependency (e.g. ``fastembed`` not
    installed) surfaces as a clean rejection rather than a 500 at first
    search.
    """
    await load_reranker(reranker)


# Mounted only through ``system.router``, which carries the ``system`` tag.
router = APIRouter()


def _declared_default(model: type, name: str):
    """The default ``model`` itself declares for ``name``."""
    return model.model_fields[name].default


def _cfg_value(section: object, model: type, name: str):
    """Read ``name`` off ``section``, falling back to the config model's default.

    ``cfg`` here is not always a real ``Mem2MemConfig``: partial, duck-typed
    stand-ins reach this builder too, so a plain attribute read raises on a
    field they never declared. The fallback still must not *restate* the value —
    that would put a second copy next to ``config.py`` (and a third in the
    response schema) free to drift from the one that is load-bearing. Take it
    from the field that defines it instead.
    """
    return getattr(section, name, _declared_default(model, name))


def _build_config_response(
    cfg,
    *,
    mtime_ns: int = -1,
    reload_error: str | None = None,
    storage: object | None = None,
    rerank_live: ConfigRerankLiveOut | None = None,
) -> ConfigResponse:
    """Build ConfigResponse from a Mem2MemConfig instance."""
    from memtomem.config import EmbeddingConfig, IndexingConfig
    from memtomem.storage.sqlite_helpers import open_storage_db_path

    return ConfigResponse(
        embedding=ConfigEmbeddingOut(
            provider=cfg.embedding.provider,
            model=cfg.embedding.model,
            dimension=cfg.embedding.dimension,
            base_url=mask_secrets(cfg.embedding.base_url, "embedding.base_url"),
            batch_size=cfg.embedding.batch_size,
            onnx_batch_size=cfg.embedding.onnx_batch_size,
            max_sequence_tokens=cfg.embedding.max_sequence_tokens,
            onnx_cpu_mem_arena=cfg.embedding.onnx_cpu_mem_arena,
            api_key=mask_secrets(cfg.embedding.api_key, "embedding.api_key"),
            threads=cfg.embedding.threads,
            onnx_variant=_cfg_value(cfg.embedding, EmbeddingConfig, "onnx_variant"),
            onnx_artifact_path=_cfg_value(cfg.embedding, EmbeddingConfig, "onnx_artifact_path"),
        ),
        storage=ConfigStorageOut(
            backend=cfg.storage.backend,
            sqlite_path=str(open_storage_db_path(storage, cfg.storage.sqlite_path)),
            collection_name=cfg.storage.collection_name,
        ),
        search=ConfigSearchOut(
            default_top_k=cfg.search.default_top_k,
            bm25_candidates=cfg.search.bm25_candidates,
            dense_candidates=cfg.search.dense_candidates,
            rrf_k=cfg.search.rrf_k,
            enable_bm25=cfg.search.enable_bm25,
            enable_dense=cfg.search.enable_dense,
            tokenizer=cfg.search.tokenizer,
            rrf_weights=cfg.search.rrf_weights,
        ),
        indexing=ConfigIndexingOut(
            memory_dirs=[str(Path(p).expanduser().resolve()) for p in cfg.indexing.memory_dirs],
            supported_extensions=sorted(cfg.indexing.supported_extensions),
            max_chunk_tokens=cfg.indexing.max_chunk_tokens,
            min_chunk_tokens=cfg.indexing.min_chunk_tokens,
            target_chunk_tokens=cfg.indexing.target_chunk_tokens,
            chunk_overlap_tokens=cfg.indexing.chunk_overlap_tokens,
            structured_chunk_mode=cfg.indexing.structured_chunk_mode,
            hard_max_chunk_tokens=_cfg_value(cfg.indexing, IndexingConfig, "hard_max_chunk_tokens"),
            chunk_context_tokens=_cfg_value(cfg.indexing, IndexingConfig, "chunk_context_tokens"),
            chunk_model_tokens=_cfg_value(cfg.indexing, IndexingConfig, "chunk_model_tokens"),
            chunk_tokenizer_path=_cfg_value(cfg.indexing, IndexingConfig, "chunk_tokenizer_path"),
            chunk_input_prefix=_cfg_value(cfg.indexing, IndexingConfig, "chunk_input_prefix"),
            watcher_debounce_ms=_cfg_value(cfg.indexing, IndexingConfig, "watcher_debounce_ms"),
            watcher_max_wait_ms=_cfg_value(cfg.indexing, IndexingConfig, "watcher_max_wait_ms"),
            exclude_patterns=list(cfg.indexing.exclude_patterns),
        ),
        decay=ConfigDecayOut(
            enabled=cfg.decay.enabled,
            half_life_days=cfg.decay.half_life_days,
        ),
        mmr=ConfigMMROut(
            enabled=cfg.mmr.enabled,
            lambda_param=cfg.mmr.lambda_param,
        ),
        rerank=ConfigRerankOut(
            enabled=cfg.rerank.enabled,
            provider=cfg.rerank.provider,
            model=cfg.rerank.model,
            oversample=cfg.rerank.oversample,
            min_pool=cfg.rerank.min_pool,
            max_pool=cfg.rerank.max_pool,
            timeout_s=cfg.rerank.timeout_s,
        ),
        namespace=ConfigNamespaceOut(
            default_namespace=cfg.namespace.default_namespace,
            enable_auto_ns=cfg.namespace.enable_auto_ns,
        ),
        config_mtime_ns=mtime_ns,
        config_reload_error=reload_error,
        config_load_warnings=[
            ConfigLoadWarningOut(
                section=diagnostic.section,
                path=diagnostic.path,
                error=diagnostic.error,
                fix=diagnostic.as_status_warning()["fix"],
            )
            for diagnostic in getattr(cfg, "load_diagnostics", ())
        ],
        config_rerank_live=rerank_live,
    )


@router.get("/config", response_model=ConfigResponse)
async def get_config_endpoint(
    request: Request,
    config=Depends(get_config),
    storage=Depends(get_storage),
    search_pipeline=Depends(get_search_pipeline),
) -> ConfigResponse:
    # Read-through reload is opportunistic and lock-free: if a write is in
    # flight, the writer will serve the fresh view on its own return. This
    # keeps the common GET path cheap while still catching CLI-side edits.
    app = request.app
    hr = getattr(_sys(), "_hot_reload", _hot_reload)
    try:
        await hr.reload_if_stale(
            app,
            storage=storage,
            search_pipeline=search_pipeline,
        )
    except Exception:
        logger.warning("reload_if_stale raised unexpectedly during GET /config", exc_info=True)

    cfg = app.state.config if getattr(app.state, "config", None) is not None else config
    live_storage = getattr(app.state, "storage", None) or storage
    err = hr.get_reload_error(app)
    return _build_config_response(
        cfg,
        mtime_ns=hr.get_config_mtime_ns(),
        reload_error=err.message if err is not None else None,
        storage=live_storage,
        rerank_live=_hot_reload.live_reranker_report(cfg, search_pipeline),
    )


@router.get("/config/defaults", response_model=ConfigResponse)
async def get_config_defaults() -> ConfigResponse:
    """Return the comparand config (defaults + env + ``config.d/`` fragments).

    Powers the Web UI per-field reset-to-default button: the client fetches
    these values to pre-fill a field when the user clicks ↺. Note that this
    is not "pristine code default" — if ``MEMTOMEM_MMR__ENABLED=true`` is in
    the environment, the comparand reflects ``true``, so ↺ shows what the
    field would revert to if ``~/.memtomem/config.json`` didn't pin it.
    After the user clicks Save, ``save_config_overrides`` drops the entry
    (now equal to comparand) and env/fragment values continue to flow. The
    entry of a field the environment sets goes only if the PATCH submits that
    field (#4415).

    Retain the selected embedding profile, including a model selected in
    config.json, but never copy its editable pins into the reset values.
    ``saved_embedding_identity`` is the same identity ``save_config_overrides``
    prunes against, resolved from the files rather than the runtime, so ↺
    offers exactly the value Save drops even when the runtime is stale.
    Read-only; no reload interaction needed.
    """
    sys_mod = _sys()
    identity_fn = getattr(sys_mod, "saved_embedding_identity", saved_embedding_identity)
    comparand_fn = getattr(sys_mod, "build_comparand", build_comparand)
    identity = identity_fn(quiet=True)
    return _build_config_response(comparand_fn(quiet=True, embedding_context=identity))


@router.get(
    "/indexing/builtin-exclude-patterns",
    response_model=BuiltinExcludePatternsResponse,
)
async def get_builtin_exclude_patterns() -> BuiltinExcludePatternsResponse:
    """Return the read-only built-in exclude pattern groups."""
    from memtomem.indexing.engine import _BUILTIN_NOISE_PATTERNS, _BUILTIN_SECRET_PATTERNS

    return BuiltinExcludePatternsResponse(
        secret=list(_BUILTIN_SECRET_PATTERNS),
        noise=list(_BUILTIN_NOISE_PATTERNS),
    )


@router.get("/privacy/patterns", response_model=PrivacyPatternsResponse)
async def get_privacy_patterns() -> PrivacyPatternsResponse:
    """Return the LTM secret-class redaction patterns in JS-RegExp shape.

    The Web UI's compose-mode privacy warning fetches this once on load
    and uses it to scan textarea content client-side. Each entry is a
    ``{pattern, flags}`` pair already translated to JS-compatible form
    by ``privacy.to_js_pattern`` — Python inline flag groups like
    ``(?i)`` are lifted out of the body, since ``new RegExp("(?i)…")``
    rejects them.

    Read-only metadata; no ``require_configured`` gate (mirrors
    ``/api/config`` and ``/api/indexing/builtin-exclude-patterns``).
    """
    from memtomem import privacy

    return PrivacyPatternsResponse(
        patterns=[PrivacyPatternEntry(**entry) for entry in privacy.JS_PATTERNS],
        sha=privacy.JS_PATTERNS_SHA,
    )


@router.get("/privacy/stats", response_model=PrivacyStatsResponse)
async def get_privacy_stats() -> PrivacyStatsResponse:
    """Return the process-lifetime redaction counters (``privacy.snapshot()``).

    The GUI view (Settings → Redaction) of the same tally the
    ``mem_add_redaction_stats`` MCP tool surfaces — how many writes the
    secret-redaction gate passed, blocked, or bypassed (``force_unsafe``),
    broken down per write surface. ADR-0006 Axis E.1 audit surface.

    Read-only metadata; no ``require_configured`` gate (mirrors
    ``/api/privacy/patterns``). Counters are in-memory and reset on restart.
    """
    from memtomem import privacy

    return PrivacyStatsResponse(**privacy.snapshot())


# ---------------------------------------------------------------------------
# PATCH /api/config — runtime configuration update
# ---------------------------------------------------------------------------


# _MUTABLE_FIELDS, _FIELD_CONSTRAINTS, _coerce_and_validate are imported
# from memtomem.config (canonical single source of truth).


_RERANK_PATCH_FIELDS = (
    "enabled",
    "provider",
    "model",
    "api_key",
    "oversample",
    "min_pool",
    "max_pool",
    # Not PATCH-mutable (absent from MUTABLE_FIELDS), but it MUST ride along
    # in the reconstruction: RerankConfig(**candidate_data) would otherwise
    # silently reset a custom timeout to the default whenever any other
    # rerank field is patched.
    "timeout_s",
)


def _resets_to_empty_extensions(value: object) -> bool:
    """True when *value* is the empty ``supported_extensions`` the lower layers already give.

    Saving it removes the ``config.json`` override instead of writing an empty
    list, so the "at least one extension" rule for new values does not apply (#4110).
    """
    return value == [] and not build_comparand(quiet=True).indexing.supported_extensions


async def _rebuild_fts_for_patch(app, storage, hr, receipt) -> ConfigFtsRebuildSummary:
    """Rebuild the FTS index for a saved ``search.tokenizer`` and summarise it.

    The switch happens inside the admitted rebuild, with the value configured
    at admission (#3193). A rebuild refused while another task holds the
    writer therefore leaves the live tokenizer, and the index built for it, as
    they were: the summary says so and carries no row count, and the request
    still succeeds, because the config change itself was applied. A same-value
    save or ``POST /api/fts-rebuild`` retries. Any other failure propagates.
    """
    try:
        count = await storage.rebuild_fts(tokenizer=lambda: app.state.config.search.tokenizer)
    except TransactionOwnedError:
        live = storage.fts_tokenizer_effective
        kept = persistence_suffix("search.tokenizer", receipt).strip()
        warning = (
            f"search.tokenizer was applied {kept}, but the FTS index was not rebuilt "
            f"because another write was still in progress; this server's search still uses "
            f"{live}. Use Rebuild FTS (POST /api/fts-rebuild), or send this change again "
            f"through the API, to retry."
        )
        logger.warning("FTS rebuild after a search.tokenizer save was refused: %s", warning)
        return ConfigFtsRebuildSummary(tokenizer=live, rebuilt_rows=None, warning=warning)
    built = storage.fts_tokenizer_effective
    fallback = hr.fts_rebuild_fallback_warning(storage)
    if fallback is None:
        logger.info("FTS index rebuilt with tokenizer=%s (%d chunks)", built, count)
    else:
        logger.warning(
            "FTS index rebuilt with tokenizer=%s (%d chunks): %s", built, count, fallback
        )
    return ConfigFtsRebuildSummary(tokenizer=built, rebuilt_rows=count, warning=fallback)


async def _reconfigure_watcher_for_patch(app, *, persisted: bool) -> None:
    """Make the running file watcher admit the new ``supported_extensions``.

    Reads the live config: a lock-free read can reload a newer one from disk
    while the PATCH waits on the FTS rebuild.
    """
    watcher = getattr(app.state, "file_watcher", None)
    if watcher is None:
        return
    try:
        await watcher.reconfigure(app.state.config.indexing)
    except Exception as exc:
        logger.exception("Could not reconfigure the file watcher")
        advice = (
            "Retry or restart mm web."
            if persisted
            else "Send the same change again. It was not saved, so restarting mm web drops it."
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "indexing.supported_extensions was applied, but the file watcher could not be "
                f"updated. {advice}"
            ),
        ) from exc


_MAX_PATCH_RELOAD_ATTEMPTS = 3


@dataclass
class _PatchAttemptResult:
    """Result of one pre-fanout ``patch_config`` attempt under ``_config_lock``."""

    config: Any
    applied: list[ConfigPatchChange]
    rejected: list[str]
    tokenizer_changed: bool = False
    onnx_batch_changed: bool = False
    extensions_changed: bool = False
    rerank_changed: bool = False
    pending_reranker: object | None = None
    pending_rerank_config: object | None = None
    receipt: Any = None
    reloaded_during_await: bool = False


async def _apply_patch_attempt(
    request: Request,
    updates_by_section: Mapping[str, Any],
    *,
    persist: bool,
    storage: Any,
    sys_mod: Any,
    hr: Any,
) -> _PatchAttemptResult:
    """Validate, apply, and optionally persist one config patch attempt.

    Re-checks ``request.app.state.config`` after any ``await`` in the rerank
    validation path so a lock-free ``GET /api/config`` reload cannot swap the
    live config out from under ``patch_config`` before it mutates and saves
    (#3994).
    """
    _check_reload_block(request)
    config = request.app.state.config

    applied: list[ConfigPatchChange] = []
    rejected: list[str] = []
    tokenizer_changed = False
    onnx_batch_changed = False
    extensions_changed = False
    rerank_changed = False
    # Deferred live-fanout state (#1567): the reranker swap and tokenizer/FTS
    # rebuild are held back until AFTER a successful persist so a persist
    # timeout/validation failure reverts config and never leaves the live
    # pipeline on a value that was rejected (the old reranker is close()'d
    # during install and can't be restored). pending_reranker may be None on a
    # disable — rerank_changed is the gate, not the reranker's presence.
    pending_reranker: object | None = None
    pending_rerank_config: object | None = None

    snapshot = (
        _ConfigSnapshot(
            config,
            {
                name: updates.keys() & MUTABLE_FIELDS.get(name, set())
                for name, updates in updates_by_section.items()
                # Extra sections may be scalars or lists. Leave
                # rejection to the loop below; snapshot only edits.
                if name in MUTABLE_FIELDS and isinstance(updates, dict)
            },
        )
        if persist
        else None
    )
    # ``rerank`` first: its validation is the only await in this loop, and
    # every other section is assigned straight into the shared config. Assigned
    # after it, they stay invisible to other tasks until the save below commits
    # them or rolls them back with no await in between — so an FTS rebuild,
    # which reads ``search.tokenizer`` at admission, never builds for a value
    # this request then withdraws (#3193).
    for section_name, updates in sorted(
        updates_by_section.items(), key=lambda item: item[0] != "rerank"
    ):
        allowed = MUTABLE_FIELDS.get(section_name, set())
        section_obj = getattr(config, section_name, None)
        if section_obj is None:
            rejected.append(f"{section_name}: unknown section")
            continue

        if section_name == "rerank":
            candidate_values: dict[str, object] = {}
            pending_changes: list[tuple[str, object, object]] = []

            for key, value in updates.items():
                full_key = f"{section_name}.{key}"
                if key not in allowed:
                    rejected.append(f"{full_key}: read-only field")
                    continue

                constraint = FIELD_CONSTRAINTS.get(full_key)
                try:
                    coerced = coerce_and_validate(value, constraint)
                except ValueError as e:
                    rejected.append(f"{full_key}: {e}")
                    continue

                old_val = getattr(section_obj, key)
                candidate_values[key] = coerced
                pending_changes.append((key, old_val, coerced))

            if not pending_changes:
                continue

            candidate_data = {
                key: getattr(section_obj, key)
                for key in _RERANK_PATCH_FIELDS
                if hasattr(section_obj, key)
            }
            candidate_data.update(candidate_values)
            try:
                candidate_rerank = RerankConfig(**candidate_data)
            except ValueError as e:
                rejected.append(f"rerank: {e}")
                continue

            new_reranker = None
            try:
                reranker_factory = getattr(sys_mod, "create_reranker", create_reranker)
                validate_ready = getattr(
                    sys_mod, "_validate_reranker_ready", _validate_reranker_ready
                )
                new_reranker = reranker_factory(candidate_rerank)
                await validate_ready(new_reranker)
            except Exception as e:
                if new_reranker is not None:
                    await hr._close_reranker_safely(new_reranker)
                if request.app.state.config is not config:
                    return _PatchAttemptResult(
                        config=config,
                        applied=[],
                        rejected=[],
                        reloaded_during_await=True,
                    )
                _check_reload_block(request)
                rejected.append(f"rerank.enabled: {e}")
                continue

            if request.app.state.config is not config:
                if new_reranker is not None:
                    await hr._close_reranker_safely(new_reranker)
                return _PatchAttemptResult(
                    config=config,
                    applied=[],
                    rejected=[],
                    reloaded_during_await=True,
                )
            try:
                _check_reload_block(request)
            except Exception:
                if new_reranker is not None:
                    await hr._close_reranker_safely(new_reranker)
                raise

            # Record the config mutation now (so it persists) but DEFER the
            # live pipeline swap until after a successful persist (see the
            # fanout block below). Validating the reranker here still rejects
            # a broken config with 400 before any write.
            config.rerank = candidate_rerank
            rerank_changed = True
            pending_reranker = new_reranker
            pending_rerank_config = candidate_rerank if candidate_rerank.enabled else None

            for key, old_val, coerced in pending_changes:
                full_key = f"{section_name}.{key}"
                old_show = str(mask_secrets(old_val, full_key))
                new_show = str(mask_secrets(coerced, full_key))
                applied.append(
                    ConfigPatchChange(
                        field=f"{section_name}.{key}",
                        old_value=old_show,
                        new_value=new_show,
                    )
                )
            continue

        # Coerce every key first, then assign the section in one go.
        # ``assign_section_fields`` re-runs the section's cross-field
        # ``@model_validator(mode="after")`` — which the bare ``setattr`` path
        # skips — so an invalid combination is rejected here instead of being
        # persisted and then dropped by every later load (#2110). Validating the
        # update as a whole matters on this surface in particular: the settings
        # card sends every dirty field of a section at once, and a per-key check
        # would refuse a pair that is legal together (raising min_chunk_tokens
        # and max_chunk_tokens in the same request) depending on key order.
        section_updates: dict[str, object] = {}
        for key, value in updates.items():
            full_key = f"{section_name}.{key}"
            if key not in allowed:
                rejected.append(f"{full_key}: read-only field")
                continue

            constraint = FIELD_CONSTRAINTS.get(full_key)
            try:
                coerced = coerce_and_validate(value, constraint)
            except ValueError as e:
                if not (
                    persist
                    and full_key == "indexing.supported_extensions"
                    and _resets_to_empty_extensions(value)
                ):
                    rejected.append(f"{full_key}: {e}")
                    continue
                coerced = value

            section_updates[key] = coerced

        if not section_updates:
            continue

        try:
            old_values = assign_section_fields(section_obj, section_updates)
        except ValueError as e:
            # Nothing was assigned — the helper restored the section.
            rejected.append(f"{section_name}: {e}")
            continue

        for key, coerced in section_updates.items():
            full_key = f"{section_name}.{key}"
            old_val = old_values[key]
            # A same-value save retries a rebuild that was refused while the
            # live tokenizer stayed behind (#3193).
            if full_key == "search.tokenizer" and (
                old_val != coerced or coerced != getattr(storage, "fts_tokenizer", coerced)
            ):
                tokenizer_changed = True
            if full_key == "embedding.onnx_batch_size" and old_val != coerced:
                onnx_batch_changed = True
            # A same-value save retries a watcher update that failed.
            if full_key == "indexing.supported_extensions":
                extensions_changed = True

            old_show = str(mask_secrets(old_val, full_key))
            new_show = str(mask_secrets(coerced, full_key))

            applied.append(
                ConfigPatchChange(
                    field=full_key,
                    old_value=old_show,
                    new_value=new_show,
                )
            )

    # Persist BEFORE any live fanout so a failed save (validation or a
    # cross-process lock timeout, #1567) reverts config and skips the
    # tokenizer/FTS/reranker fanout entirely — matching the mem_config and CLI
    # ``config set`` ordering. Otherwise a 400/503 would leave the live
    # tokenizer or reranker on the rejected value (and the old reranker already
    # close()'d, unrecoverable). Nothing accepted means nothing to write: a
    # fully-rejected request used to still take the save path, which rewrites
    # config.json (delta-only, so it can prune unrelated stale entries) on the
    # operator's behalf for a request that changed nothing. Whole-section
    # refusal (#2110) makes that case common.
    receipt = None
    if persist and (applied or rerank_changed):
        save_fn = getattr(sys_mod, "save_config_overrides", save_config_overrides)
        try:
            receipt = save_fn(config, changed={change.field for change in applied})
        except Exception as e:
            if snapshot is not None:
                snapshot.restore()
            _record_save_failure(request, hr, e)
            # Discard the validated-but-uninstalled reranker.
            if pending_reranker is not None:
                await hr._close_reranker_safely(pending_reranker)
            _raise_if_unusable(e)
            if isinstance(e, TimeoutError):
                raise HTTPException(
                    503,
                    "Config update timed out — another update may be in progress",
                )
            if isinstance(e, ValueError):
                raise HTTPException(400, detail=str(e))
            raise
        # Self-write mtime bump — otherwise the next GET sees our own edit as
        # "external" and reloads spuriously.
        hr.commit_writer_signature(request.app)

    return _PatchAttemptResult(
        config=config,
        applied=applied,
        rejected=rejected,
        tokenizer_changed=tokenizer_changed,
        onnx_batch_changed=onnx_batch_changed,
        extensions_changed=extensions_changed,
        rerank_changed=rerank_changed,
        pending_reranker=pending_reranker,
        pending_rerank_config=pending_rerank_config,
        receipt=receipt,
    )


@router.patch("/config", response_model=ConfigPatchResponse)
async def patch_config(
    req: ConfigPatchRequest,
    request: Request,
    persist: bool = False,
    storage=Depends(get_storage),
    search_pipeline=Depends(get_search_pipeline),
):
    """Update mutable runtime configuration fields."""
    sys_mod = _sys()
    hr = getattr(sys_mod, "_hot_reload", _hot_reload)
    fts_rebuild: ConfigFtsRebuildSummary | None = None
    updates_by_section = req.model_dump(exclude_none=True)

    try:
        async with _asyncio.timeout(60):
            async with _config_lock:
                # Re-read from disk before merging so a concurrent CLI edit
                # is preserved. If disk is broken, refuse rather than
                # overwrite it.
                await hr.reload_if_stale(
                    request.app, storage=storage, search_pipeline=search_pipeline
                )
                for _ in range(_MAX_PATCH_RELOAD_ATTEMPTS):
                    outcome = await _apply_patch_attempt(
                        request,
                        updates_by_section,
                        persist=persist,
                        storage=storage,
                        sys_mod=sys_mod,
                        hr=hr,
                    )
                    if not outcome.reloaded_during_await:
                        break
                else:
                    raise HTTPException(
                        status_code=409,
                        detail="Config changed while validating update; retry.",
                    )

                config = outcome.config
                applied = outcome.applied
                rejected = outcome.rejected
                tokenizer_changed = outcome.tokenizer_changed
                onnx_batch_changed = outcome.onnx_batch_changed
                extensions_changed = outcome.extensions_changed
                rerank_changed = outcome.rerank_changed
                pending_reranker = outcome.pending_reranker
                pending_rerank_config = outcome.pending_rerank_config
                receipt = outcome.receipt

                # Runtime fanout — applied only after a successful persist (or
                # immediately when persist=False). Reranker sync is inline here
                # (not via ``apply_runtime_config_changes``) because this route
                # validates + eagerly loads the reranker itself before
                # persisting. ``rerank_changed`` (not the reranker's presence)
                # is the gate so a disable — where pending_reranker is None —
                # still retires the old one and clears the pipeline.
                # ``swap_reranker`` owns the publish-first + deferred-close
                # contract (#1777), shared with ``_sync_reranker`` in
                # hot_reload.py: the new generation lands before any await, and
                # the old instance is closed only once no in-flight search
                # leases it.
                # The ONNX batch size is published before any await, so a
                # newer value published while this request waits is not
                # overwritten by this one, and a failed or refused step below
                # cannot skip it (#3193).
                if onnx_batch_changed:
                    embedder = getattr(request.app.state, "embedder", None)
                    publish_fn = getattr(
                        sys_mod, "publish_onnx_batch_size", publish_onnx_batch_size
                    )
                    publish_fn(embedder, config.embedding.onnx_batch_size)
                try:
                    if rerank_changed:
                        await search_pipeline.swap_reranker(pending_reranker, pending_rerank_config)
                    if tokenizer_changed:
                        fts_rebuild = await _rebuild_fts_for_patch(
                            request.app, storage, hr, receipt
                        )
                finally:
                    # The config is already in place whatever the reranker
                    # swap or the rebuild does.
                    if applied or rerank_changed:
                        search_pipeline.invalidate_cache()
                    if extensions_changed:
                        await _reconfigure_watcher_for_patch(request.app, persisted=persist)
    except TimeoutError:
        raise HTTPException(503, "Config update timed out — another update may be in progress")

    return ConfigPatchResponse(applied=applied, rejected=rejected, fts_rebuild=fts_rebuild)


@router.post("/config/save")
async def save_config(
    request: Request,
    storage=Depends(get_storage),
    search_pipeline=Depends(get_search_pipeline),
):
    """Persist current mutable config to ~/.memtomem/config.json."""
    sys_mod = _sys()
    hr = getattr(sys_mod, "_hot_reload", _hot_reload)
    try:
        async with _asyncio.timeout(60):
            async with _config_lock:
                await hr.reload_if_stale(
                    request.app, storage=storage, search_pipeline=search_pipeline
                )
                _check_reload_block(request)
                save_fn = getattr(sys_mod, "save_config_overrides", save_config_overrides)
                try:
                    save_fn(request.app.state.config)
                except Exception as e:
                    # Saving does not mutate config. Preserve any preceding
                    # runtime-only edits instead of replacing them from disk.
                    _record_save_failure(request, hr, e)
                    _raise_if_unusable(e)
                    if isinstance(e, ValueError):
                        raise HTTPException(400, detail=str(e))
                    raise
                hr.commit_writer_signature(request.app)
    except TimeoutError:
        raise HTTPException(503, "Config save timed out — another update may be in progress")
    return {"ok": True, "message": "Config saved to ~/.memtomem/config.json"}


_DENIED_MEMORY_DIR_PREFIXES: tuple[str, ...] = (
    "/etc",
    "/private/etc",
    "/System",
    "/usr",
    "/bin",
    "/sbin",
    "/dev",
    "/proc",
    "/sys",
)
_DENIED_MEMORY_DIR_PARTS: frozenset[str] = frozenset({".ssh", ".aws", ".gnupg", ".kube"})


def validate_memory_dir_path(dir_path: str) -> Path:
    """Validate a candidate memory_dir path before creating or registering it."""
    if "\x00" in dir_path:
        raise HTTPException(status_code=400, detail="Invalid directory path")
    expanded = Path(dir_path).expanduser()
    if expanded.is_symlink():
        raise HTTPException(status_code=403, detail="Symlinked memory directories are not allowed")
    resolved = expanded.resolve()
    if resolved == Path(resolved.anchor):
        raise HTTPException(status_code=403, detail="Path is not allowed as a memory directory")
    # Compare case-folded: on a case-insensitive filesystem (APFS and NTFS by
    # default) ``resolve()`` keeps the caller's spelling, so ``/USR/local`` and
    # ``~/.SSH`` name the denied directories. On a case-sensitive one this also
    # refuses spellings that name a different directory, which fails closed.
    folded = resolved.as_posix().casefold()
    for prefix in _DENIED_MEMORY_DIR_PREFIXES:
        denied = prefix.casefold()
        if folded == denied or folded.startswith(denied + "/"):
            raise HTTPException(status_code=403, detail="Path is not allowed as a memory directory")
    if any(part.casefold() in _DENIED_MEMORY_DIR_PARTS for part in resolved.parts):
        raise HTTPException(status_code=403, detail="Path is not allowed as a memory directory")
    if resolved.exists() and not resolved.is_dir():
        raise HTTPException(status_code=400, detail="Path is not a directory")
    return resolved


def _refuse_if_env_sets_memory_dirs() -> None:
    """Refuse to edit ``memory_dirs`` while the environment supplies the list.

    The list in use is then the variable's. Saving an edit of it would replace the
    user's own list in ``config.json``, and the next start would read the variable
    again (#4451). Names the variables, never their values.
    """
    bindings = env_bindings_for("indexing", "memory_dirs")
    if not bindings:
        return
    names = " and ".join(
        f'{b.name} (its "memory_dirs" key)' if b.whole_section else b.name for b in bindings
    )
    raise HTTPException(
        status_code=409,
        detail=(
            f"The environment sets the memory directories through {names}. That overrides "
            "config.json, so the list cannot be edited here. Change the list in the "
            "environment, or remove it from everything named here, in every upper- or "
            "lower-case spelling, to use the one in config.json. Then restart mm web."
        ),
    )


def _refuse_protected_overlap(resolved: Path, protected: Iterable[Path]) -> None:
    """Refuse a new writable root that overlaps a ``read_only_memory_dirs`` entry.

    ``IndexingConfig.check_read_only_roots_disjoint`` refuses the two lists
    together on the next load, which can keep memtomem from starting (#4451).
    Here it is asked before the caller creates the directory. Both checks know
    an existing directory, or an existing parent of a missing one, under another
    case.
    """
    for entry in protected:
        if roots_overlap(resolved, entry):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{resolved} overlaps {entry}, which read_only_memory_dirs protects. "
                    "A directory cannot be both a memory directory and read-only."
                ),
            )


def _refuse_overlap_hidden_by_env(writable: Iterable[Path]) -> None:
    """Refuse *writable* roots that overlap protection a variable currently replaces.

    The saved ``read_only_memory_dirs`` apply again once the variable is unset.
    The next load then fails, or ignores the ``indexing`` section of
    ``config.json`` when only ``config.d`` protects the directory (#4479). Only
    that field is set aside: a saved ``project_memory_dirs`` conflict that its
    own variable hides has nothing to do with this edit. A ``MEMTOMEM_INDEXING`` value keeps its other
    fields, so unsetting all of it can still load differently. When both
    variables carry the list, both are set aside: what applies with only one of
    them unset is not checked.

    The load is as tolerant as a start: another section that is rejected says
    nothing about protection, and one that loses a request for it still raises.
    """
    bare, variables = environment_without_indexing_fields(os.environ, {"read_only_memory_dirs"})
    if not variables:
        return
    names = " and ".join(variables)
    try:
        hidden = _build_config(
            quiet=True, strict_overrides=False, validate_profile=False, _environ=bare
        ).indexing.read_only_memory_dirs
    except (ConfigError, OSError, RuntimeError, ValueError) as exc:
        # Paths and validator messages come from the files.
        logger.warning("%s", scrub_text(f"Cannot read the saved protection without {names}: {exc}"))
        raise HTTPException(
            status_code=409,
            detail=(
                f"The environment sets read_only_memory_dirs through {names}, and the "
                "protected directories in the saved configuration could not be read "
                "without it. The mm web log has the reason. Nothing was changed."
            ),
        ) from exc
    for root in writable:
        for entry in hidden:
            if roots_overlap(root, entry):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{root} overlaps {entry}, which the saved read_only_memory_dirs "
                        f"protects once {names} no longer replaces that list. Saving both "
                        "can keep memtomem from starting then, or make it ignore the indexing "
                        "section of config.json."
                    ),
                )


@router.post(
    "/memory-dirs/add",
    dependencies=[Depends(require_configured), Depends(_require_localhost)],
)
async def add_memory_dir(
    request: Request,
    storage=Depends(get_storage),
    search_pipeline=Depends(get_search_pipeline),
    index_engine=Depends(get_index_engine),
):
    """Add a directory to memory_dirs watch list, optionally indexing immediately.

    Body:
        path (str, required): Absolute or ``~``-relative path.
        auto_index (bool, default True): Index the dir immediately after
            registration so a single call covers register + index +
            watcher activation. Direct-API callers that want the historic
            register-only behavior must pass ``auto_index=false``
            explicitly. JSON ``null`` is treated the same as ``false``
            (opt-out), distinct from field omission which fires the
            default. PR #571 shipped this as opt-in
            (``default=False``); PR #576 flipped the default as a
            follow-up.
        force_unsafe (bool, default False): ADR-0006 Axis E.1 — bypass the
            secret-redaction gate during the ``auto_index`` scan
            (audit-logged inside the engine). No effect when
            ``auto_index=false``. Does **not** override the
            ``project_shared`` hard-refusal (ADR-0011 §5).

    Answers 409 and changes nothing while an environment variable sets the
    list, also for a directory that is already listed. A directory that
    overlaps a ``read_only_memory_dirs`` entry is refused with 409 too: it is
    not created, registered or indexed (#4451). While a variable sets
    ``read_only_memory_dirs``, the saved entries it replaces count too, and
    they are compared with every directory the save would write (#4479).
    """
    sys_mod = _sys()
    hr = getattr(sys_mod, "_hot_reload", _hot_reload)
    body = await request.json()
    dir_path = body.get("path", "").strip()
    auto_index = bool(body.get("auto_index", True))
    # Strict: only a literal JSON ``true`` bypasses the redaction gate. A plain
    # ``bool(...)`` would make the string ``"false"`` (and any non-empty string)
    # truthy — a silent secret-bypass footgun on a security override.
    force_unsafe = body.get("force_unsafe", False) is True
    if not dir_path:
        raise HTTPException(status_code=400, detail="path is required")

    _refuse_if_env_sets_memory_dirs()
    resolved = validate_memory_dir_path(dir_path)

    try:
        async with _asyncio.timeout(60):
            async with _config_lock:
                await hr.reload_if_stale(
                    request.app, storage=storage, search_pipeline=search_pipeline
                )
                _check_reload_block(request)
                config = request.app.state.config

                # After the reload, so protection saved meanwhile counts, and
                # before ``mkdir``, so nothing is created inside a protected root.
                _refuse_protected_overlap(resolved, config.indexing.read_only_memory_dirs)
                current = [Path(p).expanduser().resolve() for p in config.indexing.memory_dirs]
                already_present = norm_path(resolved) in {norm_path(p) for p in current}
                # An add saves the whole list in use, not only the new entry.
                _refuse_overlap_hidden_by_env(
                    [resolved] if already_present else [resolved, *current]
                )
                if not resolved.is_dir():
                    resolved.mkdir(parents=True, exist_ok=True)

                # ``kind`` is preserved on the response for downstream
                # consumers (CLI scripts, settings UI). The Web UI's
                # historic "Switch view" toast was retired in PR #568 when
                # the Memory/General sub-toggle disappeared, but the
                # field stays for API stability.
                kind = memory_dir_kind(resolved)

                if not already_present:
                    snapshot = _ConfigSnapshot(config, {"indexing": {"memory_dirs"}})
                    config.indexing.memory_dirs.append(resolved)
                    save_fn = getattr(sys_mod, "save_config_overrides", save_config_overrides)
                    try:
                        save_fn(config, changed={"indexing.memory_dirs"})
                    except Exception as e:
                        snapshot.restore()
                        _record_save_failure(request, hr, e)
                        _raise_if_unusable(e)
                        if isinstance(e, TimeoutError):
                            raise HTTPException(
                                503, "memory-dirs/add timed out — another update may be in progress"
                            )
                        raise
                    hr.commit_writer_signature(request.app)

                memory_dirs_snapshot = [
                    str(Path(p).expanduser().resolve()) for p in config.indexing.memory_dirs
                ]
                message = "Already in memory_dirs" if already_present else f"Added {resolved}"
    except TimeoutError:
        raise HTTPException(503, "memory-dirs/add timed out — another update may be in progress")

    watcher = getattr(request.app.state, "file_watcher", None)
    if watcher is not None:
        try:
            await watcher.reconfigure(config.indexing)
        except Exception as exc:
            logger.error("Failed to activate memory directory watcher", exc_info=True)
            raise HTTPException(
                status_code=503,
                detail="Directory was registered, but watcher activation failed. Retry or restart mm web.",
            ) from exc

    # Index outside the config lock so a slow scan doesn't block other
    # config writers (the watcher invariant — path inside ``memory_dirs``
    # — is already satisfied by the register block above, so
    # ``index_path`` will pass its own validation).
    indexed: dict[str, object] | None = None
    index_status = "not_requested"
    if auto_index:
        try:
            stats = await index_engine.index_path(
                resolved, recursive=True, force=False, force_unsafe=force_unsafe
            )
            # #2141: register+index in one call, so a query warmed before the
            # registration would otherwise keep answering without the new
            # directory's chunks for up to ``search.cache_ttl``.
            if stats.mutated:
                search_pipeline.invalidate_cache()
            indexed = {
                "total_files": stats.total_files,
                "total_chunks": stats.total_chunks,
                "indexed_chunks": stats.indexed_chunks,
                "skipped_chunks": stats.skipped_chunks,
                "deleted_chunks": stats.deleted_chunks,
                "duration_ms": stats.duration_ms,
                "errors": list(stats.errors) if stats.errors else [],
                "retryable_errors": list(stats.retryable_errors),
                "blocked_files": stats.blocked_files,
                "blocked_paths": list(stats.blocked_paths),
                "blocked_project_shared_files": stats.blocked_project_shared_files,
                # #2076: files indexed under a frontmatter-declared exemption.
                "exempted_files": stats.exempted_files,
                "exempted_paths": list(stats.exempted_paths),
                "chunks_missing_vectors": stats.chunks_missing_vectors,
                # The advisory fields travel with every other index result;
                # this hand-built payload omitted them, so the shared reporter
                # had nothing to report here even once it was called.
                "namespaces_preserved_against_rules": (stats.namespaces_preserved_against_rules),
                "namespaces_reassigned": stats.namespaces_reassigned,
                "namespace_moves": list(stats.namespace_moves),
                "namespaces_restored_from_name": stats.namespaces_restored_from_name,
                "day_file_names_undecoded": stats.day_file_names_undecoded,
            }
            has_issues = bool(stats.errors or stats.blocked_files)
            has_processed_chunks = (stats.indexed_chunks + stats.skipped_chunks) > 0
            if not has_issues:
                index_status = "success"
            elif has_processed_chunks:
                index_status = "partial"
            else:
                index_status = "failed"
        except RetryableError:
            # Ahead of the generic branch: the engine's pre-write namespace
            # prepass (issue #2005) raises rather than returning per-file
            # errors, so the ``retryable_errors`` key populated on the success
            # path above would otherwise be absent for the one failure class it
            # exists to describe — the client would see a flat "failed" and
            # have no way to know a retry is the right move. The message is
            # fixed rather than derived from the exception: ``str(exc)`` can
            # carry the scanned path, and this response is not path-safe.
            logger.exception("Initial indexing failed (retryable) for newly registered memory dir")
            message = (
                "Initial indexing failed: chunk store unreachable. Retry once it is reachable."
            )
            indexed = {
                "error": message,
                "errors": [message],
                "retryable_errors": [message],
            }
            index_status = "failed"
        except Exception:  # pragma: no cover — surface partial result
            logger.exception("Initial indexing failed for newly registered memory directory")
            indexed = {"error": "Initial indexing failed", "errors": [], "retryable_errors": []}
            index_status = "failed"

    return {
        "ok": True,
        "message": message,
        "memory_dirs": memory_dirs_snapshot,
        "kind": kind,
        "indexed": indexed,
        "index_status": index_status,
    }


def _path_identity_key(path: str) -> str:
    """Compare a path as sent with what it resolves to.

    ``os.path.normcase`` so a Windows spelling that differs only in case or
    separators still matches; it is the identity on POSIX. No Unicode
    normalisation: ``resolve()`` keeps the names of components that are not
    symlinks as given, so a difference in form means a link was followed. On
    a filesystem that keeps NFC and NFD names apart, folding them here would
    let a symlink from one to the other pass (#2539).
    """
    return os.path.normcase(path)


@router.post("/memory-dirs/remove", dependencies=[Depends(_require_localhost)])
async def remove_memory_dir(
    request: Request,
    storage=Depends(get_storage),
    search_pipeline=Depends(get_search_pipeline),
):
    """Remove a directory from ``memory_dirs``, optionally deleting its chunks.

    Body: ``{path: str, delete_chunks?: bool}``. ``delete_chunks=False`` (the
    default) is the safe behaviour — only the registration is removed,
    indexed chunks stay searchable. ``delete_chunks=True`` additionally
    drops chunks whose stored keys match the removed directory's literal
    prefix after Unicode form folding, unless a configured root still
    contains the source. A nested root, an enclosing root,
    or the same path listed in another tier keeps its sources, since it would
    index them again anyway (#2524, #2534). The dir's status
    ``delete_chunk_count``, which the confirm dialog shows, is a preview of
    that number, and the response's ``deleted_chunks`` is what the sweep did.
    The underlying files on disk are never touched. The Web UI's delete confirm
    shows a checkbox so the user opts in explicitly.

    Known limits (#2534):

    - Containment is decided on the stored, resolved path. A symlink in a
      surviving root that points at a file under the removed one does not
      keep that file's chunks. The surviving root's next walk, or the next
      event on the link, indexes the file again.
    - The sweep takes no indexing lock. Indexing that was already under way
      when the dir was removed (a watcher flush that passed its root check, a
      backfill ``index_path`` run) can write after the sweep read its rows.
      Taking ``_index_lock`` would not close this, because the bulk path holds
      only per-file sidecars (#2105).
    - The dialog's count comes from an earlier status request, which reads
      the config without reloading it. Roots or indexed files can change
      before this request: another tab, the CLI, a ``config.json`` edit, or
      the watcher. The sweep applies the rule to the roots and rows present
      when it runs, so it can delete more or fewer chunks than the dialog
      showed. Rows counted through a case alias stay indexed, as do rows
      with a possible surviving owner whose identity cannot be checked.
      More only when a nested root went away or files were indexed
      under the dir, which leaves chunks under the dir that no remaining root
      would index. The route does not re-check the count, because any
      watcher write that changes the dir's chunks would fail it (#2537).

    The path must still resolve to itself. Both Web UI callers send a path the
    server returned already resolved. If that path, or one of its parents, has
    since become a symlink or junction, it now names a different directory,
    and removing or sweeping that one would act on a root the user did not
    pick. The route answers 409 and changes nothing. A client that sends an
    alias spelling, such as a symlinked prefix, gets the same 409 and has to
    send the resolved path (#2539).

    While an environment variable sets the list, the route answers 409 and
    changes nothing (#4451). While a variable sets ``read_only_memory_dirs``,
    the saved entries it replaces count too, and a removal whose remaining
    directories overlap one of them is refused with 409 (#4509).
    """
    sys_mod = _sys()
    hr = getattr(sys_mod, "_hot_reload", _hot_reload)
    body = await request.json()
    dir_path = body.get("path", "").strip()
    if not dir_path:
        raise HTTPException(status_code=400, detail="path is required")
    delete_chunks = bool(body.get("delete_chunks", False))
    _refuse_if_env_sets_memory_dirs()

    saved_as_removed: Path | None = None
    try:
        async with _asyncio.timeout(60) as deadline:
            async with _config_lock:
                await hr.reload_if_stale(
                    request.app, storage=storage, search_pipeline=search_pipeline
                )
                _check_reload_block(request)
                config = request.app.state.config
                if "indexing" in rejected_sections(config):
                    # The list in use is not the file's, so a 404 would mislead.
                    _raise_if_unusable(rejected_section_error("indexing"))

                # Resolved once, here, and reused below: resolving again after
                # the awaits further down would let a swap made in between
                # redirect the sweep (#2539). ``resolve()`` runs on the path as
                # sent, not on ``literal``: ``abspath`` folds ``..`` without
                # following symlinks, so on POSIX ``link/../d`` would otherwise
                # check and remove a directory the OS would not reach by that
                # path. Win32 folds ``..`` first itself, and so does
                # ``ntpath.realpath``, so there both sides agree.
                expanded = Path(dir_path).expanduser()
                literal = os.path.abspath(expanded)
                resolved = expanded.resolve()
                if _path_identity_key(literal) != _path_identity_key(str(resolved)):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"{literal} now resolves to {resolved}. Reload the list and "
                            "try again, or send the resolved path."
                        ),
                    )
                resolved_norm = fold_path_form(str(resolved))

                new_dirs = [
                    p
                    for p in config.indexing.memory_dirs
                    if norm_path(Path(p).expanduser()) != resolved_norm
                ]
                if len(new_dirs) == len(config.indexing.memory_dirs):
                    raise HTTPException(status_code=404, detail="Directory not in memory_dirs")
                if len(new_dirs) == 0:
                    raise HTTPException(status_code=400, detail="Cannot remove last memory_dir")
                # A removal saves the remaining list in use, so every surviving
                # entry must still be disjoint from any hidden protection (#4509).
                _refuse_overlap_hidden_by_env(
                    [resolve_path(Path(p).expanduser()) for p in new_dirs]
                )

                snapshot = _ConfigSnapshot(config, {"indexing": {"memory_dirs"}})
                config.indexing.memory_dirs = new_dirs
                save_fn = getattr(sys_mod, "save_config_overrides", save_config_overrides)
                try:
                    save_fn(config, changed={"indexing.memory_dirs"})
                except Exception as e:
                    snapshot.restore()
                    _record_save_failure(request, hr, e)
                    _raise_if_unusable(e)
                    if isinstance(e, TimeoutError):
                        raise HTTPException(
                            503, "memory-dirs/remove timed out — another update may be in progress"
                        )
                    raise
                hr.commit_writer_signature(request.app)
                # What follows the save gets a budget of its own (#3181): the
                # sweep's writer wait must not inherit what the lock wait spent,
                # or the deadline lands after the save and skips the watcher.
                saved_as_removed = resolved
                deadline.reschedule(_asyncio.get_running_loop().time() + _POST_SAVE_BUDGET_S)

                # Chunk cleanup happens after the registration is removed
                # so a partial failure never leaves chunks orphaned with
                # the dir still registered. ``delete_by_source`` cascades
                # to ``chunks_fts`` / ``chunks_vec`` / ``chunk_links`` via
                # the schema's ``ON DELETE CASCADE``.
                deleted_chunks = 0
                sweep_refused = False
                if delete_chunks:
                    from memtomem.indexing.engine import swept_on_remove

                    # Use the address checked above. A second resolve could
                    # follow a swapped symlink (#2539).
                    removed = str(resolved)
                    # Every root still configured now that this one is gone. A
                    # source any of them contains stays (#2524, #2534).
                    surviving = [
                        resolved_spelling(Path(p).expanduser())
                        for p in config.indexing.all_index_roots()
                    ]
                    memo = RootMatchCache()
                    # One transaction that waits for another task's (#3181).
                    # ``delete_by_source`` does not suspend, so the loop held the
                    # event loop for its whole length already; holding the writer
                    # for it too makes the sweep all-or-nothing and costs one
                    # wait, not one per source. Listing inside it sweeps a source
                    # indexed during the wait as well.
                    swept = 0
                    try:
                        async with storage.transaction(wait=WRITER_WAIT_S):
                            rows = await storage.get_source_files_with_counts()
                            for row in rows:
                                source_path = row[0]
                                # Judged and deleted by the stored key: resolving
                                # it would follow a path that has since become a
                                # link to another source's rows (#2835, #2878).
                                if swept_on_remove(str(source_path), removed, surviving, memo=memo):
                                    swept += await storage.delete_by_source(
                                        source_path, as_stored=True
                                    )
                    except TransactionOwnedError:
                        # Refused at admission: nothing was deleted.
                        sweep_refused = True
                    else:
                        deleted_chunks = swept
                        # Same cache-staleness class as #2141: these rows are
                        # gone from the store but a warmed query would still
                        # return them.
                        if deleted_chunks:
                            search_pipeline.invalidate_cache()

                watcher = getattr(request.app.state, "file_watcher", None)
                if sweep_refused:
                    # The directory is already saved as removed and a retry
                    # answers 404, so the refusal says what is left, and a
                    # watcher failure must not replace it with a bare 500.
                    detail = (
                        f"{resolved} was removed from memory_dirs, but none of its chunks were "
                        "deleted: another write held the database longer than this request "
                        "waits. Its sources that no other memory directory contains stay "
                        "indexed and can be removed from the Sources page."
                    )
                    if watcher is not None:
                        try:
                            await watcher.reconfigure(config.indexing)
                        except Exception:
                            logger.exception("Could not reconfigure the file watcher")
                            detail += (
                                " The file watcher could not be updated either; restart "
                                "mm web to stop watching the directory."
                            )
                    raise HTTPException(status_code=503, detail=detail)
                if watcher is not None:
                    await watcher.reconfigure(config.indexing)

                return {
                    "ok": True,
                    "message": f"Removed {resolved}",
                    "memory_dirs": [
                        str(Path(p).expanduser().resolve()) for p in config.indexing.memory_dirs
                    ],
                    "deleted_chunks": deleted_chunks,
                }
    except TimeoutError:
        if saved_as_removed is not None:
            raise HTTPException(
                503,
                f"{saved_as_removed} was removed from memory_dirs, but removing its chunks or "
                "updating the file watcher did not finish in time. Chunks still indexed under "
                "it can be removed from the Sources page.",
            )
        raise HTTPException(503, "memory-dirs/remove timed out — another update may be in progress")


def _open_in_file_manager(path: Path) -> None:
    """Spawn the platform's default file manager to reveal ``path``.

    On macOS / Linux this uses ``subprocess.run`` with stderr captured
    and a 5-second timeout so a non-zero exit (or a child that prints to
    stderr but technically succeeds) surfaces as an explicit error
    instead of a silent "Popen succeeded but Finder never opened"
    failure mode. The launcher itself returns immediately once the
    target app has been told to open — we're not waiting for the user
    to close Finder.

    Raises ``OSError`` for missing helpers (``xdg-open`` not installed,
    etc.), non-zero exit status, or timeout. The route handler maps
    these to a 500 with the captured stderr.
    """
    if sys.platform == "darwin":
        cmd = ["open", str(path)]
    elif sys.platform == "win32":
        # ``os.startfile`` is Windows-only and is the canonical way to
        # open a path with the default associated application. It
        # returns immediately and doesn't expose a return code; trust it.
        os.startfile(str(path))  # type: ignore[attr-defined]
        return
    else:
        # Linux/BSD/etc. — ``xdg-open`` is the desktop-agnostic choice;
        # falls through to the user's configured file manager.
        cmd = ["xdg-open", str(path)]

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except FileNotFoundError as exc:
        raise OSError(f"{cmd[0]} not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise OSError(f"{cmd[0]} timed out after 5s") from exc

    if result.returncode != 0:
        stderr = (result.stderr or "").strip() or "no stderr"
        raise OSError(f"{cmd[0]} exited {result.returncode}: {stderr}")


@router.post("/memory-dirs/open", dependencies=[Depends(_require_localhost)])
async def open_memory_dir(request: Request, config=Depends(get_config)):
    """Reveal a configured index root in the OS file manager.

    Body: ``{path: str}``. The path must already be one of
    ``config.indexing.all_index_roots()`` — user, project, or read-only
    (#2522: the Sources tree shows a group, and this button, for every
    tier). Arbitrary filesystem paths cannot be opened through this
    endpoint, since ``mm web`` is a local tool but defense-in-depth keeps
    the route useful even if the bind host were ever changed away from
    ``127.0.0.1``. Missing dirs return 404 rather than spawning a
    file-manager pointed at nothing.
    """
    body = await request.json()
    dir_path = body.get("path", "").strip()
    if not dir_path:
        raise HTTPException(status_code=400, detail="path is required")

    resolved = Path(dir_path).expanduser().resolve()
    resolved_norm = norm_path(resolved)

    # Resolved on both sides: the Sources tree sends the resolved path it
    # got from ``/api/memory-dirs/status``, which a root configured under a
    # symlinked prefix would otherwise never match.
    in_list = any(
        norm_path(Path(p).expanduser().resolve()) == resolved_norm
        for p in config.indexing.all_index_roots()
    )
    if not in_list:
        raise HTTPException(status_code=404, detail="Directory is not a configured index root")
    if not resolved.is_dir():
        raise HTTPException(status_code=404, detail="Directory does not exist on disk")

    opener = getattr(_sys(), "_open_in_file_manager", _open_in_file_manager)
    try:
        opener(resolved)
    except OSError as exc:
        # Log with the resolved path so the server log gives the user a
        # full repro line. The toast only sees the message; the log gets
        # the path too in case it's a path-related failure (NFC vs NFD,
        # special chars, etc.).
        logger.warning("memory-dirs/open failed for %s: %s", resolved, exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    return {"ok": True, "path": str(resolved)}


@router.get("/memory-dirs/status")
async def memory_dirs_status(
    request: Request,
    config=Depends(get_config),
    storage=Depends(get_storage),
):
    """Per-dir index status for the web widget.

    Drives the "(N chunks)" / "(not indexed)" badges — users pick which
    dirs need a manual reindex instead of paying a blind startup scan
    cost across every provider memory dir.

    Each entry carries ``tier`` — ``user`` (``memory_dirs``), ``project``
    (``project_memory_dirs``) or ``read_only`` (``read_only_memory_dirs``)
    — so the Sources tree can badge a group and offer "Remove from
    memory_dirs" only where it applies. (#2522)

    ``delete_chunk_count`` is a preview of what ``POST /memory-dirs/remove``
    with ``delete_chunks`` would delete for that entry: 0 when another root
    still contains the whole dir, and 0 for tiers the route cannot remove.
    (#2534) It is computed from this request's config, which is not reloaded
    here, and rows. The remove applies the same rule to what is configured
    and indexed when it runs, and reports that number (#2537).

    What the entry owns that ``GET /api/sources`` does not list by default is
    counted under the rule that route applies
    (:class:`~memtomem.web.source_visibility.SourceVisibility`):
    ``hidden_chunk_count`` / ``hidden_source_file_count`` count every such
    source once, so totals minus hidden are what the Sources tree lists for
    the root. ``held_*`` counts the held or pending ones (#2561) and
    ``project_local_*`` the ``project_local`` tier (#2567); a held draft is in
    both. The delete count still includes hidden chunks, because the sweep
    removes them.

    When a registered project directory is a symlink loop (#3987), no source's
    tier can be judged and ``GET /api/sources`` refuses with 409. This route
    still answers, adding ``visibility_unavailable`` with that refusal's
    message: every source counts as hidden (``hidden_*`` equals the totals),
    ``held_*`` is still counted, and ``project_local_*`` reads 0 because the
    tier is unknown, not because there is none.
    """
    from memtomem.errors import ProjectDirUnavailable
    from memtomem.indexing.engine import memory_dir_stats, norm_dir_prefix, remove_sweeps_nothing
    from memtomem.storage.sqlite_visibility import hidden_source_paths
    from memtomem.web.source_visibility import HELD, load_source_visibility

    visibility_unavailable: str | None = None
    try:
        visibility = await load_source_visibility(storage, config)

        def hidden_reasons(path: Path) -> Collection[str]:
            return visibility.check(path)[0]

    except ProjectDirUnavailable as exc:
        # A looping registered project directory (#3987): no source's tier can
        # be judged, and ``GET /api/sources`` refuses, so the tree lists
        # nothing and every source counts as hidden. Held sources are still
        # known; ``project_local_*`` is not, and reads 0.
        visibility_unavailable = str(exc)
        held = frozenset(str(path) for path in await hidden_source_paths(storage))

        def hidden_reasons(path: Path) -> Collection[str]:
            return (HELD, "unavailable") if str(path) in held else ("unavailable",)

    from memtomem.indexing.engine import IndexEngine

    engine = getattr(request.app.state, "index_engine", None)
    active_exts = (
        engine.active_extensions()
        if isinstance(engine, IndexEngine)
        else config.indexing.supported_extensions
    )
    stats = await memory_dir_stats(
        storage,
        config.indexing.all_index_roots(),
        supported_extensions=active_exts,
        hidden_reasons=hidden_reasons,
    )

    def _resolved(dirs: Iterable[Path]) -> set[str]:
        return {norm_path(resolve_path(Path(d).expanduser())) for d in dirs}

    # First match wins, in ``all_index_roots()`` order. Read-only roots are
    # disjoint from the writable tiers (``check_read_only_roots_disjoint``);
    # a path listed as both user and project reports ``user``.
    tiers = (
        ("user", _resolved(config.indexing.memory_dirs)),
        ("project", _resolved(config.indexing.project_memory_dirs)),
        ("read_only", _resolved(config.indexing.read_only_memory_dirs)),
    )
    # The remove route drops every ``memory_dirs`` entry equal to the path, so
    # what survives is every other root, including the same path in another
    # tier.
    user_keys = [norm_path(Path(p).expanduser()) for p in config.indexing.memory_dirs]
    others = [
        norm_dir_prefix(p)
        for p in (*config.indexing.project_memory_dirs, *config.indexing.read_only_memory_dirs)
    ]
    for entry in stats:
        key = norm_path(Path(str(entry["path"])))
        entry["tier"] = next((name for name, paths in tiers if key in paths), None)
        delete_count: object = 0
        if entry["tier"] == "user":
            surviving = [
                norm_dir_prefix(p)
                for p, k in zip(config.indexing.memory_dirs, user_keys)
                if k != key
            ] + others
            if not remove_sweeps_nothing(norm_dir_prefix(key), surviving):
                delete_count = entry["chunk_count"]
        entry["delete_chunk_count"] = delete_count
    if visibility_unavailable is not None:
        return {"dirs": stats, "visibility_unavailable": visibility_unavailable}
    return {"dirs": stats}


@router.get("/embedding-status", response_model=EmbeddingStatusResponse)
async def get_embedding_status(
    request: Request, storage=Depends(get_storage)
) -> EmbeddingStatusResponse:
    # ``stored_embedding_info`` reads the writer synchronously; wait for
    # another task's transaction first, with no ``await`` before the read (#3182).
    await wait_for_writer(storage, detail=WRITER_BUSY_READ_DETAIL)
    stored_info = getattr(storage, "stored_embedding_info", None)
    stored_out = (
        EmbeddingConfigInfo(
            dimension=stored_info["dimension"],
            provider=stored_info["provider"],
            model=stored_info["model"],
            policy_fingerprint=stored_info.get("policy_fingerprint") or "",
            max_sequence_tokens=stored_info.get("max_sequence_tokens"),
        )
        if stored_info
        else None
    )

    # Dense-vector coverage so the UI can flag "BM25-only" runs without
    # forcing the user to peek at sqlite. ``get_dense_coverage`` falls
    # back to ``with_dense=0`` when the vec virtual table is absent, so
    # we always have a numeric pair to render. Storage backends that
    # don't implement the method (e.g. mocked test doubles) leave the
    # field at ``None`` rather than 500ing this endpoint — the warning
    # banner the field feeds is informational, not load-bearing.
    coverage_out: EmbeddingCoverage | None = None
    if hasattr(storage, "get_dense_coverage"):
        try:
            cov = await storage.get_dense_coverage()
            total = int(cov["total"])
            with_dense = int(cov["with_dense"])
            pct = round((with_dense / total) * 100, 1) if total > 0 else 0.0
            coverage_out = EmbeddingCoverage(total=total, with_dense=with_dense, percent=pct)
        except Exception:
            logger.debug("dense coverage query failed", exc_info=True)

    mismatch = getattr(storage, "embedding_mismatch", None)
    if mismatch is None:
        return EmbeddingStatusResponse(has_mismatch=False, stored=stored_out, coverage=coverage_out)

    # Only the reset dialog needs the raw count, including orphan vectors.
    vector_count = await embedding_vector_count(storage)
    # Read both after the last ``await``: a reset may have cleared the record
    # meanwhile, and a reload may have replaced the config.
    mismatch = getattr(storage, "embedding_mismatch", None)
    if mismatch is None:
        # The stamp read above may be the one that reset replaced.
        return EmbeddingStatusResponse(has_mismatch=False, coverage=coverage_out)
    config = request.app.state.config
    return EmbeddingStatusResponse(
        has_mismatch=True,
        dimension_mismatch=mismatch["dimension_mismatch"],
        model_mismatch=mismatch["model_mismatch"],
        policy_mismatch=mismatch.get("policy_mismatch", False),
        # A store may not record its policy (#2619): ``None`` renders as "".
        stored=EmbeddingConfigInfo(
            **{
                **mismatch["stored"],
                "policy_fingerprint": mismatch["stored"].get("policy_fingerprint") or "",
            }
        ),
        configured=EmbeddingConfigInfo(**mismatch["configured"]),
        # What the reset route judges now, not what the store was opened with:
        # a hot reload replaces the config and leaves both the record and the
        # embedder alone (#4458).
        rejected_config=rejected_embedding_files(config),
        missing_setting=missing_identity_setting(config.embedding.provider, config.embedding.model),
        restart_required=_config_left_live_embedder(
            config, getattr(request.app.state, "live_embedding_identity", None)
        ),
        changed_while_open=bool(mismatch.get("changed_while_open")),
        coverage=coverage_out,
        vector_count=vector_count,
    )


# Providers that route through the lazy fastembed loaders we instrumented
# for #696 — i.e. ones where introspecting ``_model`` / ``_loading`` /
# ``_load_error`` is meaningful. The embedder advertises this path as
# ``"onnx"``; the reranker advertises it as ``"fastembed"``. Other
# providers (Ollama/Cohere/local) have their own connection-based
# readiness model and are reported as ``state="skipped"``.
_INTROSPECTABLE_PROVIDERS = {"onnx", "fastembed"}


def _component_for(
    *,
    provider: str,
    model: str | None,
    holder: object | None,
    enabled: bool,
    artifact_path: str = "",
) -> ModelComponent:
    """Build a ``ModelComponent`` snapshot for one lazy loader.

    ``holder`` is either an ``OnnxEmbedder`` / ``FastEmbedReranker`` (with
    ``_model``, ``_loading``, ``_load_error`` flags introduced for #696)
    or ``None`` when the component is disabled. ``enabled=False`` short-
    circuits to ``state="skipped"`` regardless of the holder.
    """
    from memtomem.embedding.aliases import approx_size_mb, resolve_embedder_id
    from memtomem.embedding.fastembed_cache import resolve_fastembed_cache_dir
    from memtomem.embedding.memtomem_small import loads_from_directory
    from memtomem.embedding.readiness import model_snapshot_present

    if not enabled or provider not in _INTROSPECTABLE_PROVIDERS or holder is None:
        return ModelComponent(state="skipped", provider=provider, model=model)

    # Embedder config stores either a short alias (``bge-m3``) or the
    # raw fastembed id; the reranker config always stores the full
    # fastembed id directly. ``resolve_embedder_id`` is a no-op for
    # already-resolved ids, so it's safe to apply uniformly.
    fastembed_id = resolve_embedder_id(model) if model else None
    cache_present = False
    if fastembed_id:
        try:
            cache_dir = resolve_fastembed_cache_dir()
            cache_present = model_snapshot_present(cache_dir, fastembed_id, artifact_path)
        except Exception:
            # Resolving the cache dir or stat'ing it should never raise in
            # practice; fall through to ``cache_present=False`` so the
            # endpoint still returns a meaningful state.
            logger.debug("model_snapshot_present probe failed", exc_info=True)

    loaded = getattr(holder, "_model", None) is not None
    loading = bool(getattr(holder, "_loading", False))
    load_error = getattr(holder, "_load_error", None)

    if loaded:
        # A lazy loader can keep a stale ``_load_error`` from an earlier
        # failed attempt even after a later search successfully constructs
        # the model. Loaded-in-memory is the authoritative terminal state.
        state: ModelComponentState = "ready"
        load_error = None
    elif load_error:
        state = "error"
    elif loading:
        local = loads_from_directory(fastembed_id or "", artifact_path)
        state = "loading" if cache_present or local else "downloading"
    else:
        state = "cold"

    return ModelComponent(
        state=state,
        provider=provider,
        model=model,
        cache_present=cache_present,
        approx_size_mb=approx_size_mb(fastembed_id) if fastembed_id else None,
        error=load_error,
    )


@router.get("/system/model-readiness", response_model=ModelReadinessResponse)
async def get_model_readiness(
    request: Request,
    embedder=Depends(get_embedder),
    live_embedding=Depends(get_live_embedding_config),
    config=Depends(get_config),
    pipeline=Depends(get_search_pipeline),
) -> ModelReadinessResponse:
    """Snapshot the load state of the embedder + reranker (issue #696).

    Read-only: inspects the lazy loaders' ``_model`` / ``_loading`` /
    ``_load_error`` flags and probes the fastembed cache directory. Never
    triggers a model download itself — the Web UI banner polls this while
    waiting for ``state="ready"`` so the user sees what's happening
    instead of a frozen Search button.
    """
    # The flags are those of the embedder in use, so the names are too: a reload
    # replaces the config but not the embedder (#4646). With ``none`` no model is
    # in use, though the section can hold the name of an earlier one.
    # The provider's case is ignored, as ``create_embedder`` ignores it.
    provider = live_embedding.provider.lower()
    embedder_component = _component_for(
        provider=provider,
        model=live_embedding.model if provider != "none" else None,
        holder=embedder,
        enabled=True,
        artifact_path=live_embedding.onnx_artifact_path,
    )

    # The flags are those of the reranker in use, so its provider and model are
    # too: the config can name another one after a reload that did not complete
    # (#4645). With none in use the component is skipped.
    live = pipeline.live_rerank_config
    rerank_cfg = config.rerank if live is None else live
    reranker_component = _component_for(
        provider=rerank_cfg.provider,
        model=rerank_cfg.model if live is not None or rerank_cfg.enabled else None,
        holder=pipeline._reranker,
        enabled=live is not None,
    )

    return ModelReadinessResponse(
        embedder=embedder_component,
        reranker=reranker_component,
    )


def _config_left_live_embedder(config, live: EmbeddingIdentity | None) -> bool:
    """Whether the reset route would refuse because the config was reloaded."""
    if live is None:
        return False
    try:
        return not EmbeddingIdentity.from_config(config.embedding).same_vectors_as(live)
    except (OSError, RuntimeError, ValueError):
        # The artifact's manifest or its path cannot be read (``RuntimeError``:
        # a symlink loop on Python 3.12). The status still has to answer.
        return False


def _live_embedder_differs_detail(configured: EmbeddingIdentity, live: EmbeddingIdentity) -> str:
    if configured.same_model_as(live):
        difference = (
            f"The configuration now selects different embedding settings (such as"
            f" max_sequence_tokens) for {configured} than this server embeds with."
        )
    else:
        difference = (
            f"The configuration now selects {configured}, but this server still embeds with {live}."
        )
    return (
        f"Embedding reset refused; nothing was changed. {difference} Restart `mm web`,"
        " then compare the configuration with the stored settings."
    )


@router.post(
    "/embedding-reset",
    response_model=EmbeddingResetResponse,
    dependencies=[Depends(_require_localhost)],
)
async def reset_embedding(
    request: Request,
    storage=Depends(get_storage),
    config=Depends(get_config),
    live_identity: EmbeddingIdentity = Depends(get_live_embedding_identity),
) -> EmbeddingResetResponse:
    """Reset embedding metadata to current config. Drops all vectors.

    Refused with 409 when the config no longer describes the live embedder.
    """
    from memtomem.config import embedding_reset_refusal
    from memtomem.errors import ConfigError

    # Recheck at POST time. Keep the count reads before the final writer wait.
    was_empty = store_has_nothing_to_reset(*await embedding_reset_counts(storage))
    # Wait out another task's transaction first (#3182); a timeout changed
    # nothing. ``reset_embedding_meta`` has no ``await`` before its idle check
    # (pinned by test_qa_audit_pins), so nothing takes the writer in between.
    await wait_for_writer(storage, detail=WRITER_BUSY_NOTHING_CHANGED_DETAIL)
    # After the wait: another request can reload the config meanwhile, or a save
    # can record a rejection on this one.
    if request.app.state.config is not config:
        raise ConfigError(
            "Embedding reset refused; no vectors were deleted. The configuration was "
            "reloaded while the reset waited. Check the embedding settings, then reset again."
        )
    refusal = embedding_reset_refusal(config, after_fix="restart `mm web` and reset again")
    if refusal is not None:
        raise ConfigError(refusal)  # the app-wide handler answers 409
    # Hot reload keeps the old embedder, so stamping a config it does not match
    # would label its vectors with another model (#4326).
    identity = EmbeddingIdentity.from_config(config.embedding)
    if not identity.same_vectors_as(live_identity):
        raise HTTPException(
            status_code=409, detail=_live_embedder_differs_detail(identity, live_identity)
        )
    try:
        await storage.reset_embedding_meta(
            dimension=identity.dimension,
            provider=identity.provider,
            model=identity.model,
            policy_fingerprint=identity.policy_fingerprint,
            max_sequence_tokens=config.embedding.max_sequence_tokens,
        )
    except EmbeddingPolicyChangedError as exc:
        raise HTTPException(status_code=409, detail=exc.public_message or str(exc)) from exc
    # The check above ignores spelling (the provider's case); searches compare
    # the stamp verbatim, so the live embedder takes the spelling just stamped.
    # The vectors are already gone here, so a missing embedder must not fail the reset.
    embedder = getattr(request.app.state, "embedder", None)
    if embedder is not None:
        bind_embedding_identity(embedder, identity)
    message = (
        "Embedding metadata reset. No chunks or vectors were found before the reset."
        if was_empty
        else "Embedding metadata reset. All indexed vectors deleted — run a forced re-index."
    )
    # A degraded startup leaves the watcher stopped, so auto-indexing is off
    # until something starts it. The MCP server does that in-process from its
    # own reset (#2181); this one does the same (#2188) rather than telling the
    # user to restart. Ordered after the write on purpose: the watcher's
    # startup backfill indexes immediately, and the mismatch must be gone
    # before the indexer touches the store.
    resume_fn = getattr(_sys(), "_resume_watching", _resume_watching)
    message += await resume_fn(request.app.state)
    return EmbeddingResetResponse(ok=True, message=message)


async def _resume_watching(state) -> str:
    """Start the file watcher a degraded startup left stopped; report in words.

    Returns the sentence to append to the reset message, empty when the
    watcher was already running and there is nothing to say.
    """
    from memtomem.indexing.watcher import WatcherResumer

    # Two resets arriving together must not both pass the "not started yet"
    # check: ``start`` overwrites the observer and the processor task, so the
    # second would strand the first pair with nothing able to stop them. Every
    # app built by ``create_app`` publishes the lock; a hand-assembled state
    # without one is single-caller by construction.
    lock = getattr(state, "file_watcher_resume_lock", None)
    if lock is None:
        return await _resume_watching_locked(state, WatcherResumer)
    async with lock:
        return await _resume_watching_locked(state, WatcherResumer)


def _no_live_events_note(watcher) -> str:
    """The reset-message clause for a running watcher whose observer failed (#3080).

    Such a watcher counts as started — its source checks run, and a second
    start would duplicate them — but no file event reaches it, so saying
    edits are auto-indexed would be false.
    """
    error = getattr(watcher, "observer_error", None)
    if not isinstance(error, str):
        return ""
    return (
        f" The file watcher could not start ({error}), so new edits are not"
        " auto-indexed: restart `mm web` to try again."
    )


async def _resume_watching_locked(state, resumer_cls) -> str:
    watcher = getattr(state, "file_watcher", None)
    # Read inside the lock: the reset that went first may have just started it.
    started = getattr(state, "file_watcher_started", watcher is not None)
    blocked = getattr(state, "file_watcher_resume_blocked", False)
    if started:
        return _no_live_events_note(watcher)
    if watcher is None or blocked:
        # No instance to start, or an earlier attempt failed in a way that
        # cannot be retried in this process.
        return (
            " File watching is off in this server and cannot be started here:"
            " restart `mm web` to resume auto-indexing."
        )

    resumer = resumer_cls(watcher, started=started, can_retry=not blocked)
    try:
        await resumer.resume()
    finally:
        # In ``finally`` for the same reason the MCP side settles there: a
        # cancellation mid-start still decides whether this instance may be
        # started again, and losing that would let a later reset start over
        # handles nothing can stop.
        state.file_watcher_started = resumer.started
        state.file_watcher_resume_blocked = not resumer.can_retry
    if resumer.started:
        return _no_live_events_note(watcher) or (
            " File watching is on again, so new edits are auto-indexed."
        )
    if resumer.can_retry:
        return (
            " Starting the file watcher failed, so auto-indexing is still off:"
            " run this reset again, or restart `mm web`."
        )
    return (
        " Starting the file watcher failed and it could not be cleaned up, so"
        " auto-indexing is still off: restart `mm web` to resume it."
    )
