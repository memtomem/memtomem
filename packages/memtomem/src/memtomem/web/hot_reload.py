"""Poll-on-request hot-reload of ``~/.memtomem/config.json`` + ``config.d/``.

The web server loads the user's ``config.json`` / ``config.d`` fragments once
at startup and caches the resulting :class:`Mem2MemConfig` on
``app.state.config``. Without this module, CLI edits made while the server is
running (``mm config set``, external editor, etc.) stay invisible to the
running server AND get silently clobbered the next time a UI handler calls
:func:`save_config_overrides` against its stale in-memory copy.

Design (see ``project_web_hot_reload_bridge.md`` for the full rationale):

* **Trigger**: every read/write handler calls :func:`reload_if_stale` which
  compares a composite ``(path, mtime_ns)`` signature of ``config.json`` plus
  every ``config.d/*.json`` entry to the last known signature. If anything
  changed, a fresh :class:`Mem2MemConfig` is built via the canonical load path
  (``Mem2MemConfig()`` → :func:`load_config_d` → :func:`load_config_overrides`)
  and swapped into ``app.state.config``.
* **Runtime fanout**: tokenizer changes rebuild the FTS5 index and every
  config change invalidates the search cache — see
  :func:`apply_runtime_config_changes`, shared between the PATCH handler and
  the reload path so a hot-reload applies the same side-effects as an
  in-process PATCH.
* **Failure mode**: if the reload raises (bad JSON, pydantic validation,
  permission error), the existing ``app.state.config`` is left in place and
  the error is recorded on ``app.state.last_reload_error`` so the FE can
  surface a banner. Write handlers refuse with HTTP 409 while the error is
  active for the current on-disk mtime.

The public surface is intentionally small: :func:`current_signature`,
:func:`reload_if_stale`, :func:`apply_runtime_config_changes`, and the
helpers :func:`get_config_mtime_ns`, :func:`get_reload_error`,
:func:`reload_error_is_stale`. Everything else is private.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memtomem._display import escaped
from memtomem.config import (
    _config_d_path,
    _override_path,
    rejected_embedding_files,
)
from memtomem.config_signature import (
    Signature as _Signature,
    _stat_mtime_ns as _stat_mtime_ns_impl,
    build_fresh_config as _build_fresh_config_impl,
    current_signature as _current_signature,
    get_config_mtime_ns as _get_config_mtime_ns,
)
from memtomem.embedding.runtime import publish_onnx_batch_size
from memtomem.errors import TransactionOwnedError
from memtomem.inference_endpoints import rerank_provider_is_local
from memtomem._settlement import settle_shielded_result
from memtomem.search.reranker.base import close_reranker_safely
from memtomem.web.schemas.config import ConfigRerankLiveOut

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastapi import FastAPI

    from memtomem.config import RerankConfig
    from memtomem.search.pipeline import SearchPipeline
    from memtomem.storage.sqlite_backend import SqliteBackend

logger = logging.getLogger(__name__)

# How long teardown waits for an in-flight FTS rebuild to settle. The rebuild
# streams in batches, so this bounds a shutdown behind a large corpus rather
# than the whole rebuild: on expiry the lifespan warns and treats the storage
# close as unconfirmed (see ``settle_fts_rebuild``).
FTS_SETTLE_TIMEOUT_S = 30.0


# ---------------------------------------------------------------------------
# Stale signature
# ---------------------------------------------------------------------------

# The stat-level signature and the strict config rebuild live in
# ``memtomem.config_signature`` — the MCP server needs the same change
# detection for its watched roots (#2186) and ``server/`` must not import from
# ``web/``. They stay reachable as attributes of this module because the CAS
# writer-signature contract below and its callers (including tests that
# monkeypatch ``hot_reload.current_signature``) address them through it.
Signature = _Signature
current_signature = _current_signature
_stat_mtime_ns = _stat_mtime_ns_impl
get_config_mtime_ns = _get_config_mtime_ns


# ---------------------------------------------------------------------------
# Reload error surface
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReloadError:
    """Captures a failed reload attempt for FE surfacing + write-handler gating."""

    message: str
    at_mtime_ns: int
    timestamp: float
    #: Composite signature of the layer set this attempt read. ``at_mtime_ns``
    #: alone describes ``config.json`` only, so a correction made in a
    #: ``config.d`` fragment leaves it unchanged and the error can never be
    #: released. Defaulted so an error recorded without one still behaves as
    #: it did before — mtime decides.
    at_signature: Signature | None = None
    #: The file this attempt was not allowed to read. Restoring its permissions
    #: moves neither axis above, so :func:`reload_if_stale` tries it directly.
    unreadable_path: Path | None = None


def _reload_error_message(exc: Exception) -> str:
    """*exc* for the Web UI, which must not show a directory of the config files.

    The log line next to each use keeps the full path.
    """
    override = _override_path()
    if isinstance(exc, OSError) and exc.filename is not None:
        name = Path(os.fsdecode(exc.filename)).name
        text = f"{name} could not be read: {exc.strerror or type(exc).__name__}"
    elif isinstance(exc, json.JSONDecodeError):
        # Only the override file is parsed strictly here.
        text = f"{override.name} is not valid JSON: {exc}"
    else:
        text = str(exc).replace(str(override), override.name)
        fragments = _config_d_path()
        text = text.replace(f"{fragments}{os.sep}", f"{fragments.name}/")
    return f"{type(exc).__name__}: {text}"


def _unreadable_path(exc: Exception) -> Path | None:
    denied = exc if isinstance(exc, PermissionError) else exc.__cause__
    if isinstance(denied, PermissionError) and denied.filename is not None:
        return Path(os.fsdecode(denied.filename))
    return None


def _reload_error(
    exc: Exception, *, at_mtime_ns: int, at_signature: Signature | None
) -> ReloadError:
    return ReloadError(
        message=_reload_error_message(exc),
        at_mtime_ns=at_mtime_ns,
        timestamp=time.time(),
        at_signature=at_signature,
        unreadable_path=_unreadable_path(exc),
    )


def _access_restored(err: ReloadError) -> bool:
    """Whether the file *err* could not read can be opened now."""
    if err.unreadable_path is None:
        return False
    try:
        with err.unreadable_path.open("rb"):
            return True
    except OSError:
        return False


def get_reload_error(app: FastAPI) -> ReloadError | None:
    return getattr(app.state, "last_reload_error", None)


def reload_error_is_stale(err: ReloadError) -> bool:
    """True when the disk no longer looks like what *err* was recorded against.

    One predicate for both consumers — the signature-match branch of
    :func:`reload_if_stale`, which releases the banner, and
    ``_check_reload_block``, which gates writes on it. They have to agree:
    a write refused for a state the reader considers recoverable strands the
    UI with a 409 nothing will clear.

    Either axis moving is enough. ``config.json`` is only one of the layers a
    reload reads, so a fragment edit changes the composite signature while the
    override mtime stands still.
    """
    if err.at_mtime_ns != get_config_mtime_ns():
        return True
    return err.at_signature is not None and err.at_signature != current_signature()


def _set_reload_error(app: FastAPI, err: ReloadError | None) -> None:
    app.state.last_reload_error = err
    _bump_reload_generation(app)


def _get_last_signature(app: FastAPI) -> Signature | None:
    return getattr(app.state, "config_signature", None)


def _set_last_signature(app: FastAPI, sig: Signature) -> None:
    app.state.config_signature = sig
    _bump_reload_generation(app)


def _get_reload_generation(app: FastAPI) -> int:
    gen = getattr(app.state, "config_reload_generation", 0)
    return gen if isinstance(gen, int) else 0


def _bump_reload_generation(app: FastAPI) -> None:
    app.state.config_reload_generation = _get_reload_generation(app) + 1


def commit_writer_signature(app: FastAPI) -> None:
    """Settle reload state after a successful write.

    Call this from any request handler that just invoked
    :func:`memtomem.config.save_config_overrides` inside ``_config_lock``.
    Without it, the next ``GET /api/config`` would see our own write as an
    "external change" and trigger a spurious reload from the same file we
    just wrote.

    Banking that signature is also what makes the load diagnostics on the
    live config go stale, so they are re-derived here in the same step.
    """
    _set_last_signature(app, current_signature())
    _refresh_load_diagnostics(app)


def _refresh_load_diagnostics(app: FastAPI) -> None:
    """Re-derive which sections the files on disk currently reject.

    The signature just banked stops a reload from replacing the record on the
    live config, so without this it could outlive a rejection in ``config.d``,
    or miss a new one. Only a fresh read knows which are current (#2385).

    A rejected ``config.json`` section, a rejected ``embedding`` section and a
    file unusable as a whole stay listed until a reload replaces the config.
    Until then the running process is without their values, whatever this read
    finds: a save relies on the record to keep the file's section (#4363), and
    the embedding reset relies on it to refuse (#4325).

    That includes a section repaired from outside during the save: it stays
    listed, and unused, until the files change again or the server restarts.

    Deliberately not the reload path: nothing here replaces ``app.state
    .config`` or touches the runtime. A failure leaves the previous records
    in place, because a stale warning is a better outcome on a write that
    otherwise succeeded than a traceback out of it.
    """
    config = getattr(app.state, "config", None)
    diagnostics = getattr(config, "_load_diagnostics", None)
    if diagnostics is None:
        return
    try:
        # Tolerant and non-migrating: this is a read for reporting only, and
        # it must not raise on the same file the write just validated, nor
        # rewrite it. Without the final profile check, which would hide the
        # rejections when the remaining settings do not fit together.
        fresh = _build_fresh_config_impl(
            migrate=False, strict_overrides=False, validate_profile=False
        )
    except Exception:
        logger.debug(
            "Could not re-read %s to refresh config load diagnostics after a write",
            _override_path(),
            exc_info=True,
        )
        return
    blocks_reset = (None, "embedding")
    kept = [
        entry
        for entry in diagnostics
        if entry.section in blocks_reset or entry.layer == "config.json"
    ]

    # By file, not by equality: the same file can fail in another way now.
    def _key(entry: Any) -> tuple[str, str | None]:
        return entry.path, None if entry.section in blocks_reset else entry.section

    listed = {_key(entry) for entry in kept}
    diagnostics[:] = kept + [entry for entry in fresh.load_diagnostics if _key(entry) not in listed]
    _tell_storage_rejected_files(app)


def _tell_storage_rejected_files(app: FastAPI) -> None:
    """Keep the store's mismatch advice on the files the live config is without (#4458)."""
    record = getattr(getattr(app.state, "storage", None), "set_rejected_embedding_config", None)
    if record is not None:
        record(rejected_embedding_files(app.state.config))


def initialize_reload_state(app: FastAPI, signature: Signature | None = None) -> None:
    """Seed ``app.state.config`` as the current on-disk view.

    *signature* is the one sampled before that config was loaded, so an edit
    saved since then still reads as a change (#4617). Leave it out only when
    nothing can have written the files since the load.

    The load itself writes ``config.json`` when it migrates ``auto_discover``.
    The config already holds that write, so its mtime replaces the sampled one.
    A reload for it would be more than redundant: it is strict where startup is
    tolerant, and could block every save over a section startup only reports.
    """
    if signature is None:
        signature = current_signature()
    elif (migrated := getattr(app.state.config, "_migration_mtime_ns", None)) is not None:
        override = str(_override_path())
        signature = tuple((p, migrated if p == override else m) for p, m in signature)
    _set_last_signature(app, signature)
    _set_reload_error(app, None)


# ---------------------------------------------------------------------------
# Reload
# ---------------------------------------------------------------------------


# Kept as a module attribute for the same reason as the signature helpers:
# handlers and tests reach it through ``hot_reload._build_fresh_config``.
_build_fresh_config = _build_fresh_config_impl


def record_save_failure(app: FastAPI) -> None:
    """Diagnose disk after a failed save, without installing its config.

    Writers restore their pre-mutation snapshots first (#2409). Re-reading
    here is only for the Settings banner and write gate; even a valid file
    can differ from the restored runtime because of prior runtime-only edits.
    Do not migrate disk, replace config, or bank a signature as applied.

    Sample both error axes before reading, so a correction made during the
    read remains eligible for the next reload. Diagnostic failures must not
    hide the save's own error or prevent candidate-reranker cleanup.
    """
    attempted_mtime_ns = get_config_mtime_ns()
    attempted_sig = current_signature()
    try:
        _build_fresh_config(migrate=False)
    except Exception as exc:
        logger.warning(
            "Could not re-read config at %s after a failed save: %s",
            _override_path(),
            exc,
            exc_info=True,
        )
        _set_reload_error(
            app,
            _reload_error(exc, at_mtime_ns=attempted_mtime_ns, at_signature=attempted_sig),
        )


async def reload_if_stale(
    app: FastAPI,
    *,
    storage: SqliteBackend | None = None,
    search_pipeline: SearchPipeline | None = None,
) -> bool:
    """Reload config from disk if the composite signature changed.

    Returns ``True`` if ``app.state.config`` was swapped, ``False`` if the
    signature matched and nothing changed. On failure, keeps the existing
    config, records :class:`ReloadError` on ``app.state.last_reload_error``,
    and returns ``False``.

    Re-reading never persists the legacy auto-discover migration, including
    when called before an explicit save. Startup retains that migration.

    ``storage`` / ``search_pipeline`` are optional; when provided, the
    runtime fanout (tokenizer FTS rebuild + cache invalidation) runs against
    them. Callers that already hold these (write handlers via ``Depends``)
    should pass them through so a disk-triggered tokenizer change still
    propagates.

    Note: runtime fanout is async so local reranker lazy loads can move to
    a worker thread instead of blocking the request event loop. FTS rebuild
    remains fire-and-forget scheduled on the running event loop; callers in
    a lock-free read context should still see the Settings swap immediately
    while the rebuild catches up out-of-band. The rebuild runs concurrently
    with any writer inside ``_config_lock``: it touches the FTS5 virtual
    table, not the ``config.json`` file, so there is no file-level race with
    ``save_config_overrides``.
    """
    sig = current_signature()
    last = _get_last_signature(app)
    entry_gen = _get_reload_generation(app)
    entry_err = get_reload_error(app)
    if last == sig:
        # Signature matches; if the disk no longer looks like what a prior
        # error was recorded against, clear it — the user fixed the override
        # file (mtime moved), fixed a ``config.d`` fragment (composite
        # signature moved), or the file vanished (mtime == -1). If neither
        # axis moved, the error is still live — leave it.
        if entry_err is None:
            return False
        if not _access_restored(entry_err):
            if reload_error_is_stale(entry_err):
                _set_reload_error(app, None)
            return False
        # The file can be read again, and the failed attempt never saw what it
        # holds. Load it rather than only clear the error: a save from the old
        # config would write over it. ``_check_reload_block`` keeps refusing
        # writes until this succeeds.

    def _is_superseded() -> bool:
        # Compare the generation alongside the signature: a permission-restored
        # recovery runs and clears the error without moving
        # ``config_signature``, and a runtime-only PATCH after it leaves the
        # signature unchanged too (#4448). The error itself is not compared: a
        # superseded attempt can raise one, and that is no newer state.
        return _get_last_signature(app) != last or _get_reload_generation(app) != entry_gen

    # What the error below is bound to. Seeded here so a failure inside the
    # rebuild still describes the disk it read.
    attempted_mtime_ns = get_config_mtime_ns()
    attempted_sig = sig
    try:
        new_cfg = _build_fresh_config(migrate=False)
        # Re-read both axes once the config exists, and before the awaited
        # validation. The await lets someone correct the file while this
        # attempt is on the worker; its error must not be bound to that later
        # correction. ``sig`` stays as observed at entry for the CAS below,
        # while the error captures the disk state before validation starts.
        attempted_mtime_ns = get_config_mtime_ns()
        attempted_sig = current_signature()
        from memtomem.chunking.bounded import validate_budget_configuration

        # Off the event loop: with an E5 profile selected this constructs a
        # ``TokenBudget``, whose ``resolve_tokenizer`` reaches
        # ``hf_hub_download`` and blocks on a cold cache. ``create_components``
        # already offloads the same call (``runtime/components.py``). Stays
        # inside this ``try`` so a validation failure keeps the existing
        # config and is recorded as a ``ReloadError`` exactly as before.
        await asyncio.to_thread(
            validate_budget_configuration, new_cfg, getattr(app.state, "config", None)
        )
    except Exception as exc:
        logger.warning(
            "Hot-reload failed for config at %s: %s", _override_path(), exc, exc_info=True
        )
        # A superseded attempt must not *replace* a banner that is already up:
        # the one standing describes a newer layer set than ours, and ours
        # would be released as stale on the next read — opening the write gate
        # on a configuration that never validated, which is precisely what
        # ``_check_reload_block`` exists to prevent.
        superseded = _is_superseded()
        candidate_err = _reload_error(
            exc, at_mtime_ns=attempted_mtime_ns, at_signature=attempted_sig
        )
        # Drop a superseded permission-recovery failure (or any failure whose
        # disk state another reload already loaded cleanly) so it neither
        # replaces a newer banner nor strands the UI with a non-stale 409.
        # Where no error is standing and disk already moved past what this
        # attempt read, the failure still surfaces (#273). It leaves the
        # generation alone: a reload of the newer file that is still running
        # would drop its own result, and a save would then write over that file.
        if not superseded:
            _set_reload_error(app, candidate_err)
        elif (
            entry_err is None
            and get_reload_error(app) is None
            and reload_error_is_stale(candidate_err)
        ):
            app.state.last_reload_error = candidate_err
        # Update the signature we've seen so we don't re-try on every hit;
        # we only retry once disk mtime changes again. Mirror of the
        # success-path CAS (#269 / issue #273): if a writer's
        # commit_writer_signature landed while _build_fresh_config was
        # failing, don't revert their bump — their view is strictly fresher
        # than the one we just failed to rebuild, and their signature will
        # satisfy the stale check on the next read.
        if not superseded:
            _set_last_signature(app, sig)
        return False

    # Compare-and-swap: while we were in _build_fresh_config or offloaded
    # validation, another reload or writer may have already resolved or
    # updated reload state (including permission recovery + runtime-only PATCH
    # that leaves the file signature unchanged). Discard our rebuild so we
    # never clobber that fresher state (#268, #4448).
    if _is_superseded():
        return False

    old_cfg = getattr(app.state, "config", None)
    app.state.config = new_cfg
    if _rerank_snapshot(old_cfg) != _rerank_snapshot(new_cfg):
        # Kept on the app, not in this call: when a step before the reranker
        # fails, the next reload compares equal configs (#4624).
        # ``_sync_reranker`` takes it.
        app.state.rerank_pending = True
    _tell_storage_rejected_files(app)
    # Before the first await below, and not in the optional fanout: the pipeline
    # must hold the sections of the installed config, or a later PATCH changes
    # objects it does not read (#4622).
    live_pipeline = getattr(app.state, "search_pipeline", None)
    if live_pipeline is not None:
        live_pipeline.apply_config(new_cfg)
    index_engine = getattr(app.state, "index_engine", None)
    if index_engine is not None:
        # Routes resolve the engine before calling ``reload_if_stale``. Update
        # the existing object in place so that request-local dependency still
        # validates against the freshly installed indexing roots.
        index_engine._config = new_cfg.indexing
    watcher = getattr(app.state, "file_watcher", None)
    if watcher is not None:
        reconfigured = watcher.reconfigure(new_cfg.indexing)
        if inspect.isawaitable(reconfigured):
            await reconfigured
    _set_last_signature(app, sig)
    _set_reload_error(app, None)

    if old_cfg is not None and (storage is not None or search_pipeline is not None):
        await apply_runtime_config_changes(
            old_cfg, new_cfg, storage=storage, search_pipeline=search_pipeline, app=app
        )

    logger.info("Hot-reloaded config from %s", _override_path())
    return True


# ---------------------------------------------------------------------------
# Runtime fanout — shared by PATCH handler and reload
# ---------------------------------------------------------------------------


async def apply_runtime_config_changes(
    old_cfg: Any,
    new_cfg: Any,
    *,
    storage: SqliteBackend | None = None,
    search_pipeline: SearchPipeline | None = None,
    app: FastAPI | None = None,
) -> None:
    """Propagate runtime-mutable config changes to live components.

    * ``search.tokenizer`` changed, or differs from *storage*'s live one → run
      ``storage.rebuild_fts()`` (backgrounded when there is an ``app``), which
      switches the tokenizer only once it is admitted (#3193).
    * ``rerank`` differs from the reranker in use → replace that one. The
      comparison is with the live pipeline, not with *old_cfg*: a reload whose
      earlier step failed is retried with the new config already installed,
      and the two configs are then equal (#4624).
    * ``embedding.onnx_batch_size`` → publish the installed value to the live
      ONNX embedder, on every call for the same reason.
    * Any change → invalidate search cache.

    Some callers of this helper (e.g. focused tests) may not provide
    ``storage`` / ``search_pipeline`` (rare), in which case the matching
    fanout step is skipped.

    ``app`` is optional: when provided, the FTS rebuild is tracked on
    ``app.state.fts_rebuild_task`` so back-to-back tokenizer changes coalesce
    (issue #278) instead of spawning overlapping rebuilds, and the lifespan can
    settle that handle at shutdown. When omitted there is nothing that could
    settle it, so the rebuild runs inline and this call does not return until it
    finishes (#2214) — non-web callers and focused unit tests.
    """
    from memtomem.chunking.bounded import validate_budget_configuration

    # Deliberately *not* offloaded, unlike the pre-commit validation in
    # ``reload_if_stale``. This call runs after the caller installed the new
    # config, and the head of this function — ``configure_chunk_budget`` (no
    # await inside it), the ONNX batch publish, scheduling the FTS rebuild — must
    # reach the runtime without yielding: a suspension here lets a second reload
    # commit and run its own fanout in between, after which neither ordering is
    # recoverable (the loser's values land on top, or are dropped while the
    # winner never applied them because it diffed against the loser's config).
    # Nothing is lost by keeping it inline: the only production caller is
    # ``reload_if_stale``, which has just validated this same config off the
    # loop, so the cold-cache ``hf_hub_download`` is already paid and
    # ``_tokenizer`` / ``_tokenizer_digest`` are warm ``lru_cache`` hits.
    validate_budget_configuration(new_cfg, old_cfg)
    try:
        tokenizer_changed = old_cfg.search.tokenizer != new_cfg.search.tokenizer
    except AttributeError:
        tokenizer_changed = False

    if storage is not None and hasattr(new_cfg, "indexing"):
        await storage.configure_chunk_budget(new_cfg.indexing)

    if app is not None:
        # The installed config, not ``new_cfg``: a call that waited behind a
        # newer reload must not publish the value that reload replaced.
        installed = getattr(getattr(app.state, "config", None), "embedding", None)
        batch = getattr(installed, "onnx_batch_size", None)
        if isinstance(batch, int) and not isinstance(batch, bool):
            publish_onnx_batch_size(getattr(app.state, "embedder", None), batch)

    if storage is not None and (
        tokenizer_changed or _tokenizer_needs_heal(storage, new_cfg, app=app)
    ):
        # No switch here: the rebuild switches once it is admitted, with the
        # value configured then, so a refused rebuild leaves the live
        # tokenizer on the index it matches (#3193).
        await _schedule_fts_rebuild(storage, new_cfg.search.tokenizer, app=app)

    if search_pipeline is not None:
        await _sync_reranker(new_cfg, search_pipeline, app=app)
        search_pipeline.invalidate_cache()


def _tokenizer_needs_heal(storage: Any, new_cfg: Any, *, app: FastAPI | None) -> bool:
    """Whether the live tokenizer lags the config with no rebuild on its way.

    A rebuild refused while another task held the writer leaves the live
    tokenizer behind the config (#3193). The next reload retries it, but not
    while a rebuild task is still in flight: that one reads the config when it
    is admitted.
    """
    live = getattr(storage, "fts_tokenizer", None)
    wanted = getattr(getattr(new_cfg, "search", None), "tokenizer", None)
    if not isinstance(live, str) or not isinstance(wanted, str) or live == wanted:
        return False
    in_flight = getattr(app.state, "fts_rebuild_task", None) if app is not None else None
    return in_flight is None or in_flight.done()


def configured_fts_tokenizer(state: Any, storage: Any) -> str:
    """``search.tokenizer`` of the config installed on ``state``, else the live one.

    The rebuild paths call it when the rebuild is admitted, so a pass that
    queued behind other writers builds for the config current then, not the
    one current when it queued.
    """
    tokenizer = getattr(getattr(getattr(state, "config", None), "search", None), "tokenizer", None)
    return tokenizer if isinstance(tokenizer, str) else storage.fts_tokenizer


_RERANK_OFF: tuple[object, ...] = ("off",)


async def _sync_reranker(
    new_cfg: Any,
    search_pipeline: SearchPipeline,
    *,
    app: FastAPI | None = None,
) -> None:
    """Bring the reranker in use in line with ``new_cfg.rerank``.

    A remote reranker that the config no longer asks for is turned off before
    its replacement is built and loaded, so a replacement that fails, never
    finishes loading or loses its caller cannot leave text going to it. A
    local one stays in use until the replacement is installed.

    The live reranker differs from the config until a load ends, so that
    difference alone does not say that there is work to do. With an ``app``,
    the change is taken from ``app.state.rerank_pending`` by one call. A load
    that fails is not tried again until the rerank settings change.
    """
    # Read once. The PATCH route replaces ``config.rerank`` on the same config
    # object, so a second read after an await can return another section.
    section: Any = getattr(new_cfg, "rerank", None)
    wanted = _rerank_section_snapshot(section)
    if wanted is None:
        return

    def current() -> bool:
        # Whether the installed config still asks for what this call builds.
        return app is None or _rerank_snapshot(getattr(app.state, "config", None)) == wanted

    if not current():
        return
    live = search_pipeline.live_rerank_config
    wanted_state = _wanted_rerank_state(wanted)
    if _live_rerank_state(live) == wanted_state:
        return
    if app is not None:
        if not getattr(app.state, "rerank_pending", True):
            # Another call took this change on: it is still loading, or it failed.
            return
        app.state.rerank_pending = False
    await _replace_reranker(section, live, wanted_state, search_pipeline, current)


async def _replace_reranker(
    section: Any,
    live: RerankConfig | None,
    wanted_state: tuple[object, ...],
    search_pipeline: SearchPipeline,
    current: Callable[[], bool],
) -> None:
    """Turn off what has to go first, then build, load and install ``section``."""
    # No await since the caller read ``live`` and ``current()``, and
    # ``swap_reranker`` publishes before its first await: both swaps below act
    # on one instant's config and reranker.
    if wanted_state is _RERANK_OFF:
        await search_pipeline.swap_reranker(None, None)
        return
    if live is not None and not rerank_provider_is_local(live.provider):
        logger.warning(
            "The config no longer asks for the %s reranker in use; reranking is off until "
            "the configured reranker is loaded",
            escaped(str(live.provider)),
        )
        await search_pipeline.swap_reranker(None, None)
        if not current():
            return

    from memtomem.search.reranker.factory import create_reranker

    try:
        new_reranker = create_reranker(section)
    except Exception:
        # The PATCH path surfaces the same failure as a 200/rejected reply
        # before mutating any state; a disk edit can only log it.
        logger.exception(
            "The reranker of the hot-reloaded config could not be built and was not installed; %s",
            _reranker_in_use(search_pipeline),
        )
        return
    if new_reranker is None:
        logger.error(
            "The reranker factory returned nothing for an enabled rerank config, so none "
            "was installed; %s",
            _reranker_in_use(search_pipeline),
        )
        return

    # Mirror the PATCH path's eager lazy-load check so a disk edit that
    # enables rerank against a missing dep (e.g. fastembed) fails here
    # instead of at first search.
    load_model = getattr(new_reranker, "_get_model", None)
    if callable(load_model):
        try:
            await asyncio.to_thread(load_model)
        except Exception:
            logger.exception(
                "The reranker of the hot-reloaded config failed to load and was not installed; %s",
                _reranker_in_use(search_pipeline),
            )
            await _close_reranker_safely(new_reranker)
            return

    if not current():
        logger.info("Skipping stale hot-reloaded reranker install; config changed while loading")
        await _close_reranker_safely(new_reranker)
        return

    # swap_reranker owns the publish-first + deferred-close contract (#1777):
    # the new generation is installed before any await, and the old instance
    # is closed only once no in-flight search leases it. The PATCH handler in
    # web/routes/system.py delegates to the same method.
    await search_pipeline.swap_reranker(new_reranker, section)


def _reranker_in_use(search_pipeline: SearchPipeline) -> str:
    """What searches rerank with right now, for a log line.

    Provider and model come from the config files as written, so control
    characters are escaped: a line break would start a forged log line.
    """
    live = search_pipeline.live_rerank_config
    if live is None:
        return "reranking is off"
    provider, model = escaped(str(live.provider)), escaped(str(live.model))
    return f"the {provider} reranker ({model}) stays in use"


def live_reranker_report(
    cfg: Any, search_pipeline: SearchPipeline | None
) -> ConfigRerankLiveOut | None:
    """Which reranker is in use, and whether it is the one ``cfg`` asks for.

    Uses the comparison of :func:`_sync_reranker`, so a reload that sees
    nothing to do and a report of a match mean the same. ``None`` when there is
    no pipeline to ask or ``cfg`` has no usable rerank section.
    """
    wanted = _rerank_snapshot(cfg)
    if wanted is None or search_pipeline is None:
        return None
    live = search_pipeline.live_rerank_config
    return ConfigRerankLiveOut(
        matches_config=_live_rerank_state(live) == _wanted_rerank_state(wanted),
        active=live is not None,
        provider=None if live is None else live.provider,
        model=None if live is None else live.model,
    )


def _wanted_rerank_state(wanted: tuple[object, ...]) -> tuple[object, ...]:
    """The state a config snapshot asks for: every disabled section is the same "off"."""
    return wanted if wanted[0] else _RERANK_OFF


def _live_rerank_state(live: RerankConfig | None) -> tuple[object, ...] | None:
    return _RERANK_OFF if live is None else _rerank_section_snapshot(live)


def _rerank_snapshot(cfg: Any) -> tuple[object, ...] | None:
    return _rerank_section_snapshot(getattr(cfg, "rerank", None))


def _rerank_section_snapshot(rerank: Any) -> tuple[object, ...] | None:
    enabled = getattr(rerank, "enabled", None)
    if not isinstance(enabled, bool):
        return None
    return (
        enabled,
        getattr(rerank, "provider", None),
        getattr(rerank, "model", None),
        getattr(rerank, "api_key", None),
        getattr(rerank, "oversample", None),
        getattr(rerank, "min_pool", None),
        getattr(rerank, "max_pool", None),
        getattr(rerank, "timeout_s", None),
    )


async def _close_reranker_safely(reranker: object) -> None:
    """Close a reranker, tolerating sync/async/missing close + errors.

    Kept as a module name because the PATCH handler in
    ``web/routes/system.py`` calls it for never-installed rerankers; the
    canonical implementation lives in ``search.reranker.base`` so the
    pipeline's deferred-close path (#1777) can share it without importing
    from ``web/``.
    """
    await close_reranker_safely(reranker)


def fts_rebuild_fallback_warning(storage: SqliteBackend) -> str | None:
    """Say so when the rebuild that just returned did not use the tokenizer it was asked for.

    Call it right after ``rebuild_fts()`` returns. A ``kiwipiepy`` rebuild in a
    process where the extra cannot be imported falls back to ``unicode61``
    mid-pass and still succeeds, so the row count alone reads the same as a
    real Kiwi rebuild. Both names come from the live backend, not from the
    value a caller queued: each rebuild attempt tokenizes with the backend's
    current tokenizer, so a queued value is scheduling history once another
    change has superseded it. Mirrors ``mm config set`` and ``mem_config``.
    """
    requested = storage.fts_tokenizer
    built = storage.fts_tokenizer_effective
    if built == requested:
        return None
    return (
        f"{requested} is unavailable (not installed), so this rebuild and every query in "
        f"this server fall back to {built}. Install it, restart the server, and rebuild "
        f"for a {requested} index."
    )


async def _schedule_fts_rebuild(
    storage: SqliteBackend,
    tokenizer: str,
    *,
    app: FastAPI | None = None,
) -> None:
    """Run ``storage.rebuild_fts()``, in the background when there is an app.

    When ``app`` is provided, enforces a per-app singleton: at most one
    rebuild task runs at a time (tracked on ``app.state.fts_rebuild_task``).
    Any tokenizer change that lands while a rebuild is in flight stores the
    tokenizer on ``app.state.fts_rebuild_pending`` — the running task picks
    it up and runs one follow-up rebuild once the current pass completes.
    Rapid back-to-back changes therefore collapse to at most two sequential
    rebuilds (issue #278). Teardown settles that handle via
    :func:`settle_fts_rebuild`.

    Without an ``app`` there is nowhere to hang the handle and so nothing that
    can settle it at shutdown, and the rebuild's worker thread opens *its own*
    writer connection — a background task there would keep writing through a
    file the process is closing, with no way to wait for it (#2214). So that
    path runs the rebuild inline instead: the caller's await *is* the
    settlement. Only the web hot-reload passes an app; this branch is for
    focused tests and non-web callers.

    Each pass switches the tokenizer only once it is admitted (#3193). With an
    app it switches to the config installed on the app at that moment, so a
    queued pass cannot undo a newer setting; without one, to ``tokenizer``.
    A background pass invalidates the app's search cache when it finishes:
    results cached while it waited were ranked against the old index. An
    inline pass leaves that to its caller, which invalidates after it returns.
    """

    def _target(queued: str):
        if app is None:
            return queued
        return lambda: configured_fts_tokenizer(app.state, storage)

    async def _run_one(target: str) -> None:
        try:
            count = await storage.rebuild_fts(tokenizer=_target(target))
        except TransactionOwnedError:
            logger.warning(
                "FTS rebuild after a search.tokenizer change was refused: another write was "
                "still in progress. search.tokenizer is configured as %s; the live "
                "tokenizer is still %s. The next config reload or Rebuild FTS "
                "(POST /api/fts-rebuild) retries.",
                configured_fts_tokenizer(app.state, storage) if app is not None else target,
                storage.fts_tokenizer,
            )
            return
        except Exception:
            logger.warning("FTS rebuild after tokenizer change failed", exc_info=True)
            return
        pipeline = getattr(app.state, "search_pipeline", None) if app is not None else None
        if pipeline is not None:
            pipeline.invalidate_cache()
        # ``target`` is only what was queued; name what the rows were built with.
        built = storage.fts_tokenizer_effective
        warning = fts_rebuild_fallback_warning(storage)
        if warning is None:
            logger.info("FTS index rebuilt with tokenizer=%s (%d chunks)", built, count)
        else:
            logger.warning(
                "FTS index rebuilt with tokenizer=%s (%d chunks): %s", built, count, warning
            )

    if app is None:
        await _run_one(tokenizer)
        return

    loop = asyncio.get_running_loop()
    in_flight = getattr(app.state, "fts_rebuild_task", None)
    if in_flight is not None and not in_flight.done():
        app.state.fts_rebuild_pending = tokenizer
        logger.info("FTS rebuild already in flight, coalescing tokenizer=%s as pending", tokenizer)
        return

    async def _run_with_coalesce() -> None:
        current = tokenizer
        while True:
            await _run_one(current)
            pending = getattr(app.state, "fts_rebuild_pending", None)
            if pending is None:
                return
            app.state.fts_rebuild_pending = None
            current = pending
            logger.info("FTS rebuild coalesce: running with pending tokenizer=%s", current)

    app.state.fts_rebuild_pending = None
    app.state.fts_rebuild_task = loop.create_task(_run_with_coalesce(), name="memtomem-fts-rebuild")


async def settle_fts_rebuild(
    app: FastAPI, *, timeout: float | None = None
) -> tuple[bool, asyncio.CancelledError | None]:
    """Wait for an in-flight FTS rebuild to finish. Returns ``(settled, cancelled)``.

    Cancelling is *not* the tool here. ``SqliteBackend.rebuild_fts`` does its
    work in ``asyncio.to_thread`` and the worker opens its own writer
    connection against the same SQLite file, so cancelling the awaiting task
    would leave the thread writing anyway — through a store that
    ``close_components`` is about to close. The rebuild is waited out instead;
    ``asyncio.wait`` is what makes that a wait rather than a cancel.

    "Settled" means the *coalescing loop* returned, not that one pass
    finished: a queued follow-up pass writes through the same connection.

    ``timeout`` bounds the wait (``None`` resolves to
    :data:`FTS_SETTLE_TIMEOUT_S` *at call time*, so tests can patch the
    constant), and a caller that gets ``settled=False`` must treat the storage
    close as unconfirmed — a worker still writing is exactly the state #1936's
    barrier polarity refuses to release on. The caught cancellation is handed
    back rather than raised so the caller can order its remaining teardown
    before propagating it.

    A *cancelled* rebuild counts as unsettled, not as finished. Cancellation
    ends the asyncio task while leaving its ``to_thread`` worker running, which
    is the precise state this function exists to refuse to confirm.
    """
    timeout = FTS_SETTLE_TIMEOUT_S if timeout is None else timeout
    task = getattr(app.state, "fts_rebuild_task", None)
    if task is None:
        return True, None
    if task.done():
        return not task.cancelled(), None
    waiter = asyncio.ensure_future(asyncio.wait({task}, timeout=timeout))
    result, cancelled = await settle_shielded_result(waiter, what="FTS rebuild settle")
    timed_out = not (isinstance(result, tuple) and not result[1])
    settled = not timed_out and not task.cancelled()
    if timed_out:
        logger.warning(
            "FTS rebuild did not settle within %.0fs; its worker may still be writing", timeout
        )
    elif not settled:
        logger.warning("FTS rebuild was cancelled; its worker may still be writing")
    return settled, cancelled
