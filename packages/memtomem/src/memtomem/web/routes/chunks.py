"""Chunk CRUD endpoints."""

from __future__ import annotations

import asyncio
import logging
import stat
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from memtomem._settlement import drain_thread_write, settle_thread_write

from memtomem.embedding.identity import embedder_identity, embedding_mismatch_config_fix
from memtomem.embedding.probe import embed_document_probe
from memtomem.errors import NamespaceResolutionError, StaleQueryEmbeddingError, StorageError
from memtomem.indexing.scope_guard import path_changed_detail, scope_held_notice
from memtomem.memory_scope import MemoryScopeError
from memtomem.models import InvalidFilterSyntaxError, NamespaceFilter
from memtomem.search.visibility import resolve_visible_chunk
from memtomem.storage.base import WRITER_WAIT_S
from memtomem.storage.sqlite_errors import is_writer_busy
from memtomem.storage.sqlite_visibility import source_hidden
from memtomem.server.tools.search import _resolve_project_context_from_dirs
from memtomem.services import tag_management as tag_svc
from memtomem.source_provenance import (
    EXCLUDED_SOURCE_DETAIL,
    SOURCE_MISSING_DETAIL,
    SOURCE_READ_ONLY_DETAIL,
    STALE_SOURCE_PROVENANCE_DETAIL,
    ExcludedSourceError,
    SourceMissingError,
    ReadOnlySourceError,
    UNMANAGED_SOURCE_DETAIL,
    UnmanagedSourceError,
    RewriteRefusedError,
    StaleSourceProvenanceError,
    UnsupportedSourceError,
    excluded_after_write_notice,
    relinked_after_write_notice,
)
from memtomem.tools.entry_replacement import (
    EntryReplacementIncompleteError,
    entry_replacement,
)
from memtomem.tools.memory_writer import (
    EditBaseMismatchError,
    IndexedBase,
    NonLfLineBreakError,
    OpenFenceEditError,
    RestoreOutcome,
    SourceBase,
    SourceChangedError,
    SourcePathChangedError,
    SourceRemovedError,
    SourceReplacedError,
    StoredReadOnlyError,
    WrittenSource,
    chunk_body_edit,
    explain_read_only_span,
    line_removal_edit,
    non_lf_line_break_refusal,
    open_fence_delete_refusal,
    open_fence_edit_refusal,
    read_bound_pre_image,
    remove_lines,
    replace_chunk_body,
    restore_pre_image_quietly,
)
from memtomem.web.deps import (
    get_config,
    get_embedder,
    get_index_engine,
    get_search_pipeline,
    get_storage,
)
from memtomem.web.frontmatter import chunk_opens_with_frontmatter, leading_frontmatter_flags
from memtomem.web.namespace_param import NAMESPACE_EXACT_DESCRIPTION, namespace_argument
from memtomem.web.routes._confirm import needs_confirmation_envelope
from memtomem.web.routes._writer_wait import (
    WRITER_BUSY_NOTHING_CHANGED_DETAIL,
    WRITER_BUSY_REFUSED_NOTHING_CHANGED_DETAIL,
    writer_busy_as_503,
)
from memtomem.web.routes._errors import (
    DEGRADED_SOURCE_EDIT_DETAIL,
    EDIT_INDEX_UNCONFIRMED_DETAIL,
    EDIT_ROLLBACK_FAILED_DETAIL,
    EDIT_ROLLBACK_UNVERIFIED_DETAIL,
    EDIT_SOURCE_REMOVED_AFTER_WRITE_DETAIL,
    EDIT_SOURCE_REPLACED_AFTER_WRITE_DETAIL,
    EDIT_WRITER_BUSY_ROLLED_BACK_DETAIL,
    MEMORY_FILE_LOCKED_DETAIL,
    NAMESPACE_LOOKUP_UNAVAILABLE_DETAIL,
    SOURCE_REMOVED_DURING_WRITE_DETAIL,
    SOURCE_REPLACED_DURING_WRITE_DETAIL,
    index_blocked_http,
    privacy_index_blocked_http,
)
from memtomem.web.schemas.core import (
    ChunkOut,
    DeleteResponse,
    SearchResultOut,
    chunk_to_out,
)
from memtomem.web.schemas.search import SimilarChunksResponse
from memtomem.web.schemas.sources import (
    ChunkEditNeedsConfirmation,
    ChunkFrontmatterOut,
    ChunkSourceOut,
    ChunksListResponse,
    EditRequest,
)
from memtomem.web.schemas.tags import TagsUpdateRequest, TagsUpdateResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/chunks", tags=["chunks"])


def _similar_mismatch_detail(mismatch: dict) -> str:
    if mismatch.get("changed_while_open"):
        # The text a stale probe gets: a refused write has recorded the same
        # condition before this request reached the store (#4444).
        return _SIMILAR_STALE_DETAIL
    config_fix = embedding_mismatch_config_fix(mismatch)
    if config_fix:
        fix = f"To fix it, {config_fix}."
    else:
        fix = (
            "Run 'mm embedding-reset' to compare them, then either return to the stored "
            "model or run 'mm embedding-reset --mode apply-current' followed by "
            "'mm index --force <path>'."
        )
    return (
        "This chunk has no stored vector, and the configured embedding model does not "
        f"match the stored index, so similar chunks cannot be computed. {fix}"
    )


_DELETE_NAMESPACE_UNAVAILABLE_DETAIL = (
    "Could not determine the source file's namespace; nothing was deleted. "
    "Retry once the chunk store is reachable."
)

_SIMILAR_STALE_DETAIL = (
    "This chunk has no stored vector, and another process changed the index's embedding "
    "settings while this server was running, so similar chunks cannot be computed. "
    "Check that the configuration names the stored model, then restart this server."
)


def _boundary(config) -> Path | None:
    """The caller's ADR-0011 project context root."""
    return _resolve_project_context_from_dirs(config.indexing.project_memory_dirs)


async def _screened_chunk(storage, chunk_id: UUID, config):
    """Fetch a chunk by id, or raise the 404 an unknown id would raise.

    ADR-0036: the id-addressed routes answer "no such chunk" and "not in your
    project" identically. Every fetch on these routes that can influence a
    response goes through here — a raw ``get_chunk`` used only as a preflight
    still leaks, because reaching a *later* check (a 403 on a symlinked
    source, say) tells the caller the row exists.
    """
    chunk = await resolve_visible_chunk(storage, chunk_id, project_context_root=_boundary(config))
    if chunk is None:
        raise HTTPException(status_code=404, detail="Chunk not found")
    return chunk


@router.get("", response_model=ChunksListResponse)
async def list_chunks(
    source: str = Query(..., description="Absolute path of the source file"),
    limit: int = Query(50, ge=1, le=500),
    storage=Depends(get_storage),
) -> ChunksListResponse:
    # The stored key the request names, matched as a string and read as stored,
    # as the source delete does. Resolving the request would follow a source
    # that has become a symlink and list another source's rows (#2896).
    request_path = await storage.find_source_key(source)
    if request_path is None:
        raise HTTPException(status_code=403, detail="Path is not an indexed source file.")
    if await source_hidden(storage, request_path):
        raise HTTPException(status_code=404, detail="Source not found")
    # The checks around the reads answer 404; the reads judge the hold
    # themselves, so rows read while the source was hidden never get here.
    chunks = await storage.list_chunks_by_source(
        request_path, limit=limit, exclude_hidden=True, as_stored=True
    )
    out = [chunk_to_out(c) for c in chunks]
    total = await storage.count_chunks_by_source(request_path, exclude_hidden=True, as_stored=True)
    if await source_hidden(storage, request_path):
        raise HTTPException(status_code=404, detail="Source not found")
    return ChunksListResponse(chunks=out, total=total)


@router.get("/{chunk_id}", response_model=ChunkOut)
async def get_chunk(
    chunk_id: UUID,
    storage=Depends(get_storage),
    config=Depends(get_config),
) -> ChunkOut:
    # Knowing an id is not authorization. Hydrate through the same always-on
    # ADR-0011 scope fragment as search/recall: outside a project only user
    # rows are visible; inside one, user + that project's rows are visible.
    # ADR-0036 generalised this route's rule to every id-addressed surface.
    chunks = await storage.recall_chunks(
        chunk_ids=(chunk_id,),
        limit=1,
        project_context_root=_boundary(config),
    )
    if not chunks:
        raise HTTPException(status_code=404, detail="Chunk not found")
    return chunk_to_out(chunks[0])


@router.get("/{chunk_id}/source", response_model=ChunkSourceOut)
async def get_chunk_source(
    chunk_id: UUID,
    storage=Depends(get_storage),
    index_engine=Depends(get_index_engine),
    config=Depends(get_config),
) -> ChunkSourceOut:
    """The span's source text an edit replaces, with the hash the edit must carry.

    The text the editor shows is the file's, not the indexed content: indexed
    content is a projection of the span (#3071), and saving an edit of it
    rewrote the span from text that did not hold all of its lines.
    """
    import asyncio

    from memtomem.source_provenance import source_span_hash
    from memtomem.tools.memory_writer import (
        chunk_source_text,
        require_lf_line_breaks,
        source_text_hash,
        stored_read_only_source_refusal,
    )
    from memtomem.indexing.redaction_exemption import indexer_text
    from memtomem.web.routes.sources import (
        read_resolved_source,
        refuse_retired_entry,
        resolve_readable_source,
    )

    # Screened like ``GET /{id}`` (ADR-0036) before anything about the source
    # is answered.
    chunks = await storage.recall_chunks(
        chunk_ids=(chunk_id,),
        limit=1,
        project_context_root=_boundary(config),
    )
    if not chunks:
        raise HTTPException(status_code=404, detail="Chunk not found")
    meta = chunks[0].metadata
    if meta.redaction_count:
        raise HTTPException(status_code=409, detail="masked_projection_read_only")
    if index_engine.is_read_only_source(meta.source_file):
        raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL)
    # Answered without reading the file: the repair is named as a condition
    # (#3807). A ``PATCH`` or ``DELETE`` that reaches the diagnosis reads the
    # file and names the separator found.
    if meta.source_read_only:
        raise HTTPException(status_code=409, detail=stored_read_only_source_refusal())
    # This route serves the editor, and the edit of such a source is refused.
    if not index_engine.is_managed_source(meta.source_file, meta):
        raise HTTPException(status_code=409, detail=UNMANAGED_SOURCE_DETAIL)
    if index_engine.is_excluded(meta.source_file):
        raise HTTPException(status_code=409, detail=EXCLUDED_SOURCE_DETAIL)
    # The raw-text gates ``GET /api/sources/content`` applies, on the stored
    # spelling: this serves a slice of the same text that route serves whole.
    path = await resolve_readable_source(storage, str(meta.source_file))
    data = await asyncio.to_thread(read_resolved_source, path)
    await refuse_retired_entry(storage, path, data)
    try:
        text = indexer_text(data)
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=409, detail=STALE_SOURCE_PROVENANCE_DETAIL) from exc
    # Ahead of the span check, as the rewriters ask it: a separator before the
    # span shifts the rows, and the stale advice it would get is a dead end (#3713).
    try:
        require_lf_line_breaks(text)
    except NonLfLineBreakError as exc:
        raise HTTPException(
            status_code=409, detail=non_lf_line_break_refusal(exc.separators, exc.line)
        ) from exc
    lines = text.splitlines()
    # The span must still be the one indexed; the edit re-checks this under the
    # source lock, so this only keeps a stale span's lines from being offered.
    if meta.source_span_hash is None or (
        source_span_hash(lines, meta.start_line, meta.end_line) != meta.source_span_hash
    ):
        raise HTTPException(status_code=409, detail=STALE_SOURCE_PROVENANCE_DETAIL)
    source = chunk_source_text(lines, meta.start_line, meta.end_line)
    return ChunkSourceOut(
        text=source,
        base_hash=source_text_hash(source),
        start_line=meta.start_line,
        end_line=meta.end_line,
    )


@router.get("/{chunk_id}/frontmatter", response_model=ChunkFrontmatterOut)
async def get_chunk_frontmatter(
    chunk_id: UUID,
    storage=Depends(get_storage),
    config=Depends(get_config),
) -> ChunkFrontmatterOut:
    """Whether the chunk's content opens with its file's YAML frontmatter.

    The detail view shows that block as metadata instead of handing it to the
    Markdown renderer, which reads ``---`` as a rule and ``key: value`` above
    the closing ``---`` as a heading (#3030). The answer is
    ``memtomem.web.frontmatter``'s, which search results carry too (#3092).
    """
    chunk = await _screened_chunk(storage, chunk_id, config)
    return ChunkFrontmatterOut(leading=await chunk_opens_with_frontmatter(storage, chunk))


@router.patch("/{chunk_id}", response_model=ChunkOut | ChunkEditNeedsConfirmation)
async def edit_chunk(
    chunk_id: UUID,
    body: EditRequest,
    storage=Depends(get_storage),
    index_engine=Depends(get_index_engine),
    search_pipeline=Depends(get_search_pipeline),
    config=Depends(get_config),
) -> ChunkOut | dict:
    chunk = await _screened_chunk(storage, chunk_id, config)
    if chunk.metadata.source_file.is_symlink():
        raise HTTPException(status_code=403, detail="Cannot edit chunks from symlinked files.")

    # Before ``locked_source_chunk`` below: taking the L2 sidecar creates
    # ``.<name>.lock`` next to the source with ``O_RDWR | O_CREAT``, which for a
    # protected source is a write into the directory this root exists to keep
    # memtomem out of — for a request that is refused a moment later. Decided on
    # the preflight chunk; the gate further down still decides on the fresh
    # chunk, which is what covers a concurrent migrate re-scoping it.
    if index_engine.is_read_only_source(chunk.metadata.source_file):
        raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL)
    # Before the lock for the same reason: no sidecar beside a file memtomem
    # was only asked to read.
    if not index_engine.is_managed_source(chunk.metadata.source_file, chunk.metadata):
        raise HTTPException(status_code=409, detail=UNMANAGED_SOURCE_DETAIL)

    from memtomem import privacy
    from memtomem.tools.memory_mutation import (
        MutationWriterBusyError,
        locked_source_chunk,
        mutate_source_and_reindex,
    )

    # #1587: hold the source file's cross-process sidecar (L2) across the whole
    # read → rewrite → reindex → rollback span and re-fetch the chunk fresh under
    # it, so a concurrent MCP CRUD / CLI write / memory-migrate cannot splice us
    # with a stale line range or lose this edit. ``mm web`` has no AppContext L1
    # lock; L2's in-process guard serializes concurrent web handlers too.
    async with locked_source_chunk(
        storage, chunk_id, project_context_root=_boundary(config), index_guard=index_engine
    ) as (
        fresh,
        reason,
        cross_process_held,
    ):
        if reason == "not_found":
            raise HTTPException(status_code=404, detail="Chunk not found")
        if reason == "moved":
            raise HTTPException(
                status_code=409, detail="Chunk moved by a concurrent migration; retry."
            )
        if reason == "read_only":
            # The helper refused before acquiring, so nothing was created beside
            # the source. Same 409 and same vocabulary as this route's own gates.
            raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL)
        if reason == "unmanaged":
            # Refused before acquiring as well.
            raise HTTPException(status_code=409, detail=UNMANAGED_SOURCE_DETAIL)
        if reason == "locked":
            raise HTTPException(status_code=503, detail=MEMORY_FILE_LOCKED_DETAIL)
        if reason == "writer_busy":
            # Refused before the route judged or changed anything; the sidecar
            # lock file the helper took is lock infrastructure, not memory data.
            raise HTTPException(status_code=503, detail=WRITER_BUSY_NOTHING_CHANGED_DETAIL)
        if not cross_process_held:
            # #2346: the source's directory was gone when the lock was taken,
            # so this span holds no cross-process exclusion. An edit rewrites
            # the file, and a directory recreated in the meantime can already
            # hold another writer — so refuse rather than splice a file nobody
            # locked. Decided on the lock we hold, not on whether the file is
            # back: that second question is stale the instant it is answered.
            raise HTTPException(status_code=409, detail=DEGRADED_SOURCE_EDIT_DETAIL)
        if fresh is None:
            raise HTTPException(status_code=409, detail="Chunk state changed; retry.")
        meta = fresh.metadata

        # Re-check the symlink refusal on the FRESH source under the lock: a
        # concurrent reindex/migration could have re-pointed the row at a
        # symlink resolving to the same target (so ``locked_source_chunk`` does
        # not flag it as "moved"), and we must not edit through it.
        if meta.source_file.is_symlink():
            raise HTTPException(status_code=403, detail="Cannot edit chunks from symlinked files.")

        # ADR-0011 PR-D review round 7: infer scope from the loaded chunk's
        # persisted metadata so both gates below fire on the web edit path
        # too. Evaluated on the fresh chunk (re-fetched under the lock) so a
        # concurrent migrate cannot leave us validating a stale scope.
        # Mirrors MCP ``mem_edit``.
        if chunk.metadata.redaction_count:
            raise HTTPException(status_code=409, detail="masked_projection_read_only")
        # On the fresh chunk as well. Every masked chunk is also stored read-only,
        # and that flag no longer refuses here: a chunk stored read-only takes the
        # write's gates to the pre-image, where a line break other than LF is
        # named with its repair (#3793).
        if meta.redaction_count:
            raise HTTPException(status_code=409, detail="masked_projection_read_only")
        # Config, not the stored flag: a source indexed before its root was
        # declared read-only still carries ``source_read_only=0``, and waiting
        # for a re-index to stamp it would leave exactly the files the user just
        # asked us to stop writing editable in the meantime.
        if index_engine.is_read_only_source(meta.source_file):
            raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL)
        # Asked again on the fresh chunk, as the read-only question is: the
        # roots can be reloaded while the lock was awaited.
        if not index_engine.is_managed_source(meta.source_file, meta):
            raise HTTPException(status_code=409, detail=UNMANAGED_SOURCE_DETAIL)

        inferred_scope = meta.scope or "user"

        # ADR-0011 §5 Gate B (#2317), the web twin of the ``mem_edit`` gate
        # and the sibling of the DELETE route's below. An edit does not move
        # the chunk between tiers, so the consent is about the write rather
        # than the destination: it rewrites a file the project commits and
        # shares. Ordered ahead of Gate A to match ``_mem_add_core`` and MCP
        # ``mem_edit``.
        #
        # Answered with the disclose-then-confirm envelope at HTTP 200, not
        # the 403 ``blocked_project_shared`` the DELETE route below uses.
        # That route has no Gate A, so there the discriminant is unambiguous;
        # here it is already spoken for by Gate A's ``force_unsafe`` refusal
        # a few lines down, which no re-request can ever satisfy. Reusing it
        # would leave a client unable to tell "ask the user and retry" from
        # "stop" — which is exactly what the SPA has to decide.
        if inferred_scope == "project_shared" and not body.confirm_project_shared:
            logger.info(
                "web edit_chunk rejected project_shared chunk without confirmation",
                extra={"chunk_id": str(chunk_id), "scope": inferred_scope},
            )
            return needs_confirmation_envelope(
                (
                    "This chunk lives in the project_shared tier, on a path the "
                    "repository tracks. Saving replaces its body for everyone who "
                    "pulls the project."
                ),
                confirm="confirm_project_shared",
            )

        # ADR-0011 §5 Gate B consent (#2306/#2317). Gate A below and the
        # mutation can still refuse: this records the consent, not the edit.
        if inferred_scope == "project_shared":
            privacy.emit_project_shared_confirmation(
                surface="web_api_chunk_edit",
                mechanism="request",
                action="edit",
                audit_context={"chunk_id": str(chunk_id)},
            )

        from memtomem.indexing.engine import MutationBlockedError, PrivacyRejection

        guard = privacy.enforce_write_guard(
            body.new_content,
            surface="web_api_chunk_edit",
            force_unsafe=body.force_unsafe,
            scope=inferred_scope,
            audit_context={"chunk_id": str(chunk_id), "scope": inferred_scope},
        )
        if guard.decision == "blocked":
            raise HTTPException(
                status_code=403,
                detail={
                    "detail": "redaction_blocked",
                    "hits": len(guard.hits),
                    "surface": "web_api_chunk_edit",
                    # The tier this refusal was decided under, read from the
                    # chunk re-fetched inside the lock — authoritative for
                    # this request and no other. A client that has to choose
                    # between "offer the bypass" and "say it cannot be
                    # bypassed here" must branch on what the server just
                    # saw, not on what an earlier response implied: a
                    # re-index can re-scope the chunk between two requests,
                    # and the SPA's confirm dialog holds that window open
                    # for as long as the user takes to answer (#2317).
                    "scope": inferred_scope,
                },
            )
        if guard.decision == "blocked_project_shared":
            raise HTTPException(
                status_code=403,
                detail={
                    "detail": "blocked_project_shared",
                    "hits": len(guard.hits),
                    "surface": "web_api_chunk_edit",
                    "message": (
                        "force_unsafe is not permitted on scope='project_shared' "
                        "chunks (git history is forever). Move the chunk to a "
                        "different scope first, or hand-edit the canonical file."
                    ),
                },
            )

        # The SPA edits the span's source text (``GET /{id}/source``) and
        # sends its hash, so the edit replaces exactly the text it showed.
        # Without a hash the request edits the indexed content, which
        # ``replace_chunk_body`` accepts only where that content is the
        # span's body (heading + blockquote header kept, ``## `` overrides
        # them); a projection of the span is refused with its source text.
        # The helper asks the engine about the file before writing and
        # rolls it back on a reindex failure.
        edit_base = (
            SourceBase(body.base_hash) if body.base_hash is not None else IndexedBase(fresh.content)
        )
        # An entry file in a repository that opted in is replaced, not
        # rewritten (ADR-0051), as in MCP ``mem_edit``.
        try:
            replacement = await asyncio.to_thread(
                entry_replacement,
                index_engine,
                fresh,
                chunk_body_edit(
                    meta.source_file,
                    meta.start_line,
                    meta.end_line,
                    body.new_content,
                    base=edit_base,
                    expected_source_span_hash=meta.source_span_hash,
                ),
                storage=storage,
                project_memory_dirs=config.indexing.project_memory_dirs,
            )
        except MemoryScopeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        try:
            stats = await mutate_source_and_reindex(
                index_engine,
                meta.source_file,
                # ``expected_identity`` is the pre-image's: the rewrite refuses
                # rather than recreating a source removed since it was read, or
                # splicing a replacement at the old file's line numbers (#2367).
                # A chunk stored read-only is checked for a line break other than
                # LF instead, and written nothing (#3793).
                None
                if meta.source_read_only
                else lambda pre: replace_chunk_body(
                    meta.source_file,
                    meta.start_line,
                    meta.end_line,
                    body.new_content,
                    base=edit_base,
                    expected_source_span_hash=meta.source_span_hash,
                    expected_identity=pre.identity,
                ),
                force_unsafe=guard.decision == "bypassed",
                stored=meta,
                replacement=replacement,
            )
            # #2141, the web twin of ``memory_crud._mutate_file_and_reindex``:
            # the edit rewrote chunk text (or only its tags / line ranges,
            # which the counters report as ``skipped``), so a query warmed
            # before it must not keep serving the pre-edit body.
            if stats.mutated:
                search_pipeline.invalidate_cache()
        except ExcludedSourceError as exc:
            # Raised before the helper reads or writes anything (#2488), so
            # there is nothing to invalidate.
            raise HTTPException(status_code=409, detail=EXCLUDED_SOURCE_DETAIL) from exc
        except SourceMissingError as exc:
            # A missing source stays visible under ``retain_missing_dirs``
            # (#2833). Raised at the pre-image read, before anything is written.
            raise HTTPException(status_code=409, detail=SOURCE_MISSING_DETAIL) from exc
        except EntryReplacementIncompleteError as exc:
            # Ahead of its base class: the edited text is in a new file and
            # indexed or not, and the old one may be as it was. A 500 with
            # what to do, not a 409: sending the edit again would save it twice.
            search_pipeline.invalidate_cache()
            logger.error("Chunk edit %s did not finish", chunk_id, exc_info=True)
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except UnsupportedSourceError as exc:
            # Raised at the pre-image read too: not a regular file, or past the
            # index size limit (#3805). Also by the rewrite itself, when the file
            # grew past that limit since, or the edit would take it past it
            # (#3843). Nothing was written in either case.
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ReadOnlySourceError as exc:
            # The gate above this ``try`` normally refuses first; this covers the
            # narrow window where the config was reloaded between the two (the
            # web runtime hot-reloads it, ``web/hot_reload.py``). Also a pure
            # refusal — nothing read, nothing written, nothing to invalidate.
            raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL) from exc
        except UnmanagedSourceError as exc:
            # The same window, and likewise nothing read or written.
            raise HTTPException(status_code=409, detail=UNMANAGED_SOURCE_DETAIL) from exc
        except EditBaseMismatchError as exc:
            # Raised inside the rewrite before a byte was written, after every
            # gate above passed: the edit was based on text the span no longer
            # (or never) held. Return what it holds so the editor can rebase.
            raise HTTPException(
                status_code=409,
                detail={
                    "detail": "edit_base_mismatch",
                    "text": exc.text,
                    "base_hash": exc.body_hash,
                },
            ) from exc
        except OpenFenceEditError as exc:
            # Raised inside the rewrite before a byte was written (#3633): the
            # edit would open a code fence over the entries after it.
            raise HTTPException(status_code=409, detail=open_fence_edit_refusal(exc.run)) from exc
        except StoredReadOnlyError as exc:
            # Ahead of its base class: a chunk stored read-only whose source
            # holds no other line break (#3793). Nothing was read past the
            # pre-image or written.
            raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL) from exc
        except NonLfLineBreakError as exc:
            # Ahead of its base class: raised before a byte was written, by the
            # rewrite or, for a chunk stored read-only, by the stand-in that
            # replaces it (#3793), and a reindex alone cannot clear it (#3713).
            raise HTTPException(
                status_code=409, detail=non_lf_line_break_refusal(exc.separators, exc.line)
            ) from exc
        except StaleSourceProvenanceError as exc:
            # Normally a pure refusal. Invalidate conservatively: if this type
            # came from a later stage, the helper still ran its normal rollback.
            search_pipeline.invalidate_cache()
            raise HTTPException(status_code=409, detail=STALE_SOURCE_PROVENANCE_DETAIL) from exc
        except SourceChangedError as exc:
            # The rewrite refused before writing a byte because the source is no
            # longer the file it read (#2367). Ahead of the generic handler: a
            # 500 would tell the caller to file a bug about somebody else's
            # ``rm``, and the two conditions need different advice, which the
            # shared details carry.
            #
            # Invalidate for the same reason both branches below do: the
            # rollback re-index inside ``mutate_source_and_reindex`` is itself a
            # write, so the index may have moved even though the file did not.
            search_pipeline.invalidate_cache()
            logger.warning("Chunk edit %s refused: %s", chunk_id, exc)
            raise HTTPException(
                status_code=409,
                detail=(
                    SOURCE_REMOVED_DURING_WRITE_DETAIL
                    if isinstance(exc, SourceRemovedError)
                    else SOURCE_REPLACED_DURING_WRITE_DETAIL
                ),
            ) from exc
        except PrivacyRejection as exc:
            # The file holds content the indexer may not store (nothing was
            # written), or the edit's result does (rolled back). The source is
            # held either way, so a warmed query must drop it.
            search_pipeline.invalidate_cache()
            raise privacy_index_blocked_http(exc, "edit") from exc
        except MutationBlockedError as exc:
            raise index_blocked_http(exc.detail) from exc
        except NamespaceResolutionError as exc:
            # Before the generic handler below, and the web twin of the MCP
            # ``_mutate_file_and_reindex`` re-raise (#2005 follow-up): the
            # re-index could not read the file's stored namespace, which is
            # transient. Where the file is as it was, a retry is the right
            # response — a 500 would tell the caller to file a bug instead.
            # Mirrors the 503 the delete route below already answers.
            #
            # "Nothing was changed" is a claim about the *file*, not the
            # index: restoring the pre-image runs a rollback re-index, which
            # is itself a write (#2141). Invalidate here for the same reason
            # the generic branch below does, and the same reason the MCP twin
            # invalidates on its rollback path.
            #
            # The claim holds only where the file is as it was (#4033), so the
            # answer follows what the rollback reported, as the MCP twin's
            # does. ``mutate_source_and_reindex`` attaches ``restore_outcome``
            # on every path past its write, so ``None`` here means the lookup
            # failed before anything was written.
            search_pipeline.invalidate_cache()
            logger.warning("Namespace lookup failed during chunk edit %s: %s", chunk_id, exc)
            outcome = exc.restore_outcome
            if outcome is RestoreOutcome.failed:
                raise HTTPException(status_code=500, detail=EDIT_ROLLBACK_FAILED_DETAIL) from exc
            if outcome is RestoreOutcome.source_replaced:
                raise HTTPException(
                    status_code=409, detail=EDIT_SOURCE_REPLACED_AFTER_WRITE_DETAIL
                ) from exc
            if outcome is RestoreOutcome.source_removed:
                # Not recreated (#2347), and possibly moved with the edit in it.
                raise HTTPException(
                    status_code=503, detail=EDIT_SOURCE_REMOVED_AFTER_WRITE_DETAIL
                ) from exc
            if outcome is RestoreOutcome.restored_unverified:
                # Restored on existence alone without file identity (#4057).
                raise HTTPException(
                    status_code=503, detail=EDIT_ROLLBACK_UNVERIFIED_DETAIL
                ) from exc
            raise HTTPException(
                status_code=503, detail=NAMESPACE_LOOKUP_UNAVAILABLE_DETAIL
            ) from exc
        except MutationWriterBusyError as exc:
            logger.warning("Chunk edit %s met a busy writer (%s)", chunk_id, exc.outcome)
            if exc.outcome == "not_written":
                raise HTTPException(
                    status_code=503, detail=WRITER_BUSY_NOTHING_CHANGED_DETAIL
                ) from exc
            # The rollback's index pass is a write, as in the generic branch below.
            search_pipeline.invalidate_cache()
            if exc.outcome == "rolled_back":
                raise HTTPException(
                    status_code=503, detail=EDIT_WRITER_BUSY_ROLLED_BACK_DETAIL
                ) from exc
            raise HTTPException(status_code=500, detail=EDIT_INDEX_UNCONFIRMED_DETAIL) from exc
        except asyncio.CancelledError:
            search_pipeline.invalidate_cache()
            raise
        except Exception as exc:
            # The rollback re-index inside ``mutate_source_and_reindex`` is
            # itself a write, and a failure can land anywhere in that pair, so
            # the only sound post-condition on this branch is "the index may
            # have moved". Mirrors the MCP twin, which invalidates on the
            # rollback path too (``memory_crud.py``).
            search_pipeline.invalidate_cache()
            logger.error("Chunk edit failed for %s: %s", chunk_id, exc, exc_info=True)
            raise HTTPException(status_code=500, detail="Edit failed. Check server logs.") from exc

    # Screened like every other fetch on this route. The edit already
    # succeeded, so this only decides whether the response echoes the fresh
    # row or the pre-edit one; a chunk re-scoped out from under us during the
    # write falls back rather than returning a row the caller may not read.
    # An entry that was replaced lives on under a new row in its new file.
    moved = await replacement.edited_chunk() if replacement is not None else None
    updated = await resolve_visible_chunk(
        storage, moved.id if moved is not None else chunk_id, project_context_root=_boundary(config)
    )
    out = chunk_to_out(updated if updated is not None else chunk)
    if stats.relinked_files:
        # Replaced by a symlink while the edit ran: the re-index held the
        # file's rows and indexed nothing through the link, so the echo is the
        # retained pre-edit row (#3172).
        out.warning = relinked_after_write_notice("edit", str(meta.source_file))
    elif stats.scope_held:
        # The tier was unregistered while the edit ran (#2923): the edit is on
        # disk and the source is held rather than re-indexed as another scope.
        out.warning = scope_held_notice("edit")
    elif stats.excluded_files:
        # Excluded while the edit ran: the re-index removed the file's chunks,
        # so ``updated`` is gone and the echo is the pre-edit row (#3163).
        out.warning = excluded_after_write_notice("edit")
    return out


@router.delete("/{chunk_id}", response_model=DeleteResponse)
async def delete_chunk(
    chunk_id: UUID,
    confirm_project_shared: bool = Query(
        False,
        description=(
            "ADR-0011 Gate B: required when the target chunk lives in "
            "scope='project_shared' (git-tracked tier)."
        ),
    ),
    storage=Depends(get_storage),
    index_engine=Depends(get_index_engine),
    config=Depends(get_config),
    search_pipeline=Depends(get_search_pipeline),
) -> DeleteResponse:
    # Preflight, screened like every other fetch on this route, so an unknown
    # or out-of-boundary id 404s before we take a lock. It is not the
    # authoritative check — ``locked_source_chunk`` re-screens the chunk it
    # re-fetches under the lock, which is the value the delete acts on.
    preflight = await _screened_chunk(storage, chunk_id, config)

    # Before ``locked_source_chunk`` below: taking the L2 sidecar creates
    # ``.<name>.lock`` next to the source with ``O_RDWR | O_CREAT``, which for a
    # protected source is a write into the directory this root exists to keep
    # memtomem out of — for a request that is refused a moment later. Decided on
    # the preflight chunk; the gate further down still decides on the fresh
    # chunk, which is what covers a concurrent migrate re-scoping it.
    if index_engine.is_read_only_source(preflight.metadata.source_file):
        raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL)
    # Before the lock for the same reason: no sidecar beside a file memtomem
    # was only asked to read.
    if not index_engine.is_managed_source(preflight.metadata.source_file, preflight.metadata):
        raise HTTPException(status_code=409, detail=UNMANAGED_SOURCE_DETAIL)

    from memtomem import privacy
    from memtomem.tools.memory_mutation import locked_source_chunk

    # #1587: hold the source file's cross-process sidecar (L2) across the
    # remove-lines + reindex span (and the Gate-B probe, re-checked on the fresh
    # chunk under the lock) so a concurrent write cannot resurrect or corrupt the
    # rows we remove. ``mm web`` has no AppContext L1 lock; L2 covers it.
    async with locked_source_chunk(
        storage, chunk_id, project_context_root=_boundary(config), index_guard=index_engine
    ) as (
        fresh,
        reason,
        cross_process_held,
    ):
        if reason == "not_found":
            raise HTTPException(status_code=404, detail="Chunk not found")
        if reason == "moved":
            raise HTTPException(
                status_code=409, detail="Chunk moved by a concurrent migration; retry."
            )
        if reason == "read_only":
            # The helper refused before acquiring, so nothing was created beside
            # the source. Same 409 and same vocabulary as this route's own gates.
            raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL)
        if reason == "unmanaged":
            # Refused before acquiring as well.
            raise HTTPException(status_code=409, detail=UNMANAGED_SOURCE_DETAIL)
        if reason == "locked":
            raise HTTPException(status_code=503, detail=MEMORY_FILE_LOCKED_DETAIL)
        if reason == "writer_busy":
            # Refused before the route judged or changed anything; the sidecar
            # lock file the helper took is lock infrastructure, not memory data.
            raise HTTPException(status_code=503, detail=WRITER_BUSY_NOTHING_CHANGED_DETAIL)
        if fresh is None:
            raise HTTPException(status_code=409, detail="Chunk state changed; retry.")
        meta = fresh.metadata
        source = meta.source_file

        async def ensure_index_row_absent(*, source_line_removed: bool) -> None:
            """Finish an index-only delete and verify the route's post-condition.

            Once the source line has been removed, a failed cleanup is a partial
            success and must not invite the caller to repeat DELETE with the now
            stale line range.  Keep that response distinct from failures before
            the source mutation (#2016).

            ``source_line_removed`` asks whether *this route* took the entry out
            of the file — not whether the file is still there. A delete that
            found the whole source already gone (or that met
            ``SourceRemovedError`` mid-write, #2367) passes ``False``: it edited
            nothing, so "no source file was changed" is the true half of the
            message, and telling the operator to reindex before retrying would
            point at a file that does not exist.
            """

            failure_detail = (
                "The source entry was removed, but index cleanup did not complete. "
                "Reindex the source before attempting another delete."
                if source_line_removed
                else "Index-only deletion failed; no source file was changed. Check server logs."
            )
            try:
                remaining = await storage.get_chunk(chunk_id)
                if remaining is not None:
                    # Waits for another task's transaction (#3181). Inside one,
                    # only ``finalize_emptied`` keeps the emptied-source cleanup
                    # the standalone delete runs. The check after it reads the
                    # pool, so it runs once this has committed.
                    try:
                        async with storage.transaction(wait=WRITER_WAIT_S):
                            await storage.delete_chunks([chunk_id], finalize_emptied=True)
                    except StorageError as exc:
                        # Rolled back, so with the source untouched nothing changed (#4648).
                        if source_line_removed or not is_writer_busy(exc):
                            raise
                        raise HTTPException(
                            status_code=503, detail=WRITER_BUSY_NOTHING_CHANGED_DETAIL
                        ) from exc
                    remaining = await storage.get_chunk(chunk_id)
            except HTTPException:
                raise
            except Exception as exc:
                logger.error("Index cleanup failed for deleted chunk %s", chunk_id, exc_info=True)
                raise HTTPException(status_code=500, detail=failure_detail) from exc
            if remaining is not None:
                logger.error("Chunk %s remained after index cleanup", chunk_id)
                raise HTTPException(status_code=500, detail=failure_detail)

        # ADR-0011 PR-D review round 7: Gate B on the web delete path —
        # mirrors the MCP ``mem_delete`` round-3 fix (8407d73). Re-checked on the
        # fresh chunk so a concurrent re-scope cannot slip a project_shared
        # delete past the confirm.
        inferred_scope = meta.scope or "user"
        if inferred_scope == "project_shared" and not confirm_project_shared:
            logger.info(
                "web delete_chunk rejected project_shared chunk without confirmation",
                extra={"chunk_id": str(chunk_id), "scope": inferred_scope},
            )
            raise HTTPException(
                status_code=403,
                detail={
                    "detail": "blocked_project_shared",
                    "surface": "web_api_chunk_delete",
                    "message": (
                        "Deleting scope='project_shared' chunks requires "
                        "confirm_project_shared=true. The chunk lives in the "
                        "git-tracked memory tier; pass the query parameter to proceed."
                    ),
                },
            )

        # ADR-0011 §5 Gate B consent (#2306). The stat policy below and the
        # mutation can still refuse: this records the consent, not the delete.
        if inferred_scope == "project_shared":
            privacy.emit_project_shared_confirmation(
                surface="web_api_chunk_delete",
                mechanism="request",
                action="delete",
                audit_context={"chunk_id": str(chunk_id)},
            )

        # The identity ``remove_lines`` refuses on (#2367), set by the stat
        # below. Declared ahead of the branch so every path has it: the
        # degraded branch never reaches the write, and a source that is simply
        # absent never opens one.
        expected_identity: tuple[int, int] | None = None

        # #2346: a degraded span holds no cross-process lock, so it takes the
        # index-only branch unconditionally — it must not remove lines from a
        # file it could not lock. Not "stat, and refuse if the file is back":
        # the file can come back between that stat and the write, so the only
        # sound answer is to decide on the lock, which cannot change under us.
        # Removing the rows is still right and still safe — the source's
        # directory was gone when this delete began, and if it has returned a
        # re-index re-adds what belongs to it.
        if not cross_process_held:
            source_exists = False
        # Otherwise: only a source that is genuinely absent permits an
        # index-only delete. ``Path.exists`` collapses permission errors,
        # ELOOP, and other failures into absence on supported Python versions;
        # that would recreate the false-success shape fixed here (#2016).
        # Mirror the fail-closed stat policy used by the namespace-mix guard
        # (#2017).
        else:
            try:
                source_stat = source.stat()
            except (FileNotFoundError, NotADirectoryError):
                source_exists = False
            except OSError as exc:
                logger.warning("Could not inspect source for chunk %s", chunk_id, exc_info=True)
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "Could not access the source file; no index entry was deleted. "
                        "Retry once the file is accessible."
                    ),
                ) from exc
            else:
                source_exists = True
                if not stat.S_ISREG(source_stat.st_mode):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "The chunk source is not a regular file; no index entry was "
                            "deleted. Repair or reindex the source before retrying."
                        ),
                    )
                # This stat is on the *path*, so it is stale the instant it is
                # read — which is the point: it is carried to the write, where
                # the same identity is re-checked on the open descriptor and a
                # swap in between is refused rather than spliced (#2367). A
                # filesystem that cannot answer identity (``st_ino == 0`` on
                # some FUSE/SMB mounts) falls back to existence, as the restore
                # does.
                if source_stat.st_ino != 0:
                    expected_identity = (source_stat.st_dev, source_stat.st_ino)

        # Remove lines from the original source file, then re-index. No file
        # rollback here (unlike edit): the intent is deletion, so on a reindex
        # failure we fall back to an index-only delete rather than restoring the
        # line. ``lock_held=True`` skips the nested sidecar acquire (#1587).
        # #2141: the chunk delete can commit and the verification read below
        # can then fail with a 500, so the invalidation belongs in ``finally``
        # rather than on the success path. It is armed rather than
        # unconditional: every gate between here and the first write refuses
        # without touching disk or the store, and ``invalidate_cache`` also
        # drops the LLM query-expansion cache, so flushing on a pure refusal
        # would be pointless churn.
        mutation_attempted = False
        relinked = False
        scope_held = False
        excluded = False
        try:
            if source_exists:
                # A chunk stored read-only without a mask goes on through the
                # gates below and is checked for a line break other than LF in
                # place of the removal (#3793).
                if meta.redaction_count:
                    raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL)
                # This route removes lines itself rather than through
                # ``mutate_source_and_reindex``, so it needs its own copy of the
                # guard: the re-index below would skip an excluded source and
                # leave the deleted chunk searchable (#2488).
                if index_engine.is_excluded(source):
                    raise HTTPException(status_code=409, detail=EXCLUDED_SOURCE_DETAIL)
                # Same reason this route copies the guard above, and the same
                # config-over-stored-flag argument as the edit route's: the
                # helper that would otherwise refuse is not on this path, and a
                # source indexed before its root became read-only still has the
                # flag unset. ``remove_lines`` below writes the file.
                if index_engine.is_read_only_source(source):
                    raise HTTPException(status_code=409, detail=SOURCE_READ_ONLY_DETAIL)
                # This route's copy of the helper's other refusal, for the
                # reason it copies the two above.
                if not index_engine.is_managed_source(source, meta):
                    raise HTTPException(status_code=409, detail=UNMANAGED_SOURCE_DETAIL)
                if meta.start_line < 1 or meta.end_line < meta.start_line:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Chunk has no usable source-line provenance; no index entry was "
                            "deleted. Reindex the source and retry."
                        ),
                    )

                # Issue #2005: ``force=True`` used to re-apply namespace
                # resolution to every chunk, including the ones this delete leaves
                # alone — so deleting one chunk from an ``aaa`` file moved its
                # survivors to whatever the rules said that day. Passing the
                # file's existing namespace was the fix at the time.
                #
                # Since #2061 / ADR-0033 the engine preserves a unanimously stored
                # namespace under ``force`` itself, and refuses outright when the
                # file's rows span several. So the re-index below deliberately
                # passes **no** namespace: this pre-flight is a gate, not the
                # write's authority. Pinning what it resolved would re-introduce
                # the bug twice over — an explicit namespace wins over the
                # refusal, and it would freeze a value read outside the write's
                # own critical section, so a concurrent writer that moved the file
                # in between would be silently undone. The engine re-resolves
                # in-lock; that answer is the authoritative one.
                #
                # What the pre-flight is still for: refusing *before* the file is
                # edited. Letting the engine refuse would leave the entry already
                # removed from disk with its chunks still indexed.
                #
                # Outside the try below on purpose. That handler's fallback is an
                # index-only delete, which is the right answer when the *file*
                # edit fails but a wrong one here: the row would go while the
                # source kept the entry, so the chunk returns on the next
                # re-index and the caller was told the delete succeeded. A
                # namespace lookup that cannot answer is retryable, and nothing
                # has been mutated yet.
                try:
                    # ``force=True`` matches the re-index below, so the decision
                    # reports what that call would decide on its own.
                    decision = await index_engine.namespace_decision_for(source, force=True)
                except NamespaceResolutionError as exc:
                    # Only this one: it is the resolver's declared "the store did
                    # not answer" signal and is genuinely retryable. Catching
                    # everything here would dress a config or programming error up
                    # as a transient failure and invite the caller to keep retrying.
                    logger.warning("Namespace lookup failed for %s: %s", source, exc)
                    raise HTTPException(
                        status_code=503, detail=_DELETE_NAMESPACE_UNAVAILABLE_DETAIL
                    ) from exc
                if decision.reason == "mixed_force_refused":
                    # Before the file edit below: refusing after it would leave the
                    # entry gone from disk with its chunks still indexed. Permanent
                    # (409, not 503) — retrying changes nothing; splitting the file
                    # per namespace does.
                    logger.warning(
                        "Refusing chunk delete for %s: source spans namespaces %s",
                        source,
                        ", ".join(sorted(decision.stored)),
                    )
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "This source file's chunks span several namespaces, and the "
                            "re-index a delete performs would rewrite every remaining chunk "
                            "into one of them. Nothing was deleted. Split the file so each "
                            "namespace has its own, then retry."
                        ),
                    )
                # An entry file in a repository that opted in is retired, not cut
                # (ADR-0051); a marker that cannot be used refuses the write.
                try:
                    replacement = await asyncio.to_thread(
                        entry_replacement,
                        index_engine,
                        fresh,
                        line_removal_edit(
                            source,
                            meta.start_line,
                            meta.end_line,
                            expected_source_span_hash=meta.source_span_hash,
                        ),
                        storage=storage,
                        project_memory_dirs=config.indexing.project_memory_dirs,
                        deletes=True,
                    )
                except MemoryScopeError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                # The re-index below must not store the file's project rows as
                # another scope, and the write must not go through a key that
                # now names another file (#2923). Asked before the pre-image is
                # read: through a relinked key the read, the privacy preflight
                # and its hold would all act on the other file.
                try:
                    with writer_busy_as_503(WRITER_BUSY_NOTHING_CHANGED_DETAIL):
                        refusal = await index_engine.rewrite_refusal(
                            str(source), op="delete", surface="web"
                        )
                except NamespaceResolutionError as exc:
                    logger.warning("Namespace lookup failed for %s: %s", source, exc)
                    raise HTTPException(
                        status_code=503, detail=_DELETE_NAMESPACE_UNAVAILABLE_DETAIL
                    ) from exc
                if refusal is not None:
                    raise index_blocked_http(refusal)
                # The re-index below judges the whole file, so a file whose
                # content may not be indexed is refused before the line comes
                # out, and held, as in the edit route's helper.
                from memtomem.indexing.engine import PrivacyRejection
                from memtomem.tools.memory_mutation import outcome_after_restore

                try:
                    pre_image, source_path = await asyncio.to_thread(read_bound_pre_image, source)
                except SourcePathChangedError as exc:
                    # A directory on the key's path replaced since the check
                    # above: nothing it led to is judged or held (#3806).
                    raise index_blocked_http(path_changed_detail(source.name, op="delete")) from exc
                except OSError as exc:
                    # A chunk stored read-only whose source cannot be read keeps
                    # the read-only refusal (#3793); a removal still raises.
                    if meta.source_read_only:
                        raise HTTPException(
                            status_code=409, detail=SOURCE_READ_ONLY_DETAIL
                        ) from exc
                    if isinstance(exc, UnsupportedSourceError):
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                    raise
                preflight = await asyncio.to_thread(
                    index_engine.preflight_mutation,
                    source,
                    pre_image.data,
                    source_path=source_path,
                )
                if preflight.rejection is not None:
                    mutation_attempted = True  # the hold changes what search may serve
                    rejection = await index_engine.refuse_mutation(source, preflight)
                    raise privacy_index_blocked_http(rejection, "delete")
                if preflight.relinked:
                    await index_engine.hold_relinked_mutation(source, preflight)
                blocker = preflight.blocker("delete", source.name, needs_valve=False)
                if blocker is not None:
                    raise index_blocked_http(blocker)
                if meta.source_read_only:
                    # In place of the removal, from the bytes the preflight
                    # judged, and outside the handler below whose fallback is
                    # an index-only delete: this writes nothing (#3793).
                    try:
                        await asyncio.to_thread(explain_read_only_span, pre_image.data)
                    except NonLfLineBreakError as exc:
                        raise HTTPException(
                            status_code=409,
                            detail=non_lf_line_break_refusal(exc.separators, exc.line),
                        ) from exc
                    except StoredReadOnlyError as exc:
                        raise HTTPException(
                            status_code=409, detail=SOURCE_READ_ONLY_DETAIL
                        ) from exc
                    raise AssertionError("explain_read_only_span returned")
                try:
                    # Armed before the call, not after: a partial write that
                    # then raises is exactly the case the flag must cover.
                    mutation_attempted = True
                    if replacement is not None:
                        stats = await replacement.run(pre_image, source_path)
                    else:
                        _, cancelled = await settle_thread_write(
                            "memory delete",
                            remove_lines,
                            source,
                            meta.start_line,
                            meta.end_line,
                            expected_source_span_hash=meta.source_span_hash,
                            expected_identity=expected_identity,
                        )
                        if cancelled is not None:
                            raise cancelled
                except EntryReplacementIncompleteError as exc:
                    logger.error("Chunk delete %s did not finish", chunk_id, exc_info=True)
                    raise HTTPException(status_code=500, detail=str(exc)) from exc
                except SourceRemovedError:
                    # Somebody removed the source between the stat above and the
                    # write (#2367). The write refused rather than recreating
                    # it, and that is not a failure of *this* request: the entry
                    # the caller asked to delete is gone from disk, which is the
                    # post-condition a delete promises. So finish the way a
                    # delete whose source was already absent finishes — drop the
                    # row and report success — rather than answering 503 and
                    # inviting a retry that will meet the same absent file.
                    #
                    # ``source_line_removed=False``: this route edited nothing.
                    # No re-index either; there is no file to index, and the
                    # ``else`` branch below is skipped for exactly that reason.
                    logger.info(
                        "Source of chunk %s was removed while the delete ran; "
                        "removing the index row only",
                        chunk_id,
                    )
                    await ensure_index_row_absent(source_line_removed=False)
                except SourceReplacedError as exc:
                    # A *different* file now stands at the path, so the line
                    # range this delete carries describes a file that is no
                    # longer there. Nothing was written. 409 like the sibling
                    # "not a regular file" refusal above: a retry re-reads the
                    # same stale provenance, a reindex is what fixes it.
                    logger.warning("Source of chunk %s was replaced mid-delete: %s", chunk_id, exc)
                    raise HTTPException(
                        status_code=409, detail=SOURCE_REPLACED_DURING_WRITE_DETAIL
                    ) from exc
                except OpenFenceEditError as exc:
                    # Ahead of its base class below. Raised inside the rewrite
                    # before a byte was written (#3669): removing the span would
                    # open a code fence over the entries after it.
                    mutation_attempted = False
                    raise HTTPException(
                        status_code=409, detail=open_fence_delete_refusal(exc.run)
                    ) from exc
                except NonLfLineBreakError as exc:
                    # Ahead of its base class below; a reindex alone cannot
                    # clear it (#3713).
                    mutation_attempted = False
                    raise HTTPException(
                        status_code=409,
                        detail=non_lf_line_break_refusal(exc.separators, exc.line),
                    ) from exc
                except StaleSourceProvenanceError as exc:
                    mutation_attempted = False
                    raise HTTPException(
                        status_code=409, detail=STALE_SOURCE_PROVENANCE_DETAIL
                    ) from exc
                except RewriteRefusedError as exc:
                    # Ahead of the ``OSError`` arm below, whose 503 invites a
                    # retry that meets the same file. Raised inside the rewrite
                    # before a byte was written (#3843, #3985).
                    mutation_attempted = False
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                except ValueError as exc:
                    logger.warning("Stale line provenance for chunk %s: %s", chunk_id, exc)
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "Chunk source-line provenance is stale; no index entry was deleted. "
                            "Reindex the source and retry."
                        ),
                    ) from exc
                except OSError as exc:
                    logger.warning(
                        "Source file deletion failed for chunk %s", chunk_id, exc_info=True
                    )
                    raise HTTPException(
                        status_code=503,
                        detail=(
                            "Could not update the source file; no index entry was deleted. "
                            "Retry once the file is accessible."
                        ),
                    ) from exc
                except Exception as exc:
                    logger.error("Source deletion failed for chunk %s", chunk_id, exc_info=True)
                    raise HTTPException(
                        status_code=500,
                        detail="Source deletion failed; no index entry was deleted. Check server logs.",
                    ) from exc
                else:
                    # Only when the line really came out of the file. The
                    # refusal arms above must not reach here: re-indexing a
                    # source that was removed or replaced would either do
                    # nothing or index somebody else's file, and the
                    # post-condition below would be checked against the wrong
                    # write (#2367).
                    try:
                        # No ``namespace=``: see the pre-flight above. The engine
                        # preserves the file's stored namespace in-lock, which is both
                        # the correct value and a fresher one than anything read here.
                        # The purge covers an exclusion installed since the guard
                        # above: the sibling chunks would otherwise keep their
                        # pre-delete line ranges (#3163). A path that stopped
                        # holding the rewritten file since the write is held,
                        # not indexed as this delete (#3172): the engine reads
                        # the file the rewrite went through (#3320).
                        if replacement is None:
                            stats = await index_engine.index_file(
                                source,
                                force=True,
                                ingress_guarded=True,
                                lock_held=True,
                                purge_if_excluded=True,
                                written_source=WrittenSource(source_path, pre_image.identity),
                            )
                    except PrivacyRejection as exc:
                        # Removing the line made the rest of the file refusable
                        # (two lines joined into a match). Put the line back;
                        # the pre-image passed the preflight and its chunks are
                        # the ones stored, so the row stays and the hold the
                        # refusal placed is what the caller is told about.
                        restored, restore_cancelled = await drain_thread_write(
                            "memory delete rollback", restore_pre_image_quietly, source, pre_image
                        )
                        if restore_cancelled is not None:
                            raise restore_cancelled
                        exc.mutation_outcome = outcome_after_restore(restored)
                        raise privacy_index_blocked_http(exc, "delete") from exc
                    except Exception as exc:
                        logger.warning("Re-index failed after deleting chunk %s: %s", chunk_id, exc)
                    else:
                        if stats.errors:
                            logger.warning(
                                "Re-index reported errors after deleting chunk %s: %s",
                                chunk_id,
                                "; ".join(stats.errors),
                            )
                        relinked = bool(stats.relinked_files)
                        scope_held = stats.scope_held
                        excluded = bool(stats.excluded_files)

                    # A single-file index can report an error in IndexingStats instead
                    # of raising (for example, an embedding failure), or can finish with
                    # zero work after a read error.  Verify the target row rather than
                    # treating the await itself as proof of deletion.
                    await ensure_index_row_absent(source_line_removed=True)
            else:
                # The index-only branch deletes rows directly inside the
                # helper, so it is a mutation by definition.
                mutation_attempted = True
                await ensure_index_row_absent(source_line_removed=False)
        finally:
            if mutation_attempted:
                search_pipeline.invalidate_cache()

    warning = None
    if relinked:
        warning = relinked_after_write_notice("delete", str(source))
    elif scope_held:
        warning = scope_held_notice("delete")
    elif excluded:
        warning = excluded_after_write_notice("delete")
    return DeleteResponse(deleted=1, warning=warning)


@router.patch("/{chunk_id}/tags", response_model=TagsUpdateResponse)
async def update_chunk_tags(
    chunk_id: UUID,
    body: TagsUpdateRequest,
    storage=Depends(get_storage),
    search_pipeline=Depends(get_search_pipeline),
    config=Depends(get_config),
) -> TagsUpdateResponse:
    """Replace the tags on a chunk with the given list.

    Routed through ``services.tag_management`` so the same
    ``_tag_write_lock`` and cache-invalidation policy that govern global
    rename/delete/merge also cover per-chunk edits — the previous direct
    ``upsert_chunks`` call could race against an in-flight bulk rewrite
    and leave search-result tag filters cached against stale tags.
    """
    # The service does not wait for another task's transaction (see its
    # docstring); its refusal comes before the write, so it answers 503 (#3182).
    with writer_busy_as_503(WRITER_BUSY_REFUSED_NOTHING_CHANGED_DETAIL):
        updated = await tag_svc.replace_chunk_tags(
            storage,
            chunk_id,
            body.tags,
            project_context_root=_boundary(config),
            search_pipeline=search_pipeline,
        )
    if updated is None:
        raise HTTPException(status_code=404, detail="Chunk not found")
    return TagsUpdateResponse(id=str(chunk_id), tags=list(updated.metadata.tags))


@router.get("/{chunk_id}/similar", response_model=SimilarChunksResponse)
async def similar_chunks(
    chunk_id: UUID,
    top_k: int = Query(5, ge=1, le=50),
    namespace: str | None = Query(
        None, description="Namespace filter for the neighbours; omitted hides system namespaces"
    ),
    namespace_exact: str | None = Query(None, description=NAMESPACE_EXACT_DESCRIPTION),
    storage=Depends(get_storage),
    embedder=Depends(get_embedder),
    config=Depends(get_config),
) -> SimilarChunksResponse:
    """Find chunks semantically similar to the given chunk using dense search.

    The neighbours are read the way a default search reads: without
    ``namespace`` the system namespaces stay hidden, even when the chunk asked
    about lives in one (#3117). Reading that chunk by its id is allowed
    (ADR-0036); the other chunks it brings back are a search result.
    """
    # A blank value names no namespace, as in ``GET /api/search``: parsed as
    # given it would be an exact namespace ``""`` that matches no row.
    try:
        ns_filter = NamespaceFilter.parse(
            namespace_argument(namespace, namespace_exact),
            system_prefixes=tuple(config.search.system_namespace_prefixes),
        )
    except InvalidFilterSyntaxError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    chunk = await _screened_chunk(storage, chunk_id, config)

    # Search with the vector the chunk is stored with. Re-embedding cannot be
    # trusted to reproduce it: ingress embeds ``retrieval_content`` (heading or
    # retrieval-context prefix + body), and re-embedding bare ``content`` shared
    # on average fewer than 3 of 5 neighbours with the stored vector on a real
    # E5 store. The lookup is unfiltered, so it must stay after the screening
    # above.
    stored = await storage.get_embeddings_for_chunks([str(chunk.id)])
    embedding = stored.get(str(chunk.id))
    probe_identity = None  # a stored vector needs no check against the store
    if embedding is None:
        # Not vectorised yet (first index in progress, or just after a reset).
        # Under a model mismatch the current embedder would probe a different
        # space than the table holds, and ``dense_search`` only checks width,
        # so a same-width mismatch would return confident nonsense. The search
        # pipeline suppresses dense retrieval for the same condition.
        mismatch = getattr(storage, "embedding_mismatch", None)
        if isinstance(mismatch, dict):
            raise HTTPException(status_code=409, detail=_similar_mismatch_detail(mismatch))
        # Embed what ingress embeds, on the document side (#2461).
        probe_identity = embedder_identity(embedder)
        embedding = await embed_document_probe(embedder, chunk.retrieval_content)
    # ADR-0011 PR-D round 11 (P2): pin similar-chunk dense search to
    # the SOURCE chunk's own ``project_root`` rather than letting the
    # always-on storage scope filter default to user-only. Without
    # this, finding similar chunks for a project_shared / project_local
    # row excludes every other project-tier chunk in the same project,
    # because the storage layer treats missing
    # ``project_context_root`` as out-of-project. The chunk we're
    # comparing IS the project context for "similar chunks under the
    # same scope".
    #
    # One extra row makes room for the chunk itself, dropped by id below, but
    # only when the filter lets it through. Otherwise the extra row can only be
    # filled by another neighbour, and when the nearest candidates are mostly
    # filtered out, asking for it makes ``dense_search`` widen its KNN pass.
    source_passes = ns_filter is None or ns_filter.matches(chunk.metadata.namespace)
    try:
        raw = await storage.dense_search(
            embedding,
            top_k=top_k + 1 if source_passes else top_k,
            namespace_filter=ns_filter,
            project_context_root=chunk.metadata.project_root,
            probe_identity=probe_identity,
        )
    except StaleQueryEmbeddingError as exc:
        raise HTTPException(status_code=409, detail=_SIMILAR_STALE_DETAIL) from exc

    # Ranks stay the dense positions, the chunk itself included.
    neighbours = [(i + 1, r) for i, r in enumerate(raw) if r.chunk.id != chunk_id][:top_k]
    flags = await leading_frontmatter_flags(
        storage, [r.chunk for _, r in neighbours], project_context_root=_boundary(config)
    )
    results = [
        SearchResultOut(
            chunk=chunk_to_out(r.chunk),
            score=r.score,
            rank=rank,
            source="dense",
            leading_frontmatter=flag,
        )
        for (rank, r), flag in zip(neighbours, flags, strict=True)
    ]

    return SimilarChunksResponse(results=results, total=len(results))
