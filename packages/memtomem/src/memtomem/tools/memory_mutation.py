"""Surface-neutral helpers for the cross-process memory-CRUD write span (#1587).

The MCP tools (``server/tools/memory_crud``) hold the per-file in-process lock
(L1, ``AppContext.get_memory_file_lock``) plus the cross-process sidecar (L2).
The web routes and CLI reach the same markdown files but have no ``AppContext``,
so they take only L2 — and that is sufficient: L2's in-process guard serializes
same-process web handlers (so they queue in memory instead of spending the
flock's timeout budget on each other) while the flock serializes across
processes. That guard is also what remains when the span runs on a source whose
directory has been removed and the sidecar has to be skipped (#2346); see the
lock-ordering invariant in :mod:`memtomem.context._atomic`.

These helpers give the web/CLI edit paths the same fresh-re-fetch-under-lock and
rollback contract the MCP tools already have, without threading an ``AppContext``
through the web layer.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Literal

from memtomem._settlement import drain_thread_write, settle_thread_write
from memtomem.context import _atomic
from memtomem.context._atomic import async_memory_file_lock
from memtomem.errors import NamespaceResolutionError, StorageError
from memtomem.search.visibility import chunk_in_scope_boundary
from memtomem.storage.sqlite_errors import is_writer_busy
from memtomem.storage.sqlite_helpers import fold_path_form
from memtomem.source_provenance import (
    EXCLUDED_AFTER_APPEND_NOTICE,
    ExcludedSourceError,
    ReadOnlySourceError,
    RewriteRefusedError,
    SourceMissingError,
    StaleSourceProvenanceError,
    UnmanagedSourceError,
    UnsupportedSourceError,
    relinked_after_write_notice,
)
from memtomem.tools.memory_writer import (
    RestoreOutcome,
    SourceChangedError,
    SourcePathChangedError,
    StoredReadOnlyError,
    WrittenSource,
    explain_read_only_span,
    holds_pre_image,
    read_bound_pre_image,
    restore_pre_image_quietly,
)

if TYPE_CHECKING:
    from memtomem.indexing.engine import MutationOutcome, RemedySurface
    from memtomem.tools.memory_writer import Rewrite
    from memtomem.tools.entry_replacement import EntryReplacement
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path
    from uuid import UUID

    from memtomem.models import Chunk, ChunkMetadata, IndexingStats
    from memtomem.tools.memory_writer import Appended, JudgedSource, PreImage

logger = logging.getLogger(__name__)


class MutationWriterBusyError(StorageError):
    """:func:`mutate_source_and_reindex` met a held writer (#4648).

    ``outcome`` is what it left. ``not_written``: nothing was changed.
    ``rolled_back``: the file is restored and its index rows are confirmed.
    ``index_unconfirmed``: the file is restored and the rows are not, so a retry
    needs a reindex first. A ``StorageError``, because a batch caller records
    that type as one file's error and goes on.
    """

    def __init__(self, outcome: Literal["not_written", "rolled_back", "index_unconfirmed"]) -> None:
        super().__init__(
            {
                "not_written": "the store's writer is busy; nothing was changed. Retry.",
                "rolled_back": "the store's writer is busy; the change was rolled back. Retry.",
                "index_unconfirmed": (
                    "the store's writer is busy; the change was rolled back and the source file "
                    "restored, but the index may be out of date. Reindex the source before "
                    "retrying."
                ),
            }[outcome]
        )
        self.outcome = outcome


@asynccontextmanager
async def locked_source_chunk(
    storage,
    chunk_id: UUID,
    *,
    project_context_root: Path | None,
    index_guard,
    budget: float | None = None,
) -> AsyncIterator[tuple[Chunk | None, str | None, bool]]:
    """Yield ``(chunk, None, cross_process_held)`` with the chunk's source-file
    sidecar (L2) held and the chunk re-fetched fresh under it, or
    ``(None, reason, cross_process_held)`` where ``reason`` is one of
    ``"not_found"`` / ``"moved"`` / ``"locked"`` / ``"read_only"`` /
    ``"unmanaged"`` / ``"writer_busy"``.

    Two-step acquire (issue #1587): fetch once *unlocked* to learn the
    ``source_file`` (the lock key), acquire that file's sidecar, then re-fetch
    *under the lock* so ``start_line`` / ``end_line`` and ``scope`` reflect any
    write committed while we waited. Unlike the MCP ``_locked_chunk`` (which
    re-keys onto a moved file and holds the L1 lock too), a file moved by
    ``memory-migrate`` between the two fetches is reported as ``"moved"`` for the
    caller to retry — web/CLI callers re-issue the request rather than looping.
    ``"locked"`` means the sidecar acquire timed out. ``"writer_busy"`` means the
    re-fetch, which reads the store's writer, waited ``WRITER_WAIT_S`` for another
    task in this process to finish its transaction and gave up; nothing was read
    or changed. The read takes no SQLite lock, so another process's writer does
    not hold it up. Exactly one ``yield`` runs on every path.

    The re-fetch uses the writer after acquiring the lock. Its ``scope`` decides
    the caller's Gate-B check and its line range determines what the caller
    cuts from the file (#3202).

    The span is ``async_memory_file_lock``, not a bare sidecar acquire: this
    helper is reached for a *delete* as well as an edit, and a chunk can
    outlive the directory its source lived in. Taking the sidecar there would
    ``mkdir`` the removed directory back just to lock a delete (#2346), so on
    a vanished parent the span degrades to L2's in-process layer alone. What a
    caller holds on a successful yield is therefore "the full sidecar, or the
    same-loop guard when the source's directory is gone", and the third element
    says which.

    **A caller that gets ``cross_process_held=False`` must not write bytes to
    the source file.** The degraded span cannot exclude another process, and a
    directory recreated after the degrade can already hold a writer — so an
    edit would splice a file this span never locked, on line numbers taken
    from before it existed. Checking whether the file came back is not a
    substitute: that answer is stale the moment it is read. The bit is not,
    which is why the rule is stated on the bit. Row-level work stays allowed;
    the worst case there is a re-index re-adding what was removed.

    ``project_context_root`` is the caller's ADR-0011 boundary and is required
    — there is no value that safely means "skip the check", so a caller with no
    project context passes ``None`` to say exactly that. The boundary is
    applied at both fetches and the **second** one decides (ADR-0036):
    ``memory-migrate`` can re-scope a chunk while we wait for the sidecar, and
    a check on the discarded probe would be a check on a value the write never
    uses. An out-of-boundary chunk reports ``"not_found"``, the same reason a
    missing id gets, so callers cannot tell them apart. So does a chunk under a
    redaction hold (#2777), screened at the same two fetches.
    """
    if budget is None:
        # Resolve at call time so tests can monkeypatch the module constant.
        budget = _atomic._CRUD_SIDECAR_LOCK_BUDGET_S
    chunk = await storage.get_chunk(chunk_id, exclude_withheld=True)
    if chunk is None or not chunk_in_scope_boundary(chunk.metadata, project_context_root):
        yield None, "not_found", False
        return
    resolved = chunk.metadata.source_file.expanduser().resolve()
    # Here, not in the caller: this is the path the acquire below will lock, and
    # only this function knows it. A caller's own gate judges an *earlier* fetch,
    # so a ``memory-migrate`` landing between the two makes us lock the protected
    # source — and the post-lock fetch then agrees with ``resolved``, so the
    # ``"moved"`` refusal does not fire either. Acquiring creates
    # ``.<name>.lock`` beside the source with ``O_RDWR | O_CREAT``.
    if index_guard is not None and index_guard.is_read_only_source(resolved):
        yield None, "read_only", False
        return
    # Same place for the same reason: a source outside every memory directory
    # gets no sidecar beside it. ``"unmanaged"`` is a refusal of its own so a
    # caller can say which of the two it was.
    if index_guard is not None and not index_guard.is_managed_source(resolved, chunk.metadata):
        yield None, "unmanaged", False
        return
    # ``acquired`` distinguishes a timeout from the sidecar *acquire* (→ report
    # "locked") from a ``TimeoutError`` raised by the caller's own body after we
    # yielded — that must propagate, not be masked as a lock timeout or trigger
    # a second yield (which would break the @asynccontextmanager protocol).
    acquired = False
    try:
        async with async_memory_file_lock(resolved, timeout=budget) as cross_process_held:
            acquired = True
            try:
                fresh = await storage.get_chunk(chunk_id, exclude_withheld=True, read_writer=True)
            except StorageError as exc:
                if not is_writer_busy(exc):
                    raise
                yield None, "writer_busy", cross_process_held
                return
            if fresh is None or not chunk_in_scope_boundary(fresh.metadata, project_context_root):
                yield None, "not_found", cross_process_held
                return
            if fresh.metadata.source_file.expanduser().resolve() != resolved:
                yield None, "moved", cross_process_held
                return
            yield fresh, None, cross_process_held
    except TimeoutError:
        if acquired:
            raise
        # Nothing was acquired, so nothing is held — report it as such rather
        # than letting a caller read the default as "you have the flock".
        yield None, "locked", False


async def mutate_source_and_reindex(
    index_engine,
    source_file: Path,
    mutate: Callable[[PreImage], Rewrite | None] | None,
    *,
    force_unsafe: bool = False,
    stored: ChunkMetadata | None = None,
    op: str = "edit",
    surface: RemedySurface = "web",
    replacement: EntryReplacement | None = None,
) -> IndexingStats:
    """Backup-read → ``mutate`` (in a worker thread) → incremental re-index with
    ``lock_held=True``, restoring the pre-image and re-raising on failure.

    The caller MUST already hold ``source_file``'s **full** L2 sidecar via
    :func:`locked_source_chunk` — that is, it must have yielded
    ``cross_process_held=True``. This function writes bytes, and #2346's rule
    is that a degraded span does not; the callers refuse before reaching here.
    ``lock_held=True`` skips the nested engine acquire that would otherwise
    self-deadlock. Mirrors the MCP
    ``_mutate_file_and_reindex`` rollback contract, giving the web edit path the
    rollback it previously lacked.

    The pre-image goes back only when the source is still the file it was read
    from: that lock binds cooperating writers, never an external ``rm`` / ``mv``
    / save-via-rename, so an unconditional write would recreate a file somebody
    deleted while this ran (#2347). The restore reports instead of raising, and
    this function always re-raises the *body's* exception — the route
    (``web/routes/chunks.py``) classifies on its type, and a restore's own
    ``ENOENT`` arriving in its place would answer 500 to a transient failure the
    caller should have been told to retry. What the restore did is said in the
    log; for a ``NamespaceResolutionError`` it is also attached to the
    re-raised exception (below), because the route's answer to that type
    depends on it (#4033).

    ``mutate`` receives the pre-image so the write it performs can refuse on the
    same identity the rollback would check (#2367); a mutation that refuses says
    so with a ``SourceChangedError`` and is not rolled back, since it wrote
    nothing to roll back.

    A source indexing now skips raises :class:`ExcludedSourceError` before
    anything is read or written: its re-index would return zeroed stats and
    leave the old chunks searchable beside the new bytes (#2488). A source under
    a read-only index root raises :class:`ReadOnlySourceError` in the same
    place and for the same reason — refusing before the read is what keeps a
    write off a file another tool owns, whatever the stored per-chunk flag says.
    A source outside every memory directory raises :class:`UnmanagedSourceError`
    there too; ``stored`` is the metadata of the chunk ``source_file`` came
    from, for :meth:`~memtomem.indexing.engine.IndexEngine.is_managed_source`.
    Before ``mutate`` runs, the engine judges the file as it stands, as in the
    MCP twin: content that may not be indexed is recorded, held, and raised as
    :class:`~memtomem.indexing.engine.PrivacyRejection` with
    ``mutation_outcome="not_written"``; a reviewed masking manifest, or a forced
    edit of a file that already holds something flagged, raises
    :class:`~memtomem.indexing.engine.MutationBlockedError`, as does a rewrite
    that would re-index the source's project rows as another scope or go
    through a key that now names another file (#2923). A refusal of the
    result after the write restores the pre-image and re-raises with
    ``mutation_outcome="rolled_back"`` (or ``"rolled_back_unverified"`` when
    file identity was unavailable, #4057), without the rollback re-index that
    would lift the hold the refusal placed; a restore that could not run (a
    failure, a file with more than one hard-linked name, #3985) re-raises with
    ``"not_rolled_back"``, and one that found the file changed with
    ``"superseded"`` (:func:`outcome_after_restore`). A
    :class:`~memtomem.errors.NamespaceResolutionError` from past the write
    carries the restore's :class:`RestoreOutcome` as ``restore_outcome``, so
    the route can tell a restored file from one it may not have restored
    (#4033). A held writer, met by the scope check or by the re-index, is raised
    as :class:`MutationWriterBusyError` with what it left, unless the restore did
    not put the file back; then the original error is re-raised (#4648).

    ``mutate=None`` is for a chunk stored ``source_read_only`` (#3793), as in
    the MCP twin: every gate above runs, and in place of the write
    :func:`~memtomem.tools.memory_writer.explain_read_only_span` raises
    ``NonLfLineBreakError`` or ``StoredReadOnlyError`` from the pre-image the
    preflight judged, before the rollback region, having written nothing.

    ``replacement`` does the edit of an entry file instead of ``mutate``
    (``tools/entry_replacement.py``, ADR-0051). It runs after every gate, on the
    same pre-image, and has its own answers: nothing below rolls back for it.
    """
    if index_engine.is_excluded(source_file):
        raise ExcludedSourceError(str(source_file))
    if index_engine.is_read_only_source(source_file):
        raise ReadOnlySourceError(str(source_file))
    if not index_engine.is_managed_source(source_file, stored):
        raise UnmanagedSourceError(str(source_file))
    from memtomem.indexing.engine import MutationBlockedError, PrivacyRejection

    # ``source_file`` is the chunk's stored key. Re-indexing must not store its
    # project rows as another scope, and the write must not go through a key
    # that now names another file (#2923). Asked before the pre-image is read:
    # through a relinked key the read, the privacy preflight and its hold would
    # all act on the other file.
    try:
        refusal = await index_engine.rewrite_refusal(str(source_file), op=op, surface=surface)
    except StorageError as exc:
        if not is_writer_busy(exc):
            raise
        raise MutationWriterBusyError("not_written") from exc
    if refusal is not None:
        raise MutationBlockedError(refusal)
    try:
        pre_image, source_path = await asyncio.to_thread(read_bound_pre_image, source_file)
    except FileNotFoundError as exc:
        # Nothing read, nothing written (#2833).
        raise SourceMissingError(str(source_file)) from exc
    except SourcePathChangedError as exc:
        # A directory on the key's path replaced since ``rewrite_refusal``
        # checked it: nothing it led to is judged or held (#3806).
        from memtomem.indexing.scope_guard import path_changed_detail

        raise MutationBlockedError(path_changed_detail(source_file.name, op=op)) from exc
    except OSError as exc:
        # A chunk stored read-only whose source cannot be read keeps the
        # read-only refusal (#3793); a write still raises the error, among them
        # the ``UnsupportedSourceError`` of a path that is not a regular file
        # or is past the index size limit (#3805).
        if mutate is None:
            raise StoredReadOnlyError() from exc
        raise
    preflight = await asyncio.to_thread(
        index_engine.preflight_mutation, source_file, pre_image.data, source_path=source_path
    )
    if preflight.rejection is not None:
        rejection = await index_engine.refuse_mutation(source_file, preflight)
        rejection.mutation_outcome = "not_written"
        raise rejection
    if preflight.relinked:
        await index_engine.hold_relinked_mutation(source_file, preflight)
    blocker = preflight.blocker(op, source_file.name, needs_valve=force_unsafe)
    if blocker is not None:
        raise MutationBlockedError(blocker)
    if mutate is None:
        await asyncio.to_thread(explain_read_only_span, pre_image.data)
        raise AssertionError("explain_read_only_span returned")
    if replacement is not None:
        return await replacement.run(pre_image, source_path)
    mutation_completed = False
    try:
        written, cancelled = await settle_thread_write("memory rewrite", mutate, pre_image)
        mutation_completed = True
        if cancelled is not None:
            raise cancelled
        # The valve covers this edit only: bound to the judged file plus the
        # edit, and not forwarded when the rewrite read something else.
        valve_text = rewrite_valve_text(pre_image.data, written) if force_unsafe else None
        # An exclusion installed since the check above would make the engine
        # skip the file and leave the pre-edit chunks beside the new bytes; the
        # purge judges it again under the locks (#3163). A path that stopped
        # holding the rewritten file since the write, after the relinked-key
        # refusal above, is held rather than indexed as this edit (#3172): the
        # engine reads the file the rewrite went through, by identity (#3320).
        return await index_engine.index_file(
            source_file,
            ingress_guarded=True,
            force_unsafe=valve_text is not None,
            valve_text=valve_text,
            lock_held=True,
            purge_if_excluded=True,
            written_source=WrittenSource(source_path, pre_image.identity),
        )
    except Exception as exc:
        if isinstance(exc, StaleSourceProvenanceError) and not mutation_completed:
            # No byte was written. In particular, do not reindex here: doing
            # so could erase the stale row and bless an unrelated replacement.
            raise
        if isinstance(exc, RewriteRefusedError) and not mutation_completed:
            # Refused at the rewrite's own read or before its write (#3843, #3985).
            # Restoring the pre-image would overwrite what another writer put there.
            raise
        if isinstance(exc, SourceChangedError) and not mutation_completed:
            # The write refused before putting a byte on disk (#2367), so there
            # is no mutation of ours to undo — and restoring anyway would be the
            # very resurrection this refusal exists to prevent: on a filesystem
            # that cannot answer identity the restore proceeds on existence
            # alone, so a file that reappeared in the meantime would be
            # overwritten with the pre-image of a write that never happened.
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
            if restore_cancelled is not None:
                raise restore_cancelled
        if isinstance(exc, PrivacyRejection):
            # The pre-image passed the preflight and its chunks are the ones in
            # the store; re-indexing it would only lift the hold just placed.
            exc.mutation_outcome = outcome_after_restore(outcome)
        else:
            if isinstance(exc, NamespaceResolutionError):
                # The route says "nothing was changed" only after a restore (#4033).
                exc.restore_outcome = outcome
            indexed = False
            try:
                stats = await index_engine.index_file(
                    source_file, ingress_guarded=True, lock_held=True
                )
            except Exception:
                logger.warning("Rollback re-index also failed", exc_info=True)
            else:
                # Not ``errors`` alone: a file that could not be read reports none (#3168).
                indexed = not stats.errors and stats.current_files == 1
            if outcome is RestoreOutcome.restored and is_writer_busy(exc):
                # The pass indexed the file it found, which another program can
                # have changed or replaced since the restore.
                confirmed = indexed and await asyncio.to_thread(
                    holds_pre_image, source_path, pre_image
                )
                raise MutationWriterBusyError(
                    "rolled_back" if confirmed else "index_unconfirmed"
                ) from exc
        if outcome is RestoreOutcome.failed:
            logger.error(
                "%s: the rollback failed after %s; the file may still hold the partial edit",
                source_file,
                exc,
            )
        elif outcome is RestoreOutcome.restored_unverified:
            logger.warning(
                "%s: rolled back without file-identity verification after %s — the pre-image "
                "was written back, but whether another process replaced the file first could not "
                "be checked",
                source_file,
                exc,
            )
        elif outcome is not RestoreOutcome.restored:
            logger.warning(
                "%s: not rolled back (%s) — the source was changed by another process while "
                "the edit ran, so nothing was written back over it",
                source_file,
                outcome,
            )
        raise


async def preflight_refusal(
    index_engine, path: Path, *, op: str, needs_valve: bool, surface: RemedySurface
) -> tuple[str | None, JudgedSource]:
    """Ask the engine whether ``path`` may take a write; the refusal text if not.

    For memory tools that append to or edit a file and then re-index it. The
    caller holds ``path``'s sidecar. The re-index judges the whole file, so a
    file whose content may not be indexed is refused before anything is
    written, and recorded and held (``refuse_mutation``); so is a file under a
    reviewed masking manifest, and a forced write (``needs_valve``) into a file
    that already holds something flagged or masked. ``None`` means write.

    Also returns what the preflight judged (``memory_writer.read_for_append``).
    The append takes it (``append_blocks(..., judged=)``) and writes only to
    that file (#3289); a caller forwarding its valve binds it to its bytes
    (:func:`appended_valve_text`), not to a later re-read. ``surface`` is the
    caller's, for the remedy the refusal names.
    """
    from memtomem.tools.memory_writer import JudgedSource, read_for_append

    # Nothing was read on a refusal below, so nothing was judged: the callers
    # use ``judged`` only when there is no refusal.
    unread = JudgedSource(data=b"", identity=None, existed=True, source_path=path)
    try:
        judged = await asyncio.to_thread(read_for_append, path)
    except UnsupportedSourceError as exc:
        return f"Error: {exc}", unread
    except SourcePathChangedError:
        return f"Error: {unverified_read_detail(op, path)}", unread
    preflight = await asyncio.to_thread(
        index_engine.preflight_mutation, path, judged.data, source_path=judged.source_path
    )
    if preflight.rejection is not None:
        rejection = await index_engine.refuse_mutation(path, preflight)
        return rejection.mutation_detail(op, outcome="not_written", surface=surface), judged
    if preflight.relinked:
        await index_engine.hold_relinked_mutation(path, preflight)
    return preflight.blocker(op, path.name, needs_valve=needs_valve), judged


def unverified_read_detail(op: str, path: Path) -> str:
    """The refusal for an append whose read found a link, a directory leaf or a file parent.

    ``memory_writer.read_for_append`` binds the read to the path the caller
    resolved and gated (#2819), so the path changed after that check: the
    write is refused before anything is read, judged or held. Names the file
    by its name only, never the path a link leads to.
    """
    return (
        f"{op} refused: {path.name} changed on its path after it was checked, so it could "
        "not be verified for reading; nothing was written."
    )


async def refuse_changed_append(index_engine, path: Path, judged: JudgedSource, *, op: str) -> str:
    """Settle an append refused at its open (``memory_writer.SourceChangedError``, #3289).

    The path stopped holding the file the preflight judged between the
    preflight and the open, so nothing was written. That is the observation
    :meth:`IndexEngine.hold_relinked_mutation` acts on, made later: the source
    that was read is held under the read's key, whatever is at the path now.
    Returns the refusal text, in the wording of the preflight's own
    ``relinked`` refusal.
    """
    await index_engine.hold_relinked_source(path, fold_path_form(str(judged.source_path)))
    return (
        f"Error: {op} refused: {path.name} was replaced after it was read; nothing was "
        "written. Try again."
    )


def append_warning(stats: IndexingStats, judged: JudgedSource, appended: Appended) -> str | None:
    """What an append that landed tells its caller when its entry may not be indexed as written.

    An exclusion installed between the append and its re-index (#3165), or
    the file replaced by a symlink in that window, which the re-index holds
    rather than following (#3289). Otherwise, a file that already ended inside
    an open code fence before the append (:func:`preexisting_open_fence_notice`,
    #3632). The entry is on disk in every case, so it is a warning, not a
    failure: a failure would invite the caller to append it again.
    """
    if stats.excluded_files:
        return EXCLUDED_AFTER_APPEND_NOTICE
    if stats.relinked_files:
        return relinked_after_write_notice("entry", fold_path_form(str(judged.source_path)))
    return preexisting_open_fence_notice(judged, appended)


def preexisting_open_fence_notice(judged: JudgedSource, appended: Appended) -> str | None:
    """The note for an append to a file that already ended inside an open code fence (#3632).

    Every entry writer refuses an entry that would leave a fence open
    (``memory_writer.entry_open_fence``, #3618), but a file can already end
    inside one: an entry written before that, a truncated record, a hand edit.
    The Markdown chunker reads an unclosed fence as running to the end of the
    file, so what is appended after it may be read as code: no chunk, heading
    or tags of its own. The append is not refused, which would leave the file
    unwritable until someone repaired it, and nothing is repaired here; the
    caller is told which line opened the fence.

    It judges the bytes the preflight read (``judged.data``), in the view
    ``entry_open_fence`` uses (indexer text, wikilinks resolved), and says
    nothing about how the appended text itself pairs with that fence: an entry
    whose own fence markers re-pair it can still be indexed in part, which is
    why the note says "may". ``None`` when nothing was appended, or when the
    file is not one the Markdown chunker reads.
    """
    from memtomem._runtime_paths import scrub_text
    from memtomem.chunking.markdown import (
        MARKDOWN_EXTENSIONS,
        resolve_wikilinks,
        unclosed_fence_opener,
    )
    from memtomem.indexing.redaction_exemption import indexer_text

    if not appended.text or judged.source_path.suffix not in MARKDOWN_EXTENSIONS:
        return None
    # Wikilinks never span a newline, so the line number is the file's own.
    opener = unclosed_fence_opener(resolve_wikilinks(indexer_text(judged.data, errors="replace")))
    if opener is None:
        return None
    run, line = opener
    # The fence is described, not quoted: a run has no length limit, and the
    # note is returned on every append and stored for an idempotent replay.
    fence = f"{len(run)}-{'backtick' if run[0] == '`' else 'tilde'}"
    # Every line separator is unprintable, so the path cannot split the note
    # into apparent result lines, nor carry a terminal escape to the CLI.
    return (
        f"{scrub_text(str(judged.source_path))}: before this write, the Markdown index read "
        f"the file as ending inside a {fence} code fence opened at line {line}, so what this "
        "write added may be read as code inside that fence. The entry was written; check "
        f"line {line} of the file."
    )


def outcome_after_restore(restore: RestoreOutcome) -> MutationOutcome:
    """What a refused write's caller is told, given what the restore did."""
    if restore is RestoreOutcome.restored:
        return "rolled_back"
    if restore is RestoreOutcome.restored_unverified:
        return "rolled_back_unverified"
    if restore is RestoreOutcome.failed:
        return "not_rolled_back"
    return "superseded"


def appended_valve_text(pre_image: bytes, appended: str) -> str:
    """The text a file should read as after ``appended`` landed on ``pre_image``.

    For binding a forwarded ``force_unsafe`` (``IndexEngine.index_file``'s
    ``valve_text``) to exactly this write: ``pre_image`` must be the bytes the
    preflight judged, and the append writes ``appended`` in text mode, so the
    platform newline is applied before decoding as the indexer reads. Anything
    another writer added in between makes the file differ, and the engine then
    judges it without the valve.
    """
    from memtomem.indexing.append_attribution import text_after_append

    return text_after_append(pre_image, appended)


def rewrite_valve_text(pre_image: bytes, rewrite: Rewrite | None) -> str | None:
    """``valve_text`` for an in-place rewrite, or ``None`` when it cannot be bound.

    The rewrite reads the file again through its own descriptor. Only when that
    text is the one the preflight judged does the result consist of the
    judged file plus this caller's edit; otherwise the result may carry
    somebody else's bytes, and the caller must not forward its valve.
    """
    from memtomem.indexing.redaction_exemption import indexer_text

    if rewrite is None or rewrite.base != indexer_text(pre_image, errors="replace"):
        return None
    return rewrite.result
