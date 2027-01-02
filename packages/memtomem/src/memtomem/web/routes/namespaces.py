"""Namespace management endpoints.

Tier split (after ADR-0007):

* ``list_namespaces`` and ``update_metadata`` are tier-mounted in
  ``namespaces_read`` (prod). They read or cosmetically edit per-namespace
  metadata (color, description) — both are safe to expose without
  chunk-migration policy.
* ``get_namespace``, ``rename_namespace``, and ``delete_namespace`` stay on
  ``admin_router`` (dev-only). Rename and delete need chunk-id stability
  design (ADR-0005) before promotion; the per-namespace info GET is
  redundant with the list endpoint and stays admin-side.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException

from memtomem.constants import InvalidNameError, validate_namespace
from memtomem.errors import (
    NamespaceConflictError,
    NamespaceMutationBusyError,
    NamespaceMutationLockError,
)
from memtomem.services import namespace_management
from memtomem.web.deps import get_index_engine, get_search_pipeline, get_storage
from memtomem.web.routes._writer_wait import (
    WRITER_BUSY_READ_DETAIL,
    writer_busy_as_503,
    writer_transaction,
)
from memtomem.web.schemas import (
    DeleteResponse,
    NamespaceInfoResponse,
    NamespaceMetaRequest,
    NamespaceOut,
    NamespaceRenameResponse,
    NamespacesListResponse,
    RenameRequest,
)

logger = logging.getLogger(__name__)

admin_router = APIRouter(prefix="/namespaces", tags=["namespaces"])

# Per-``reason_code`` 409 wording for the rename route. The UI offers no merge
# affordance (``renameNamespace()`` posts ``{new_name}`` only), so the only
# remedy that exists on this surface is "choose a different name" — telling a
# UI user to pass ``merge=True`` or call ``ns_assign`` would be advice they
# cannot follow.
_RENAME_CONFLICT_DETAIL = {
    "target_exists": "A namespace named '{new}' already exists. Choose a different name.",
    "same_name": "'{new}' is the current name — pick a different one.",
}


# Registered on the read router in namespaces_read.py; not on admin_router
# (read-side surface lives in the prod tier — see web/app.py _PROD_ROUTERS).
async def list_namespaces(storage=Depends(get_storage)) -> NamespacesListResponse:
    """List every namespace with metadata and its chunks listed under the Sources visibility rule."""
    with writer_busy_as_503(WRITER_BUSY_READ_DETAIL):
        # Every stored namespace stays, so the Settings cards can still rename
        # or delete one whose chunks are all held; the count is the listed one.
        meta_list = await storage.list_namespace_meta(listed=True)
    out = [
        NamespaceOut(
            namespace=m["namespace"],
            chunk_count=m["chunk_count"],
            description=m.get("description", ""),
            color=m.get("color", ""),
        )
        for m in meta_list
    ]
    return NamespacesListResponse(namespaces=out, total=len(out))


@admin_router.get("/{namespace}", response_model=NamespaceInfoResponse)
async def get_namespace(namespace: str, storage=Depends(get_storage)) -> NamespaceInfoResponse:
    """Get info for a specific namespace."""
    # Whether it exists is the stored count's answer; the count shown is listed.
    # One statement, so a rename cannot land between the two.
    stored, count = await storage.count_namespace_stored_and_listed(namespace)
    if stored == 0:
        raise HTTPException(status_code=404, detail=f"Namespace '{namespace}' not found")

    with writer_busy_as_503(WRITER_BUSY_READ_DETAIL):
        meta = await storage.get_namespace_meta(namespace)
    return NamespaceInfoResponse(
        namespace=namespace,
        chunk_count=count,
        description=meta.get("description", "") if meta else "",
        color=meta.get("color", "") if meta else "",
    )


# Registered on the read router in namespaces_read.py (prod tier — cosmetic
# edit doesn't migrate chunks). Rename and delete stay on admin_router below.
async def update_metadata(
    namespace: str,
    body: NamespaceMetaRequest,
    storage=Depends(get_storage),
) -> NamespaceInfoResponse:
    """Update namespace description and/or color.

    The write and the receipt reads share one transaction that waits for
    another task's (#3182), so the receipt reads this write on the writer.
    """
    async with writer_transaction(storage):
        await storage.set_namespace_meta(
            namespace,
            description=body.description,
            color=body.color,
            surface="web_api_namespace_update",
        )
        meta = await storage.get_namespace_meta(namespace)
        _stored, count = await storage.count_namespace_stored_and_listed(namespace)
    return NamespaceInfoResponse(
        namespace=namespace,
        chunk_count=count,
        description=meta.get("description", "") if meta else "",
        color=meta.get("color", "") if meta else "",
    )


@admin_router.post("/{namespace}/rename", response_model=NamespaceRenameResponse)
async def rename_namespace(
    namespace: str,
    body: RenameRequest,
    storage=Depends(get_storage),
    index_engine=Depends(get_index_engine),
    search_pipeline=Depends(get_search_pipeline),
) -> NamespaceRenameResponse:
    """Rename a namespace.

    Refuses with 409 when the target namespace already exists (or equals the
    source). To consolidate into an existing namespace instead, repeat the
    request with ``"merge": true`` — a literal JSON boolean: the chunks move,
    the *target's* description and color are kept, and chunks it already holds
    are dropped rather than duplicated (`duplicates_dropped` in the response
    says how many). 404 when the source namespace holds nothing.

    The 409 ``detail`` is written for the settings UI, which posts renames
    without a merge affordance; API clients get the merge option from this
    description. See ``NamespaceOps.rename_namespace``.

    ``new_name`` goes through :func:`validate_namespace`, as ``new`` does on
    the MCP ``mem_ns_rename``; a name it refuses answers 400 with the same
    message. The request schema runs first, so an empty name or one over 200
    characters still answers 422.

    The source name in the path is not validated: storage matches it exactly,
    so a stored name that fails validation (a literal ``!system``, say) can
    still be renamed out, and a name that is not stored moves nothing and
    answers 404. That is the outcome the MCP tool reaches with its
    stored-name exception, though the MCP tool refuses an invalid name that is
    not stored instead of answering "not found".
    """
    try:
        validate_namespace(body.new_name)
    except InvalidNameError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        result = await namespace_management.rename_namespace(
            storage,
            namespace,
            body.new_name,
            is_managed_source=index_engine.can_create_source_sidecar,
            merge=body.merge,
        )
    except NamespaceMutationBusyError as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "Namespace sources changed or remained locked; nothing was changed. "
                "Retry the rename."
            ),
        ) from exc
    except NamespaceMutationLockError as exc:
        logger.warning(
            "Namespace rename %s -> %s lock failed: %s",
            namespace,
            body.new_name,
            exc,
        )
        raise HTTPException(
            status_code=409,
            detail=(
                "A source lock or path could not be established; nothing was changed. "
                "Check the server log for the affected path and permissions."
            ),
        ) from exc
    except NamespaceConflictError as exc:
        # Caller-resolvable collision (existing target, or old == new), not an
        # internal fault — without this it would land on the generic 500
        # handler in web/app.py. The detail is phrased for *this* surface:
        # forwarding storage's message would tell a UI user to "pass
        # merge=True" or call a tool the UI has no affordance for (#1870).
        template = _RENAME_CONFLICT_DETAIL.get(exc.reason_code, "Cannot rename '{old}' to '{new}'.")
        detail = template.format(old=namespace, new=body.new_name)
        raise HTTPException(status_code=409, detail=detail) from exc
    if not (result.chunks_moved or result.metadata_renamed or result.merged):
        # Nothing moved because the source held nothing. Falling through would
        # answer 200 with the *target's* count and metadata — a rename that
        # never happened, presented as one that did. 404 matches the info GET.
        raise HTTPException(status_code=404, detail=f"Namespace '{namespace}' not found")
    if result.chunks_moved or result.duplicates_dropped:
        search_pipeline.invalidate_cache()
    # Report the target's resulting total, not the moved-row count: on a merge
    # the two differ, and the list / info endpoints would immediately
    # contradict a moved count. Listed, as those endpoints count (#3718), and
    # read for that one namespace on the writer that just committed the rename.
    _stored, count = await storage.count_namespace_stored_and_listed(body.new_name, writer=True)
    meta = await storage.get_namespace_meta(body.new_name)
    return NamespaceRenameResponse(
        namespace=body.new_name,
        chunk_count=count,
        description=meta.get("description", "") if meta else "",
        color=meta.get("color", "") if meta else "",
        chunks_moved=result.chunks_moved,
        # A merge deletes the source's copy of chunks the target already had;
        # the receipt says how many so the deletion is never silent.
        duplicates_dropped=result.duplicates_dropped,
        merged=result.merged,
    )


@admin_router.delete("/{namespace}", response_model=DeleteResponse)
async def delete_namespace(
    namespace: str,
    storage=Depends(get_storage),
    search_pipeline=Depends(get_search_pipeline),
) -> DeleteResponse:
    """Delete all chunks in a namespace."""
    async with writer_transaction(storage):
        deleted = await storage.delete_by_namespace(namespace)
    if deleted:
        search_pipeline.invalidate_cache()
    return DeleteResponse(deleted=deleted)


# Module-attribute alias keeping web/app.py's include loop (`module.router`)
# wired to the dev-only admin surface. The read-side endpoint is mounted via
# the sibling ``namespaces_read`` module in _PROD_ROUTERS.
router = admin_router
