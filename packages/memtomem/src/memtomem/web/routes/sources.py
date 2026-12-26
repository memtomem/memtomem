"""Source file management endpoints."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from memtomem.config import MemoryDirKind, TargetScope, memory_dir_kind
from memtomem.indexing.engine import norm_dir_prefix
from memtomem.indexing.summarizer import regenerate_for_paths
from memtomem.storage.sqlite_helpers import fold_path_form, norm_path
from memtomem.web.deps import (
    get_config,
    get_search_pipeline,
    get_storage,
)
from memtomem.web.source_visibility import load_source_visibility, stat_file_sizes
from memtomem.web.routes._confirm import needs_confirmation_envelope
from memtomem.web.routes._writer_wait import writer_transaction
from memtomem.web.schemas.core import DeleteResponse
from memtomem.web.schemas.sources import (
    ChunkSizeBucket,
    LanguageDriftInfo,
    RegenerateStartResponse,
    RegenerateStatusResponse,
    SourceContentMatchesResponse,
    SourceOut,
    SourcesResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sources", tags=["sources"])


# Heuristic preview cap. Mirrored in the docstring for ``SourceOut.excerpt``
# — keep both in sync if you tune this value.
_EXCERPT_MAX_CHARS = 200


def _derive_summary(
    heading_hierarchy: list[str], first_chunk_content: str
) -> tuple[str | None, str | None]:
    """Turn a stored ``(hierarchy, content)`` pair into ``(title, excerpt)``.

    Title: the most-general heading entry (``"# Foo"`` → ``"Foo"``); falls
    back to ``None`` for files without headings (raw notes, generated
    manifests). Excerpt: the first non-blank lines of the first chunk's
    body, whitespace-collapsed and trimmed to ``_EXCERPT_MAX_CHARS`` with a
    trailing ellipsis when truncated. The chunker already strips heading
    lines from ``content``, so we don't re-strip.
    """
    title: str | None = None
    if heading_hierarchy:
        raw = heading_hierarchy[0].lstrip("#").strip()
        title = raw or None

    excerpt: str | None = None
    body = (first_chunk_content or "").strip()
    if body:
        flat = " ".join(body.split())
        if len(flat) > _EXCERPT_MAX_CHARS:
            excerpt = flat[: _EXCERPT_MAX_CHARS - 1].rstrip() + "…"
        else:
            excerpt = flat

    return title, excerpt


@router.get("", response_model=SourcesResponse)
async def list_sources(
    limit: int = Query(100, ge=1, le=10000),
    offset: int = Query(0, ge=0),
    kind: MemoryDirKind | None = Query(
        None,
        description=(
            "Filter to one bucket of the Sources page sub-toggle. "
            "``memory`` keeps only sources under a configured index root "
            "whose kind is ``memory``; ``general`` keeps the rest, "
            "including orphan sources that no configured root owns "
            "(so they don't disappear from the UI)."
        ),
    ),
    target_scope: TargetScope | None = Query(
        None,
        description=(
            "ADR-0016 §7 canonical-residency tier filter. Default (omit) "
            "shows ``user`` + ``project_shared`` only; ``project_local`` "
            "is hidden until explicitly requested (ADR-0015 §4a — keeps "
            "the draft tier out of overview unless the operator opts in). "
            "Passing one of the three literal tokens narrows the list "
            "to that tier; passing ``project_local`` is the only way to "
            "surface those sources."
        ),
    ),
    storage=Depends(get_storage),
    config=Depends(get_config),
) -> SourcesResponse:
    rows = await storage.get_source_files_with_counts()
    # Held/pending and the tier filter, the same rule the per-root counts in
    # ``/api/memory-dirs/status`` apply (#2567).
    visibility = await load_source_visibility(storage, config)

    # Pre-compute (prefix, dir_path, kind) once per request so the
    # per-source classification stays O(D × startswith) instead of
    # O(D × Path.resolve()). For ~30 dirs × ~300 sources that drops
    # ~9000 syscalls / Unicode-form folds off the hot path of
    # ``GET /api/sources``. Sorted by prefix length descending so the
    # first match in the inner loop is the longest-prefix-wins one —
    # matches :func:`resolve_owning_memory_dir`'s tie-break rule for
    # nested configured dirs without repeating the comparison logic.
    #
    # ``dir_path`` is resolved (not just expanded) so the response
    # ``memory_dir`` matches sibling ``/api/memory-dirs/status`` paths
    # — both produce ``Path(d).expanduser().resolve()`` strings. Without
    # this, frontend ``STATE.memoryStatusByPath[source.memory_dir]``
    # lookups miss whenever a memory_dir is registered under a symlinked
    # prefix (macOS ``/tmp`` → ``/private/tmp``, Docker bind mounts).
    # Same one-line treatment as #668 / engine.py:memory_dir_stats. (#675)
    #
    # Every tier owns its sources, not just ``memory_dirs``: a file under a
    # ``project_memory_dirs`` or ``read_only_memory_dirs`` root is indexed
    # from that root, so it must not be reported as an orphan. Same root
    # list ``/api/memory-dirs/status`` walks, so each ``memory_dir`` here
    # has a status entry to look up. (#2522)
    indexed_dirs: list[tuple[str, Path, MemoryDirKind]] = sorted(
        (
            (norm_dir_prefix(d), Path(d).expanduser().resolve(), memory_dir_kind(d))
            for d in config.indexing.all_index_roots()
        ),
        key=lambda t: -len(t[0]),
    )

    visible_rows: list[
        tuple[
            Path, int, str | None, str | None, int, int, int, str | None, MemoryDirKind | None, str
        ]
    ] = []
    for p, cnt, last_indexed_iso, ns_csv, avg_tok, min_tok, max_tok in sorted(rows):
        # Grouped by the stored key, the rule the remove sweep and the status
        # counts use, not by where a since-relinked path points (#2878).
        target = fold_path_form(str(p))
        match = next(
            (
                (dir_path, dir_kind)
                for prefix, dir_path, dir_kind in indexed_dirs
                if target.startswith(prefix)
            ),
            None,
        )
        source_kind: MemoryDirKind | None
        memory_dir_str: str | None
        if match is None:
            # Orphan: indexed source that no configured root owns — an
            # Index-tab upload, or a root removed from config after its
            # files were indexed. Show in General view rather than hiding so
            # users can still find and prune the chunks; ``kind=None``
            # signals that the categorisation is unknowable, not that
            # the source is "general" by intent.
            source_kind = None
            memory_dir_str = None
        else:
            owning_dir, source_kind = match
            memory_dir_str = str(owning_dir)

        if kind is not None:
            # Orphans (kind=None) ride along with ``general`` so they
            # remain reachable from the Sources page; filtering to
            # ``memory`` excludes them. This is the only place orphans
            # need special handling — every other call site can treat
            # ``kind`` as the authoritative bucket.
            if kind == "memory" and source_kind != "memory":
                continue
            if kind == "general" and source_kind == "memory":
                continue

        # After the kind filter, so rows it drops are never classified: the
        # scope half resolves project-shaped paths. ADR-0016 §7:
        # ``source_scope`` is the path-classified tier, which matches the
        # chunk's stored ``meta.scope`` (``classify_scope`` refuses
        # project-tier paths whose project_memory_dir is not registered).
        # ADR-0015 §4a: without ``?target_scope=`` the ``project_local`` draft
        # tier is hidden; with it the list narrows to exactly that tier, the
        # only way to surface ``project_local`` sources.
        hidden_reasons, source_scope = visibility.check(p, target_scope)
        if hidden_reasons:
            continue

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

    total = len(visible_rows)
    page_rows = visible_rows[offset : offset + limit]

    # Heuristic preview (first heading + first chunk body), fetched only for
    # the paginated slice (#3112), and stat() offloaded from the event loop.
    if page_rows:
        page_paths = [str(row[0]) for row in page_rows]
        summaries = await storage.get_source_summaries(paths=page_paths)
        file_sizes = await asyncio.to_thread(stat_file_sizes, [row[0] for row in page_rows])
    else:
        summaries = {}
        file_sizes = []

    # Cached LLM summaries (path → record dict). Empty dict when the
    # ``auto_summarize`` flag has never produced a row. Like the heuristic
    # preview above, it drops sources hidden when it reads: each read sees the
    # holds committed before it, so a hold committed between the two (during
    # the stat) drops the cached summary but not the preview already read.
    ai_summaries = await storage.get_all_ai_summaries(exclude_hidden=True)

    page: list[SourceOut] = []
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
    ), file_size in zip(page_rows, file_sizes):
        last_indexed_at: datetime | None = None
        if last_indexed_iso:
            try:
                last_indexed_at = datetime.fromisoformat(last_indexed_iso)
                if last_indexed_at.tzinfo is None:
                    last_indexed_at = last_indexed_at.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                pass

        namespaces = ns_csv.split(",") if ns_csv else ["default"]

        path_str = str(p)
        hh, first_content = summaries.get(path_str, ([], ""))
        title, excerpt = _derive_summary(hh, first_content)

        ai_record = ai_summaries.get(path_str) or {}
        ai_summary_text = ai_record.get("summary") or None
        ai_summary_lang = ai_record.get("language") or None

        page.append(
            SourceOut(
                path=path_str,
                chunk_count=cnt,
                last_indexed_at=last_indexed_at,
                file_size=file_size,
                namespaces=namespaces,
                avg_tokens=avg_tok,
                min_tokens=min_tok,
                max_tokens=max_tok,
                memory_dir=memory_dir_str,
                kind=source_kind,
                target_scope=source_scope,
                title=title,
                excerpt=excerpt,
                ai_summary=ai_summary_text,
                ai_summary_language=ai_summary_lang,
            )
        )

    # Language-drift summary — count cached AI summaries whose language
    # tag differs from the current ``summary_language`` setting. Only
    # populated when count > 0 so the UI's "no banner" branch is the
    # trivial ``language_drift is None`` check.
    target_lang = config.indexing.summary_language
    drift_count = sum(1 for rec in ai_summaries.values() if rec.get("language") != target_lang)
    drift_info: LanguageDriftInfo | None = None
    if drift_count > 0:
        drift_info = LanguageDriftInfo(count=drift_count, current_setting=target_lang)

    return SourcesResponse(
        sources=page,
        total=total,
        offset=offset,
        limit=limit,
        language_drift=drift_info,
    )


@router.get("/content-matches", response_model=SourceContentMatchesResponse)
async def source_content_matches(
    q: str = Query(
        ...,
        min_length=1,
        max_length=500,
        description="Plain text to match in indexed chunk content",
    ),
    limit: int = Query(10000, ge=1, le=10000),
    target_scope: TargetScope | None = Query(
        None,
        description=(
            "Apply the same canonical-residency tier visibility as GET "
            "/api/sources. Omitted hides project_local; passing a scope narrows "
            "to exactly that tier."
        ),
    ),
    storage=Depends(get_storage),
    config=Depends(get_config),
) -> SourceContentMatchesResponse:
    """Return source paths whose indexed text contains ``q``.

    This powers the Sources tab's lightweight body-aware filter. It uses
    indexed chunk text and cached source summaries, not raw file reads, so
    held or pending sources are hidden until their availability is confirmed.
    """
    query = q.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Query must not be blank.")

    visibility = await load_source_visibility(storage, config)

    def _visible_for_scope(path: Path | str) -> bool:
        hidden_reasons, _scope = visibility.check(path, target_scope)
        return not hidden_reasons

    # One row past ``limit`` tells a full answer from a cut one (#2572).
    # Storage cuts before the visibility check below, so an extra row means
    # the search stopped early, not that a visible match was left out: the
    # client's note says matches "may" be missing.
    candidates = await storage.search_source_files_by_content(query, limit=limit + 1)
    truncated = len(candidates) > limit
    paths: list[Path] = []
    for candidate in candidates:
        if _visible_for_scope(candidate):
            if len(paths) >= limit:
                truncated = True
                break
            paths.append(candidate)
    seen = {str(p) for p in paths}
    needle = query.casefold()
    for path, record in (await storage.get_all_ai_summaries(exclude_hidden=True)).items():
        summary = (record or {}).get("summary") or ""
        if path not in seen and needle in summary.casefold() and _visible_for_scope(path):
            if len(paths) >= limit:
                truncated = True
                break
            paths.append(Path(path))
            seen.add(path)
    return SourceContentMatchesResponse(
        query=query, paths=[str(p) for p in paths], truncated=truncated
    )


@router.delete("")
async def delete_source(
    path: str = Query(..., description="Absolute path of the source file to remove"),
    confirm_project_shared: bool = Query(
        False,
        description=(
            "ADR-0011 opt-in for sources holding project_shared chunks. Query "
            "parameter (not a body field) because DELETE bodies are "
            "client-hostile; the needs_confirmation envelope names the same "
            "flag. Source deletes are all-or-nothing, matching mem_delete."
        ),
    ),
    storage=Depends(get_storage),
    search_pipeline=Depends(get_search_pipeline),
) -> dict:
    """Remove every indexed chunk for ``path``. The file itself is not deleted.

    Mirrors ``mem_delete(source_file=...)``: the same ADR-0011 Gate-B scope
    confirmation, and the same cache invalidation afterwards. Without the
    latter, a search served from the pipeline's cache keeps returning the
    chunks this call just deleted until the entry ages out.
    """
    # The stored key the request names, matched as a string and used as stored
    # by the probe and the delete alike. Resolving the request would follow a
    # source that has become a symlink to another source's rows (#2835).
    request_path = await storage.find_source_key(path)
    if request_path is None:
        raise HTTPException(status_code=403, detail="Path is not an indexed source file.")

    # The probe, the consent decision and the delete share one transaction
    # that waits for another task's (#3182). Nothing can commit while this
    # request holds the writer, so the scopes the probe reads are the ones the
    # delete removes; a wait between them would let a policy job make the
    # source project_shared after the probe said it was not. The probe reads
    # the writer inside the transaction, not a pool connection, which can still
    # hold a snapshot from before that commit.
    async with writer_transaction(storage):
        # Gate-B: a bulk source delete that would take project_shared chunks with
        # it needs consent first. The probe is re-read below rather than trusted
        # from a caller-supplied hint — the flag says the user consented, it does
        # not say what they consented to.
        scopes = await storage.list_scopes_by_source(request_path, as_stored=True)
        if "project_shared" in scopes and not confirm_project_shared:
            logger.info(
                "delete_source rejected project_shared source without confirmation",
                extra={"scopes": sorted(scopes)},
            )
            return needs_confirmation_envelope(
                (
                    "This source holds project_shared chunks that are shared with the "
                    "repository. Deleting it removes them for everyone using this "
                    "project. Source deletes are all-or-nothing."
                ),
                confirm="confirm_project_shared",
                scopes=sorted(scopes),
            )

        # ADR-0011 §5 Gate B consent (#2306). Mirrors the gate's predicate: the
        # probe, not the caller's scope hint, decides whether consent was needed.
        if "project_shared" in scopes:
            from memtomem import privacy

            privacy.emit_project_shared_confirmation(
                surface="web_api_source_delete",
                mechanism="request",
                action="delete",
                audit_context={"scopes": len(scopes)},
            )

        deleted = await storage.delete_by_source(request_path, as_stored=True)
    search_pipeline.invalidate_cache()
    return DeleteResponse(deleted=deleted).model_dump()


MAX_SOURCE_READ_BYTES = 1_048_576


def _resolve_source_paths(key: Path, raw_path: str) -> tuple[Path, Path]:
    """Resolve the stored key and check the caller's spelling off the event loop."""
    request_path = Path(norm_path(key))

    # Checked on the caller's spelling as well as the resolved one, and only
    # after the indexed-source gate so this route cannot probe arbitrary paths.
    if Path(raw_path).expanduser().is_symlink():
        raise HTTPException(status_code=403, detail="Symlinked files are not served.")

    # Normalized again: ``norm_path`` folds the Unicode form after resolving,
    # so ``request_path`` can itself pass through another link where the
    # volume keeps the two forms apart.
    return request_path, Path(norm_path(request_path))


def _check_regular_source_file(request_path: Path) -> None:
    """Verify *request_path* is a non-symlink regular file off the event loop."""
    # Only a regular file is a source's text. A named pipe, device or directory
    # left at an indexed path answers as a missing file does, here, ahead of the
    # mask gate, so the two cannot be told apart (#3800).
    if not request_path.is_file():
        raise HTTPException(status_code=404, detail="Source file not found on disk.")

    # Reject symlinks to prevent traversal via symlinked indexed files
    if request_path.is_symlink():
        raise HTTPException(status_code=403, detail="Symlinked files are not served.")


def _check_source_file_size(request_path: Path) -> None:
    """Verify *request_path* still exists and fits within ``MAX_SOURCE_READ_BYTES``."""
    try:
        size = request_path.stat().st_size
    except (FileNotFoundError, NotADirectoryError) as exc:
        # Gone, or its parent replaced by a file, since the check above.
        raise HTTPException(status_code=404, detail="Source file not found on disk.") from exc
    if size > MAX_SOURCE_READ_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 1 MB).")


async def resolve_readable_source(storage, path: str) -> Path:
    """The on-disk file behind indexed source *path*, if its raw text may be served.

    The gates every route that hands out a source's raw text shares; each
    refusal is an ``HTTPException``. *path* is the caller's spelling of a stored
    source key (for a chunk, its stored ``source_file``).

    Every filesystem check runs in a worker thread so a slow or stalled mount
    cannot hold the web server's event loop (#3094), while the storage gates
    stay awaited on the loop in the same order.
    """
    # The stored key the request names, matched as a string as the other
    # per-source routes do (#2898). The checks below and the read go through
    # the file that key resolves to on disk.
    key = await storage.find_source_key(path)
    if key is None:
        raise HTTPException(status_code=403, detail="Path is not an indexed source file.")

    request_path, hidden_target = await asyncio.to_thread(_resolve_source_paths, key, path)

    from memtomem.storage.sqlite_visibility import source_hidden

    # The holds are keyed on the stored path, compared as stored. Judged on the
    # file the read will reach, not on ``key``, when a parent directory was
    # retargeted since indexing.
    if await source_hidden(storage, hidden_target):
        raise HTTPException(status_code=404, detail="Source file not found on disk.")

    await asyncio.to_thread(_check_regular_source_file, request_path)

    # A masked projection's chunks are what search serves; the file behind them
    # still holds the values the mask removed. Refuse rather than re-derive the
    # mask here — the engine's projection depends on scope and the reviewed
    # masking manifest, and a second copy of that decision would drift from it.
    # Not read as stored: like the hold check, this judges the file the read
    # reaches, since its bytes are what is served.
    # An existence query, not a listing: search probes this gate once per result
    # source, and a listing hydrated every chunk of each one.
    if await storage.source_has_redacted_chunks(request_path):
        raise HTTPException(status_code=409, detail="masked_projection_read_only")

    await asyncio.to_thread(_check_source_file_size, request_path)
    return request_path


def read_resolved_source(path: Path) -> bytes:
    """The bytes of a path :func:`resolve_readable_source` returned.

    Read through the pid-file probe's reader, as ``web/frontmatter.py`` does: it
    checks the path is a regular file without following a link, opens it without
    blocking and checks the descriptor again, so a named pipe swapped in after
    the resolver's checks is refused instead of waiting for a writer (#3800). It
    stops one byte past the limit, so a file that grew since the resolver's
    ``stat`` is refused from the bytes read. Every refusal answers as a missing
    file. Decode with ``indexer_text`` to get the text ``Path.read_text`` gave.
    """
    from memtomem.cli._liveness import _read_bounded_regular_file

    data = _read_bounded_regular_file(path, MAX_SOURCE_READ_BYTES)
    if data is None:
        raise HTTPException(status_code=404, detail="Source file not found on disk.")
    return data


async def refuse_retired_entry(storage, path: Path, data: bytes) -> None:
    """Refuse to serve a replaced or deleted shared memory whose rows are still there.

    A merge can leave the old text in such a file (ADR-0051), and it was indexed
    if the repository's marker arrived after it. The next index pass drops the
    rows; until then its text is not served either.
    """
    from memtomem.indexing.redaction_exemption import indexer_text
    from memtomem.memory_scope import holds_retired_line, is_retired_entry

    text = indexer_text(data, errors="replace")
    if not holds_retired_line(text):
        return
    if "project_shared" in await storage.list_scopes_by_source(path) and await asyncio.to_thread(
        is_retired_entry, path, "project_shared", text
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "This shared memory was replaced or deleted, and the index still holds it. "
                "Run `mm index` on the project's .memtomem/memories directory."
            ),
        )


@router.get("/content")
async def source_content(
    path: str = Query(..., description="Absolute path of the source file"),
    storage=Depends(get_storage),
):
    """Return the raw text content of an indexed source file (max 1 MB)."""
    from memtomem.indexing.redaction_exemption import indexer_text

    request_path = await resolve_readable_source(storage, path)
    # Off the event loop, as ``GET /api/chunks/{id}/source`` does: a slow or
    # stalled mount cannot hold other requests (#3094), and the bounded regular-
    # file reader still refuses a pipe without waiting (#3800).
    data = await asyncio.to_thread(read_resolved_source, request_path)
    await refuse_retired_entry(storage, request_path, data)
    text = indexer_text(data, errors="replace")
    return {"path": str(request_path), "content": text, "size": len(data)}


@router.get("/chunk-sizes", response_model=list[ChunkSizeBucket])
async def source_chunk_sizes(
    path: str = Query(..., description="Absolute path of the source file"),
    storage=Depends(get_storage),
) -> list[ChunkSizeBucket]:
    """Return chunk size distribution for a single source file."""
    from memtomem.storage.sqlite_visibility import source_hidden

    # Taken and read as ``GET /api/chunks`` does: the stored key, matched as a
    # string and read as stored, so a source that has become a symlink is not
    # measured by its target's rows (#2898).
    key = await storage.find_source_key(path)
    if key is None:
        raise HTTPException(status_code=403, detail="Path is not an indexed source file.")
    if await source_hidden(storage, key):
        raise HTTPException(status_code=404, detail="Source not found")
    dist = await storage.get_chunk_size_distribution(
        source_file=key, exclude_hidden=True, as_stored=True
    )
    if await source_hidden(storage, key):
        raise HTTPException(status_code=404, detail="Source not found")
    return [ChunkSizeBucket(**d) for d in dist]


# ---------------------------------------------------------------------------
# AI summary bulk regenerate (language drift opt-in)
# ---------------------------------------------------------------------------


async def _run_summary_regen(
    request_app_state,
    storage,
    llm,
    paths: list[Path],
    indexing_config,
) -> None:
    """Background task body — iterates ``paths`` and rewrites cached
    summaries in ``indexing_config.summary_language``.

    Mutates ``request_app_state.summary_regen`` in place so the status
    endpoint can report progress. Always clears ``running`` on exit, even
    if :func:`regenerate_for_paths` raises.
    """
    state = request_app_state.summary_regen
    assert state is not None  # caller initialised it before scheduling

    async def _chunks_for(p: Path):
        # Unbounded ``limit_per_file`` would risk loading enormous files
        # into memory; the summarizer only consumes the first 5 chunks
        # anyway, so cap conservatively. ``p`` is a stored summary key: read
        # it as stored, and skip a hidden source (its text would go to the
        # LLM; an empty read counts as skipped and leaves its summary alone).
        return await storage.list_chunks_by_source(p, limit=64, exclude_hidden=True, as_stored=True)

    def _progress(processed: int, total: int, failed: int) -> None:
        state["done"] = processed
        state["failed"] = failed

    try:
        result = await regenerate_for_paths(
            storage,
            llm,
            paths,
            _chunks_for,
            indexing_config,
            progress=_progress,
        )
        state["done"] = result["processed"]
        state["failed"] = result["failed"]
        state["skipped"] = result["skipped"]
    except Exception as exc:
        # Defensive — fail-soft path lives inside ``regenerate_for_paths``,
        # but a buggy storage method or cancelled task could still bubble
        # up. Surface via logs so operators see why progress stalled.
        logger.exception("Summary regenerate task aborted: %s", exc)
    finally:
        state["running"] = False


@router.post("/regenerate-summaries", response_model=RegenerateStartResponse)
async def regenerate_summaries(
    request: Request,
    storage=Depends(get_storage),
    config=Depends(get_config),
) -> RegenerateStartResponse:
    """Kick off a background regeneration of every cached AI summary
    whose language doesn't match ``IndexingConfig.summary_language``.

    Idempotent — calling while a job is running returns ``started=False``
    with the running job's ``total``. The frontend's [Regenerate all]
    button polls :func:`get_summary_regen_status` for progress.
    """
    if not config.indexing.auto_summarize:
        raise HTTPException(
            status_code=400,
            detail=(
                "auto_summarize is disabled. Enable indexing.auto_summarize "
                "in config before regenerating summaries."
            ),
        )

    llm = getattr(request.app.state, "llm", None)
    if llm is None:
        raise HTTPException(
            status_code=400,
            detail="LLM is not configured. Enable llm.enabled in config.",
        )

    state = getattr(request.app.state, "summary_regen", None)
    if state and state.get("running"):
        return RegenerateStartResponse(started=False, total=state.get("total", 0))

    target_lang = config.indexing.summary_language
    drift_paths = await storage.list_language_drift_paths(target_lang)

    new_state = {
        "running": True,
        "total": len(drift_paths),
        "done": 0,
        "failed": 0,
        "skipped": 0,
    }
    request.app.state.summary_regen = new_state

    if not drift_paths:
        # Nothing to do — mark complete immediately so the status
        # endpoint converges without a polling round trip.
        new_state["running"] = False
        return RegenerateStartResponse(started=True, total=0)

    from memtomem.server.background import bg_task_error_cb

    # Held on app.state, not dropped on the floor: ``create_task`` keeps only a
    # weak reference, and the lifespan needs a handle to cancel this before
    # ``close_components`` — otherwise the job outlives storage and writes into
    # a closed connection (#2185).
    task = asyncio.create_task(
        _run_summary_regen(request.app.state, storage, llm, drift_paths, config.indexing),
        name="memtomem-summary-regen",
    )
    task.add_done_callback(bg_task_error_cb)
    request.app.state.summary_regen_task = task
    return RegenerateStartResponse(started=True, total=len(drift_paths))


@router.get("/regenerate-status", response_model=RegenerateStatusResponse)
async def get_summary_regen_status(request: Request) -> RegenerateStatusResponse:
    """Return the current bulk-regenerate job's progress, or zeros if no
    job has run since startup."""
    state = getattr(request.app.state, "summary_regen", None)
    if not state:
        return RegenerateStatusResponse(running=False, total=0, done=0, failed=0, skipped=0)
    return RegenerateStatusResponse(
        running=bool(state.get("running")),
        total=int(state.get("total", 0)),
        done=int(state.get("done", 0)),
        failed=int(state.get("failed", 0)),
        skipped=int(state.get("skipped", 0)),
    )
