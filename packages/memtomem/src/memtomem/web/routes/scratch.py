"""Working memory (scratch) endpoints."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anyio
from fastapi import APIRouter, Depends, HTTPException

from memtomem._settlement import settle_thread_write

from memtomem.errors import NamespaceResolutionError, TransactionOwnedError
from memtomem.models import stored_namespace
from memtomem.storage.base import WRITER_WAIT_S
from memtomem.storage.sqlite_helpers import norm_path
from memtomem.source_provenance import (
    EXCLUDED_TARGET_DETAIL,
    READ_ONLY_TARGET_DETAIL,
    AppendRefusedError,
    UnsupportedSourceError,
)
from memtomem.web.deps import get_config, get_index_engine, get_search_pipeline, get_storage
from memtomem.web.routes._writer_wait import (
    WRITER_BUSY_NOTHING_CHANGED_DETAIL,
    WRITER_BUSY_READ_DETAIL,
    writer_busy_as_503,
    writer_transaction,
)
from memtomem.web.routes._errors import (
    NAMESPACE_LOOKUP_UNAVAILABLE_DETAIL,
    index_blocked_http,
    privacy_index_blocked_http,
)
from memtomem.web.schemas.scratch import (
    ScratchDeleteResponse,
    ScratchEntryOut,
    ScratchListResponse,
    ScratchPromoteRequest,
    ScratchPromoteResponse,
    ScratchSetRequest,
    ScratchSetResponse,
)

router = APIRouter(prefix="/scratch", tags=["scratch"])
logger = logging.getLogger(__name__)

_NOT_MARKED_PROMOTED = (
    "The entry was appended to {file} but could not be marked promoted: another write "
    "held the database longer than this request waits. Promoting it again would append "
    "it a second time; delete it from working memory instead."
)


async def _mark_promoted(storage, key: str, value: str) -> bool:
    """Mark ``key`` promoted once the appended entry is durable.

    The append and the index before it await, so another task can own the
    writer by now; this waits for it (#3181). ``False`` means the wait ran out
    and the entry is in the file but not marked.
    """
    try:
        async with storage.transaction(wait=WRITER_WAIT_S):
            await storage.scratch_promote(key, expected_value=value)
    except TransactionOwnedError:
        return False
    return True


async def _release_claim(storage, key: str, token: str) -> None:
    """Release an in-flight promotion claim when no durable write landed."""
    try:
        async with writer_transaction(storage):
            await storage.scratch_release(key, token=token)
    except Exception:
        logger.warning("Failed to release scratch claim for %r", key, exc_info=True)


@router.get("", response_model=ScratchListResponse)
async def list_scratch(
    storage=Depends(get_storage),
) -> ScratchListResponse:
    """List all working memory entries."""
    with writer_busy_as_503(WRITER_BUSY_READ_DETAIL):
        rows = await storage.scratch_list()
    entries = [ScratchEntryOut(**r) for r in rows]
    return ScratchListResponse(entries=entries, total=len(entries))


@router.post("", response_model=ScratchSetResponse)
async def set_scratch(
    body: ScratchSetRequest,
    storage=Depends(get_storage),
) -> ScratchSetResponse:
    """Set a working memory entry."""
    expires_at = None
    if body.ttl_minutes:
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=body.ttl_minutes)).isoformat(
            timespec="seconds"
        )
    async with writer_transaction(storage):
        await storage.scratch_set(
            body.key, body.value, session_id=body.session_id, expires_at=expires_at
        )
    return ScratchSetResponse(key=body.key)


@router.delete("/{key}", response_model=ScratchDeleteResponse)
async def delete_scratch(
    key: str,
    storage=Depends(get_storage),
) -> ScratchDeleteResponse:
    """Delete a working memory entry."""
    async with writer_transaction(storage):
        deleted = await storage.scratch_delete(key)
    return ScratchDeleteResponse(key=key, deleted=deleted)


@router.post("/{key}/promote", response_model=ScratchPromoteResponse)
async def promote_scratch(
    key: str,
    body: ScratchPromoteRequest,
    storage=Depends(get_storage),
    config=Depends(get_config),
    index_engine=Depends(get_index_engine),
    search_pipeline=Depends(get_search_pipeline),
) -> ScratchPromoteResponse:
    """Promote a working memory entry to long-term memory."""
    import asyncio as _asyncio

    with writer_busy_as_503(WRITER_BUSY_NOTHING_CHANGED_DETAIL):
        entry = await storage.scratch_get(key)
    if not entry:
        raise HTTPException(status_code=404, detail=f"Key '{key}' not found")
    if entry.get("promoted"):
        raise HTTPException(
            status_code=409,
            detail=f"Key '{key}' was already promoted to long-term memory.",
        )
    if entry.get("claimed"):
        raise HTTPException(
            status_code=409,
            detail=f"Promotion of '{key}' is already in progress.",
        )

    from memtomem import privacy
    from memtomem.tools.memory_writer import (
        append_entry,
        entry_guard_text,
        entry_open_fence,
        open_fence_refusal,
    )

    # An entry that leaves a fence open makes every later entry in the file
    # code inside it (#3618).
    fence = entry_open_fence(entry["value"], body.title, body.tags)
    if fence is not None:
        raise HTTPException(
            status_code=422,
            detail={
                "detail": "unclosed_code_fence",
                "fence": fence,
                "surface": "web_api_scratch_promote",
                "message": open_fence_refusal(fence),
            },
        )

    # Promotion is the trust-boundary crossing — scratch is short-term
    # and stays in SQLite, but LTM markdown lands on disk and feeds
    # search. Apply the same guard as ``mem_add``, to the entry as it is
    # written (title and tags go into the file too).
    guard = privacy.enforce_write_guard(
        entry_guard_text(entry["value"], body.title, body.tags),
        surface="web_api_scratch_promote",
        force_unsafe=body.force_unsafe,
        audit_context={"key": key},
    )
    if guard.decision == "blocked":
        raise HTTPException(
            status_code=403,
            detail={
                "detail": "redaction_blocked",
                "hits": len(guard.hits),
                "surface": "web_api_scratch_promote",
            },
        )

    bases = [Path(d).expanduser().resolve() for d in config.indexing.memory_dirs]
    bases_norm = [Path(norm_path(b)) for b in bases]
    if body.file:
        raw_target = Path(body.file).expanduser()
        if raw_target.is_symlink():
            raise HTTPException(status_code=403, detail="Symlinked targets are not allowed")
        target = raw_target.resolve()
        if target.is_symlink():
            raise HTTPException(status_code=403, detail="Symlinked targets are not allowed")
        if target.suffix.lower() not in {".md", ".markdown"}:
            raise HTTPException(
                status_code=400,
                detail="Target file must be a Markdown file (.md or .markdown)",
            )
        target_norm = Path(norm_path(target))
        if not any(target_norm.is_relative_to(b) for b in bases_norm):
            raise HTTPException(
                status_code=403, detail="Path is outside configured memory directories"
            )
        # Promotion writes to the user tier, and the guard above ran for it. A
        # tier registered inside a memory directory is another tier with its
        # own gates (a project_shared file is tracked by git and refuses
        # ``force_unsafe``), so a file there is refused, as on ``/api/add``.
        from memtomem.memory_scope import explicit_target_tier_refusal
        from memtomem.web.routes.system_indexing import _web_scope_hint

        tier_err = explicit_target_tier_refusal(
            target,
            "user",
            memory_dirs=config.indexing.memory_dirs,
            project_memory_dirs=config.indexing.project_memory_dirs,
            scope_hint=lambda tier: f"POST /api/add and {_web_scope_hint(tier)}",
        )
        if tier_err is not None:
            raise HTTPException(status_code=422, detail=tier_err)
    else:
        from memtomem.memory_scope import MemoryScopeError, require_user_base, resolve_scope_target

        # ConfigError → the app-level 409 handler; the "index nothing"
        # state has no default promotion destination (#1768).
        base = require_user_base(config.indexing.memory_dirs, config.indexing.project_memory_dirs)
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Judged where it resolves (#2807), with the same status as the
        # explicit-target refusals above: a link at the day file must not
        # carry the promotion out of the user tier.
        try:
            target = resolve_scope_target(
                base,
                f"{date_str}.md",
                scope="user",
                project_memory_dirs=config.indexing.project_memory_dirs,
            )
        except MemoryScopeError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    # #2488: indexing skips an excluded target, so the promoted entry would never
    # become searchable while the scratch row is marked promoted. Refuse first.
    if index_engine.is_excluded(target):
        raise HTTPException(status_code=409, detail=EXCLUDED_TARGET_DETAIL)
    if index_engine.is_read_only_source(target):
        raise HTTPException(status_code=409, detail=READ_ONLY_TARGET_DETAIL)

    from memtomem.context._atomic import (
        _CRUD_SIDECAR_LOCK_BUDGET_S,
        AppendLockError,
        async_writable_memory_file_lock,
    )

    try:
        async with async_writable_memory_file_lock(
            target, resolved_append=True, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S
        ):
            # Resolve the namespace before appending, as web ``/api/add`` does
            # (#2005 follow-up): a lookup failure inside ``index_file`` would
            # land after the append is durable, and a retry of the 500 would
            # append the entry again (#2731). Passing the answer on keeps the
            # re-index from asking a second time.
            try:
                resolved_ns = await index_engine.effective_namespace_for(target)
            except NamespaceResolutionError as exc:
                raise HTTPException(
                    status_code=503, detail=NAMESPACE_LOOKUP_UNAVAILABLE_DETAIL
                ) from exc
            # ``None`` is the untagged carve-out; passing it back would re-enter
            # rule resolution, so pass the namespace it is stored as.
            write_ns = stored_namespace(resolved_ns)
            # Read again under the lock, right before the append: promoted means
            # the body is already in a memory file (also after an append the
            # indexer refused), and a second promote must not add it again.
            with writer_busy_as_503(WRITER_BUSY_NOTHING_CHANGED_DETAIL):
                current = await storage.scratch_get(key)
            if not current:
                raise HTTPException(status_code=404, detail=f"Key '{key}' not found")
            if current.get("promoted"):
                raise HTTPException(
                    status_code=409,
                    detail=f"Key '{key}' was already promoted to long-term memory.",
                )
            if current.get("claimed"):
                raise HTTPException(
                    status_code=409,
                    detail=f"Promotion of '{key}' is already in progress.",
                )
            if current.get("value") != entry["value"]:
                # Replaced while this request waited for the lock: the value it
                # guarded is no longer the entry's, so promote nothing.
                raise HTTPException(
                    status_code=409,
                    detail=f"Key '{key}' changed while it was being promoted; nothing "
                    "was written. Promote it again.",
                )
            # The re-index after the append judges the whole file; refuse a file
            # whose content may not be indexed before anything is written. The
            # entry stays in scratch, unpromoted.
            from memtomem.indexing.engine import PrivacyRejection
            from memtomem.tools.memory_mutation import (
                append_warning,
                appended_valve_text,
                refuse_changed_append,
                unverified_read_detail,
            )
            from memtomem.tools.memory_writer import (
                SourceChangedError,
                SourcePathChangedError,
                read_for_append,
            )

            needs_valve = guard.decision == "bypassed"
            try:
                judged = await _asyncio.to_thread(read_for_append, target)
            except UnsupportedSourceError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except SourcePathChangedError as exc:
                raise index_blocked_http(unverified_read_detail("promote", target)) from exc
            preflight = await _asyncio.to_thread(
                index_engine.preflight_mutation,
                target,
                judged.data,
                source_path=judged.source_path,
            )
            if preflight.rejection is not None:
                rejection = await index_engine.refuse_mutation(target, preflight)
                search_pipeline.invalidate_cache()
                raise privacy_index_blocked_http(rejection, "promote")
            if preflight.relinked:
                await index_engine.hold_relinked_mutation(target, preflight)
            blocker = preflight.blocker("promote", target.name, needs_valve=needs_valve)
            if blocker is not None:
                raise index_blocked_http(blocker)
            async with writer_transaction(storage):
                claim_token = await storage.scratch_claim(key, expected_value=entry["value"])
            if claim_token is None:
                with writer_busy_as_503(WRITER_BUSY_NOTHING_CHANGED_DETAIL):
                    current = await storage.scratch_get(key)
                if not current:
                    raise HTTPException(status_code=404, detail=f"Key '{key}' not found")
                if current.get("promoted"):
                    raise HTTPException(
                        status_code=409,
                        detail=f"Key '{key}' was already promoted to long-term memory.",
                    )
                if current.get("claimed"):
                    raise HTTPException(
                        status_code=409,
                        detail=f"Promotion of '{key}' is already in progress.",
                    )
                raise HTTPException(
                    status_code=409,
                    detail=f"Key '{key}' changed while it was being promoted; nothing "
                    "was written. Promote it again.",
                )
            appended_landed = False
            try:
                appended, cancelled = await settle_thread_write(
                    "scratch promotion append",
                    append_entry,
                    target,
                    entry["value"],
                    title=body.title,
                    tags=body.tags,
                    judged=judged,
                )
                appended_landed = True
                if cancelled is not None:
                    # The entry already landed on disk; mark it promoted so a
                    # second promote cannot append it again (#4038).
                    search_pipeline.invalidate_cache()
                    with anyio.CancelScope(shield=True):
                        try:
                            await _mark_promoted(storage, key, entry["value"])
                        except Exception:
                            logger.warning(
                                "Failed to mark scratch key %r promoted after cancelled append",
                                key,
                                exc_info=True,
                            )
                    raise cancelled
            except SourceChangedError as exc:
                # Nothing was written; the entry stays in scratch, unpromoted.
                await _release_claim(storage, key, claim_token)
                refusal = await refuse_changed_append(index_engine, target, judged, op="promote")
                search_pipeline.invalidate_cache()
                raise index_blocked_http(refusal) from exc
            except AppendRefusedError as exc:
                # Nothing was written, and the file is the one judged: no hold (#3916, #3985).
                await _release_claim(storage, key, claim_token)
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except BaseException:
                if not appended_landed:
                    with anyio.CancelScope(shield=True):
                        await _release_claim(storage, key, claim_token)
                raise
            try:
                stats = await index_engine.index_file(
                    target,
                    namespace=write_ns,
                    ingress_guarded=True,
                    force_unsafe=needs_valve,
                    valve_text=(
                        appended_valve_text(judged.data, appended.text) if needs_valve else None
                    ),
                    lock_held=True,
                    written_source=appended.source,
                )
            except PrivacyRejection as exc:
                # The entry is now in the file, unindexed. Mark it promoted so a
                # second promote cannot append it again, then refuse with a 409
                # the SPA will not answer by resending with force_unsafe.
                search_pipeline.invalidate_cache()
                exc.mutation_outcome = "appended"
                if not await _mark_promoted(storage, key, entry["value"]):
                    # The privacy diagnosis comes first: it says why the entry
                    # is not searchable, which no retry changes.
                    raise HTTPException(
                        status_code=503,
                        detail=exc.mutation_detail("promote", outcome="appended", surface="web")
                        + " "
                        + _NOT_MARKED_PROMOTED.format(file=target.name),
                    ) from exc
                raise privacy_index_blocked_http(exc, "promote") from exc
            # #2141: a warmed query must not answer as if the entry was never added.
            if stats.mutated:
                search_pipeline.invalidate_cache()
            # Marked under the lock, like the privacy arm above: once it is
            # released, a second promote can read the entry unmarked and append
            # it again while this mark waits for the writer.
            if not await _mark_promoted(storage, key, entry["value"]):
                detail = _NOT_MARKED_PROMOTED.format(file=target.name)
                warning = append_warning(stats, judged, appended)
                if warning is not None:
                    detail = f"{warning} {detail}"
                raise HTTPException(status_code=503, detail=detail)
    except AppendLockError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503, detail="Memory file is locked by another writer; try again."
        ) from exc

    return ScratchPromoteResponse(
        key=key,
        promoted=True,
        file=str(target),
        indexed_chunks=stats.indexed_chunks,
        # Excluded or relinked while the entry was appended, or already open-fenced (#3632).
        warning=append_warning(stats, judged, appended),
    )
