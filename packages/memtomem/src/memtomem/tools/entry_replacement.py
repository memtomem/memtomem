"""Change an entry file so that two branches changing it still merge (ADR-0051 §2).

An edit made in place conflicts with any other change to the same lines, and so
does replacing the file: git pairs a removed file with a similar new one as a
rename. So the new text goes to a new file and the old file becomes one constant
line (``memory_scope.RETIRED_ENTRY_LINE``), the same bytes whoever changed it and
whether it was edited or deleted. Both sides of a merge then hold the same file.

An edit writes the new file, indexes it, retires the old one and indexes that. A
delete retires the whole memory; a part of one is not deleted here. No step is
undone. A success is read back from the disk and the index. Anything else after
the first write names the files and asks to look at them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable, Coroutine
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memtomem._settlement import settle_async_outcome, settle_thread_write
from memtomem.chunking.markdown import MarkdownChunker
from memtomem.errors import IndexingError
from memtomem.indexing.redaction_exemption import indexer_text
from memtomem.memory_scope import (
    NO_TEXT_REFUSAL,
    RETIRED_ENTRY_LINE,
    RETIRED_LINE_REFUSAL,
    EntryFileName,
    MemoryScopeError,
    entry_file_exists_refusal,
    holds_retired_line,
    new_entry_token,
    parse_entry_file,
    resolve_entry_target,
    uses_entry_files,
)
from memtomem.shared_entry import (
    TAGS_LINE,
    author_tag_in,
    certainly_absent,
    entry_confirmed,
    entry_head,
    has_searchable_text,
    still_holds,
)
from memtomem.source_provenance import (
    EXCLUDED_TARGET_DETAIL,
    READ_ONLY_TARGET_DETAIL,
    RewriteRefusedError,
    StaleSourceProvenanceError,
    UnsupportedSourceError,
)
from memtomem.tools.memory_writer import (
    PreImage,
    SourceChangedError,
    WrittenSource,
    append_blocks,
    open_written,
    read_for_append,
    rewrite_whole_file,
)

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from memtomem.models import Chunk, IndexingStats
    from memtomem.tools.memory_writer import JudgedSource


def successor_text(edited: str, old: str, author_tag: str | None) -> str:
    """The text of the file that replaces ``old``, from the ``edited`` text of its entry.

    The one place a successor's header is made. It is the edited one, but always
    with the creation line of the old one, and with its author unless the edit
    names another. Every other line of ``edited`` is kept.
    """
    old_lines, lines = old.split("\n"), edited.split("\n")
    _, old_at, old_end = entry_head(old_lines)
    _, at, end = entry_head(lines)
    header = old_lines[old_at:old_end][:1] + lines[at + 1 : end] if old_at < old_end else []
    header = header or lines[at:end]
    row = next((i for i, text in enumerate(header) if text.startswith(TAGS_LINE)), len(header))
    tags = MarkdownChunker._parse_tags_value("".join(header[row : row + 1])[len(TAGS_LINE) :], [])
    if author_tag is not None and author_tag_in(tags) is None:
        header[row : row + 1] = [TAGS_LINE + json.dumps([*tags, author_tag], ensure_ascii=False)]
    after = lines[end:]
    if after and after[0].strip():
        after.insert(0, "")
    return "\n".join([*lines[:at], *header, *after])


class EntryReplacementIncompleteError(RewriteRefusedError):
    """Some of the steps were done and not all, and the message says which file holds what.

    A ``RewriteRefusedError`` because the callers' answer is the same: they report
    it and roll nothing back.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(f"entry_replacement_incomplete: {detail}")


class EntryReplacement:
    """One edit or delete of an entry file: :meth:`run`."""

    def __init__(
        self,
        index_engine,
        source_file: Path,
        name: EntryFileName,
        edit: Callable[[str], str],
        *,
        chunk: Chunk,
        storage,
        project_memory_dirs: list,
        deletes: bool = False,
    ) -> None:
        self._engine, self._old, self._name, self._edit = index_engine, source_file, name, edit
        self._chunk, self._storage, self._dirs = chunk, storage, project_memory_dirs
        self._deletes, self._line_shift = deletes, 0
        #: The new file, from the moment it may hold something, and what indexing it did.
        self.created: Path | None = None
        self.stats: IndexingStats | None = None
        #: Whether anything on disk may be different now.
        self.changed = False

    async def run(self, pre_image: PreImage, source_path: Path) -> IndexingStats:
        """Make the change and index both files; the old one's stats.

        ``pre_image`` is what the surface read and judged, under the old file's
        locks, which it holds throughout.

        Raises ``EntryReplacementIncompleteError`` when something was written and the
        whole change could not be confirmed, and otherwise what the in-place change
        raises, having changed nothing.
        """
        from memtomem.context import _atomic

        try:
            base = await asyncio.to_thread(self._current_text, pre_image)

            async def retire() -> IndexingStats:
                await asyncio.to_thread(self._write, pre_image, base)
                stats = await self._engine.index_file(
                    self._old,
                    ingress_guarded=True,
                    lock_held=True,
                    purge_if_excluded=True,
                    written_source=WrittenSource(source_path, pre_image.identity),
                )
                await self._require_retired(stats, WrittenSource(source_path, pre_image.identity))
                return stats

            if self._deletes:
                await asyncio.to_thread(self._refuse_a_part, base)
                return await self._settled(retire())
            text = await asyncio.to_thread(self._successor, base)
            target = self._target()
            if self._engine.is_read_only_source(target):
                raise RewriteRefusedError(READ_ONLY_TARGET_DETAIL)
            if self._engine.is_excluded(target):
                raise RewriteRefusedError(EXCLUDED_TARGET_DETAIL)
            try:
                # Inside the caller's lock on the old file. No other holder can be
                # waiting for this one: the name is not on disk yet.
                async with _atomic.async_writable_memory_file_lock(
                    target, resolved_append=True, timeout=_atomic._CRUD_SIDECAR_LOCK_BUDGET_S
                ):
                    await asyncio.to_thread(self._recheck_layout)
                    judged = await self._preflight_refusal(target, text)
                    written = await self._write_new(target, text, judged)
                    self.stats = await self._engine.index_file(
                        target,
                        namespace=self._chunk.metadata.namespace,
                        ingress_guarded=True,
                        lock_held=True,
                        written_source=written,
                    )
                    await self._require_saved(written, text)
                    await asyncio.to_thread(self._flush, written)
                    stats = await self._settled(retire())
                    await self._require_saved(written, text)
                    return stats
            except (_atomic.AppendLockError, TimeoutError) as exc:
                if self.changed:
                    raise
                raise RewriteRefusedError(f"{target} could not be locked: {exc}") from exc
        except Exception as exc:
            if not self.changed:
                raise
            # A retryable cause included: a second run could save the text twice.
            if self._deletes:
                said = (
                    f"the delete was not confirmed ({exc}). {self._old} may still hold the memory, "
                    "or a part of it. Look at the file, then run `mm index` on it."
                )
            else:
                said = (
                    f"the edit was not confirmed ({exc}). {self.created} may hold the new text, and "
                    f"{self._old} the earlier one, each whole or in part. Do not repeat the edit: "
                    "look at both files first, then run `mm index` on them and delete the memory "
                    "you do not want."
                )
            raise EntryReplacementIncompleteError(said) from exc

    async def _settled(self, step: Coroutine[Any, Any, IndexingStats]) -> IndexingStats:
        """``step`` to its end, also when the caller is cancelled.

        Between the line on disk and its index pass, search would go on finding the
        memory with nothing left to correct it.
        """
        outcome = await settle_async_outcome("memory entry retirement", step)
        if outcome.cancelled is not None:
            if outcome.error is not None:
                # The caller is gone, so this is the only place that says it.
                logger.error(
                    "%s was being replaced or deleted when the call was cancelled, and that was "
                    "not confirmed (%s). New file: %s. Look at them, then run `mm index` on them.",
                    self._old,
                    outcome.error,
                    self.created,
                )
            raise outcome.cancelled
        if outcome.error is not None:
            raise outcome.error
        assert outcome.value is not None
        return outcome.value

    def _current_text(self, pre_image: PreImage) -> str:
        """The old file's text, once it is known to be the memory the row shows."""
        try:
            base = indexer_text(pre_image.data)
        except UnicodeDecodeError as exc:
            raise StaleSourceProvenanceError("Source is no longer readable UTF-8") from exc
        if holds_retired_line(base):
            raise RewriteRefusedError(
                f"{self._old} was replaced or deleted already, so nothing was changed. Run "
                "`mm index` on it and search again."
            )
        return base

    def _successor(self, base: str) -> str:
        """The new file's text."""
        edited = self._edit(base)
        result = successor_text(edited, base, author_tag_in(self._chunk.metadata.tags))
        if holds_retired_line(result):
            raise RewriteRefusedError(RETIRED_LINE_REFUSAL)
        if not has_searchable_text(result):
            raise RewriteRefusedError(NO_TEXT_REFUSAL)
        self._line_shift = result.count("\n") - edited.count("\n")
        return result

    def _refuse_a_part(self, base: str) -> None:
        """Raise unless the chunk's lines are all that the file says.

        Judged on the file, not on the stored rows: what somebody added since the
        last index is text the caller has not seen.
        """
        self._edit(base)  # Refuses a row whose lines are not the file's any more.
        rows, meta = base.split("\n"), self._chunk.metadata
        heading, _, end = entry_head(rows)
        if any(
            row.strip()
            for at, row in enumerate(rows)
            if not meta.start_line - 1 <= at < meta.end_line and not heading <= at < end
        ):
            raise RewriteRefusedError(
                f"{self._old} holds more than this part, and a shared memory is only deleted "
                "whole; nothing was changed. To remove this part, edit it. To delete the whole "
                f"memory, replace everything in the file with the line `{RETIRED_ENTRY_LINE}` and "
                "run `mm index` on the file."
            )

    def _recheck_layout(self) -> None:
        """Raise when the marker left since it was read: the line would be ordinary text."""
        try:
            if uses_entry_files(self._old, "project_shared"):
                return
        except MemoryScopeError as exc:
            raise RewriteRefusedError(str(exc)) from exc
        raise RewriteRefusedError(
            "The repository's .memtomem/shared-memory.json was removed meanwhile, so "
            f"{self._old} was not changed. Retry."
        )

    def _target(self) -> Path:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        name = self._name.successor(date_str=date_str, token=new_entry_token())
        try:
            return resolve_entry_target(
                self._old.parent.parent, name, project_memory_dirs=self._dirs
            )
        except MemoryScopeError as exc:
            raise RewriteRefusedError(str(exc)) from exc

    async def _preflight_refusal(self, target: Path, text: str) -> JudgedSource:
        """Raise unless ``target`` is free and may hold ``text``, judged before it is on disk.

        As the index will judge it: a git-tracked directory must not hold a refused text.
        """
        try:
            judged = await asyncio.to_thread(read_for_append, target)
        except (SourceChangedError, UnsupportedSourceError) as exc:
            raise RewriteRefusedError(str(exc)) from exc
        if judged.existed:
            raise RewriteRefusedError(entry_file_exists_refusal(target))
        preflight = await asyncio.to_thread(
            self._engine.preflight_mutation,
            target,
            text.encode("utf-8"),
            source_path=judged.source_path,
        )
        if preflight.rejection is not None:
            if preflight.replay is not None:
                preflight.replay()
            preflight.rejection.mutation_outcome = "not_written"
            raise preflight.rejection
        if preflight.relinked:
            await self._engine.hold_relinked_mutation(target, preflight)
        blocker = preflight.blocker("edit", target.name, needs_valve=False)
        if blocker is not None:
            raise RewriteRefusedError(blocker.removeprefix("Error: "))
        return judged

    async def _write_new(self, target: Path, text: str, judged: JudgedSource) -> WrittenSource:
        try:
            appended, cancelled = await settle_thread_write(
                "memory entry replacement", append_blocks, target, [text], judged=judged
            )
        except SourceChangedError as exc:
            # The name was taken since it was judged; that file is another writer's.
            raise RewriteRefusedError(str(exc)) from exc
        except OSError as exc:
            if await asyncio.to_thread(certainly_absent, target):
                raise RewriteRefusedError(
                    f"{target} could not be written ({exc}), so nothing was changed. Retry."
                ) from exc
            self.created, self.changed = target, True
            raise
        self.created, self.changed = target, True
        if cancelled is not None:
            raise cancelled
        return appended.source

    async def _require_saved(self, written: WrittenSource, text: str) -> None:
        """Raise unless the very file that was written holds ``text``, and the index has it."""
        assert self.stats is not None
        if not await entry_confirmed(self._storage, written, text, self.stats):
            raise IndexingError(
                "; ".join(self.stats.errors) or "the new file changed, or was not indexed"
            )

    @staticmethod
    def _flush(written: WrittenSource) -> None:
        """Get the new file to disk before the old one goes, as far as the platform lets us."""
        from memtomem.context._atomic import fsync_dir

        if os.name != "nt":
            # Windows flushes only a writable handle, and this one reads.
            with open_written(written) as handle:
                os.fsync(handle.fileno())
        for directory in (written.source_path.parent, written.source_path.parent.parent):
            fsync_dir(directory)

    async def _require_retired(self, stats: IndexingStats, old: WrittenSource) -> None:
        """Raise unless the very file that was written holds the line alone, and the index
        has nothing under the key it was stored by."""
        if stats.errors:
            raise IndexingError("; ".join(stats.errors))
        await asyncio.to_thread(self._recheck_layout)
        if stats.relinked_files or not await asyncio.to_thread(
            still_holds, old, f"{RETIRED_ENTRY_LINE}\n"
        ):
            raise IndexingError(f"{self._old} changed meanwhile")
        if await self._storage.count_chunks_by_source(self._old, as_stored=True):
            raise IndexingError(f"the index still has the earlier text of {self._old}")

    def _write(self, pre_image: PreImage, base: str) -> None:
        """Replace the old file's content with the constant line."""

        def _line(text: str) -> str:
            if text != base:
                raise StaleSourceProvenanceError("The entry changed while it was edited")
            return f"{RETIRED_ENTRY_LINE}\n"

        self._recheck_layout()
        try:
            rewrite_whole_file(self._old, pre_image.identity, _line)
        except (SourceChangedError, UnsupportedSourceError):
            raise
        except OSError as exc:
            # Nothing is put back: another program can have changed the file since.
            try:
                kept = self._old.read_bytes() == pre_image.data
            except OSError:
                kept = False
            if kept:
                raise RewriteRefusedError(
                    f"{self._old} could not be written ({exc}) and keeps the earlier text."
                ) from exc
            self.changed = True
            raise
        self.changed = True

    async def edited_chunk(self) -> Chunk | None:
        """The row the edited chunk became in the new file."""
        if self.created is None:
            return None
        rows = await self._storage.list_chunks_by_source(self.created, limit=None)
        at = self._chunk.metadata.start_line + self._line_shift
        # The edit can have moved the text down, below a heading of its own.
        rows.sort(key=lambda row: row.metadata.start_line)
        # The edit can have moved the text down, below a heading of its own.
        after = [row for row in rows if row.metadata.end_line >= at]
        return next(iter(after or rows[-1:]), None)


def entry_replacement(
    index_engine,
    chunk: Chunk,
    edit: Callable[[str], str],
    *,
    storage,
    project_memory_dirs: list,
    deletes: bool = False,
) -> EntryReplacement | None:
    """How to change ``chunk``'s file by replacement, or ``None`` for a change in place.

    Only an entry file of a repository that opted in is replaced. Everything else
    is changed in place, the day files from before included. ``deletes`` says that
    ``edit`` removes the chunk, which has to be the whole memory.

    Raises:
        MemoryScopeError: The repository's marker cannot be used.
    """
    source_file, meta = chunk.metadata.source_file, chunk.metadata
    # A chunk stored read-only gets its answer from the in-place path (#3793).
    if not uses_entry_files(source_file, meta.scope or "user") or meta.source_read_only:
        return None
    name = parse_entry_file(source_file)
    if name is None:
        return None
    return EntryReplacement(
        index_engine,
        source_file,
        name,
        edit,
        chunk=chunk,
        storage=storage,
        project_memory_dirs=project_memory_dirs,
        deletes=deletes,
    )
