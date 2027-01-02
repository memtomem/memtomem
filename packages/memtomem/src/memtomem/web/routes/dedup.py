"""Deduplication scan, merge and checked removal endpoints."""

from __future__ import annotations

import asyncio
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from memtomem.errors import RetryableError
from memtomem.runtime.components import Components
from memtomem.search.dedup import parse_scan_cursor
from memtomem.server.context import AppContext
from memtomem.server.tools.dedup_decay import remove_duplicate
from memtomem.server.tools.memory_crud import ChunkDeletion
from memtomem.tools.memory_writer import RestoreOutcome
from memtomem.web.deps import (
    get_config,
    get_dedup_scanner,
    get_embedder,
    get_index_engine,
    get_search_pipeline,
    get_storage,
)
from memtomem.web.routes._errors import MEMORY_FILE_LOCKED_DETAIL
from memtomem.web.schemas import (
    DedupCandidateOut,
    DedupRemoveRequest,
    DedupScanResponse,
    MergeRequest,
    MergeResponse,
)
from memtomem.web.schemas.core import DeleteResponse, chunk_to_out

router = APIRouter(prefix="/dedup", tags=["dedup"])

_DEDUP_SCAN_TIMEOUT = 120  # seconds


@router.get("/candidates", response_model=DedupScanResponse)
async def scan_duplicates(
    threshold: float = Query(0.92, ge=0.0, le=1.0),
    # No upper bound, unlike the tool and the scheduled job (500): this is the
    # one surface that can return more than 500 pairs in one call.
    limit: int = Query(100, ge=1),
    max_scan: int = Query(500, ge=1),
    after: str | None = None,
    offset: int = Query(0, ge=0),
    dedup_scanner=Depends(get_dedup_scanner),
) -> DedupScanResponse:
    """Scan for duplicate chunk candidates (dry-run, no mutations).

    ``after`` is a chunk id: the scan takes the chunks after it in chunk-id
    order. A response's ``next_after`` is the value that continues from it.

    ``offset`` skips that many of the pool's pairs, so a pool with more pairs
    than ``limit`` is listed by scanning it again with the same ``after``,
    ``max_scan`` and ``threshold``. Go back to 0 when moving on with
    ``next_after``. Two pages line up only when both scans produce the same
    list: the exact pairs come first and depend on the pool alone, while which
    near pairs the list holds depends on which of several equally distant
    neighbours the vector search keeps at its cut, which it does not promise,
    and a pair that enters or leaves shifts the positions after it.
    ``pairs_found`` counts the pool's pairs.
    """
    try:
        cursor = parse_scan_cursor(after)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        candidates, coverage = await asyncio.wait_for(
            dedup_scanner.scan_with_coverage(
                threshold=threshold, limit=limit, max_scan=max_scan, after=cursor, offset=offset
            ),
            timeout=_DEDUP_SCAN_TIMEOUT,
        )
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=408,
            detail=f"Dedup scan timed out after {_DEDUP_SCAN_TIMEOUT}s. "
            f"Try reducing max_scan (current: {max_scan}).",
        )
    out = [
        DedupCandidateOut(
            chunk_a=chunk_to_out(c.chunk_a),
            chunk_b=chunk_to_out(c.chunk_b),
            score=c.score,
            exact=c.exact,
        )
        for c in candidates
    ]
    return DedupScanResponse(
        candidates=out,
        total=len(out),
        scanned_chunks=coverage.pool,
        eligible_chunks=coverage.eligible,
        near_search_enabled=coverage.near_search_enabled,
        probed_chunks=coverage.probed,
        chunks_without_vector=coverage.without_vector,
        same_source_read_only_pairs=coverage.same_source_read_only,
        pairs_found=coverage.pairs_found,
        offset=offset,
        after=None if coverage.after is None else str(coverage.after),
        remaining_chunks=coverage.remaining,
        next_after=None if coverage.next_after is None else str(coverage.next_after),
    )


@router.post("/merge", response_model=MergeResponse)
async def merge_duplicates(
    body: MergeRequest,
    dedup_scanner=Depends(get_dedup_scanner),
    search_pipeline=Depends(get_search_pipeline),
) -> MergeResponse:
    """Merge duplicates: keep *keep_id* chunk, delete *delete_ids* chunks."""
    try:
        keep_uuid = UUID(body.keep_id)
        delete_uuids = [UUID(d) for d in body.delete_ids]
    except ValueError as exc:
        # Pure rejection: nothing was written, keep the cache (and the LLM
        # query-expansion cache ``invalidate_cache`` would also drop).
        raise HTTPException(status_code=422, detail=f"Invalid UUID: {exc}") from exc

    if not delete_uuids:
        # ``merge`` returns 0 without reading or writing anything.
        return MergeResponse(deleted=0, kept_id=body.keep_id)

    try:
        deleted = await dedup_scanner.merge(keep_uuid, delete_uuids)
    finally:
        # ``merge`` commits the kept chunk's merged tags and the deletes
        # together, so a failed call normally leaves nothing written. The
        # invalidation stays anyway (#2157): it costs a cache rebuild and does
        # not depend on where the failure happened. The MCP twin invalidates
        # on this path too.
        search_pipeline.invalidate_cache()
    return MergeResponse(deleted=deleted, kept_id=body.keep_id)


# Only fixed web details cross this boundary. The MCP explanations can contain
# absolute paths, command names and the exception that triggered a rollback.
_REMOVAL_ERRORS = {
    "not_found": (404, "Chunk not found"),
    "locked": (503, MEMORY_FILE_LOCKED_DETAIL),
    "moving": (503, "The source file is being moved. Refresh and try again."),
    "embedding_mismatch": (
        409,
        "The embedding settings do not match the index. No lines were removed. "
        "Resolve the mismatch before removing duplicates.",
    ),
    "index_unconfirmed": (
        500,
        "The source file was restored, but the index may be out of date. "
        "Reindex the source before retrying.",
    ),
    "stale": (
        409,
        "The index may be out of date. No lines were removed. "
        "Reindex both files and scan for duplicates again.",
    ),
    "refused": (
        409,
        "The safety checks blocked removal. Review both files and scan for duplicates again.",
    ),
    RestoreOutcome.restored: (
        409,
        "Removal failed and was rolled back. Check both files and scan for duplicates again.",
    ),
    RestoreOutcome.failed: (
        500,
        "Removal failed and the rollback failed too. "
        "Lines may be missing from the source file. Check the file and server log before retrying.",
    ),
    RestoreOutcome.source_replaced: (
        409,
        "The source file was replaced during removal. The replacement was left untouched. "
        "Check both files and reindex before retrying.",
    ),
    RestoreOutcome.source_removed: (
        503,
        "The source file was removed or moved during removal. It was not recreated. "
        "Check for a moved copy before retrying.",
    ),
    RestoreOutcome.restored_unverified: (
        503,
        "Removal failed. The original contents were written back, "
        "but the restored file's identity could not be verified. Check both files before retrying.",
    ),
}


@router.post("/remove", response_model=DeleteResponse)
async def remove_duplicate_from_file(
    body: DedupRemoveRequest,
    storage=Depends(get_storage),
    index_engine=Depends(get_index_engine),
    config=Depends(get_config),
    search_pipeline=Depends(get_search_pipeline),
    embedder=Depends(get_embedder),
) -> DeleteResponse:
    """Remove a duplicate from its file, rechecking the keeper before committing."""
    if body.keep_id == body.remove_id:
        raise HTTPException(status_code=422, detail="Choose two different chunks.")

    # Borrow the web server's live dependencies. This context starts no services
    # and does not own the handles. The shared rewrite takes the source sidecar.
    app = AppContext.from_components(
        Components(config, storage, embedder, index_engine, search_pipeline)
    )
    surface = "web_api_dedup_remove"
    try:
        result = await remove_duplicate(
            app,
            str(body.remove_id),
            str(body.keep_id),
            body.confirm_project_shared,
            surface=surface,
            mechanism="request",
        )
    except RetryableError as exc:
        raise HTTPException(
            status_code=503,
            # After a rollback the restored section can have a new ID.
            detail="Removal is temporarily unavailable. Please try again. "
            "If the chunk is no longer found, scan for duplicates again.",
        ) from exc
    if isinstance(result, ChunkDeletion):
        return DeleteResponse(deleted=1, warning="\n".join(result.notices) or None)
    if result.kind == "confirmation":
        raise HTTPException(
            status_code=403,
            detail={
                "detail": "blocked_project_shared",
                "surface": surface,
                "message": "Confirm deletion of this shared project memory to proceed.",
            },
        )
    status, detail = _REMOVAL_ERRORS[result.kind]
    raise HTTPException(status_code=status, detail=detail)
