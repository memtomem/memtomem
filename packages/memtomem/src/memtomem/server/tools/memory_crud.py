"""Tools: mem_add, mem_edit, mem_delete, mem_batch_add."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import stat
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Literal, ParamSpec, TypeVar, cast
from uuid import UUID

import anyio

from memtomem._display import chunk_preview
from memtomem._settlement import drain_thread_write, settle_thread_write
from memtomem.config import TargetScope
from memtomem.constants import writable_namespace_arg
from memtomem.errors import IndexingError, RetryableError, StorageError
from memtomem.indexing.scope_guard import path_changed_detail, scope_held_notice
from memtomem.memory_scope import (
    NS_RETARGET_ATTEMPTS,
    MemoryScopeError,
    entry_file_exists_refusal,
    entry_is_link,
    namespace_for_append,
)
from memtomem.memory_scope import NS_RETARGET_EXHAUSTED_ERROR as _NS_RETARGET_EXHAUSTED
from memtomem.server import mcp
from memtomem.server.context import AppContext, CtxType, _get_app_initialized
from memtomem.server.error_handler import public_error_reply, tool_handler
from memtomem.server.helpers import _announce_dim_mismatch_once, _check_embedding_mismatch
from memtomem.server.tool_registry import register
from memtomem.server.tools._id_access import caller_boundary, in_boundary
from memtomem.server.tools._provenance import (
    capture_session_and_namespace,
    flag_untracked_write,
    mark_provenance_incomplete,
    record_write_provenance,
    untracked_write,
)
from memtomem.server.validation import MAX_CONTENT_LENGTH, MAX_IDEMPOTENCY_KEY_LENGTH
from memtomem.storage.base import WRITER_WAIT_S
from memtomem.storage.sqlite_errors import is_writer_busy
from memtomem.storage.sqlite_helpers import fold_path_form
from memtomem.source_provenance import (
    EXCLUDED_AFTER_APPEND_NOTICE,
    EXCLUDED_SOURCE_DETAIL,
    SOURCE_MISSING_DETAIL,
    EXCLUDED_TARGET_DETAIL,
    READ_ONLY_TARGET_DETAIL,
    SOURCE_READ_ONLY_DETAIL,
    STALE_SOURCE_PROVENANCE_DETAIL,
    UNMANAGED_SOURCE_DETAIL,
    AppendRefusedError,
    RewriteRefusedError,
    StaleSourceProvenanceError,
    UnsupportedSourceError,
    excluded_after_write_notice,
    relinked_after_write_notice,
)
from memtomem.tools.memory_writer import (
    EditBaseMismatchError,
    NonLfLineBreakError,
    OpenFenceEditError,
    RestoreOutcome,
    SourceChangedError,
    SourcePathChangedError,
    StoredReadOnlyError,
    WrittenSource,
    append_size_refusal,
    explain_read_only_span,
    holds_pre_image,
    non_lf_line_break_refusal,
    open_fence_delete_refusal,
    open_fence_edit_refusal,
    read_bound_pre_image,
    restore_pre_image_quietly,
    valid_base_hash,
)


_P = ParamSpec("_P")
_T = TypeVar("_T")


async def _append_settled(
    append: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs
) -> tuple[_T, asyncio.CancelledError | None]:
    """Run an append on a thread; a cancel waits for a running one (#4066)."""
    return await settle_thread_write("memory append", append, *args, **kwargs)


def edit_base_mismatch_message(exc: EditBaseMismatchError) -> str:
    """The refusal ``mem_edit`` returns: the span's source text and its hash."""
    return (
        "Error: edit_base_mismatch. This chunk's text is not its source text "
        "(resolved wikilinks, merged sections or frontmatter differ), or the "
        "source changed since it was read; editing it would rewrite lines it "
        "does not show. Edit the source text below and call mem_edit again with "
        f"base_hash={exc.body_hash}; new_content then replaces it as given.\n"
        f"\n--- source text ---\n{exc.text}"
    )


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from memtomem.models import Chunk, ChunkMetadata, IndexingStats
    from memtomem.shared_entry import WriteLayout
    from memtomem.tools.entry_replacement import EntryReplacement
    from memtomem.storage.base import StorageBackend
    from memtomem.tools.memory_writer import Appended, JudgedSource, PreImage, Rewrite

    _Postcheck = Callable[[], Awaitable[None]]

logger = logging.getLogger(__name__)

# Bound on how many times ``_locked_chunk`` re-keys onto a moved file before
# giving up. A migrate (``mm context memory-migrate``) that races the lock a
# few times is transient; a chunk that keeps moving returns a retryable error
# instead of spinning.
_CHUNK_LOCK_MOVE_RETRIES = 3

# ``mem_add``'s duplicate warning. The threshold is on the storage dense score,
# ``1/(1+L2)``, not a cosine: for unit vectors 0.85 is a cosine of about 0.984.
# Target near copies. Lowering this to catch retitled entries also admits
# changed claims (tools/retrieval-eval/measure_mem_add.py, #2944).
_DUPLICATE_DENSE_MIN = 0.85
# At most this many of the write's own chunks probe for neighbours; all of
# them are excluded as "self".
_DUPLICATE_PROBES = 8


# Bounded chunking can move the heading into retrieval_context.
_UNTAGGED_ENTRY_HEADER = re.compile(
    r"(?:## [^\n]+\n\n)?> created: \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00(?:\n\n|\Z)"
)


def _matches_entry_body(stored: str, body: str) -> bool:
    """Match one stored chunk after the generated untagged entry header."""
    header = _UNTAGGED_ENTRY_HEADER.match(stored)
    return header is not None and stored[header.end() :] == body


async def _is_repost(storage: StorageBackend, chunk: Chunk, body: str) -> bool:
    """Check the entry boundary only for a matching opening chunk."""
    if not body or not _matches_entry_body(chunk.content, body):
        return False

    # Only inspect the physical successor for an entry boundary. An anchor
    # lost to reindexing is inconclusive.
    try:
        windows = await storage.get_context_windows(
            chunk.metadata.source_file,
            [chunk.id],
            1,
            ns_filter=None,
            system_prefixes=(),
            scope_filter=None,
            project_context_root=None,
            as_of_unix=None,
            hide_unavailable=True,
        )
    except Exception:
        logger.warning(
            "Repost entry-boundary lookup failed for chunk %s",
            chunk.id,
            exc_info=True,
        )
        return False
    window = windows.get(chunk.id)
    if window is None:
        return False
    if not window.after:
        return True
    # A heading alone can be part of the same submission, even when it
    # repeats the title. A heading-only entry can end at the timestamp.
    following = window.after[0]
    headings = following.metadata.heading_hierarchy
    if not headings:
        return False
    if headings[-1].startswith("## ") and _UNTAGGED_ENTRY_HEADER.match(following.content):
        return True
    # The chunker strips a tagged entry's entire header. Look for a tag
    # introduced at this H2, ignoring tags shared through file frontmatter.
    # If the entry opens with a sub-heading, the empty H2 section is dropped
    # and its tags are inherited onto that sub-section chunk. Only another H2
    # tells it from a tagged sub-heading of the same entry, so a successor that
    # repeats the title is missed there.
    own_h2 = [h for h in chunk.metadata.heading_hierarchy if h.startswith("## ")]
    next_h2 = [h for h in headings if h.startswith("## ")]
    if headings[-1].startswith("## ") or (next_h2 and next_h2 != own_h2):
        return bool(set(following.metadata.tags).difference(chunk.metadata.tags))
    return False


def _degraded_source_error(chunk_id: str) -> str:
    """The refusal a byte-writing CRUD branch gives on a degraded L2 span.

    One function so ``mem_edit`` and ``mem_delete``'s chunk branch cannot drift
    into saying different things about the same condition (#2346).
    """
    return (
        f"Error: chunk {chunk_id} source directory has been removed, so its file "
        "could not be locked; nothing was changed. Restore the directory (or "
        "reindex) and retry."
    )


@dataclass(frozen=True)
class ChunkFailure:
    """Keep the MCP explanation separate from the outcome a web caller can disclose."""

    message: str
    kind: (
        Literal[
            "refused",
            "not_found",
            "locked",
            "moving",
            "confirmation",
            "stale",
            "embedding_mismatch",
            "index_unconfirmed",
        ]
        | RestoreOutcome
    ) = "refused"

    def __str__(self) -> str:
        return self.message

    @classmethod
    def not_found(cls, chunk_id: str) -> ChunkFailure:
        return cls(f"Error: chunk {chunk_id} not found.", "not_found")


def _rollback_error(
    op: str,
    source_file: Path,
    exc: Exception,
    outcome: RestoreOutcome,
    *,
    reconciled: bool,
    held: bool = False,
) -> str:
    """The result string for a failed ``op`` and what its rollback managed (#2347).

    One function, for the same reason as :func:`_degraded_source_error`:
    ``mem_edit`` and ``mem_delete``'s chunk branch must not drift into wording
    the same condition differently. Each outcome states what is on disk now,
    because only ``restored`` leaves the pre-state the caller assumed.

    ``reconciled`` is what the caller *verified* about the index, never what it
    assumed: a rollback re-index reports trouble in ``stats.errors`` rather than
    raising, and on a removed source it can return a clean zero result while
    holding its chunks (#2498). The message names the verified visibility
    state: purged, held outside search, or unresolved.
    """
    if outcome is RestoreOutcome.source_removed:
        index_note = (
            "its indexed chunks were retained but hidden from search"
            if held
            else "its index rows were removed too"
            if reconciled
            else "its index rows may still be searchable (see the server log); run mem_index"
        )
        return (
            f"Error: {op} failed, and {source_file} was removed by another process while "
            f"it ran; nothing was recreated and {index_note}: {exc}"
        )
    if outcome is RestoreOutcome.source_replaced:
        index_note = (
            "re-indexed in place"
            if reconciled
            else "left un-reindexed (see the server log); run mem_index"
        )
        return (
            f"Error: {op} failed, and {source_file} was replaced by another process while "
            f"it ran; the replacement was left exactly as found and {index_note}: {exc}"
        )
    if outcome is RestoreOutcome.failed:
        return (
            f"Error: {op} failed and the rollback failed too; {source_file} may still hold "
            f"the partial {op} (see the server log): {exc}"
        )
    if outcome is RestoreOutcome.restored_unverified:
        return (
            f"Error: {op} failed and wrote the pre-image back to {source_file}, but file "
            "identity was unavailable so which file was restored could not be verified "
            f"(if another process replaced it, the moved file may still hold the partial {op}): "
            f"{exc}"
        )
    return f"Error: {op} failed and rolled back: {exc}"


# Appended to a result string returned from the idempotency ledger (issue
# #1573) so a replayed keyed write is distinguishable from the original —
# nothing machine-parses these strings, but the marker stops an LLM caller
# from concluding a second physical write happened.
_REPLAY_MARKER = "\n\n[idempotent replay] Result returned from ledger; no new write was performed."


def _idempotency_in_progress_error(key: str) -> str:
    """Retryable message when a concurrent call already holds the claim.

    Only reachable when two same-key calls race to *different* targets (a
    same-target race is serialized by the per-file lock, so the second sees a
    completed claim and replays). A sequential retry after this resolves once
    the in-flight write completes.
    """
    return (
        f"Error: a memory write with idempotency_key '{key}' is already in progress; retry shortly."
    )


def _timed_out_after_append(op: str, path: Path, appended: str) -> str:
    """What a ``TimeoutError`` raised after the append means (#3621).

    The lock span's ``except TimeoutError`` also sees timeouts from after the
    append — the re-index, or anything later in the span — and those are not
    lock contention: the entry is on disk, so "retry" would write it twice.
    Whether indexing finished is not known here (the timeout may come from
    before it or after it), so the text says only what is.
    """
    return (
        f"{op}: {appended} appended to {path}, but the write timed out after that, "
        "so it may not be indexed. Do not repeat this write."
    )


class TimedOutAfterAppendError(IndexingError):
    """``_mem_add_core``'s timeout after a durable append (#3621).

    Its own type so a caller that tracks its write (formation approval) can
    tell it from a failure that wrote nothing; ``detail`` restates it in the
    caller's own operation name.
    """

    def __init__(self, op: str, path: Path, appended: str) -> None:
        self.path = path
        self.appended = appended
        super().__init__(_timed_out_after_append(op, path, appended))

    def detail(self, op: str) -> str:
        return _timed_out_after_append(op, self.path, self.appended)


def _validate_idempotency_key(key: str) -> str | None:
    """Return an ``Error: ...`` string for an invalid idempotency key, else None.

    Over-long keys are rejected loudly rather than truncated: truncation could
    collide two distinct keys and silently drop a write, which is strictly
    worse than an error the caller can see and fix.
    """
    if not key.strip():
        return "Error: idempotency_key must be non-empty."
    if len(key) > MAX_IDEMPOTENCY_KEY_LENGTH:
        return (
            f"Error: idempotency_key too long "
            f"(max {MAX_IDEMPOTENCY_KEY_LENGTH} chars, got {len(key)})."
        )
    return None


async def _refusal_unless_key_held(
    app: AppContext,
    tool: str,
    key: str | None,
    refusal: str,
    *,
    effect_reported: bool = False,
) -> str:
    """A keyed write's answer for a refusal met before its idempotency claim (#3984).

    The refusals between the fast-path lookup and the claim come first so that
    a refusal never has to release a claim. The claim is also what tells a
    same-key call aimed at another file that the key is held, so the ledger is
    read again here: "in progress" while the key is pending, the replay once it
    completed, the refusal while it is free or its state cannot be read without
    waiting. ``effect_reported`` is for a refusal whose text is the only report
    of something it did (a preflight's hold): it follows the answer as ``Also:``,
    ahead of the replay marker, which stays last.

    A ledger read that fails raises, as the fast-path lookup's would: the
    caller then sees the store's own error (a superseded schema's restart
    instruction, say), not advice about the target file. For an
    ``effect_reported`` refusal the error is answered here instead, in the tool
    handler's words, with the refusal after it as ``Also:``, so what the
    preflight did is still reported.
    """
    if key is None:
        return refusal
    try:
        state, stored = await app.storage.idempotency_peek(tool, key)
    except Exception as exc:
        if not effect_reported:
            raise
        logger.error("idempotency ledger read failed after a preflight refusal", exc_info=True)
        return f"{public_error_reply(exc)}\n\nAlso: {refusal}"
    also = f"\n\nAlso: {refusal}" if effect_reported else ""
    if state == "completed":
        assert stored is not None  # completed rows always carry a result
        return stored + also + _REPLAY_MARKER
    if state == "pending":
        return _idempotency_in_progress_error(key) + also
    return refusal


async def _release_idempotency_claim(app: AppContext, tool: str, key: str) -> None:
    """Best-effort release of a won-but-failed claim so the key stays re-runnable.

    A release failure must not mask the write error that triggered it, so it is
    swallowed and logged.
    """
    try:
        await app.storage.idempotency_release(tool, key)
    except Exception:
        logger.warning("idempotency claim release failed for %s", tool, exc_info=True)


NS_RETARGET_EXHAUSTED_ERROR = f"Error: {_NS_RETARGET_EXHAUSTED}"


def _day_file_retarget(
    app: AppContext,
    *,
    target: Path,
    day_base: Path | None,
    layout: WriteLayout,
    effective_ns: str | None,
) -> Path | None:
    """Default file this write belongs in, if it is not ``target`` (issue #2005).

    Returns ``None`` when ``target`` is already right — including for every
    explicit ``file=`` target, which the caller chose and this never
    overrides (``day_base`` is ``None`` there).

    The day file's name depends on the namespace, but the namespace is only
    authoritative once resolved *inside* the lock (#1991), and the lock is
    keyed to the file. So the caller picks a file from a pre-lock guess,
    and this reports the disagreement so it can re-acquire on the right
    one instead of appending to a file named for someone else's namespace.

    The new file is judged where it resolves, like the first one (#2807):
    raises ``MemoryScopeError`` when it leaves ``day_base`` or its scope.
    """
    if day_base is None:
        return None
    desired = layout.target(day_base, effective_ns, app.config, scope=layout.scope)
    return desired if desired != target else None


async def _namespace_mix_refusal(
    app: AppContext,
    target: Path,
    effective_ns: str | None,
    *,
    allow_namespace_mix: bool,
    override_hint: str = "allow_namespace_mix=true",
) -> str | None:
    """Refusal message when appending would mix namespaces in ``target`` (#2005).

    ``index_file`` re-chunks the whole file and stamps one namespace on
    every chunk it rewrites, so an append that merges with an existing
    entry silently moves that entry into this write's namespace. Compare
    against what the engine will actually stamp — ``effective_ns`` may be
    ``None``, which the engine resolves through its namespace rules — so
    the guard does not fire on writes that agree with the file.
    """
    if allow_namespace_mix:
        return None
    from memtomem.memory_scope import namespace_mix_refusal

    err = await namespace_mix_refusal(
        index_engine=app.index_engine,
        storage=app.storage,
        target=target,
        effective_ns=effective_ns,
        override_hint=override_hint,
    )
    return f"Error: {err}" if err else None


async def _write_layout(
    app: AppContext, *, scope: str, project_root: Path | None, named: Path | None
) -> WriteLayout:
    """:func:`~memtomem.shared_entry.write_layout` for an add, before its guard.

    ``named`` is the explicit ``file=`` target, if there is one. Otherwise the
    project is ``project_root``, else the caller's, looked up as the default
    target's own resolution looks it up later. A lookup that fails here is left
    to that resolution, whose answer is the one the caller gets today.
    """
    from memtomem.memory_scope import project_tier_dir
    from memtomem.server.tools.search import _resolve_project_context_root
    from memtomem.shared_entry import write_layout

    path = named
    if path is None and scope == "project_shared":
        root = project_root
        if root is None:
            try:
                root = _resolve_project_context_root(app)
            except (OSError, RuntimeError, ValueError):
                root = None
        path = None if root is None else project_tier_dir("project_shared", root)
    return await write_layout(
        path,
        scope=scope,
        config=app.config,
        named_file=None if named is None else "file=",
    )


@asynccontextmanager
async def _locked_chunk(
    app: AppContext, uid: UUID, chunk_id: str, *, rewrite_guard: bool = True
) -> AsyncIterator[tuple[Chunk | None, ChunkFailure | None, bool]]:
    """Yield ``(chunk, None, cross_process_held)`` with the source file's L1+L2
    locks held and the chunk re-fetched fresh under them, or
    ``(None, failure, cross_process_held)``.

    ``rewrite_guard=False`` leaves out :func:`_scope_loss_refusal`, for a caller
    that may only remove the row and asks it itself before any rewrite.

    ``cross_process_held`` is ``False`` when the source's directory was gone and
    L2 degraded to its in-process layer (#2346). A caller that then writes bytes
    to the file would be splicing one nothing locked, so the two callers that
    rewrite the source refuse on it; ``mem_delete``'s row-only work does not.

    Three-step acquire (issues #1570, #1587):

    1. Fetch the chunk *unlocked* to learn its ``source_file`` — the lock key,
       which we can only get by reading the chunk.
    2. Acquire that file's in-process per-file lock (L1,
       ``get_memory_file_lock``) *and* its cross-process sidecar (L2,
       ``async_memory_file_lock``). L2 is held for the whole span, so a second
       MCP server, the CLI, or ``memory-migrate`` cannot mutate or move the
       file under us — this is what closes the cross-process hole #1570 left
       open. A chunk can outlive the directory its source lived in, and this
       span is reached for a *delete* as well as an edit, so L2 is taken
       through ``async_memory_file_lock``: on a vanished parent it holds the
       in-process layer alone rather than ``mkdir``-resurrecting the removed
       directory to lock a delete (#2346). L1 is held either way, so the
       degraded cell still has this server's own per-file exclusion.
    3. Re-fetch *under both locks* so ``start_line`` / ``end_line`` reflect any
       CRUD write that committed while we waited (chunk UUIDs are stable across
       incremental re-index, ADR-0005 and #1788).

    If ``memory-migrate`` grabbed L2 first and moved the file between the
    unlocked fetch and our re-fetch, the fresh chunk's ``source_file`` differs;
    re-key onto the new path and retry, bounded by ``_CHUNK_LOCK_MOVE_RETRIES``.
    A sidecar acquire that times out (another process holds it past the budget)
    surfaces a retryable error instead of blocking. Exactly one ``yield`` runs
    on every path so the ``@asynccontextmanager`` protocol holds.

    The ADR-0011 project boundary is applied at **both** fetches, and the
    second one is the one that decides (ADR-0036). Screening only the probe
    would be a check on a value that is then thrown away: ``memory-migrate``
    can re-scope a chunk into another project while we wait for L2, and the
    write would land on the fresh chunk the screen never saw. Out-of-boundary
    reports the same "not found" as a missing id — a caller must not be able
    to tell the two apart. A redaction hold (#2777) is screened at the same
    two fetches with the same answer: a write would re-index a file the guard
    refused, and a hold that commits while we wait is judged on the fresh row.
    """
    from memtomem.context._atomic import (
        _CRUD_SIDECAR_LOCK_BUDGET_S,
        async_memory_file_lock,
    )

    boundary = caller_boundary(app)
    chunk = await app.storage.get_chunk(uid, exclude_withheld=True)
    if chunk is None or not in_boundary(chunk, boundary):
        yield None, ChunkFailure.not_found(chunk_id), False
        return
    source_file = chunk.metadata.source_file
    stored = chunk.metadata
    for _ in range(_CHUNK_LOCK_MOVE_RETRIES):
        # Inside the loop, immediately before the acquire, and asked about
        # ``source_file`` — the path this iteration is about to lock. Acquiring
        # the sidecar creates ``.<name>.lock`` beside it with ``O_RDWR |
        # O_CREAT``: a file written into a directory a read-only root exists to
        # keep memtomem out of, for a request that is then refused anyway.
        #
        # Outside the loop this covered only the first candidate: a
        # ``memory-migrate`` re-scoping the chunk mid-span re-keys ``source_file``
        # below and the next iteration would lock the *new* path ungated. The
        # per-chunk gates in the tool bodies still decide the mutation itself;
        # this one only keeps a refusal from leaving a file behind.
        if app.index_engine.is_read_only_source(source_file):
            yield None, ChunkFailure(f"Error: {SOURCE_READ_ONLY_DETAIL}"), False
            return
        # Here for the same two reasons: no sidecar beside a file memtomem was
        # only asked to read, and each path the loop re-keys onto is judged.
        if not app.index_engine.is_managed_source(source_file, stored):
            yield None, ChunkFailure(f"Error: {UNMANAGED_SOURCE_DETAIL}"), False
            return
        key = AppContext.memory_file_lock_key(source_file)
        try:
            async with app.get_memory_file_lock(key):
                async with async_memory_file_lock(
                    source_file, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S
                ) as cross_process_held:
                    # Re-read on the writer under the locks. This row's scope decides
                    # the Gate-B check and its line range what the caller cuts (#3202).
                    try:
                        fresh = await app.storage.get_chunk(
                            uid, exclude_withheld=True, read_writer=True
                        )
                    except StorageError as exc:
                        if not is_writer_busy(exc):
                            raise
                        raise RetryableError(_WRITER_BUSY_NOTHING_CHANGED) from exc
                    if fresh is None or not in_boundary(fresh, boundary):
                        yield None, ChunkFailure.not_found(chunk_id), cross_process_held
                        return
                    if AppContext.memory_file_lock_key(fresh.metadata.source_file) == key:
                        refusal = (
                            await _scope_loss_refusal(app, fresh, chunk_id)
                            if rewrite_guard
                            else None
                        )
                        if refusal is not None:
                            yield None, ChunkFailure(refusal), cross_process_held
                            return
                        yield fresh, None, cross_process_held
                        return
                    # Moved out from under us (migrate re-scoped the chunk before
                    # we took L2): re-key onto the new path and retry there.
                    source_file = fresh.metadata.source_file
                    stored = fresh.metadata
        except TimeoutError:
            yield (
                None,
                ChunkFailure(
                    f"Error: chunk {chunk_id} source file is locked by another process "
                    "(migration in flight?); retry.",
                    "locked",
                ),
                False,
            )
            return
    yield (
        None,
        ChunkFailure(
            f"Error: chunk {chunk_id} source file is being moved concurrently; retry.", "moving"
        ),
        False,
    )


_WRITER_BUSY_NOTHING_CHANGED = "the store's writer is busy; nothing was changed. Retry."
# The rollback's index pass can store the restored lines under a new ID.
_WRITER_BUSY_ROLLED_BACK = (
    "the store's writer is busy; the removal was rolled back. "
    "Find the duplicate again, since its ID may have changed, then retry."
)


def _writer_busy_rolled_back(op: str) -> str:
    """:data:`_WRITER_BUSY_ROLLED_BACK` for ``mem_edit`` and ``mem_delete`` (#4648)."""
    return (
        f"the store's writer is busy; the {op} was rolled back. "
        "Search for the chunk again, since its ID may have changed, then retry."
    )


async def _source_rows(app: AppContext, chunk: Chunk) -> list[Chunk]:
    """Every row of ``chunk``'s source; inside ``transaction()`` this reads the writer."""
    return await app.storage.list_chunks_by_source(
        chunk.metadata.source_file, limit=None, as_stored=True
    )


def _equal_rows(rows: list[Chunk], chunk: Chunk) -> int:
    return sum(row.content_hash == chunk.content_hash for row in rows)


@asynccontextmanager
async def _gated_delete_transaction(app: AppContext) -> AsyncIterator[None]:
    """One writer transaction for a bulk delete's Gate-B probe and the delete itself.

    Nothing can commit while the body holds the writer, so the scopes the probe
    reads on that connection are the rows the delete removes (#3202).
    Waits up to ``WRITER_WAIT_S`` for another task's transaction. A
    busy writer, here or in another process, is a retryable refusal; the
    transaction rolls back on it, so nothing was deleted.
    """
    try:
        async with app.storage.transaction(wait=WRITER_WAIT_S):
            yield
    except StorageError as exc:
        if not is_writer_busy(exc):
            raise
        raise RetryableError(_WRITER_BUSY_NOTHING_CHANGED) from exc


async def _scope_loss_refusal(app: AppContext, chunk: Chunk, chunk_id: str) -> str | None:
    """Refuse a rewrite that would re-index project memory as another scope or project.

    Edit and delete rewrite the chunk's file and re-index all of it, and the
    re-index classifies by path against the tiers registered *now*. A row
    stored as ``project_local`` whose tier was unregistered since would come
    back as ``user``, readable from every project (#2920). A key that became a
    symlink would send the write into another file (#2923). Judged by the
    engine, under the locks the rewrite holds; the re-index holds the source
    rather than rewrite it if the registry changes after this check. The check
    reads the store's writer, and nothing is written yet when that is busy
    (#4648).
    """
    try:
        detail = await app.index_engine.rewrite_refusal(
            str(chunk.metadata.source_file), op=f"chunk {chunk_id} rewrite", surface="mcp"
        )
    except StorageError as exc:
        if not is_writer_busy(exc):
            raise
        raise RetryableError(_WRITER_BUSY_NOTHING_CHANGED) from exc
    return None if detail is None else f"Error: {detail}"


async def _flag_imprecise_write(
    app: AppContext, session_id: str | None, stats: IndexingStats, *, appended: bool = True
) -> None:
    """Mark the session when an append's own record may not be exact.

    The record names :func:`~memtomem.server.tools._provenance.written_chunk_ids`:
    the chunks the indexer attributed to the append when it could
    (``appended_attribution`` ``exact`` or ``merged``, #3292/#3315), the
    whole file's ``new_chunk_ids`` otherwise. The cases below each leave
    that record describing something other than "exactly what this call
    contributed", or leave earlier records of the session in doubt.

    ``appended_attribution`` is ``merged``. A chunk the append touches
    starts before it: a short entry merged into the section before it, or
    an entry that continues a section in the same chunk. That chunk holds
    text from outside this call's append, whether the earlier text was
    indexed (its old chunk is deleted) or still pending (nothing is
    deleted, so the rule below does not see it).

    ``deleted_chunks`` is non-zero. An append re-indexes the whole file,
    and the chunker merges adjacent small sections — so appending under a
    heading another session already wrote to produces one chunk holding
    both texts, with a new id, and the old chunk deleted. That case is
    also ``merged``, but this rule stays for every attribution: a deletion
    says the re-index rewrote text outside this call's append, and an id
    an earlier event recorded can survive such a rewrite holding other
    text (content-hash reuse keeps the id across a heading rename, #3333),
    which an ``exact`` attribution of this append says nothing about. A
    pure append to fresh material deletes nothing, which is what makes
    this a precise signal rather than a blanket one.

    ``errors`` is non-empty. Indexing reports some failures by returning
    them rather than raising — an embedding failure typically comes back
    as an error with zero new ids. The file is already durable at that
    point, so the content exists, will be picked up by the watcher later,
    and belongs to no event. Only the raising path was handled before.

    ``excluded_files`` is non-zero. An exclusion installed between the
    append and its re-index made the engine skip the file: the entry is on
    disk with no new ids, and ``record_write_provenance`` records nothing
    for an empty list (#3165). ``relinked_files`` is the same shape: the file
    was replaced by a symlink between the append and its re-index, which held
    it instead of indexing the link's target (#3289). ``appended`` is false
    for a batch whose entries were all empty: it wrote nothing, so there is
    nothing missing from the record.
    """
    if (
        stats.appended_attribution == "merged"
        or stats.deleted_chunks
        or stats.errors
        or ((stats.excluded_files or stats.relinked_files) and appended)
    ):
        await mark_provenance_incomplete(app, session_id)


def _entry_chunks_line(stats: IndexingStats) -> str:
    """The ``- Entry chunks:`` line of a ``mem_add`` result (#3400).

    ``- Chunks indexed`` is the whole file's upsert count, so it cannot say
    whether the appended entry stayed in one chunk. This line can: it counts
    the indexed chunks the entry's lines fall in, ``appended_chunk_ids``
    (#3292), including a chunk that kept an existing id by content hash. The
    count is by span, not by content, so a whitespace-only fragment inside the
    entry counts too. It describes the file as this write indexed it; a later
    write to the file can chunk the entry differently.

    * ``exact``: the number alone. Every counted chunk holds only appended text.
    * ``merged``: the number, and that the first chunk also holds text from
      before the entry (a short entry merged into the previous section, or an
      entry header that lands in that section's chunk, which counts even when
      the entry's body stays in one chunk of its own).
    * ``unverified``: ``unknown``. The spans cannot say what a chunk holds
      (overlap, a masked projection, a chunker other than Markdown), or the
      file was not the text this call wrote.
    * The index pass did not leave the file's chunks current (``current_files``
      is 0: an exclusion, a relink, an embedding failure, a suffix with no
      chunker, a size or binary skip, any hold). Older rows can remain, a
      reused entry chunk among them, so this is ``unknown``, not 0.

    The number comes first, so a reader can match ``Entry chunks: (\\d+)``.
    """
    if not stats.current_files:
        return "- Entry chunks: unknown (this write did not index the file)"
    count = len(stats.appended_chunk_ids)
    if stats.appended_attribution == "exact":
        return f"- Entry chunks: {count}"
    if stats.appended_attribution == "merged":
        return f"- Entry chunks: {count} (shares its first chunk with text before the entry)"
    return "- Entry chunks: unknown"


async def _preflight_refusal(
    app: AppContext, path: Path, *, op: str, needs_valve: bool
) -> tuple[str | None, JudgedSource]:
    """:func:`~memtomem.tools.memory_mutation.preflight_refusal`, dropping warmed
    queries when a refusal held the file."""
    from memtomem.tools.memory_mutation import preflight_refusal

    refusal, judged = await preflight_refusal(
        app.index_engine, path, op=op, needs_valve=needs_valve, surface="mcp"
    )
    if refusal is not None:
        app.search_pipeline.invalidate_cache()
    return refusal, judged


async def _changed_append_refusal(
    app: AppContext, path: Path, judged: JudgedSource, *, op: str
) -> str:
    """:func:`~memtomem.tools.memory_mutation.refuse_changed_append`, dropping warmed
    queries the way a preflight refusal does."""
    from memtomem.tools.memory_mutation import refuse_changed_append

    refusal = await refuse_changed_append(app.index_engine, path, judged, op=op)
    app.search_pipeline.invalidate_cache()
    return refusal


def _rewrite_notices(op: str, stats: IndexingStats, source_file: Path) -> tuple[str, ...]:
    """The lines a completed rewrite adds when its re-index did not index the file."""
    notices = []
    if stats.relinked_files:
        notices.append(relinked_after_write_notice(op, str(source_file)))
    if stats.scope_held:
        notices.append(scope_held_notice(op))
    if stats.excluded_files:
        notices.append(excluded_after_write_notice(op))
    return tuple(notices)


def _mcp_bullets(notices: tuple[str, ...]) -> str:
    return "".join(f"\n- {notice}" for notice in notices)


def _unwritten_refusal(exc: Exception, op: str) -> str | None:
    """The answer for a rewrite refused before it wrote a byte, or ``None`` for another failure.

    Nothing is restored or re-indexed after one of these. Restoring the pre-image
    would overwrite what another writer put there, and a re-index could erase the
    stale row and bless an unrelated replacement.
    """
    from memtomem.indexing.engine import PrivacyRejection

    if isinstance(exc, EditBaseMismatchError):
        # Hand back what the span holds, so one retry against the source text
        # can succeed.
        return edit_base_mismatch_message(exc)
    if isinstance(exc, OpenFenceEditError):
        # (#3633, #3669)
        refusal = open_fence_delete_refusal if op == "delete" else open_fence_edit_refusal
        return f"Error: {refusal(exc.run)}"
    if isinstance(exc, NonLfLineBreakError):
        # Ahead of its base class: a reindex alone cannot clear it (#3713).
        return f"Error: {non_lf_line_break_refusal(exc.separators, exc.line)}"
    if isinstance(exc, StaleSourceProvenanceError):
        return f"Error: {STALE_SOURCE_PROVENANCE_DETAIL}"
    if isinstance(exc, RewriteRefusedError):
        # At the rewrite's own read or before its write (#3843, #3985).
        return f"Error: {exc}"
    if isinstance(exc, PrivacyRejection) and exc.mutation_outcome == "not_written":
        # An entry's replacement is judged before anything is written.
        return exc.mutation_detail(f"mem_{op}", outcome="not_written", surface="mcp")
    return None


async def _mutate_file_and_reindex(
    app: AppContext,
    source_file: Path,
    mutate: Callable[[PreImage], Rewrite | None] | None,
    op: str,
    *,
    force_unsafe: bool = False,
    stored: ChunkMetadata | None = None,
    postcheck: _Postcheck | None = None,
    verify_removed: Chunk | None = None,
    replacement: EntryReplacement | None = None,
) -> tuple[IndexingStats | None, ChunkFailure | None]:
    """Backup-read → ``mutate`` → incremental re-index, rolling back on failure.

    ``mutate=None`` is for a chunk stored ``source_read_only`` (#3793): every
    gate below runs as for a write, and in place of the write
    :func:`~memtomem.tools.memory_writer.explain_read_only_span` checks the
    pre-image the preflight judged for a line break other than LF: the answer
    names that repair when it finds one and is the read-only refusal otherwise.
    It writes nothing, so it runs before the rollback region, and the answer is
    always an error.

    Shared tail of ``mem_edit`` and ``mem_delete``'s chunk branch so the
    rollback contract lives in exactly one place. The caller MUST hold the
    file's L1 *and* L2 locks (via ``_locked_chunk``): under them, no other
    CRUD writer — in this process or any other, and no ``memory-migrate`` —
    can commit between the backup read and the restore, so putting the
    pre-image back reverts only this call's own mutation. Because L2 is
    already held, both ``index_file`` calls pass ``lock_held=True`` to skip
    the nested sidecar acquire that would otherwise self-deadlock (#1587).

    "L2" is the full sidecar here. ``_locked_chunk`` can also hold the
    degraded form on a source whose directory is gone (#2346), which excludes
    only this process — but it refuses to yield when that directory returns,
    and a source that is still absent fails the pre-image read below before
    any of this runs. So a span that reaches this function holds the flock.

    What those locks do *not* bind is an external mutation of the data file —
    an ``rm``, an ``mv``, an editor saving via rename (``indexing/engine.py``
    states the same limit). So the restore is
    :func:`~memtomem.tools.memory_writer.restore_pre_image_quietly`, which
    never creates and never raises: it will not resurrect a file somebody
    deleted while this ran, and its own failure is logged under the body's
    exception rather than over it (#2347, the rule #2229 set on the lock's
    release path). Only a ``restored`` outcome leaves the pre-state the caller
    assumed, so only that one re-raises a ``RetryableError``. A busy writer is
    retryable only when the rollback's index pass also says the file's rows are
    current and the restored file is still the one there (#4648).

    ``mutate`` receives the pre-image so its own write can be refused on that
    same identity (#2367) — the forward twin of the rule above, since a plain
    write recreates a removed source just as a plain restore did. A refusal is
    reported through the same vocabulary and takes no restore: it wrote nothing.

    Before ``mutate`` runs, the engine judges the file as it stands
    (:meth:`~memtomem.indexing.engine.IndexEngine.preflight_mutation`). A file
    whose content may not be indexed is refused untouched, and held: the
    re-index after the write would judge the whole file and refuse it anyway,
    and the caller's ingress scanned only its own ``new_content``.
    ``force_unsafe`` is the caller's valve, already decided at its ingress; it
    reaches the re-index only when the preflight found nothing flagged or
    masked, so it covers this write and nothing else.

    ``stored`` is the metadata of the chunk ``source_file`` came from, for
    :meth:`~memtomem.indexing.engine.IndexEngine.is_managed_source`.

    ``replacement`` does the change of an entry file instead of ``mutate``
    (ADR-0051), after every gate and on the same pre-image. It has its own
    answers and nothing is rolled back for it. ``postcheck`` is not for it:
    ``mem_dedup_remove`` refuses such a file.

    For checked duplicate removal, ``verify_removed`` is the row that must
    disappear before the rewrite commits. Its ID alone cannot tell: the indexer
    matches equal chunks by content, so an equal section left in the file can
    take the ID over. The removal failed only if the ID is still there and the
    source holds as many rows with that content as before. A deliberate hold
    keeps rows and has its own notice.

    Returns ``(stats, None)`` on success or ``(None, error_message)`` after
    a refusal or a rollback; ``op`` ("edit"/"delete") only shapes the messages.
    """
    # Before any write: a source indexing now skips would take the mutation and
    # then re-index to zeroed stats, leaving the old chunks searchable (#2488).
    from memtomem.indexing.engine import PrivacyRejection
    from memtomem.tools.memory_mutation import rewrite_valve_text

    if app.index_engine.is_excluded(source_file):
        return None, ChunkFailure(f"Error: {EXCLUDED_SOURCE_DETAIL}")
    # Likewise before any write, and asked of the config rather than the stored
    # ``source_read_only``: the per-chunk gates in ``mem_edit`` / ``mem_delete``
    # cannot speak for a file indexed before its root was declared read-only,
    # whose chunks still carry the flag unset.
    if app.index_engine.is_read_only_source(source_file):
        return None, ChunkFailure(f"Error: {SOURCE_READ_ONLY_DETAIL}")
    # The writer's own copy of the check ``_locked_chunk`` makes before it
    # locks, so a caller that reaches this function another way still refuses.
    if not app.index_engine.is_managed_source(source_file, stored):
        return None, ChunkFailure(f"Error: {UNMANAGED_SOURCE_DETAIL}")
    # Spanned from before the awaits below: a session that ends during the
    # re-index would otherwise lose the flag, and one that starts would
    # inherit a mutation that happened in its predecessor.
    async with untracked_write(app) as provenance_session_id:
        try:
            pre_image, source_path = await asyncio.to_thread(read_bound_pre_image, source_file)
        except FileNotFoundError:
            # A missing source stays visible under ``retain_missing_dirs`` (#2833);
            # nothing has been read or written yet.
            return None, ChunkFailure(f"Error: {SOURCE_MISSING_DETAIL}")
        except SourcePathChangedError:
            # A directory on the key's path replaced since ``rewrite_refusal``
            # checked it: nothing it led to is judged or held (#3806). Ahead of the
            # read-only arm, as ``rewrite_refusal`` answers a relink ahead of it.
            return None, ChunkFailure(
                f"Error: {path_changed_detail(source_file.name, op=f'mem_{op}')}"
            )
        except OSError as exc:
            # A chunk stored read-only whose source cannot be read is refused as
            # it was before it was diagnosed (#3793); a write still raises.
            if mutate is None:
                return None, ChunkFailure(f"Error: {SOURCE_READ_ONLY_DETAIL}")
            if isinstance(exc, UnsupportedSourceError):
                return None, ChunkFailure(f"Error: {exc}")
            raise
        preflight = await asyncio.to_thread(
            app.index_engine.preflight_mutation,
            source_file,
            pre_image.data,
            source_path=source_path,
        )
        if preflight.rejection is not None:
            rejection = await app.index_engine.refuse_mutation(source_file, preflight)
            # Holding hides the file's older chunks from search, session entity
            # derivation, and summary provenance, so a held source invalidates the
            # captured session's completeness just like a completed rewrite (#3941).
            if rejection.held:
                await flag_untracked_write(app, provenance_session_id)
            app.search_pipeline.invalidate_cache()
            return None, ChunkFailure(
                rejection.mutation_detail(f"mem_{op}", outcome="not_written", surface="mcp")
            )
        if preflight.relinked:
            if await app.index_engine.hold_relinked_mutation(source_file, preflight):
                await flag_untracked_write(app, provenance_session_id)
        blocker = preflight.blocker(f"mem_{op}", source_file.name, needs_valve=force_unsafe)
        if blocker is not None:
            return None, ChunkFailure(blocker)
        if mutate is None:
            try:
                await asyncio.to_thread(explain_read_only_span, pre_image.data)
            except NonLfLineBreakError as exc:
                return None, ChunkFailure(
                    f"Error: {non_lf_line_break_refusal(exc.separators, exc.line)}"
                )
            except StoredReadOnlyError:
                return None, ChunkFailure(f"Error: {SOURCE_READ_ONLY_DETAIL}")
            raise AssertionError("explain_read_only_span returned")
        copies_before = 0
        if verify_removed is not None:
            async with _gated_delete_transaction(app):
                copies_before = _equal_rows(await _source_rows(app, verify_removed), verify_removed)
        mutation_completed = False
        cancelled = None
        if replacement is not None:
            try:
                return await replacement.run(pre_image, source_path), None
            except SourceChangedError as exc:
                return None, ChunkFailure(f"Error: {exc}")
            except Exception as exc:
                refusal = _unwritten_refusal(exc, op)
                if refusal is None:
                    raise
                return None, ChunkFailure(refusal)
            finally:
                if replacement.changed:
                    app.search_pipeline.invalidate_cache()
                    with anyio.CancelScope(shield=True):
                        await flag_untracked_write(app, provenance_session_id)
        try:
            written, cancelled = await settle_thread_write("memory rewrite", mutate, pre_image)
            mutation_completed = True
            if postcheck is not None:
                # The deletion is provisional until the keeper passes again.
                # Even cancellation during the write or check must go through
                # the identity-checked restore before leaving the locks.
                if cancelled is None:
                    try:
                        await postcheck()
                    except asyncio.CancelledError as cancel:
                        cancelled = cancel
                if cancelled is not None:
                    raise IndexingError("post-write check cancelled") from cancelled
                postcheck = None
            if cancelled is not None:
                # The rewrite already landed on disk without re-indexing: drop
                # warmed results and mark the session incomplete while still
                # holding the file locks (#4038).
                app.search_pipeline.invalidate_cache()
                with anyio.CancelScope(shield=True):
                    await flag_untracked_write(app, provenance_session_id)
                raise cancelled
            # The valve covers this edit only: bound to the judged file plus the
            # edit, and not forwarded when the rewrite read something else.
            valve_text = rewrite_valve_text(pre_image.data, written) if force_unsafe else None
            # The exclusion check above ran before several awaits, and
            # ``exclude_patterns`` is runtime-mutable: one installed since would
            # make the engine skip the file and leave the pre-edit chunks beside
            # the new bytes. The purge judges it again under the locks (#3163).
            # A path that stopped holding the rewritten file since the write,
            # which the caller's relinked-key refusal (#2923) could not see, is
            # held rather than indexed as this edit (#3172). The engine reads the
            # file the rewrite went through, by identity, or nothing (#3320).
            stats = await app.index_engine.index_file(
                source_file,
                ingress_guarded=True,
                force_unsafe=valve_text is not None,
                valve_text=valve_text,
                lock_held=True,
                purge_if_excluded=True,
                written_source=WrittenSource(source_path, pre_image.identity),
            )
            # index_file may report errors or do no work without raising.
            # Verify under the same locks while the pre-image is still available.
            if verify_removed is not None and not stats.scope_held and not stats.relinked_files:
                async with app.storage.transaction(wait=WRITER_WAIT_S):
                    rows = await _source_rows(app, verify_removed)
                if (
                    any(row.id == verify_removed.id for row in rows)
                    and _equal_rows(rows, verify_removed) >= copies_before
                ):
                    raise IndexingError("The duplicate is still in the index after re-indexing.")
            app.search_pipeline.invalidate_cache()
            await flag_untracked_write(app, provenance_session_id)
            return stats, None
        except Exception as exc:
            if not mutation_completed and (refusal := _unwritten_refusal(exc, op)) is not None:
                return None, ChunkFailure(refusal)
            if isinstance(exc, SourceChangedError) and not mutation_completed:
                # The write refused before putting a byte on disk (#2367), so there
                # is nothing of ours to undo — and restoring anyway would be the
                # resurrection the refusal exists to prevent: where the filesystem
                # cannot answer identity the restore proceeds on existence alone,
                # so a file that reappeared in between would be overwritten with
                # the pre-image of a write that never happened.
                # Both halves of the condition are load-bearing. The type says
                # a write refused; the completion flag says it was *this* span's
                # write. This handler also covers the re-index (and, on the MCP
                # twin, the cache and provenance work after it), so a
                # ``SourceChangedError`` surfacing from a later stage names a
                # mutation that already landed and must still be rolled back.
                outcome = exc.outcome
            else:
                outcome, restore_cancelled = await drain_thread_write(
                    "memory rewrite rollback", restore_pre_image_quietly, source_file, pre_image
                )
                if mutation_completed and postcheck is not None:
                    # The index still describes the pre-image. Reindexing a
                    # clean restore here would disturb its receipt (#3425).
                    restore_cancelled = cancelled or restore_cancelled
                    if restore_cancelled is None and outcome is RestoreOutcome.restored:
                        app.search_pipeline.invalidate_cache()
                        if isinstance(exc, RetryableError):
                            raise
                        return None, ChunkFailure(
                            _rollback_error(op, source_file, exc, outcome, reconciled=True), outcome
                        )
                if restore_cancelled is not None:
                    app.search_pipeline.invalidate_cache()
                    with anyio.CancelScope(shield=True):
                        await flag_untracked_write(app, provenance_session_id)
                    raise restore_cancelled
            # Past the refusals above, this span's write may have landed and been
            # partly indexed, and every arm below answers with a reply rather than
            # a raise: flag before the reply hides the failure from the span (#3895).
            await flag_untracked_write(app, provenance_session_id)
            if isinstance(exc, PrivacyRejection):
                # The result of this write may not be indexed. The pre-image passed
                # the preflight and its chunks are the ones in the store, so there
                # is nothing to re-index: doing so would only lift the hold the
                # refusal just placed while ``exc.held`` still reported it.
                # Worded as the web twin words it (``mutate_source_and_reindex``):
                # what the restore did, what the hold did, and the remedy.
                from memtomem.tools.memory_mutation import outcome_after_restore

                app.search_pipeline.invalidate_cache()
                detail = exc.mutation_detail(
                    f"mem_{op}", outcome=outcome_after_restore(outcome), surface="mcp"
                )
                return None, ChunkFailure(detail, outcome)
            reconciled = True
            indexed = False
            held = False
            try:
                rollback_stats = await app.index_engine.index_file(
                    source_file, ingress_guarded=True, lock_held=True
                )
            except Exception:
                reconciled = False
                logger.warning("Rollback re-index also failed", exc_info=True)
            else:
                # A re-index that returns is not a re-index that reconciled. It
                # reports per-file trouble in ``stats.errors`` instead of raising,
                # so reading only the exception would call an oversized or
                # unreadable replacement a clean reconcile.
                reconciled = not rollback_stats.errors
                # Only this count says the restored file's rows are current: a
                # file that could not be read reports no error (#3168).
                indexed = reconciled and rollback_stats.current_files == 1
            if outcome is RestoreOutcome.source_removed and reconciled:
                # A clean return is not proof of a purge. Missing sources now keep
                # their chunks under a visibility hold; verify whether rows were
                # removed or held before telling the caller what happened.
                try:
                    rows = await app.storage.list_chunks_by_source(source_file.resolve())
                    if rows:
                        held = await app.storage.is_source_held(source_file)
                        reconciled = held
                except Exception:
                    # This check runs inside the rollback handler, so it lives under
                    # the same rule as the restore beside it (#2347): a cleanup step
                    # that fails must not become the exception the caller sees, and
                    # must not skip the cache invalidation below. An unanswerable
                    # question is reported as unreconciled rather than as a purge.
                    reconciled = False
                    logger.warning("Rollback index check failed for %s", source_file, exc_info=True)
            app.search_pipeline.invalidate_cache()
            logger.error(
                "mem_%s rollback after indexing failure (restore: %s): %s",
                op,
                outcome,
                exc,
                exc_info=True,
            )
            # A held writer: met by the index pass or by a check after it (#4648).
            writer_busy = is_writer_busy(exc)
            # The pass indexed the file it found, which another program can have
            # changed or replaced since the restore.
            confirmed = (
                writer_busy
                and outcome is RestoreOutcome.restored
                and indexed
                and await asyncio.to_thread(holds_pre_image, source_path, pre_image)
            )
            if outcome is RestoreOutcome.restored and (
                not confirmed if writer_busy else verify_removed is not None and not reconciled
            ):
                return None, ChunkFailure(
                    "Error: the source file was restored, but the index may be out of date. "
                    "Reindex the source before retrying.",
                    "index_unconfirmed",
                )
            if outcome is RestoreOutcome.restored and writer_busy:
                raise RetryableError(
                    _WRITER_BUSY_ROLLED_BACK
                    if verify_removed is not None
                    else _writer_busy_rolled_back(op)
                ) from exc
            if outcome is RestoreOutcome.restored and isinstance(exc, RetryableError):
                # Rolled back cleanly, and the cause was transient — re-raise so
                # ``tool_handler`` labels it ``Error (retryable):``. Flattening it
                # into the generic string here would tell the caller a transient
                # store failure was a permanent one, and a retry is exactly the
                # right response to it.
                #
                # Gated on the outcome (#2347, #4057): "retryable" is a claim that the
                # pre-state is back. Where the source was removed, replaced, restored
                # without identity verification, or the restore failed, a retry answers
                # something unrelated — "not found", or #2346's degraded refusal — and
                # the caller never learns what actually happened to its file. Those say
                # so in the result string.
                raise
            detail = _rollback_error(
                op, source_file, exc, outcome, reconciled=reconciled, held=held
            )
            return None, ChunkFailure(detail, outcome)


_UNRESOLVED_SPELLING_ERROR = (
    "Error: file= must be spelled as the path it resolves to, with no symbolic link, "
    "junction or '..' on it; nothing was written. Spell the target directly."
)
_UNRESOLVABLE_FILE_ERROR = "Error: file= could not be resolved; nothing was written."
_UNRESOLVABLE_ROOTS_ERROR = (
    "Error: a configured memory directory could not be resolved; nothing was written."
)
_TIER_MISMATCH_ERROR = (
    "Error: file= lies in a memory tier other than the one its path would be indexed as, so "
    "the gates and later edits would disagree about it; nothing was written. A path spelled "
    "in another case or Unicode form than its tier's registration, or a tier registered "
    "inside another tier, can cause this."
)
_UNREGISTERED_TIER_ERROR = (
    "Error: file= is shaped as a project memory tier, but no registered tier directory owns "
    "it, so its tier is unknown; nothing was written. indexing.project_memory_dirs takes a "
    "tier's own <project>/.memtomem/memories or memories.local directory, or a subdirectory "
    "of it that contains file=; a project directory listed there is not a tier."
)
_UNKNOWN_TIER_ERROR = (
    "Error: could not tell which memory tier file= is in; nothing was written. Spell the "
    "target as its tier is registered, and check indexing.project_memory_dirs."
)


def _same_spelling(spelled: PurePath, resolved: PurePath) -> bool:
    """Whether ``resolved`` is ``spelled`` component for component, case kept.

    ``PureWindowsPath`` equality folds case, so the parts are compared as
    strings instead. Only a drive letter's case is let go: Windows answers it
    either way and it names the same volume. A UNC drive (server and share) is
    compared as spelled.
    """

    def drive(p: PurePath) -> str:
        d = p.drive
        return d.casefold() if len(d) == 2 and d[1] == ":" else d

    def rest(p: PurePath) -> tuple[str, ...]:
        return p.parts[1:] if p.anchor else p.parts

    return (
        drive(spelled) == drive(resolved)
        and spelled.root == resolved.root
        and rest(spelled) == rest(resolved)
    )


def _validate_path(
    path_str: str,
    memory_dirs: list,
    project_memory_dirs: list | None = None,
    *,
    scope: TargetScope = "user",
    project_root: Path | None = None,
    require_resolved_spelling: bool = False,
) -> tuple[Path | None, str | None]:
    """Validate and resolve a user-supplied path.

    Relative paths default to the first user-tier ``memory_dir``. When
    the caller passes an explicit project-tier ``scope`` together with a
    ``project_root``, relative paths instead resolve under the matching
    project tier (``<project_root>/.memtomem/memories[.local]``) so the
    explicit scope kwarg is honoured (ADR-0011 PR-D round 8). Absolute
    paths must live under one of ``memory_dirs`` or
    ``project_memory_dirs``.

    Without the scope/project_root override the function preserves its
    historical behaviour for unmodified callers (e.g. ``mem_delete``
    which never accepts a scope kwarg).

    ``require_resolved_spelling`` is for a path a write goes to (#3631): the
    path must already be the one it resolves to — the base it is joined to,
    which is resolved, plus ``path_str``, or ``path_str`` itself when absolute.
    A link, junction or ``..`` anywhere on it is refused, wherever the link
    sits and wherever it points: a link inside one project's checkout would
    otherwise carry the write into another project's registered tier, and
    deciding whose link it is takes the whole chain. ``~``, ``.`` components
    and repeated separators are accepted (except exactly two leading ones on
    POSIX, which name a different root), as is the drive letter's case on
    Windows; nothing else is normalised. An error names no path: the
    caller's spelling may lead into another project.

    Returns (resolved_path, None) on success, or (None, error_message)
    on failure.
    """
    if require_resolved_spelling:
        try:
            raw = Path(path_str).expanduser()
        except (OSError, RuntimeError, ValueError):
            return None, _UNRESOLVABLE_FILE_ERROR
        # ``name`` rather than ``parts``: ``/``, ``C:\`` and the drive-relative
        # ``C:`` / ``C:.`` have parts but no name, and the last two joined to the
        # base are the base itself.
        if not raw.name:
            return None, "Error: file= names no file; nothing was written."
        if ".." in raw.parts:
            return None, _UNRESOLVED_SPELLING_ERROR
    else:
        raw = Path(path_str).expanduser()
    try:
        user_bases = [Path(d).expanduser().resolve() for d in memory_dirs]
        project_bases = [Path(d).expanduser().resolve() for d in (project_memory_dirs or [])]
    except (OSError, RuntimeError, ValueError):
        if not require_resolved_spelling:
            raise
        # A configured directory that became a symlink loop raises with its
        # absolute path, which may be another project's.
        return None, _UNRESOLVABLE_ROOTS_ERROR
    bases = user_bases + project_bases

    spelled: Path
    if raw.is_absolute():
        spelled = raw
    elif scope in ("project_shared", "project_local"):
        # ADR-0011 PR-D round 8 — explicit project-tier scope on a
        # relative path: resolve under the requested tier base instead
        # of ``user_bases[0]``. Without this branch ``classify_scope``
        # downstream would see a user-tier path and silently flip the
        # effective scope back to ``user``, dropping the caller's
        # explicit project-scope intent.
        if project_root is None:
            return (
                None,
                (
                    f"Error: scope='{scope}' with a relative file path "
                    "requires a registered project context "
                    "(no project_memory_dirs entry covers the current cwd)."
                ),
            )
        from memtomem.memory_scope import (
            MemoryScopeError,
            resolve_project_tier_write_dir,
        )

        try:
            # ``user_base`` is unused for project tiers — don't index a
            # possibly-empty ``memory_dirs`` here (#1768). A linked tier is
            # refused: its target may be another project's registered tier,
            # which the root check below would accept (#3623).
            base = resolve_project_tier_write_dir(scope, project_root)
        except MemoryScopeError as exc:
            return None, f"Error: {exc}"
        spelled = base / raw
    else:
        # Resolve relative paths against the first user-tier memory_dir.
        # Project-tier roots are absolute-only; mixing them in here would
        # surprise existing callers that pass plain filenames.
        if not user_bases:
            from memtomem.memory_scope import EMPTY_MEMORY_DIRS_ERROR

            return None, f"Error: {EMPTY_MEMORY_DIRS_ERROR}"
        spelled = user_bases[0] / raw

    if require_resolved_spelling:
        # Python 3.13's non-strict ``resolve()`` returns a symlink loop as
        # spelled (3.12 raises), so equal spellings alone do not prove that no
        # link was on the way: each entry of the result is asked as well, the
        # result and its parents as they are (rebuilding a prefix from its
        # parts can re-read a Windows ``a:b`` component as a drive). An entry
        # that cannot be inspected counts as a link.
        try:
            target = spelled.resolve()
            relinked = not _same_spelling(spelled, target) or any(
                entry_is_link(entry) for entry in (target, *target.parents[:-1])
            )
        except (OSError, RuntimeError, ValueError):
            return None, _UNRESOLVABLE_FILE_ERROR
        if relinked:
            return None, _UNRESOLVED_SPELLING_ERROR
    else:
        target = spelled.resolve()

    if not any(target.is_relative_to(b) for b in bases):
        return None, "Error: path is outside configured memory directories."

    return target, None


def _judge_explicit_file(
    app: AppContext,
    file: str,
    scope: TargetScope,
    project_root_override: Path | None = None,
) -> tuple[Path, TargetScope, Path | None] | str:
    """Where an explicit ``file=`` is written, and the scope its tier gives it.

    Returns ``(target, scope, project_root)``, the last two read from the target,
    or an error message. The caller's ``scope`` picks the base of a relative path
    (ADR-0011 PR-D round 8); for a project tier that base comes from
    ``project_root_override``, else the project context, which is looked up first
    for an absolute path too.

    The unbound context lookup, and the classification of a project-shaped
    target, resolve registered project directories themselves. Python 3.12 raises on one that became a
    symlink loop, naming its absolute path, which may be another project's
    (#3831), so the write is refused instead. It is not given a ``None`` context:
    which project the caller is in is unknown then.
    """
    from memtomem.config import classify_scope
    from memtomem.server.tools.search import _resolve_project_context_root

    pmdirs = app.config.indexing.project_memory_dirs
    project_root: Path | None = None
    if scope in ("project_shared", "project_local"):
        project_root = project_root_override
        if project_root is None:
            try:
                project_root = _resolve_project_context_root(app)
            except (OSError, RuntimeError, ValueError):
                return _UNRESOLVABLE_ROOTS_ERROR
    target, err = _validate_path(
        file,
        app.config.indexing.memory_dirs,
        pmdirs,
        scope=scope,
        project_root=project_root,
        require_resolved_spelling=True,
    )
    if err:
        return err
    assert target is not None
    try:
        inferred_scope, inferred_root = classify_scope(target, pmdirs)
    except (OSError, RuntimeError, ValueError):
        return _UNRESOLVABLE_ROOTS_ERROR
    # The tier inferred from the spelling must also be the tier whose
    # directory owns the target (#3268): another case or Unicode form of a
    # registered tier, or a shared tier registered inside a local one, is
    # spelled as one tier and stored in another.
    from memtomem.integrations.langgraph import (
        TargetTierUnknown,
        TierWouldNotRoundTrip,
        UnregisteredProjectTarget,
        resolve_target_scope,
    )

    try:
        resolve_target_scope(target, app.config.indexing.memory_dirs, pmdirs)
    except TierWouldNotRoundTrip:
        # The refusal states the disagreement, not its cause: which spelling or
        # registration would resolve it is not something this check proves.
        return _TIER_MISMATCH_ERROR
    except UnregisteredProjectTarget:
        return _UNREGISTERED_TIER_ERROR
    except TargetTierUnknown:
        return _UNKNOWN_TIER_ERROR
    return target, cast(TargetScope, inferred_scope), inferred_root


#: Why the rest of a batch is not saved when its repository's setup changed.
_BATCH_STOPPED = (
    ".memtomem/shared-memory.json changed while the batch was saved, so the repository keeps "
    "shared memory another way now. Send these items again."
)


@dataclass(slots=True)
class _BatchItem:
    """One entry of a batch in a tier of entry files, and what became of it (ADR-0051)."""

    #: The entry's file, from the moment the entry may be in it.
    file: Path | None = None
    #: The file holds the entry and the index has it.
    confirmed: bool = False
    #: The tier stopped keeping entry files: the rest of the batch has no place to go.
    stop: bool = False


async def _mem_add_core(
    content: str,
    title: str | None,
    tags: list[str] | None,
    file: str | None,
    namespace: str | None,
    template: str | None,
    ctx: CtxType,
    force_unsafe: bool = False,
    scope: TargetScope = "user",
    confirm_project_shared: bool = False,
    project_root_override: Path | None = None,
    idempotency_key: str | None = None,
    allow_namespace_mix: bool = False,
    *,
    event_type: str,
    confirmation_surface: str = "mem_add",
    file_name: str | None = None,
    new_file_only: bool = False,
    before_append: Callable[[], Awaitable[None]] | None = None,
    on_appended: Callable[[str], None] | None = None,
    ledger_tool: str = "mem_add",
    batch_item: _BatchItem | None = None,
) -> tuple[str, "IndexingStats | None"]:
    """Core logic for ``mem_add`` — also usable from internal callers that
    need the ``IndexingStats`` (e.g. ``mem_consolidate_apply`` linking new
    summary chunks by id without the old ``recall_chunks(limit=1)`` race).

    ``scope`` is ADR-0011 Gate B: passing anything other than ``"user"``
    requires explicit caller intent. ``project_shared`` additionally
    requires ``confirm_project_shared=True`` (the gate-B confirm
    surrogate for MCP callers; the CLI uses an interactive prompt).

    ``project_root_override`` pins the project tier write target to a
    specific project regardless of the MCP server's current cwd. Used
    by ``mem_consolidate_apply`` so a summary written from chunks that
    live under ``/projA`` lands in ``/projA/.memtomem/...`` even when
    the server itself is running with cwd in ``/projB``. Without this,
    ``_resolve_project_context_root(app)`` would resolve to the server
    cwd and the summary would silently cross project boundaries
    (ADR-0011 PR-D review round 7).

    ``idempotency_key`` makes the write idempotent (issue #1573): a retry
    with the same key returns the original result and performs no second
    write. On such a replay ``stats`` is ``None`` (the write already
    happened), so id-consuming internal callers must not pass a key.

    ``allow_namespace_mix`` opts out of the issue #2005 guard that refuses
    to append into a file already holding a different namespace. The guard
    exists because re-chunking restamps merged chunks with this write's
    namespace, silently moving the earlier entry; the override is for
    callers that accept that outcome.

    ``event_type`` names the *public* surface this write arrived on, for
    the session-provenance event (issue #1876). It is required and has no
    default on purpose: this helper serves four different tools, so a
    default would silently mislabel a fifth caller — or let it skip
    provenance altogether, which is the exact failure #1876 is about.
    Instrumenting here rather than in each tool is what makes the
    attribution correct: the session id has to be captured under the file
    lock, after the wait, and that only exists inside this function.

    ``file_name`` replaces the day file as the default target, relative to
    the same scope base and behind the same registration check. It is for
    internal callers whose entry must sit in a file of its own: a
    consolidation summary in the shared day file can be re-chunked together
    with a neighbouring entry, and the new chunk id drops the summary's
    ``consolidated_into`` edges (#2802). The file holds one namespace by
    construction, so it is never re-targeted the way a day file is (#2005).
    Ignored when ``file`` is given.

    ``new_file_only`` refuses the write when the target file already exists,
    before anything is written: for a ``file_name`` whose point is that the
    entry is the file's only one (a share copy #3324, a consolidation summary
    #3474). The check reads the
    preflight's view of the file under the lock; a file created after it is
    refused by the writer's exclusive create.

    ``before_append`` runs under the final target's lock after the refusal
    checks, immediately before the writer opens the file. It can raise to
    stop the append if the caller cannot claim the write.

    ``on_appended`` is called once with the text this call appended, under the
    file lock, right after the append and before the re-index.
    ``stats.appended_chunk_ids`` names the chunks this entry became (#3292),
    while ``stats.new_chunk_ids`` describes the whole file's re-index.

    ``ledger_tool`` is the tool name ``idempotency_key`` is recorded under.
    The ledger is keyed by ``(tool, key)``, so a caller whose keys must not
    replay, or be replayed by, an ordinary ``mem_add`` key names its own.

    ``batch_item`` says this is one entry of a ``mem_batch_add`` (ADR-0051): the
    caller recorded the consent for all of them, the answer has no advice after it,
    and a tier that keeps no entry files any more refuses it.

    In a tier of entry files a key is completed only when the entry was confirmed
    (``shared_entry.entry_confirmed``), and freed only when its file is certainly not there.

    Returns:
        Tuple of ``(user_facing_message, stats)``. ``stats`` is ``None``
        for early error returns (empty content, oversized content,
        redaction-guard hit without ``force_unsafe``, template failure,
        invalid path, missing project_shared confirm) and for an
        idempotent replay, so callers must tolerate ``None``.
    """
    if idempotency_key is not None:
        key_err = _validate_idempotency_key(idempotency_key)
        if key_err:
            return (key_err, None)
    if not content.strip():
        return ("Error: content cannot be empty.", None)
    if len(content) > MAX_CONTENT_LENGTH:
        return ("Error: content too large (max 100,000 characters).", None)

    from memtomem import privacy
    from memtomem.tools.memory_writer import _split_leading_h2, append_entry

    app = await _get_app_initialized(ctx)

    # Fast-path idempotent replay: return the stored result before re-running
    # the redaction gates (avoids double-counting privacy outcomes). The
    # authoritative re-check happens under the file lock below.
    if idempotency_key is not None:
        stored = await app.storage.idempotency_get(ledger_tool, idempotency_key)
        if stored is not None:
            return (stored + _REPLAY_MARKER, None)

    async def refused(message: str, *, effect_reported: bool = False) -> tuple[str, None]:
        # Every refusal from here to the claim answers through this (#3984).
        answer = await _refusal_unless_key_held(
            app, ledger_tool, idempotency_key, message, effect_reported=effect_reported
        )
        return (answer, None)

    # Block vector-dependent writes when the server is in degraded mode
    # (see issue #349). Without this gate the subsequent ``index_file``
    # call hits ``upsert_chunks`` and crashes on a missing ``chunks_vec``.
    mismatch_msg = _check_embedding_mismatch(app)
    if mismatch_msg:
        return await refused(mismatch_msg)

    mdirs = app.config.indexing.memory_dirs
    pmdirs = app.config.indexing.project_memory_dirs

    # ADR-0011: derive the *effective* scope before running the gates.
    # When the caller passes a ``file=`` path and that path lands in a
    # registered project tier directory, the indexer will tag the
    # resulting chunks with that project tier — so Gate A/B must see
    # the same tier the chunks will end up in. A caller leaving scope
    # at its default ``user`` while pointing ``file=`` at a project-
    # shared path would otherwise bypass Gate B (no confirm required)
    # and Gate A (force_unsafe=True still allowed). Mirrors the
    # ``mem_edit`` / ``mem_delete`` inferred-scope contract.
    target: Path | None = None
    # Set only for the default day-file target: it is the base directory the
    # per-namespace day file is (re)built under when the in-lock namespace
    # disagrees with the pre-lock guess (issue #2005). An explicit ``file=``
    # leaves it ``None`` — that target is the caller's choice, not ours.
    day_base: Path | None = None
    if file:
        judged_file = _judge_explicit_file(app, file, scope, project_root_override)
        if isinstance(judged_file, str):
            return await refused(judged_file)
        effective_project_root: Path | None
        target, effective_scope, effective_project_root = judged_file
    else:
        effective_scope = scope
        effective_project_root = None

    # Gate B (surface layer). project_shared writes go to git; require
    # explicit confirm so MCP callers cannot silently commit PII to a
    # tracked tier through a default-bool oversight.
    if effective_scope == "project_shared" and not confirm_project_shared:
        hint = (
            ""
            if effective_scope == scope
            else " (scope inferred from file= path; the target directory is "
            f"a registered project_shared tier under {effective_project_root})"
        )
        return await refused(
            "Error: scope='project_shared' writes to a git-tracked "
            f"directory. Pass confirm_project_shared=True to proceed.{hint}"
        )

    # ADR-0011 §5 Gate B: record the consent that just cleared the gate
    # (#2306). ``confirmation_surface`` names the public tool the caller
    # reached us through — this helper also backs ``mem_consolidate_apply``,
    # whose consent belongs to that tool, not to ``mem_add``. Gate A runs
    # next and can still refuse: the line records the consent, not the write.
    if effective_scope == "project_shared" and batch_item is None:
        privacy.emit_project_shared_confirmation(
            surface=confirmation_surface,
            mechanism="param",
            audit_context={
                "namespace": namespace,
                "scope_inferred_from_path": effective_scope != scope,
            },
        )

    # ADR-0051: a repository that keeps one file per write also names each
    # entry's author, in a tag the guard below has to read.
    try:
        layout = await _write_layout(
            app,
            scope=effective_scope,
            project_root=project_root_override,
            named=target,
        )
        if batch_item is not None and not layout.entry_files:
            raise MemoryScopeError(_BATCH_STOPPED)
    except MemoryScopeError as exc:
        if batch_item is not None:
            batch_item.stop = True
        return await refused(f"Error: {exc}")
    author_notice = layout.notice(tags)
    tags = layout.tagged(tags)

    # Gate A (chokepoint). enforce_write_guard hard-refuses
    # ``force_unsafe=True`` when scope=='project_shared'.
    #
    # The scan covers the entire ``content`` regardless of length — a secret
    # pasted past any byte offset still trips it. The asymmetry with STM's
    # compression-side scanner is intentional: STM's window is a routing
    # signal, while this is the write-rejection gate at the trust boundary.
    # (Kept as a comment rather than in the tool description: it explains why
    # the server behaves this way, which no caller needs in order to call it.)
    #
    # The template is rendered first and the guard reads the entry as it will
    # be written, title and tags included: a template puts the title into its
    # own heading, so scanning the arguments as given would miss it there.
    if template:
        from memtomem.templates import list_templates, render_template

        try:
            content = render_template(template, content, title=title)
            # Template already includes its own heading — don't duplicate
            title = None
        except ValueError as exc:
            return await refused(f"Error: {exc}\n\nAvailable templates:\n{list_templates()}")

    from memtomem.tools.memory_writer import entry_guard_text, entry_open_fence, open_fence_refusal

    # An entry that leaves a fence open makes every later entry in the file
    # code inside it (#3618). Refused before the privacy guard, so the guard
    # records no outcome (a Gate B consent line above can still have been
    # emitted: it records the consent, not the write).
    fence = entry_open_fence(content, title, tags)
    if fence is not None:
        return await refused(f"Error: {open_fence_refusal(fence)}")
    retired = layout.refusal(content, title, tags)
    if retired is not None:
        return await refused(f"Error: {retired}")

    guard = privacy.enforce_write_guard(
        entry_guard_text(content, title, tags),
        surface="mem_add" if batch_item is None else "mem_batch_add",
        force_unsafe=force_unsafe,
        scope=effective_scope,
        audit_context={
            "namespace": namespace,
            "file": file,
            "scope": effective_scope,
            "scope_inferred_from_path": effective_scope != scope,
        },
    )
    if guard.decision == "blocked":
        return await refused(
            f"Error: content matches {len(guard.hits)} privacy pattern(s); "
            "write rejected. Retry with force_unsafe=True to bypass "
            "(audit-logged)."
        )
    if guard.decision == "blocked_project_shared":
        return await refused(
            f"Error: content matches {len(guard.hits)} privacy pattern(s) "
            "and force_unsafe=True is not permitted on scope='project_shared' "
            "(git history is forever). Retry with scope='project_local' "
            "or scope='user' to bypass; manually edit the canonical file "
            "if a project_shared write is required."
        )

    if target is None:
        # ADR-0011: route the default-dated file to the canonical
        # directory for the requested scope. Without this branch, MCP
        # ``mem_add(scope='project_shared')`` would still write to the
        # user-tier path even though the gate accepted the call — the
        # CLI/MCP divergence flagged in PR-D review.
        from memtomem.errors import ConfigError
        from memtomem.memory_scope import (
            is_project_tier_registered,
            project_tier_registration_error,
            require_user_base,
            resolve_project_tier_write_dir,
            resolve_scope_target,
        )
        from memtomem.server.tools.search import _resolve_project_context_root

        if effective_scope == "user":
            # No silent cwd fallback: an empty ``memory_dirs`` must name
            # the config field, not write under the server's cwd (#1768).
            try:
                base = require_user_base(mdirs, pmdirs)
            except ConfigError as exc:
                return await refused(f"Error: {exc}")
        else:
            # ADR-0011 PR-D: keep the destination project for both the
            # tier directory and the post-write duplicate check.
            effective_project_root = project_root_override
            if effective_project_root is None:
                effective_project_root = _resolve_project_context_root(app)
            try:
                # A linked tier is refused before the registration check,
                # which would accept another project's tier it leads to (#3623).
                base = resolve_project_tier_write_dir(effective_scope, effective_project_root)
            except MemoryScopeError as exc:
                return await refused(f"Error: {exc}")
            # ADR-0011: refuse if the resolved tier directory is not
            # registered — otherwise the row's scope flips to project
            # but the read surface / watcher cannot see it. Mirrors
            # the ``mm context memory-migrate`` registration guard.
            if not is_project_tier_registered(base, pmdirs):
                return await refused(
                    f"Error: {project_tier_registration_error(base, effective_scope)}"
                )
        name = file_name
        if name is None:
            # Issue #2005: a day file is shared by every write of the day, and
            # ``index_file`` stamps one namespace across the whole file — so two
            # namespaces in one day file lose one of them as soon as chunk
            # merging joins their entries. Give each namespace its own day file.
            # The namespace here is only a *guess* (the authoritative one is
            # resolved inside the lock, #1991); the lock block re-targets if the
            # guess turns out wrong.
            # A repository on entry files (ADR-0051) shares no file at all.
            day_base = base
            _, candidate_ns = await capture_session_and_namespace(app, namespace)
        # Judged where it resolves (#2807): a link at the target, or at a
        # component of ``file_name``, would carry the write out of ``base``,
        # past the scope the gates above were run for.
        try:
            if name is None:
                target = layout.target(base, candidate_ns, app.config, scope=effective_scope)
            else:
                target = resolve_scope_target(
                    base, name, scope=effective_scope, project_memory_dirs=pmdirs
                )
        except MemoryScopeError as exc:
            return await refused(f"Error: {exc}")

    assert target is not None

    # Serialize append + re-index under the per-file lock (issue #1570) plus the
    # cross-process sidecar (issue #1587): a concurrent mem_edit/mem_delete
    # rollback — in this process OR another server/CLI — restores its own
    # pre-image, so an append landing mid-span would be silently erased without
    # both. ``lock_held=True`` skips index_file's nested sidecar acquire.
    from memtomem.context._atomic import (
        _CRUD_SIDECAR_LOCK_BUDGET_S,
        AppendLockError,
        async_writable_memory_file_lock,
    )

    # The gauge spans capture -> append -> index -> provenance event, not
    # just the indexing. Released any earlier, session teardown could
    # observe idle, snapshot the event list, and miss a write that was
    # still persisting its own provenance a moment later.
    async with app.write_in_flight():
        # The loop re-acquires on a different day file when the in-lock
        # namespace disagrees with the pre-lock guess the file name was built
        # from (issue #2005). Nothing durable happens before the append and the
        # idempotency claim is taken *after* the re-target check, so an aborted
        # attempt leaves no trace — not on disk, and not in the ledger.
        from memtomem.indexing.append_attribution import append_region
        from memtomem.indexing.engine import PrivacyRejection
        from memtomem.tools.memory_mutation import (
            appended_valve_text,
            preexisting_open_fence_notice,
        )

        # Set once the append returns: from then on a timeout is not lock
        # contention (see the ``except TimeoutError`` below), and an exit that
        # skips the provenance event leaves a write it does not name.
        appended_durable = False
        # Any exit from here on, a cancellation included, that comes after
        # ``appended_durable`` flags the session before the gauge's ticket is
        # released (#3939): ``except Exception`` alone lets a ``CancelledError``
        # past, and a teardown would then read the row as complete.
        try:
            for _attempt in range(NS_RETARGET_ATTEMPTS):
                # Re-asked each attempt, not only before the loop: a retarget moves
                # ``target`` to a different day file, and the next acquire resolves
                # and locks *that* one.
                if app.index_engine.is_read_only_source(target):
                    return await refused(f"Error: {READ_ONLY_TARGET_DETAIL}")
                try:
                    async with (
                        app.get_memory_file_lock(AppContext.resolved_memory_file_lock_key(target)),
                        async_writable_memory_file_lock(
                            target,
                            resolved_append=True,
                            timeout=_CRUD_SIDECAR_LOCK_BUDGET_S,
                        ),
                    ):
                        # Resolve the session-derived namespace *inside* the lock: waiting on
                        # the lock is a suspension point, and the active session can change
                        # during it — the entry must land under the namespace active at write
                        # time, not one captured before the wait.
                        #
                        # The session id is captured in the *same* lock acquisition as the
                        # namespace, not separately: a transition landing between the two
                        # reads would file this write's chunks under the new session's
                        # namespace and its provenance under the old session's id.
                        provenance_session_id, effective_ns = await capture_session_and_namespace(
                            app, namespace
                        )
                        try:
                            retarget = _day_file_retarget(
                                app,
                                target=target,
                                day_base=day_base,
                                layout=layout,
                                effective_ns=effective_ns,
                            )
                            layout.recheck(target)
                        except MemoryScopeError as exc:
                            if batch_item is not None:
                                batch_item.stop = True
                            return await refused(f"Error: {exc}")
                        if retarget is not None:
                            target = retarget
                            continue
                        # #2488: an excluded target would take the append and then re-index
                        # to zeroed stats — the entry unindexed, any old chunks still
                        # served. Ahead of the mix refusal: that one is overridable, this
                        # one is not, so it must not be masked by it.
                        if app.index_engine.is_excluded(target):
                            return await refused(f"Error: {EXCLUDED_TARGET_DETAIL}")
                        if app.index_engine.is_read_only_source(target):
                            return await refused(f"Error: {READ_ONLY_TARGET_DETAIL}")
                        # Issue #2005: refuse before appending when the file already holds
                        # other namespaces — re-chunking would restamp their chunks with
                        # this write's namespace. Ahead of the claim, not after it: a
                        # refusal is an ordinary outcome, and releasing a won claim is
                        # best-effort (see ``_release_idempotency_claim``), so claiming
                        # first would let a swallowed release strand the key as pending
                        # for the ledger's full TTL. ``refused`` still answers for a key
                        # another call holds (#3984).
                        mix_err = await _namespace_mix_refusal(
                            app, target, effective_ns, allow_namespace_mix=allow_namespace_mix
                        )
                        if mix_err is not None:
                            return await refused(mix_err)
                        index_ns = await namespace_for_append(
                            index_engine=app.index_engine, target=target, effective_ns=effective_ns
                        )
                        # The re-index after the append judges the whole file, so a
                        # file whose content may not be indexed is refused here,
                        # before anything durable — and, like the mix refusal, before
                        # the claim. ``force_unsafe`` covers this write only when the
                        # file holds nothing flagged or masked.
                        needs_valve = guard.decision == "bypassed"
                        refusal, judged = await _preflight_refusal(
                            app, target, op="mem_add", needs_valve=needs_valve
                        )
                        if refusal is not None:
                            return await refused(refusal, effect_reported=True)
                        if judged.existed and (
                            new_file_only or (day_base is not None and layout.entry_files)
                        ):
                            return await refused(f"Error: {entry_file_exists_refusal(target)}")
                        # A file the preflight read already past the size the indexer
                        # reads would take an entry it never indexes (#3916). Ahead of
                        # the claim, like the refusals above; the append's own open
                        # decides the rest (a file grown since, an entry that crosses).
                        size_err = append_size_refusal(len(judged.data), 0)
                        if size_err is not None:
                            return await refused(f"Error: {size_err}")
                        # Idempotency claim under the lock (issue #1573). The claim is a
                        # global (tool, key) row, not a file lock, so it also blocks a
                        # concurrent same-key call that targets a *different* file: exactly
                        # one caller wins the write, the rest replay or get "in progress".
                        if idempotency_key is not None:
                            state, stored = await app.storage.idempotency_claim(
                                ledger_tool, idempotency_key
                            )
                            if state == "completed":
                                assert stored is not None  # completed rows always carry a result
                                return (stored + _REPLAY_MARKER, None)
                            if state == "pending":
                                return (_idempotency_in_progress_error(idempotency_key), None)
                        # Release the claim only for a failure *before* the append is
                        # durable (the append itself) — nothing landed, so the key must
                        # stay re-runnable. Once the append lands we NEVER release: a keyed
                        # retry must not re-append. If index_file (below) raises, the claim
                        # is left pending (retry gets "in progress", not a duplicate) and
                        # the watcher / ``mm index --force`` recovers the un-indexed entry.
                        # The append makes any missing directory itself, under the judged
                        # path (#3289): a ``mkdir`` here would follow a parent relinked
                        # since the preflight.
                        try:
                            if before_append is not None:
                                await before_append()
                            appended, cancelled = await _append_settled(
                                append_entry, target, content, title=title, tags=tags, judged=judged
                            )
                        except SourceChangedError:
                            # The path stopped holding the judged file before the open:
                            # nothing was written. A refusal, so ``stats is None``.
                            if idempotency_key is not None:
                                await _release_idempotency_claim(app, ledger_tool, idempotency_key)
                            refusal = await _changed_append_refusal(
                                app, target, judged, op="mem_add"
                            )
                            return (refusal, None)
                        except AppendRefusedError as exc:
                            # Nothing was written, and the file is the one judged: no hold.
                            if idempotency_key is not None:
                                await _release_idempotency_claim(app, ledger_tool, idempotency_key)
                            return (f"Error: {exc}", None)
                        except Exception as exc:
                            from memtomem.shared_entry import certainly_absent

                            if layout.entry_files and not await asyncio.to_thread(
                                certainly_absent, target
                            ):
                                # Written in part, or whole and failed at the close. The
                                # claim stays: a retry could save the entry twice.
                                appended_durable = True
                                if batch_item is not None:
                                    batch_item.file = target
                                raise IndexingError(
                                    f"writing {target} failed ({exc}), and it may hold the entry "
                                    "or a part of it. Look at the file. If the entry is whole, "
                                    "run `mm index` on it; if not, delete the file and save the "
                                    "entry again, with another idempotency_key if you used one."
                                ) from exc
                            if idempotency_key is not None:
                                await _release_idempotency_claim(app, ledger_tool, idempotency_key)
                            raise
                        appended_durable = True
                        if batch_item is not None:
                            batch_item.file = target
                        if on_appended is not None:
                            on_appended(appended.text)
                        if cancelled is not None:
                            raise cancelled
                        # Re-index the whole file via the standard pipeline so the watcher
                        # (which also calls index_file) produces identical hashes → no dups.
                        # The append is already durable, so a failure from here on
                        # leaves content on disk that this session created but has
                        # no provenance event for — the watcher or ``mm index`` will
                        # index it later, outside the session. The handler around
                        # the loop says so before the error propagates.
                        try:
                            stats = await app.index_engine.index_file(
                                target,
                                namespace=index_ns,
                                ingress_guarded=True,
                                force_unsafe=needs_valve,
                                # Bound to the judged file plus this append: the
                                # valve covers nothing another writer added since.
                                valve_text=(
                                    appended_valve_text(judged.data, appended.text)
                                    if needs_valve
                                    else None
                                ),
                                lock_held=True,
                                # The engine reads the file the append went through,
                                # by identity, or nothing: a path that stopped holding
                                # it since is held, not followed (#3320).
                                written_source=appended.source,
                                # ``judged.data`` was read under this lock right before
                                # the append, so the engine can say which chunks it became.
                                append_region=append_region(judged.data, appended.text),
                            )
                        except PrivacyRejection as exc:
                            # The entry is on disk and the result may not be indexed
                            # (e.g. a title the ingress never scanned). Raised, not
                            # returned: ``stats is None`` tells callers nothing landed
                            # (formation, agent share and scratch release or retry on
                            # it), and here something did. The claim stays pending, as
                            # for any failure after the durable append. The handler
                            # around the loop flags the session.
                            exc.mutation_outcome = "appended"
                            raise
                        await _flag_imprecise_write(app, provenance_session_id, stats)
                        if layout.entry_files:
                            from memtomem.shared_entry import entry_confirmed, unconfirmed_entry

                            if not await entry_confirmed(
                                app.storage, appended.source, appended.text, stats
                            ):
                                # Raised, not returned beside its stats: every caller takes
                                # those for a save. The claim stays pending, as above.
                                raise IndexingError(unconfirmed_entry(target, stats))
                            if batch_item is not None:
                                batch_item.confirmed = True
                        display_ns = await _written_namespace_label(
                            app, target, effective_ns, stats
                        )
                        result = (
                            f"Memory added to {target}\n"
                            f"- Namespace: {display_ns}\n"
                            f"- Chunks indexed: {stats.indexed_chunks}\n"
                            f"{_entry_chunks_line(stats)}\n"
                            f"- File: {target}"
                        )
                        # A fact of this write, not an advisory tail: stored with the
                        # base result, so a replay reports it too (#3165).
                        if stats.excluded_files:
                            result += f"\n- {EXCLUDED_AFTER_APPEND_NOTICE}"
                        if stats.relinked_files:
                            result += "\n- " + relinked_after_write_notice(
                                "entry", fold_path_form(str(judged.source_path))
                            )
                        # Indexed, but after a fence the file already left open (#3632).
                        elif not stats.excluded_files and (
                            fence_note := preexisting_open_fence_notice(judged, appended)
                        ):
                            result += f"\n- {fence_note}"
                        if author_notice is not None:
                            result += f"\n- {author_notice}"
                        # Fill in the won claim with the base result, under the lock. Only
                        # the deterministic base message is stored — the advisory tails
                        # below are non-deterministic and original-only. A complete failure
                        # leaves the row pending (never released — the append is durable),
                        # so a retry replays/blocks instead of duplicating.
                        if idempotency_key is not None:
                            try:
                                await app.storage.idempotency_complete(
                                    ledger_tool, idempotency_key, result
                                )
                            except Exception:
                                logger.warning(
                                    "idempotency ledger complete failed; mem_add key left pending "
                                    "(retry blocks until TTL)",
                                    exc_info=True,
                                )
                except AppendLockError as exc:
                    return await refused(f"Error: {exc}")
                except TimeoutError as exc:
                    if appended_durable:
                        # Raised, not returned: callers read ``stats is None`` as
                        # "nothing landed", and the entry did (#3621).
                        raise TimedOutAfterAppendError("mem_add", target, "the entry was") from exc
                    return (
                        f"Error: {target} is locked by another process (migration in flight?); retry.",
                        None,
                    )
                app.search_pipeline.invalidate_cache()
                # After the lock, deliberately: ``add_session_event`` commits, and a
                # commit inside the CRUD lock span would flush while another process
                # may still be waiting on the same sidecar.
                await record_write_provenance(
                    app,
                    session_id=provenance_session_id,
                    event_type=event_type,
                    stats=stats,
                )
                break
            else:
                return await refused(NS_RETARGET_EXHAUSTED_ERROR)
        except (Exception, asyncio.CancelledError):
            if appended_durable:
                await mark_provenance_incomplete(app, provenance_session_id)
                app.search_pipeline.invalidate_cache()
            raise

    if batch_item is not None:
        return (result, stats)

    # Semantic duplicate check: warn if very similar content already exists
    try:
        if len(content) > 20:
            # ADR-0011 PR-D round 9: thread project context so the
            # duplicate check sees the same scope set the just-written
            # chunk lives under. Without this, a project_shared write
            # would only get matched against user-tier candidates and
            # genuine in-project duplicates would slip through.
            import time

            from memtomem.chunking.markdown import resolve_wikilinks
            from memtomem.models import NamespaceFilter
            from memtomem.search.dedup import nearest_stored_neighbours
            from memtomem.server.tools.search import _resolve_project_context_root

            # Not a search: a search's score scale depends on the pipeline
            # configuration (a rerank logit, an RRF sum, a boosted score), so no
            # fixed threshold means anything on it (#2934). The chunks this
            # write upserted probe with their stored vectors, and they are the
            # "self" that is excluded, by id. Namespaces as a default search
            # sees them; the active session namespace does not narrow it.
            own_ids = stats.new_chunk_ids
            similar = await nearest_stored_neighbours(
                app.storage,
                own_ids[:_DUPLICATE_PROBES],
                exclude_ids=own_ids,
                per_probe_k=3,
                namespace_filter=NamespaceFilter.parse(
                    None, system_prefixes=tuple(app.config.search.system_namespace_prefixes)
                ),
                project_context_root=effective_project_root or _resolve_project_context_root(app),
                as_of_unix=int(time.time()),
            )
            # Compare only neighbours that passed the same visibility and self filters.
            body = content.strip()
            if body.startswith("## "):
                _, body = _split_leading_h2(body)
            body = resolve_wikilinks(body.replace("\r\n", "\n").replace("\r", "\n"))
            dupes = []
            for n in similar:
                if n.score >= _DUPLICATE_DENSE_MIN or await _is_repost(app.storage, n.chunk, body):
                    dupes.append(n)
                    if len(dupes) == 3:
                        break
            if dupes:
                result += "\n\n⚠ Similar memories found:"
                for d in dupes:
                    preview = chunk_preview(d.chunk.content, 80)
                    result += f"\n  - (dense {d.score:.2f}) {preview}..."
    except Exception:
        logger.warning("Duplicate check after mem_add failed", exc_info=True)

    # Fire webhook (see ``WebhookManager.fire`` — it spawns its own tracked task).
    if app.webhook_manager:
        await app.webhook_manager.fire("add", {"file": str(target), "chunks_indexed": 1})

    # One-shot dim-mismatch hint — only emitted the first time per MCP session.
    dim_notice = await _announce_dim_mismatch_once(app)
    if dim_notice:
        result += f"\n\n{dim_notice}"

    return (result, stats)


async def _written_namespace_label(
    app: AppContext, written_file: Path, effective_ns: str | None, stats: IndexingStats
) -> str:
    """The namespace to report for a write that just indexed *written_file*.

    The engine's in-lock answer when this write applied exactly one: a rule,
    ``enable_auto_ns``, or the namespace the file was already stored under
    (#2061) can each differ from what the caller passed. A write that applied
    none (every entry skipped, nothing re-indexed) asks the engine where the
    file's chunks go, the same question ``index_file`` answers, instead of
    substituting the configured default: the indexer skips a default the
    write gate refuses (#2946), and a stored file keeps its own namespace.
    The append is already durable here, so a failed lookup is reported, not
    raised.
    """
    from memtomem.models import stored_namespace

    applied = stats.applied_namespaces
    if len(applied) == 1:
        return stored_namespace(applied[0])
    try:
        return stored_namespace(
            await app.index_engine.effective_namespace_for(written_file, effective_ns)
        )
    except Exception:
        logger.warning(
            "could not resolve the namespace of %s for the reply", written_file, exc_info=True
        )
        return "unknown (the chunk store did not answer)"


@mcp.tool()
@tool_handler
async def mem_add(
    content: str,
    title: str | None = None,
    tags: list[str] | None = None,
    file: str | None = None,
    namespace: str | None = None,
    template: str | None = None,
    force_unsafe: bool = False,
    scope: TargetScope = "user",
    confirm_project_shared: bool = False,
    idempotency_key: str | None = None,
    allow_namespace_mix: bool = False,
    ctx: CtxType = None,
) -> str:
    """Add a new memory entry to a markdown file and immediately index it.

    The entry is appended to the target file (or a new timestamped file is
    created in the first configured memory directory), then re-indexed so it
    is immediately searchable.

    All content is scanned for secrets before any filesystem write; a match
    rejects the write. See ``force_unsafe`` below for the one escape hatch
    and ``mem_add_redaction_stats`` for the outcome counters.

    Args:
        content: The memory content to store
        title: Optional heading title for the entry
        tags: Optional tags for categorisation
        file: Target .md filename (relative or absolute; no symlink or
              ``..`` on it). If omitted, a timestamped file is created in
              the first memory_dir.
        namespace: Assign indexed chunks to this namespace (default: config default)
        template: Use a built-in template (adr, meeting, debug, decision,
                  procedure). Content can be JSON with field values or plain text.
        force_unsafe: When True, bypass the redaction guard for this call
                      even when content matches a secret pattern. Use only
                      when matches are known false positives (e.g.,
                      documenting an example credential schema). The bypass
                      is recorded with a ``bypassed`` outcome and an audit
                      line, and it never applies to
                      ``scope="project_shared"`` — that combination is
                      hard-refused, because git history cannot be retracted
                      from clones.
        scope: Write tier: ``user`` (default), ``project_local``, or
               ``project_shared``.
        confirm_project_shared: Required explicit consent for a Git-tracked
                                ``project_shared`` write.
        idempotency_key: Optional key (max 256 chars) making this write
                         idempotent for 24h — a retry with the same key
                         returns the original result and writes nothing.
                         A failed call may be retried with it, unless the
                         answer says the entry may be on disk. Without a
                         key, semantics are at-least-once.
        allow_namespace_mix: Append even if ``file`` holds another
                             namespace (refused by default).

    Returns a confirmation message, plus a duplicate warning when a
    near-identical memory already exists.
    """
    from memtomem.indexing.engine import PrivacyRejection

    # Before anything is written: a namespace the read side cannot address by
    # name (#2933). ``_mem_add_core`` is not gated itself; its other callers
    # pass None, an already-validated target, or a namespace read back from
    # stored rows (consolidation).
    namespace = writable_namespace_arg(namespace)
    try:
        message, _stats = await _mem_add_core(
            content=content,
            title=title,
            tags=tags,
            file=file,
            namespace=namespace,
            template=template,
            force_unsafe=force_unsafe,
            scope=scope,
            confirm_project_shared=confirm_project_shared,
            idempotency_key=idempotency_key,
            allow_namespace_mix=allow_namespace_mix,
            ctx=ctx,
            event_type="add",
        )
    except PrivacyRejection as exc:
        if exc.mutation_outcome != "appended":
            raise
        return exc.mutation_detail("mem_add", outcome="appended", surface="mcp")
    return message


@mcp.tool()
@tool_handler
@register("crud")
async def mem_edit(
    chunk_id: str,
    new_content: str,
    force_unsafe: bool = False,
    confirm_project_shared: bool = False,
    base_hash: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Edit an existing memory entry in its source markdown file.

    Without ``base_hash``, ``new_content`` is treated as body-only: the
    heading line and the section-leading ``> created:`` / ``> tags:``
    blockquote header are preserved automatically. To override the heading
    explicitly, prefix ``new_content`` with ``## `` and the call reverts to
    a full replacement of the chunk's line range. That applies only where
    the chunk's text is its source body; for a chunk whose text differs
    from its source (resolved wikilinks, merged sections, frontmatter) the
    edit is refused with ``edit_base_mismatch``, the source text and its
    hash. Edit that text and send it back with ``base_hash``: it then
    replaces the source text verbatim.

    Where a repository keeps one file per shared memory, the edited memory
    goes to a new file with its creation time and author kept, and the old
    file keeps one line.

    Editing an agent consolidation summary keeps its originals covered: the
    re-index moves their ``consolidated_into`` edges to the summary's new
    chunk, when the summary is the only chunk of its own file.

    ``new_content`` passes through the same trust-boundary redaction
    guard as ``mem_add``. A match rejects the edit unless
    ``force_unsafe=True``; bypass events are audit-logged. See
    ``mem_add_redaction_stats`` for the counter snapshot.

    ADR-0011: both gates read the scope **inferred from the loaded
    chunk**, not from a caller parameter. Editing a chunk whose
    persisted ``scope == 'project_shared'`` requires
    ``confirm_project_shared=True`` (Gate B) and enforces the same
    hard-refusal of ``force_unsafe=True`` (Gate A) that applies to
    ``mem_add(scope='project_shared', ...)`` — a client cannot bypass
    either gate by omitting an explicit scope kwarg on the edit path.

    Args:
        chunk_id: The UUID of the chunk to edit (shown in mem_search results)
        new_content: The replacement body. Heading + per-entry metadata
            blockquote are preserved unless the value starts with ``## ``.
        force_unsafe: When True, bypass the redaction guard for this call
            even when ``new_content`` matches a secret pattern. Use only
            when matches are known false positives. The bypass is recorded
            with a ``bypassed`` outcome and an audit line. It does not apply
            when the edited chunk's own scope is ``project_shared``: that is
            hard-refused, because git history cannot be retracted from
            clones.
        confirm_project_shared: Required when the edited chunk lives in
            ``scope='project_shared'``. Replacing its body is a
            git-tracked write, so it takes the same explicit consent
            ``mem_delete`` takes to remove the very same chunk.
        base_hash: The hash an ``edit_base_mismatch`` refusal returned with
            the chunk's source text; ``new_content`` is then the edited
            source text, written as given.
    """
    if not new_content.strip():
        return "Error: new_content cannot be empty."
    if base_hash is not None and not valid_base_hash(base_hash):
        return "Error: base_hash must be the 64-character hex hash an edit_base_mismatch returned."

    from memtomem import privacy
    from memtomem.tools.entry_replacement import entry_replacement
    from memtomem.tools.memory_writer import (
        IndexedBase,
        SourceBase,
        chunk_body_edit,
        replace_chunk_body,
    )

    app = await _get_app_initialized(ctx)
    mismatch_msg = _check_embedding_mismatch(app)
    if mismatch_msg:
        return mismatch_msg

    try:
        uid = UUID(chunk_id)
    except (ValueError, TypeError):
        return f"Error: invalid chunk ID format: {chunk_id}"

    # Serialize the whole read → rewrite → re-index → rollback span on the
    # chunk's source file, re-fetching the chunk fresh under the lock so the
    # line range reflects any concurrent CRUD write (issue #1570).
    async with _locked_chunk(app, uid, chunk_id) as (chunk, lock_err, cross_process_held):
        if lock_err:
            return str(lock_err)
        if not cross_process_held:
            # #2346: the source's directory was gone when L2 was taken, so this
            # span holds only the in-process layer — and this branch rewrites
            # the file. A directory recreated in the meantime can already hold
            # another writer, so refuse rather than splice a file nothing
            # locked. Decided on the lock, not on whether the file is back:
            # that second answer is stale as soon as it is read.
            return _degraded_source_error(chunk_id)
        assert chunk is not None
        meta = chunk.metadata
        if meta.redaction_count:
            return (
                "Error: masked_projection_read_only. "
                "Edit the original source and reindex this masked projection."
            )

        # A chunk stored ``source_read_only`` is not refused here: it takes the
        # write's gates to the pre-image, and ``mutate=None`` below names the
        # line-break repair when that applies, or refuses it as read-only (#3793).

        # ADR-0011: infer scope from the loaded chunk's persisted metadata.
        # Both gates below see the same scope the chunk lives under, so
        # editing a project_shared chunk gets the project_shared rules even
        # when the caller did not pass an explicit scope kwarg. Evaluated on
        # the fresh chunk: a migrate could have re-scoped it while we waited,
        # and validating a stale snapshot would reopen the Gate-A bypass
        # ADR-0011 closed — and would now let a re-scoped chunk past Gate B
        # on a consent the caller never gave for the tier it ended up in.
        inferred_scope = meta.scope or "user"

        # ADR-0011 §5 Gate B (#2317). Editing a chunk does not move it
        # between tiers, so this consent is not about the destination —
        # it is about the write: replacing the body of a git-tracked note
        # puts new bytes on a path the project commits and shares, and
        # until now
        # it was the one such write nobody was asked to confirm while
        # ``mem_delete`` asked before removing the same chunk. Ordered
        # ahead of Gate A to match ``_mem_add_core``, and evaluated on the
        # fresh chunk for the same reason the scan below is.
        if inferred_scope == "project_shared" and not confirm_project_shared:
            logger.info(
                "mem_edit rejected project_shared chunk without confirmation",
                extra={"chunk_id": chunk_id, "scope": inferred_scope},
            )
            return (
                "Error: editing scope='project_shared' chunks requires "
                "confirm_project_shared=True. The chunk lives in the git-tracked "
                "memory tier; the replacement is what the project commits "
                "and everyone who pulls it reads."
            )
        # Mirrors the gate's predicate: an ordinary user-tier edit asked
        # for no consent and must not be recorded as having given one.
        if inferred_scope == "project_shared":
            privacy.emit_project_shared_confirmation(
                surface="mem_edit",
                mechanism="param",
                action="edit",
                audit_context={"chunk_id": chunk_id},
            )

        guard = privacy.enforce_write_guard(
            new_content,
            surface="mem_edit",
            force_unsafe=force_unsafe,
            scope=inferred_scope,
            audit_context={"chunk_id": chunk_id, "scope": inferred_scope},
        )
        if guard.decision == "blocked":
            return (
                f"Error: new_content matches {len(guard.hits)} privacy pattern(s); "
                "edit rejected. Retry with force_unsafe=True to bypass (audit-logged)."
            )
        if guard.decision == "blocked_project_shared":
            return (
                f"Error: new_content matches {len(guard.hits)} privacy pattern(s) "
                "and force_unsafe=True is not permitted on scope='project_shared' "
                "chunks (git history is forever). Move the chunk to a different "
                "scope first, or hand-edit the canonical file with explicit review."
            )
        # Without ``base_hash`` the edit is of the indexed content, which
        # ``replace_chunk_body`` accepts only where that content is the span's
        # body (heading + blockquote header kept; ``## `` overrides them). A
        # projection is refused with the source text and hash to edit instead.
        edit_base = SourceBase(base_hash) if base_hash is not None else IndexedBase(chunk.content)
        # An entry file in a repository that opted in is replaced, not rewritten
        # (ADR-0051), so that two branches that change it still merge.
        try:
            replacement = await asyncio.to_thread(
                entry_replacement,
                app.index_engine,
                chunk,
                chunk_body_edit(
                    meta.source_file,
                    meta.start_line,
                    meta.end_line,
                    new_content,
                    base=edit_base,
                    expected_source_span_hash=meta.source_span_hash,
                ),
                storage=app.storage,
                project_memory_dirs=app.config.indexing.project_memory_dirs,
            )
        except MemoryScopeError as exc:
            return f"Error: {exc}"
        stats, mutate_err = await _mutate_file_and_reindex(
            app,
            meta.source_file,
            # ``expected_identity`` is the pre-image's, so the rewrite refuses
            # rather than recreating a source removed since it was read, or
            # splicing a replacement at the removed file's line numbers (#2367).
            None
            if meta.source_read_only
            else lambda pre: replace_chunk_body(
                meta.source_file,
                meta.start_line,
                meta.end_line,
                new_content,
                base=edit_base,
                expected_source_span_hash=meta.source_span_hash,
                expected_identity=pre.identity,
            ),
            force_unsafe=guard.decision == "bypassed",
            op="edit",
            stored=meta,
            replacement=replacement,
        )
        if mutate_err:
            return str(mutate_err)
        assert stats is not None
        if replacement is not None and replacement.stats is not None:
            return (
                f"Memory updated in {replacement.created}\n"
                f"- Replaces {meta.source_file}, which stays in the repository as one line "
                "so that other changes to it merge\n"
                f"- Re-indexed: {replacement.stats.indexed_chunks} chunks"
            ) + _mcp_bullets(_rewrite_notices("edit", stats, meta.source_file))

        return (
            f"Memory updated in {meta.source_file}\n"
            f"- Lines {meta.start_line}-{meta.end_line} replaced\n"
            f"- Re-indexed: {stats.indexed_chunks} chunks"
        ) + _mcp_bullets(_rewrite_notices("edit", stats, meta.source_file))


SHARED_DELETE_REFUSAL = (
    "Error: deleting scope='project_shared' chunks requires confirm_project_shared=True."
)


def _gate_b_refusal(
    meta: ChunkMetadata,
    chunk_id: str,
    confirm_project_shared: bool,
    *,
    surface: str,
    mechanism: Literal["param", "request"] = "param",
) -> ChunkFailure | None:
    """ADR-0011 Gate B for a chunk delete, and its consent audit when it passes."""
    from memtomem import privacy

    inferred_scope = meta.scope or "user"
    if inferred_scope != "project_shared":
        # An ordinary user-tier delete asked for no consent and must not be
        # recorded as having given one.
        return None
    if not confirm_project_shared:
        logger.info(
            f"{surface} rejected project_shared chunk without confirmation",
            extra={"chunk_id": chunk_id, "scope": inferred_scope},
        )
        return ChunkFailure(SHARED_DELETE_REFUSAL, "confirmation")
    privacy.emit_project_shared_confirmation(
        surface=surface,
        mechanism=mechanism,
        action="delete",
        audit_context={"chunk_id": chunk_id},
    )
    return None


def _stat_unless_missing(path: Path) -> os.stat_result | None:
    """``path``'s stat, or ``None`` when nothing is there; other failures raise."""
    try:
        return path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None


async def _source_missing_for_delete(
    chunk: Chunk, chunk_id: str, cross_process_held: bool
) -> tuple[bool, str | None]:
    """Whether a chunk delete may remove only the row: ``(missing, refusal)``.

    The web route's policy (``web/routes/chunks.py`` ``delete_chunk``). A span
    that took no cross-process lock had no directory to lock in, and is decided
    on that, not on a stat: the file can come back after the acquire, and the
    row-only delete then writes no bytes to it (#2346). Otherwise only confirmed
    absence counts. A stat that fails another way, or finds something other
    than a regular file, is refused: neither is an archive. The pre-image read
    refuses what is put there after this stat (#3805).
    """
    if not cross_process_held:
        return True, None
    try:
        found = await asyncio.to_thread(_stat_unless_missing, chunk.metadata.source_file)
    except OSError:
        logger.warning("Could not inspect the source of chunk %s", chunk_id, exc_info=True)
        return False, (
            f"Error: could not access chunk {chunk_id}'s source file; nothing was deleted. "
            "Retry once it is accessible."
        )
    if found is None:
        return True, None
    if not stat.S_ISREG(found.st_mode):
        return False, (
            f"Error: chunk {chunk_id}'s source is not a regular file; nothing was deleted. "
            "Repair or reindex the source and retry."
        )
    return False, None


async def _delete_row_of_missing_source(
    app: AppContext,
    chunk: Chunk,
    chunk_id: str,
    confirm_project_shared: bool,
    *,
    surface: str,
    mechanism: Literal["param", "request"],
) -> ChunkDeletion | ChunkFailure:
    """Remove the row of a chunk whose source file is missing; the source is not written (#2842).

    Runs under the source's locks. The checks that decide the delete read the
    writer inside the delete's own transaction, so nothing commits between
    them and the delete (#3202): a redaction hold placed or a re-scope made
    since the locked fetch is judged here. The config-level read-only and
    managed-source gates are asked again here too, as the rewrite asks them
    again after its locks: ``_locked_chunk`` asked them before it waited, and
    root reconciliation can change both meanwhile. The rewrite's own gates
    (stored read-only flags, exclusion, the scope-loss guard) are left out, as
    on the web route: they protect bytes and a re-index, and there is neither.
    """
    source_file = chunk.metadata.source_file
    async with untracked_write(app) as provenance_session_id:
        async with _gated_delete_transaction(app):
            fresh = await app.storage.get_chunk(chunk.id, exclude_withheld=True, read_writer=True)
            # Resolved here, not before the wait: a project tier unregistered
            # meanwhile puts the caller outside a project its row still names.
            if fresh is None or not in_boundary(fresh, caller_boundary(app)):
                return ChunkFailure.not_found(chunk_id)
            if str(fresh.metadata.source_file) != str(source_file):
                raise RetryableError(
                    f"chunk {chunk_id} moved to another source file while it was deleted; "
                    "nothing was deleted. Retry."
                )
            if app.index_engine.is_read_only_source(source_file):
                return ChunkFailure(f"Error: {SOURCE_READ_ONLY_DETAIL}")
            if not app.index_engine.is_managed_source(source_file, fresh.metadata):
                return ChunkFailure(f"Error: {UNMANAGED_SOURCE_DETAIL}")
            refusal = _gate_b_refusal(
                fresh.metadata,
                chunk_id,
                confirm_project_shared,
                surface=surface,
                mechanism=mechanism,
            )
            if refusal is not None:
                return refusal
            deleted = await app.storage.delete_chunks([chunk.id], finalize_emptied=True)
        if not deleted:
            return ChunkFailure.not_found(chunk_id)
        app.search_pipeline.invalidate_cache()
        await flag_untracked_write(app, provenance_session_id)
    return ChunkDeletion(
        f"Memory deleted from the index: chunk {chunk_id}\n"
        f"- Source file {source_file} was missing and was left untouched"
    )


@dataclass(frozen=True)
class ChunkDeletion:
    """A completed deletion and its path-free notices."""

    message: str
    notices: tuple[str, ...] = ()

    def __str__(self) -> str:
        return self.message + _mcp_bullets(self.notices)


async def _delete_chunk(
    app: AppContext,
    uid: UUID,
    chunk_id: str,
    confirm_project_shared: bool,
    *,
    surface: str = "mem_delete",
    mechanism: Literal["param", "request"] = "param",
    precheck: Callable[[Chunk], Awaitable[ChunkFailure | _Postcheck]] | None = None,
    index_only_if_missing: bool = False,
    explain_read_only: bool = False,
) -> ChunkFailure | ChunkDeletion:
    """Remove one chunk's lines from its file and re-index it: ``mem_delete``'s chunk branch.

    ``precheck`` runs under the file's locks, after every gate and before the
    pre-image read, on the fresh chunk; a failure it returns is the refusal and
    nothing past it runs. Otherwise it returns a check to run between the
    rewrite and re-index. ``mem_dedup_remove`` uses it to recheck the keeper.
    ``surface`` names the tool in the consent audit and its log line.
    ``explain_read_only`` sends a chunk stored read-only down the write path,
    where a line break other than LF is named with its repair (#3793), instead
    of refusing it at the flag; the dedup removal
    leaves it off, since its ``precheck`` reads both members' files first.

    ``index_only_if_missing=True`` removes the chunk from the index without
    writing the file when the source file is missing, as the web route's chunk
    delete does (#2842); without it a missing source is refused. It does not
    combine with ``precheck``, whose checks are about the file the rewrite
    would change.
    """
    from memtomem.tools.entry_replacement import entry_replacement
    from memtomem.tools.memory_writer import line_removal_edit, remove_lines

    assert precheck is None or not index_only_if_missing
    # Serialize the read → rewrite → re-index → rollback span on the
    # chunk's source file; re-fetch fresh under the lock (issue #1570).
    async with _locked_chunk(app, uid, chunk_id, rewrite_guard=not index_only_if_missing) as (
        chunk,
        lock_err,
        cross_process_held,
    ):
        if lock_err:
            return lock_err
        assert chunk is not None
        if index_only_if_missing:
            missing, refusal = await _source_missing_for_delete(chunk, chunk_id, cross_process_held)
            if refusal is not None:
                return ChunkFailure(refusal)
            if missing:
                return await _delete_row_of_missing_source(
                    app,
                    chunk,
                    chunk_id,
                    confirm_project_shared,
                    surface=surface,
                    mechanism=mechanism,
                )
            # The guard ``_locked_chunk`` left out for this caller, asked under
            # the same locks on the same row, before anything below rewrites.
            refusal = await _scope_loss_refusal(app, chunk, chunk_id)
            if refusal is not None:
                return ChunkFailure(refusal)
        if not cross_process_held:
            # See ``mem_edit``: this branch removes the chunk's lines from
            # the file, so it may not run on a span that took no
            # cross-process lock (#2346).
            return ChunkFailure(_degraded_source_error(chunk_id))
        meta = chunk.metadata
        if meta.redaction_count or (meta.source_read_only and not explain_read_only):
            return ChunkFailure(f"Error: {SOURCE_READ_ONLY_DETAIL}")
        # Confirm gate on the fresh chunk: a migrate could have re-scoped
        # it while we waited for the lock (see mem_edit for the rationale).
        gate = _gate_b_refusal(
            meta, chunk_id, confirm_project_shared, surface=surface, mechanism=mechanism
        )
        if gate is not None:
            return gate
        try:
            # An entry file in a repository that opted in is retired, and a part
            # of one is not deleted (ADR-0051).
            replacement = await asyncio.to_thread(
                entry_replacement,
                app.index_engine,
                chunk,
                line_removal_edit(
                    meta.source_file,
                    meta.start_line,
                    meta.end_line,
                    expected_source_span_hash=meta.source_span_hash,
                ),
                storage=app.storage,
                project_memory_dirs=app.config.indexing.project_memory_dirs,
                deletes=True,
            )
        except MemoryScopeError as exc:
            return ChunkFailure(f"Error: {exc}")
        postcheck = await precheck(chunk) if precheck is not None else None
        if isinstance(postcheck, ChunkFailure):
            return postcheck
        stats, mutate_err = await _mutate_file_and_reindex(
            app,
            meta.source_file,
            # See ``mem_edit``: the pre-image's identity is what keeps this
            # from recreating a source somebody else already removed (#2367).
            None
            if meta.source_read_only
            else lambda pre: remove_lines(
                meta.source_file,
                meta.start_line,
                meta.end_line,
                expected_source_span_hash=meta.source_span_hash,
                expected_identity=pre.identity,
            ),
            op="delete",
            stored=meta,
            postcheck=postcheck,
            verify_removed=chunk if precheck is not None else None,
            replacement=replacement,
        )
        if mutate_err:
            return mutate_err
        assert stats is not None
        if replacement is not None:
            return ChunkDeletion(
                f"Memory deleted from {meta.source_file}\n"
                "- The file stays in the repository as one line so that other changes to it merge",
                _rewrite_notices("delete", stats, meta.source_file),
            )
        notices = _rewrite_notices("delete", stats, meta.source_file)
        if precheck is not None and stats.errors:
            notices += (
                "The lines were removed, but indexing reported errors. "
                "Check the source and reindex it before scanning for duplicates again.",
            )
        return ChunkDeletion(
            f"Memory deleted from {meta.source_file}\n"
            f"- Lines {meta.start_line}-{meta.end_line} removed\n"
            f"- Re-indexed: {stats.indexed_chunks} chunks",
            notices,
        )


@mcp.tool()
@tool_handler
@register("crud")
async def mem_delete(
    chunk_id: str | None = None,
    source_file: str | None = None,
    namespace: str | None = None,
    confirm_project_shared: bool = False,
    ctx: CtxType = None,
) -> str:
    """Delete memory entries from the index (and optionally from the source file).

    When chunk_id is given, the specific chunk's line range is removed from
    the markdown file and the file is re-indexed. If that file is missing
    from disk, the chunk is removed from the index instead, as the Web UI's
    chunk delete does; the source is not written.
    Where a repository keeps one file per shared memory, a memory is deleted
    only whole: one part of a longer one is refused, and the answer says how.
    When source_file is given, all chunks from that file are removed from the
    index (the file itself is NOT deleted).
    When namespace is given, all chunks in that namespace are removed from the index.
    ADR-0011: deleting project_shared chunks requires
    ``confirm_project_shared=True``. Bulk source deletes are all-or-nothing:
    if any matched chunk is project_shared, the whole source delete is rejected.

    Args:
        chunk_id: UUID of a specific chunk to delete
        source_file: Path to remove all indexed chunks from
        namespace: Namespace to delete all chunks from
        confirm_project_shared: Required for project_shared chunks
    """
    from memtomem import privacy

    app = await _get_app_initialized(ctx)
    if chunk_id:
        # Spans its own session capture where the chunk is mutated
        # (``_mutate_file_and_reindex`` / ``_delete_chunk``).
        try:
            uid = UUID(chunk_id)
        except (ValueError, TypeError):
            return f"Error: invalid chunk ID format: {chunk_id}"

        result = await _delete_chunk(
            app,
            uid,
            chunk_id,
            confirm_project_shared,
            index_only_if_missing=True,
            explain_read_only=True,
        )
        return str(result)

    # Spanned around the bulk branches rather than inside them: each awaits
    # before it knows how much it deleted, and the flag has to name the
    # session that was live when the delete was issued (#3895).
    async with untracked_write(app) as provenance_session_id:
        if source_file:
            # ``source_file`` usually names a stored key, as ``mem_list`` prints it
            # or relative to the first memory dir as ``_validate_path`` reads it.
            # The key is matched as a string, never by resolving the request, and
            # is probed and deleted as stored (#2835): resolving would follow a
            # source that has become a symlink to another source's rows, and fold
            # a legacy NFD key to an NFC one with no rows. One that now resolves
            # to another file is refused before it is resolved: ``_validate_path``
            # and the locks below would act on the target, deleting its rows and
            # creating a sidecar beside it.
            from memtomem.storage.sqlite_helpers import norm_path, stored_key_moved

            raw = Path(source_file).expanduser()
            user_dirs = app.config.indexing.memory_dirs
            stored_key: Path | None = None
            if raw.is_absolute():
                stored_key = await app.storage.find_source_key(str(raw))
            elif user_dirs:
                # Joined to the dir as configured first. A key there that has
                # moved is refused below; resolving the dir instead would follow a
                # root that became a symlink to another root's key. Only when
                # nothing is stored under the configured spelling is the resolved
                # dir tried, for a root configured through a symlink.
                configured = Path(user_dirs[0]).expanduser()
                stored_key = await app.storage.find_source_key(str(configured / raw))
                if stored_key is None:
                    base = await asyncio.to_thread(norm_path, configured)
                    stored_key = await app.storage.find_source_key(str(Path(base) / raw))
            if stored_key is not None and await asyncio.to_thread(
                stored_key_moved, str(stored_key)
            ):
                return (
                    f"Error: {source_file} now resolves to another file (it became a symlink "
                    "after it was indexed), so its rows cannot be deleted by path here. "
                    "Delete it from the Sources tab of the web UI (mm web)."
                )
            sf_path, sf_err = _validate_path(
                str(stored_key) if stored_key is not None else source_file,
                app.config.indexing.memory_dirs,
                app.config.indexing.project_memory_dirs,
            )
            if sf_err:
                return sf_err
            assert sf_path is not None
            if stored_key is None:
                return (
                    f"Error: {source_file} is not an indexed source file. Pass the path "
                    "mem_list shows; other spellings of it are not resolved."
                )
            # Same per-file lock as the chunk branch (issue #1570) plus the
            # cross-process sidecar (#1587): without both locks, a concurrent
            # incremental ``index_file`` — in this process or another — can land
            # after this delete and re-upsert the whole file, silently
            # resurrecting the rows just removed. The Gate-B scope probe runs under
            # the locks too, and in one writer transaction with the delete, so it
            # sees the state the delete acts on (#3202).
            #
            # L2 through ``async_memory_file_lock`` (#2346): ``_validate_path``
            # resolves and range-checks ``source_file`` but never stats it, so
            # "clean up the rows for the file I deleted" reaches here with the
            # parent directory gone. This branch removes no bytes — it is a pure
            # index delete — so taking the sidecar would both recreate the removed
            # directory and, where the directory is simply not there (an unmounted
            # store), fail a delete that needs no file at all. An unwritable parent
            # still fails — that is permissions, not absence.
            from memtomem.context._atomic import (
                _CRUD_SIDECAR_LOCK_BUDGET_S,
                async_memory_file_lock,
            )

            try:
                async with (
                    app.get_memory_file_lock(sf_path),
                    async_memory_file_lock(sf_path, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S),
                ):
                    # No ``cross_process_held`` gate here, unlike the chunk branch:
                    # this branch writes no bytes (#2346's rule is about the file,
                    # not the rows). If the directory returned after the degrade,
                    # the worst case is rows removed for a file that is back, which
                    # the next index of that file restores.
                    async with _gated_delete_transaction(app):
                        scopes = await app.storage.list_scopes_by_source(stored_key, as_stored=True)
                        if "project_shared" in scopes and not confirm_project_shared:
                            logger.info(
                                "mem_delete rejected bulk project_shared source without confirmation",
                                extra={"source_file": str(sf_path), "scopes": sorted(scopes)},
                            )
                            return (
                                "Error: source_file delete would remove scope='project_shared' chunks; "
                                "pass confirm_project_shared=True to proceed. Bulk source deletes are "
                                "all-or-nothing; use chunk_id for per-chunk control."
                            )
                        # Same predicate as the gate — a source holding no
                        # project_shared chunks needed no consent.
                        if "project_shared" in scopes:
                            privacy.emit_project_shared_confirmation(
                                surface="mem_delete",
                                mechanism="param",
                                action="delete",
                                audit_context={"source_file": sf_path.name, "scopes": len(scopes)},
                            )
                        deleted = await app.storage.delete_by_source(stored_key, as_stored=True)
            except TimeoutError:
                return f"Error: {source_file} is locked by another process (migration in flight?); retry."
            app.search_pipeline.invalidate_cache()
            if deleted:
                # A bulk delete removes chunks an earlier provenance event may
                # still name, so the session's record no longer describes its
                # own chunk set.
                await flag_untracked_write(app, provenance_session_id)
            return f"Removed {deleted} chunks from index for {source_file}"

        if namespace:
            # Lock every source file currently holding chunks in the namespace
            # (issue #1570): a concurrent locked CRUD span on any of those files
            # would otherwise re-upsert it after this delete and resurrect its
            # rows. Keys are acquired in sorted order, so two multi-lock deletes
            # cannot deadlock each other, and every other CRUD path holds at most
            # one of these locks without acquiring more — no cycle is possible.
            # A file that gains namespace chunks after this snapshot is not
            # locked (same point-in-time semantics the unlocked delete had).
            #
            # This branch stays L1-only (no L2 sidecar) by design (#1587): it is a
            # DB-only bulk delete over N files with no file read/rewrite, and taking
            # N sidecars would add a shared-deadline multi-resource acquire for a
            # race whose only cross-process outcome — a concurrent add re-inserting
            # rows for a file that still exists on disk — is coherent
            # file-is-source-of-truth behavior, not corruption.
            sources = await app.storage.list_sources_by_namespace(namespace)
            lock_keys = sorted({AppContext.memory_file_lock_key(p) for p in sources})
            async with AsyncExitStack() as stack:
                for lock_key in lock_keys:
                    await stack.enter_async_context(app.get_memory_file_lock(lock_key))
                # ADR-0011 PR-D Gate B on bulk namespace delete. project_shared
                # memories can sit in the default namespace alongside user
                # memories, so the namespace string alone does not imply the
                # trust tier — probe the persisted scope set (under the locks and
                # in one writer transaction with the delete, so the gate sees the
                # state the delete acts on, #3202).
                async with _gated_delete_transaction(app):
                    ns_scopes = await app.storage.list_scopes_by_namespace(namespace)
                    if "project_shared" in ns_scopes and not confirm_project_shared:
                        logger.info(
                            "mem_delete rejected bulk project_shared namespace without confirmation",
                            extra={"namespace": namespace, "scopes": sorted(ns_scopes)},
                        )
                        return (
                            f"Error: namespace='{namespace}' delete would remove "
                            "scope='project_shared' chunks; pass confirm_project_shared=True "
                            "to proceed. Bulk namespace deletes are all-or-nothing; use "
                            "chunk_id for per-chunk control."
                        )
                    # Same predicate as the gate — a namespace holding no
                    # project_shared chunks needed no consent.
                    if "project_shared" in ns_scopes:
                        privacy.emit_project_shared_confirmation(
                            surface="mem_delete",
                            mechanism="param",
                            action="delete",
                            audit_context={"namespace": namespace, "scopes": len(ns_scopes)},
                        )
                    deleted = await app.storage.delete_by_namespace(namespace)
            app.search_pipeline.invalidate_cache()
            if deleted:
                await flag_untracked_write(app, provenance_session_id)
            return f"Removed {deleted} chunks from namespace '{namespace}'"

    return "Provide chunk_id, source_file, or namespace."


#: Apart from the whole-batch records of ``mem_batch_add``, whose keys callers choose.
_BATCH_ITEM_LEDGER = "mem_batch_add:item"


async def _batch_destination(
    app: AppContext, scope: TargetScope, file: str | None
) -> tuple[tuple[Path, TargetScope, Path | None] | str | None, WriteLayout | None, str]:
    """Where a batch goes and how the tier there keeps memory, decided once for the call.

    ``(what file= names, or its refusal; the layout; why it has none)``. Asked
    before the ledger: only a tier of day files answers a whole batch from it.
    """
    judged = _judge_explicit_file(app, file, scope) if file else None
    if isinstance(judged, str):
        return judged, None, judged
    target, effective_scope = (judged[0], judged[1]) if judged else (None, scope)
    try:
        layout = await _write_layout(app, scope=effective_scope, project_root=None, named=target)
    except MemoryScopeError as exc:
        return judged, None, f"Error: {exc}"
    return judged, layout, ""


def _entry_parts(entry: dict) -> tuple[str | None, str, list[str] | None]:
    """``(title, value, tags)`` of one ``mem_batch_add`` entry, as the caller gave them."""
    title = entry.get("key") or entry.get("title", "")
    return title or None, entry.get("value") or entry.get("content", ""), entry.get("tags")


def _batch_item_key(
    project_root: Path | None, key: str, namespace: str | None, at: int, item: tuple
) -> str:
    """The ledger key of one entry of a keyed batch: the caller's key, its place and content.

    Another batch under the same key shares no entry's key, unless it has the same
    entry at the same place. The project is part of it as well, as for a decision
    record. A digest, because the caller's key may be as long as a key can be.
    """
    parts = [key, str(project_root), namespace, at, item]
    text = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


_INTERRUPTED_ITEM = (
    "an earlier call with this key began to save this item and did not report the end. It is still "
    "running, or it stopped, so the item may be on disk without being indexed. It is not written "
    "again while the key is held (24h). Run `mm index` on the shared memories and search for it "
    "before you send it with a new key"
)


def _batch_saved_line(at: int, message: str, namespaces: dict[str, None], *, replay: bool) -> str:
    """The ``Saved:`` line of an item from ``_mem_add_core``'s answer; notes its namespace."""
    head, label = message.splitlines()[:2]
    namespaces[label] = None
    path = head.removeprefix("Memory added to ")
    return f"[{at}] {path}" + (" (by an earlier call with this key)" * replay)


async def _batch_add_entry_files(
    app: AppContext,
    entries: list[dict],
    *,
    project_root: Path | None,
    namespace: str | None,
    idempotency_key: str | None,
    author_notice: str | None,
    ctx: CtxType,
) -> str:
    """``mem_batch_add`` where each entry has a file of its own (ADR-0051).

    Every entry is one :func:`_mem_add_core`, with that function's checks under
    its own lock and its own ledger key. Nothing is undone: the answer says what
    happened to each entry, and one that is not confirmed is not among the saved.
    The project and the layout are the batch's: when the marker goes or changes
    meanwhile, the rest is not saved.
    """
    saved: list[str] = []
    uncertain: list[str] = []
    # By cause: a repository that takes no write refuses every entry for the same one.
    unsaved: dict[str, list[int]] = {}
    namespaces: dict[str, None] = {}
    replays = chunks = skipped = 0
    item = _BatchItem()
    # Items not tried once the setup changed, and why. The item that met the change
    # can itself be saved or uncertain, by another call with its key.
    stopped: list[int] = []
    stop_cause = _BATCH_STOPPED

    for at, entry in enumerate(entries):
        title, value, tags = _entry_parts(entry)
        if not value:
            skipped += 1
            continue
        key = None
        if idempotency_key is not None:
            key = _batch_item_key(
                project_root, idempotency_key, namespace, at, (title, value, tags)
            )
        if item.stop:
            # Nothing more is written. An earlier call can have saved this one.
            state, stored = "absent", None
            if key is not None:
                state, stored = await app.storage.idempotency_peek(_BATCH_ITEM_LEDGER, key)
            if stored is not None:
                replays += 1
                saved.append(_batch_saved_line(at, stored, namespaces, replay=True))
            elif state == "absent":
                stopped.append(at)
            else:
                uncertain.append(f"[{at}] {_INTERRUPTED_ITEM}")
            continue
        item = _BatchItem()
        try:
            message, stats = await _mem_add_core(
                content=value,
                title=title,
                tags=tags,
                file=None,
                namespace=namespace,
                template=None,
                ctx=ctx,
                scope="project_shared",
                confirm_project_shared=True,
                project_root_override=project_root,
                idempotency_key=key,
                ledger_tool=_BATCH_ITEM_LEDGER,
                event_type="batch_add",
                batch_item=item,
            )
        except Exception as exc:
            logger.error("mem_batch_add item %d failed", at, exc_info=True)
            message, stats = public_error_reply(exc), None
        if item.file is not None and not item.confirmed:
            uncertain.append(f"[{at}] {item.file} ({message.removeprefix('Error: ')})")
        elif stats is not None or message.endswith(_REPLAY_MARKER):
            replay = stats is None
            replays += replay
            chunks += stats.indexed_chunks if stats else 0
            saved.append(_batch_saved_line(at, message, namespaces, replay=replay))
        elif key is not None and _idempotency_in_progress_error(key) in message:
            uncertain.append(f"[{at}] {_INTERRUPTED_ITEM}")
        else:
            cause = message.removeprefix("Error: ")
            unsaved.setdefault(cause, []).append(at)
            if item.stop:
                stop_cause = cause
    if stopped:
        unsaved.setdefault(stop_cause, []).extend(stopped)

    total = len(entries) - skipped
    if unsaved or uncertain:
        result = (
            f"Error: {total - len(saved)} of {total} items were not confirmed as saved; "
            f"{len(saved)} were. Nothing was undone."
        )
    else:
        result = f"Batch add complete ({len(entries)} entries)"
    result += "".join(f"\n{label}" for label in namespaces)
    result += f"\n- Chunks indexed: {chunks}"
    if skipped:
        result += f"\n- Skipped: {skipped} entries (empty content)"
    result += "".join(f"\n- Saved: {line}" for line in saved)
    result += "".join(f"\n- Not confirmed: {line}" for line in uncertain)
    if uncertain:
        result += (
            "\n- Look at a file that is not confirmed before you send its item again. If the entry "
            "is whole, run `mm index` on the file."
        )
    result += "".join(f"\n- Not saved: {at}: {cause}" for cause, at in unsaved.items())
    if unsaved:
        result += (
            "\n- Send only the items that were not saved, not the whole batch."
            if idempotency_key is None
            else "\n- The repository's setup for shared memory changed meanwhile, and this key belongs "
            "to the earlier one. Send only the items that were not saved, with a new idempotency_key."
            if item.stop
            else "\n- With the same idempotency_key the whole batch can be sent again: no item is "
            "written twice."
        )
    if author_notice is not None and (saved or uncertain):
        result += f"\n- {author_notice}"
    if replays and replays == total:
        result += _REPLAY_MARKER
    return result


@mcp.tool()
@tool_handler
@register("crud")
async def mem_batch_add(
    entries: list[dict],
    namespace: str | None = None,
    file: str | None = None,
    force_unsafe: bool = False,
    scope: TargetScope = "user",
    confirm_project_shared: bool = False,
    idempotency_key: str | None = None,
    allow_namespace_mix: bool = False,
    ctx: CtxType = None,
) -> str:
    """Add multiple memory entries in one call (KV batch).

    Each entry dict should have "key" (title) and "value" (content), and
    optionally "tags" (list[str]).  All entries are appended to the same file
    and indexed once, all or none. In a repository that keeps one file per
    shared memory, ``project_shared`` entries are saved one by one, each in its
    own file: a failure undoes nothing, and the result lists which were saved.

    Like ``mem_add``, the default target is per namespace per day, and
    appending into a ``file`` that already holds a different namespace is
    refused unless ``allow_namespace_mix=True`` (issue #2005).

    Each entry's content passes through the same trust-boundary redaction
    guard as ``mem_add`` — routed through ``enforce_write_guard`` per
    entry (ADR-0011 PR-D refactor of the earlier inline-scan path) so
    the project_shared hard refusal is unbypassable on the batch path.
    If any entry matches a secret pattern, the whole batch is rejected
    — partial-success on a flagged batch would leak the transactional
    contract callers rely on. Pass ``force_unsafe=True`` to bypass for
    the whole batch (each hit item is recorded with a ``bypassed``
    outcome label per audit). When ``scope='project_shared'``,
    ``force_unsafe=True`` is hard-refused regardless: git history is
    forever (ADR-0011 §5).

    Each entry's full value is scanned regardless of length — the scan
    no longer truncates at a fixed window, so a secret embedded past any
    byte offset still trips the guard.

    Args:
        entries: List of {"key": "title", "value": "content", "tags": [...]}
        namespace: Namespace for all entries (default: config default)
        file: Target .md file.  If omitted, a timestamped file is created.
              It must be spelled as the path it resolves to: no symbolic
              link, junction or ``..`` on it.
        force_unsafe: When True, bypass the redaction guard for any flagged
                      entries. Each bypass is recorded per item with a
                      ``bypassed`` outcome and an audit line. It never
                      applies to ``scope="project_shared"`` — that
                      combination is hard-refused for the whole batch,
                      because git history cannot be retracted from clones.
        scope: ADR-0011 scope axis (``user`` / ``project_shared`` /
               ``project_local``). Applies to every entry in the batch.
        confirm_project_shared: Required when ``scope='project_shared'``
                                — Gate B explicit opt-in for git-tracked writes.
        idempotency_key: Optional client-chosen key (max 256 chars) making
                         this write idempotent for 24h: a retried call with
                         the same key returns the original result and performs
                         no new write. Only successful writes are recorded — a
                         failed call may be retried with the same key. Where a
                         shared memory is a file of its own, this holds for each
                         item instead: a saved one is not written again, and one
                         that is not confirmed keeps the key for 24h. Without
                         a key, semantics stay at-least-once (a transport retry
                         may duplicate the entries).
        allow_namespace_mix: When True, append even though ``file`` already
                             holds a different namespace. Re-indexing may then
                             restamp the existing entries' chunks with this
                             batch's namespace (issue #2005); without it such
                             a call is refused.
    """
    namespace = writable_namespace_arg(namespace)  # #2933, before anything is written
    if len(entries) > 500:
        return f"Error: batch too large (max 500 entries, got {len(entries)})."
    if idempotency_key is not None:
        key_err = _validate_idempotency_key(idempotency_key)
        if key_err:
            return key_err

    from memtomem import privacy
    from memtomem.tools.memory_writer import append_blocks, format_entry_block

    app = await _get_app_initialized(ctx)
    mismatch_msg = _check_embedding_mismatch(app)
    if mismatch_msg:
        return mismatch_msg

    # Fast-path idempotent replay before the redaction loop so a retry doesn't
    # re-record per-entry privacy outcomes. Authoritative re-check is under the
    # file lock below.
    # Where the tier keeps entry files, or cannot say, the key belongs to the items,
    # one record each (ADR-0051), and a batch recorded under it from somewhere else
    # says nothing about them.
    judged_file, layout, layout_error = await _batch_destination(app, scope, file)
    entry_files = not isinstance(judged_file, str) and (layout is None or layout.entry_files)
    if idempotency_key is not None and not entry_files:
        stored = await app.storage.idempotency_get("mem_batch_add", idempotency_key)
        if stored is not None:
            return stored + _REPLAY_MARKER

    async def refused(message: str, *, effect_reported: bool = False) -> str:
        # Every refusal from here to the claim answers through this (#3984).
        return await _refusal_unless_key_held(
            app,
            "mem_batch_add",
            None if entry_files else idempotency_key,
            message,
            effect_reported=effect_reported,
        )

    mdirs = app.config.indexing.memory_dirs
    pmdirs = app.config.indexing.project_memory_dirs

    # ADR-0011: derive the *effective* scope before running Gate A/B.
    # When the caller passes a ``file=`` path that lands in a
    # registered project tier directory, the indexer will tag the
    # resulting chunks with that project tier — so the gates must see
    # the same tier the chunks will end up in. A caller leaving scope
    # at its default ``user`` while pointing ``file=`` at a project-
    # shared path would otherwise bypass Gate B (no confirm required)
    # and Gate A (force_unsafe=True still allowed). Mirrors the
    # ``_mem_add_core`` inferred-scope contract.
    target: Path | None = None
    # Day-file base for the issue #2005 re-target, like ``_mem_add_core``.
    day_base: Path | None = None
    if isinstance(judged_file, str):
        return await refused(judged_file)
    if judged_file is not None:
        target, effective_scope, _ = judged_file
    else:
        effective_scope = scope

    # Gate B (surface layer). Mirrors mem_add — explicit confirm
    # required for any project_shared write, batch or single.
    if effective_scope == "project_shared" and not confirm_project_shared:
        hint = (
            ""
            if effective_scope == scope
            else " (scope inferred from file= path; the target directory is "
            "a registered project_shared tier)"
        )
        return await refused(
            "Error: scope='project_shared' writes to a git-tracked "
            f"directory. Pass confirm_project_shared=True to proceed.{hint}"
        )

    # ADR-0011 §5 Gate B consent (#2306). One line per batch: one
    # confirmation authorised the whole set, and every entry lands in the
    # same tier. The count says how much it covered.
    if effective_scope == "project_shared":
        privacy.emit_project_shared_confirmation(
            surface="mem_batch_add",
            mechanism="param",
            audit_context={
                "namespace": namespace,
                "entries": len(entries),
                "scope_inferred_from_path": effective_scope != scope,
            },
        )

    # Trust-boundary redaction guard. Each entry routes through
    # ``enforce_write_guard(record_outcome=False)`` so the
    # project_shared force_unsafe hard refusal applies on the batch
    # path too — the earlier inline ``privacy.scan`` + manual
    # ``record`` pattern bypassed gate A and was the bypass route
    # ADR-0011 §5 explicitly closes. We collect decisions first and
    # only record outcomes after deciding whether to commit the
    # whole batch (transactional invariant: no pass record on a
    # rejected batch).
    from memtomem.tools.memory_writer import entry_guard_text, entry_open_fence

    # As in ``_mem_add_core`` (ADR-0051): one author for the batch, in each entry.
    if layout is None:
        return await refused(layout_error)
    author_notice = layout.notice(*[entry.get("tags") for entry in entries])

    def _entry_fields(entry: dict) -> tuple[str | None, str, list[str] | None]:
        """``(title, value, tags)`` as the block is written; the guard reads the same."""
        title, value, tags = _entry_parts(entry)
        return title, value, layout.tagged(tags)

    # A block that leaves a fence open would make every block after it, and every
    # later entry in the file, code inside it (#3618). The whole batch is refused,
    # before any guard decision is taken or recorded.
    open_fences = []
    for idx, entry in enumerate(entries):
        entry_title, value, entry_tags = _entry_fields(entry)
        if value and entry_open_fence(value, entry_title, entry_tags) is not None:
            open_fences.append(idx)
    if open_fences:
        return await refused(
            f"Error: items at indices {open_fences} leave a code fence open, so every "
            "entry written to the file after them would be indexed inside that fence. "
            "Whole batch rejected; close the fences and retry."
        )

    unusable: dict[str, list[int]] = {}
    for idx, entry in enumerate(entries):
        entry_title, value, entry_tags = _entry_fields(entry)
        if value and (reason := layout.refusal(value, entry_title, entry_tags)) is not None:
            unusable.setdefault(reason, []).append(idx)
    if unusable:
        why = " ".join(f"items at indices {at}: {reason}" for reason, at in unusable.items())
        return await refused(f"Error: {why}")

    decisions: list[tuple[int, str, int]] = []  # (idx, decision, hit_count)
    for idx, entry in enumerate(entries):
        entry_title, value, entry_tags = _entry_fields(entry)
        if not value:
            continue
        guard = privacy.enforce_write_guard(
            entry_guard_text(value, entry_title, entry_tags),
            surface="mem_batch_add",
            force_unsafe=force_unsafe,
            scope=effective_scope,
            audit_context={
                "namespace": namespace,
                "file": file,
                "item_idx": idx,
                "scope": effective_scope,
                "scope_inferred_from_path": effective_scope != scope,
            },
            record_outcome=False,
        )
        decisions.append((idx, guard.decision, len(guard.hits)))

    blocked = [d for d in decisions if d[1] == "blocked"]
    blocked_shared = [d for d in decisions if d[1] == "blocked_project_shared"]
    if blocked_shared:
        # Hard-refusal on project_shared force_unsafe — record blocked_project_shared
        # for each hit item, no pass for clean items (transactional reject).
        for _ in blocked_shared:
            privacy.record("blocked_project_shared", "mem_batch_add")
        idxs = [d[0] for d in blocked_shared]
        return await refused(
            f"Error: items at indices {sorted(idxs)} match privacy patterns "
            "and force_unsafe=True is not permitted on scope='project_shared' "
            "(git history is forever). Whole batch rejected. Move flagged "
            "items to scope='project_local' or scope='user' to bypass."
        )
    if blocked:
        for _ in blocked:
            privacy.record("blocked", "mem_batch_add")
        idxs = [d[0] for d in blocked]
        return await refused(
            f"Error: items at indices {sorted(idxs)} match privacy patterns; "
            "whole batch rejected. Resubmit with hit items removed, or pass "
            "force_unsafe=True to bypass (audit-logged)."
        )

    if layout.entry_files:
        # One entry per file (ADR-0051), each with its own guard outcome.
        return await _batch_add_entry_files(
            app,
            entries,
            project_root=layout.project_root,
            namespace=namespace,
            idempotency_key=idempotency_key,
            author_notice=author_notice,
            ctx=ctx,
        )

    # Batch will commit — record per-entry outcomes and emit bypass
    # audits for any force-unsafe hits.
    for idx, decision, hit_count in decisions:
        if decision == "bypassed":
            privacy.record("bypassed", "mem_batch_add")
            value = entries[idx].get("value") or entries[idx].get("content", "")
            privacy.emit_bypass_audit(
                surface="mem_batch_add",
                content_chars=len(value),
                hits=hit_count,
                audit_context={
                    "namespace": namespace,
                    "file": file,
                    "item_idx": idx,
                    "scope": effective_scope,
                },
            )
        else:
            privacy.record("pass", "mem_batch_add")

    if target is None:
        # ADR-0011: scope-aware default-dated file target. Mirrors
        # ``_mem_add_core`` so MCP ``mem_batch_add(scope='project_shared')``
        # lands in the project's ``.memtomem/memories/`` directory, not
        # the user-tier path.
        from memtomem.errors import ConfigError
        from memtomem.memory_scope import (
            is_project_tier_registered,
            project_tier_registration_error,
            require_user_base,
            resolve_project_tier_write_dir,
        )
        from memtomem.server.tools.search import _resolve_project_context_root

        if effective_scope == "user":
            # No silent cwd fallback: an empty ``memory_dirs`` must name
            # the config field, not write under the server's cwd (#1768).
            try:
                base = require_user_base(mdirs, pmdirs)
            except ConfigError as exc:
                return await refused(f"Error: {exc}")
        else:
            project_root = _resolve_project_context_root(app)
            try:
                # A linked tier is refused, as in ``_mem_add_core`` (#3623).
                base = resolve_project_tier_write_dir(effective_scope, project_root)
            except MemoryScopeError as exc:
                return await refused(f"Error: {exc}")
            # ADR-0011 PR-D round 6: refuse if the resolved tier dir is
            # not registered in IndexingConfig.project_memory_dirs.
            # Otherwise the row's scope flips to project but the read
            # surface / watcher cannot see it.
            if not is_project_tier_registered(base, pmdirs):
                return await refused(
                    f"Error: {project_tier_registration_error(base, effective_scope)}"
                )
        # Per-namespace day file (issue #2005) — same contract and same
        # pre-lock-guess/in-lock-retarget split as ``_mem_add_core``.
        day_base = base
        _, candidate_ns = await capture_session_and_namespace(app, namespace)
        # Judged where it resolves, as in ``_mem_add_core`` (#2807).
        try:
            target = layout.target(base, candidate_ns, app.config, scope=effective_scope)
        except MemoryScopeError as exc:
            return await refused(f"Error: {exc}")

    assert target is not None

    def _append_entries(path: Path, judged: JudgedSource) -> tuple[int, Appended]:
        """Append all non-empty entries in ONE write; returns the skipped
        count and what was appended. Composing every block up front and doing a single append
        makes the batch all-or-nothing (issue #1573) — a mid-batch failure
        can no longer leave entries ``0..k-1`` stranded on disk. Runs in one
        worker thread so formatting up to 500 blocks doesn't block the loop.

        The target is a parameter rather than a closure variable: the #2005
        re-target loop below can rebind ``target``, and a closure would make
        the file this writes to depend on when the thread happened to read
        it.
        """
        skipped = 0
        blocks: list[str] = []
        for entry in entries:
            entry_title, value, entry_tags = _entry_fields(entry)
            if not value:
                skipped += 1
                continue
            blocks.append(format_entry_block(value, title=entry_title, tags=entry_tags))
        return skipped, append_blocks(path, blocks, judged=judged)

    # Serialize the batch append + re-index under the per-file lock (issue
    # #1570) plus the cross-process sidecar (#1587) so a concurrent
    # mem_edit/mem_delete rollback — in this process or another — cannot erase
    # these entries, same as the single-entry mem_add path above.
    from memtomem.context._atomic import (
        _CRUD_SIDECAR_LOCK_BUDGET_S,
        AppendLockError,
        async_writable_memory_file_lock,
    )

    # Same gauge span as ``_mem_add_core``: capture through provenance
    # event, so session teardown cannot snapshot around this write.
    async with app.write_in_flight():
        # Bounded re-target loop, same contract as ``_mem_add_core``
        # (issue #2005): the day file's name depends on the namespace, which
        # is only authoritative once resolved inside the lock.
        from memtomem.indexing.append_attribution import append_region
        from memtomem.indexing.engine import PrivacyRejection
        from memtomem.tools.memory_mutation import (
            appended_valve_text,
            preexisting_open_fence_notice,
        )

        # As in ``_mem_add_core``: set once the append wrote something.
        appended_durable = False
        # Set right before the re-index. A batch of only empty entries appends
        # nothing and still re-indexes the file, which can rewrite its chunks, so
        # an exit after this point is treated as one that may have written —
        # conservatively, including a cancel while the index waits for its lock.
        index_entered = False
        try:
            for _attempt in range(NS_RETARGET_ATTEMPTS):
                # Before the sidecar acquire: ``memory_lock_path`` RESOLVES the target, so a day file that is a symlink into a protected root gets its ``.lock`` created inside that root — a write into the directory we are about to refuse to write. The in-lock gate stays authoritative for the final target.
                if app.index_engine.is_read_only_source(target):
                    return await refused(f"Error: {READ_ONLY_TARGET_DETAIL}")
                try:
                    async with (
                        app.get_memory_file_lock(AppContext.resolved_memory_file_lock_key(target)),
                        async_writable_memory_file_lock(
                            target,
                            resolved_append=True,
                            timeout=_CRUD_SIDECAR_LOCK_BUDGET_S,
                        ),
                    ):
                        # Inside the lock for the same write-time-namespace reason as
                        # ``_mem_add_core`` — the session can change during the lock wait
                        # — and in one acquisition with the session id for the same
                        # reason: split, a transition between them would file the chunks
                        # and their provenance under different sessions.
                        provenance_session_id, effective_ns = await capture_session_and_namespace(
                            app, namespace
                        )
                        try:
                            retarget = _day_file_retarget(
                                app,
                                target=target,
                                day_base=day_base,
                                layout=layout,
                                effective_ns=effective_ns,
                            )
                            layout.recheck(target)
                        except MemoryScopeError as exc:
                            return await refused(f"Error: {exc}")
                        if retarget is not None:
                            target = retarget
                            continue
                        # #2488 excluded-target refusal, as in ``_mem_add_core``.
                        if app.index_engine.is_excluded(target):
                            return await refused(f"Error: {EXCLUDED_TARGET_DETAIL}")
                        if app.index_engine.is_read_only_source(target):
                            return await refused(f"Error: {READ_ONLY_TARGET_DETAIL}")
                        # Issue #2005 mixed-namespace refusal, same rule and same
                        # before-the-claim placement as ``_mem_add_core``.
                        mix_err = await _namespace_mix_refusal(
                            app, target, effective_ns, allow_namespace_mix=allow_namespace_mix
                        )
                        if mix_err is not None:
                            return await refused(mix_err)
                        index_ns = await namespace_for_append(
                            index_engine=app.index_engine, target=target, effective_ns=effective_ns
                        )
                        # The re-index after the append judges the whole file, so a
                        # file whose content may not be indexed is refused here,
                        # before anything durable — and, like the mix refusal, before
                        # the claim. ``force_unsafe`` covers this write only when the
                        # file holds nothing flagged or masked.
                        needs_valve = any(d[1] == "bypassed" for d in decisions)
                        refusal, judged = await _preflight_refusal(
                            app, target, op="mem_batch_add", needs_valve=needs_valve
                        )
                        if refusal is not None:
                            return await refused(refusal, effect_reported=True)
                        # As in ``_mem_add_core`` (#3916): a file already past the size
                        # the indexer reads is refused before the claim. A batch of only
                        # empty entries writes nothing, so it is not refused.
                        if any(_entry_fields(entry)[1] for entry in entries):
                            size_err = append_size_refusal(len(judged.data), 0)
                            if size_err is not None:
                                return await refused(f"Error: {size_err}")
                        # Idempotency claim under the lock (issue #1573), same protocol as
                        # ``_mem_add_core``: the global (tool, key) claim blocks a concurrent
                        # same-key batch even when it targets a different file. Taken after
                        # the re-target check and the guard so neither leaves a ledger row.
                        if idempotency_key is not None:
                            state, stored = await app.storage.idempotency_claim(
                                "mem_batch_add", idempotency_key
                            )
                            if state == "completed":
                                assert stored is not None  # completed rows always carry a result
                                return stored + _REPLAY_MARKER
                            if state == "pending":
                                return _idempotency_in_progress_error(idempotency_key)
                        # Release only for a failure before the append is durable (same rule
                        # as ``_mem_add_core``); once the single append lands the claim is
                        # never released, so a keyed retry can't duplicate the batch.
                        try:
                            (skipped, appended), cancelled = await _append_settled(
                                _append_entries, target, judged
                            )
                        except SourceChangedError:
                            if idempotency_key is not None:
                                await _release_idempotency_claim(
                                    app, "mem_batch_add", idempotency_key
                                )
                            return await _changed_append_refusal(
                                app, target, judged, op="mem_batch_add"
                            )
                        except AppendRefusedError as exc:
                            if idempotency_key is not None:
                                await _release_idempotency_claim(
                                    app, "mem_batch_add", idempotency_key
                                )
                            return f"Error: {exc}"
                        except Exception:
                            if idempotency_key is not None:
                                await _release_idempotency_claim(
                                    app, "mem_batch_add", idempotency_key
                                )
                            raise
                        # A batch of only empty entries returns here having written nothing.
                        appended_durable = bool(appended.text)
                        if cancelled is not None:
                            raise cancelled
                        # The append is already durable, so a failure from here on
                        # leaves content on disk that this session created but has
                        # no provenance event for — the watcher or ``mm index`` will
                        # index it later, outside the session. The handler around
                        # the loop says so before the error propagates.
                        index_entered = True
                        try:
                            stats = await app.index_engine.index_file(
                                target,
                                namespace=index_ns,
                                ingress_guarded=True,
                                force_unsafe=needs_valve,
                                # Bound to the judged file plus this append: the
                                # valve covers nothing another writer added since.
                                valve_text=(
                                    appended_valve_text(judged.data, appended.text)
                                    if needs_valve
                                    else None
                                ),
                                lock_held=True,
                                written_source=appended.source,
                                # One region for every entry: the batch's provenance
                                # event names the chunks the whole batch became, so
                                # no reader needs them entry by entry.
                                append_region=append_region(judged.data, appended.text),
                            )
                        except PrivacyRejection as exc:
                            # The entry is on disk and the result may not be indexed
                            # (e.g. a title the ingress never scanned). The claim stays
                            # pending, as for any failure after the durable append.
                            await mark_provenance_incomplete(app, provenance_session_id)
                            app.search_pipeline.invalidate_cache()
                            return exc.mutation_detail(
                                "mem_batch_add", outcome="appended", surface="mcp"
                            )
                        await _flag_imprecise_write(
                            app, provenance_session_id, stats, appended=bool(appended.text)
                        )
                        display_ns = await _written_namespace_label(
                            app, target, effective_ns, stats
                        )
                        result = (
                            f"Batch add complete ({len(entries)} entries) → {target}\n"
                            f"- Namespace: {display_ns}\n"
                            f"- Chunks indexed: {stats.indexed_chunks}"
                        )
                        if skipped:
                            result += f"\n- Skipped: {skipped} entries (empty content)"
                        # Part of the stored base result, as in ``_mem_add_core`` (#3165).
                        # Not for a batch of only empty entries: it appended nothing.
                        if stats.excluded_files and appended.text:
                            result += f"\n- {EXCLUDED_AFTER_APPEND_NOTICE}"
                        if stats.relinked_files and appended.text:
                            result += "\n- " + relinked_after_write_notice(
                                "batch", fold_path_form(str(judged.source_path))
                            )
                        # Indexed, but after a fence the file already left open (#3632).
                        # ``None`` for a batch that appended nothing.
                        elif not stats.excluded_files and (
                            fence_note := preexisting_open_fence_notice(judged, appended)
                        ):
                            result += f"\n- {fence_note}"
                        # Fill in the won claim under the lock. A complete failure leaves the
                        # row pending (never released — the append is durable), so a retry
                        # replays/blocks instead of duplicating.
                        if idempotency_key is not None:
                            try:
                                await app.storage.idempotency_complete(
                                    "mem_batch_add", idempotency_key, result
                                )
                            except Exception:
                                logger.warning(
                                    "idempotency ledger complete failed; mem_batch_add key left "
                                    "pending (retry blocks until TTL)",
                                    exc_info=True,
                                )
                except AppendLockError as exc:
                    return await refused(f"Error: {exc}")
                except TimeoutError:
                    # A reply, not a raise, so the handler around the loop never
                    # sees it: flag here, before the ticket is released.
                    if appended_durable or index_entered:
                        await mark_provenance_incomplete(app, provenance_session_id)
                        app.search_pipeline.invalidate_cache()
                    if appended_durable:
                        written = f"{len(entries) - skipped} of {len(entries)} entries were"
                        return "Error: " + _timed_out_after_append("mem_batch_add", target, written)
                    return f"Error: {target} is locked by another process (migration in flight?); retry."
                app.search_pipeline.invalidate_cache()
                # A batch of only empty entries wrote nothing, so the re-index's
                # ids, if any, are another writer's pending text, not this session's.
                if appended.text:
                    await record_write_provenance(
                        app,
                        session_id=provenance_session_id,
                        event_type="batch_add",
                        stats=stats,
                    )
                break
            else:
                return await refused(NS_RETARGET_EXHAUSTED_ERROR)
        except (Exception, asyncio.CancelledError):
            if appended_durable or index_entered:
                await mark_provenance_incomplete(app, provenance_session_id)
                app.search_pipeline.invalidate_cache()
            raise

    return result


@mcp.tool()
@tool_handler
@register("crud")
async def mem_add_redaction_stats(
    ctx: CtxType = None,
) -> str:
    """Return a JSON snapshot of redaction-guard outcomes since process start.

    Outcome labels:
        blocked  — write rejected because content matched a privacy pattern.
        pass     — write proceeded; content matched no patterns.
        bypassed — write proceeded with ``force_unsafe=True`` despite a match.

    The ``by_tool`` map breaks the same outcomes down by ingress tool
    (``mem_add``, ``mem_batch_add``).

    Counts reflect attempted *write outcomes*, not raw scans. A rejected
    ``mem_batch_add`` records ``blocked`` once per hit item but does not
    record ``pass`` for the clean siblings in the same rejected batch
    (no write occurred for them). Summing
    ``blocked + pass + bypassed`` therefore equals the count of actual
    or attempted writes that reached the guard, not the total number
    of entries inspected.
    """
    from memtomem import privacy

    return json.dumps(privacy.snapshot(), indent=2)
