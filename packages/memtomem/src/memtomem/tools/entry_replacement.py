"""Change an entry file so that two branches changing it still merge (ADR-0051 §2).

An edit made in place conflicts with any other change to the same lines, and so
does replacing the file: git pairs a removed file with a similar new one as a
rename. So the new text goes to a new file and the old file becomes one constant
line (``memory_scope.RETIRED_ENTRY_LINE``), the same bytes whoever changed it and
whether it was edited or deleted. Both sides of a merge then hold the same file.

One line of steps: write the new file, index it, retire the old one, index that.
None of them is undone. A failure leaves the earlier text or both, and says so.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem._settlement import settle_thread_write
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
    is_day_file_name,
    new_entry_token,
    parse_entry_file,
    resolve_entry_target,
    uses_entry_files,
)
from memtomem.shared_entry import (
    CREATED_LINE_RE,
    EntrySpan,
    author_tag_in,
    entry_at,
    has_searchable_text,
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
    read_bound_pre_image,
    read_for_append,
    restore_pre_image_quietly,
    rewrite_whole_file,
)

if TYPE_CHECKING:
    from memtomem.models import Chunk, IndexingStats
    from memtomem.tools.memory_writer import JudgedSource

_TAGS = "> tags: "


def _entry_head(lines: list[str]) -> tuple[int, int, int]:
    """``(heading, header, end)`` rows of a file's first entry.

    ``heading`` is the row of its heading, or ``header`` without one. ``header``
    to ``end`` is the blockquote header ``memory_writer`` generates, empty when
    there is none: only an exact creation line opens one, so a quotation the
    author begins with is text.
    """

    def past_blank(at: int) -> int:
        while at < len(lines) and not lines[at].strip():
            at += 1
        return at

    at = past_blank(0)
    if at < len(lines) and lines[at] == "---" and "---" in lines[at + 1 :]:
        # Frontmatter someone added by hand has to stay the first thing in the file.
        at = past_blank(lines.index("---", at + 1) + 1)
    heading = at
    if at < len(lines) and lines[at].startswith("#"):
        at = past_blank(at + 1)
    end = at
    if at < len(lines) and CREATED_LINE_RE.fullmatch(lines[at]):
        while end < len(lines) and lines[end].startswith(">"):
            end += 1
    return heading, at, end


def successor_text(edited: str, old: str, author_tag: str | None) -> str:
    """The text of the file that replaces ``old``, from the ``edited`` text of its entry.

    The one place a successor's header is made. It is the edited one, but always
    with the creation line of the old one, and with its author unless the edit
    names another. A delete that took the heading gets it back, since the rest
    is still that memory. Every other line of ``edited`` is kept.
    """
    old_lines, lines = old.split("\n"), edited.split("\n")
    old_heading, old_at, old_end = _entry_head(old_lines)
    heading, at, end = _entry_head(lines)
    header = old_lines[old_at:old_end][:1] + lines[at + 1 : end] if old_at < old_end else []
    header = header or lines[at:end]
    row = next((i for i, text in enumerate(header) if text.startswith(_TAGS)), len(header))
    tags = MarkdownChunker._parse_tags_value("".join(header[row : row + 1])[len(_TAGS) :], [])
    if author_tag is not None and author_tag_in(tags) is None:
        header[row : row + 1] = [_TAGS + json.dumps([*tags, author_tag], ensure_ascii=False)]
    before = lines[:at]
    if heading == at and old_heading != old_at:
        before += [old_lines[old_heading], ""]
    after = lines[end:]
    if after and after[0].strip():
        after.insert(0, "")
    return "\n".join([*before, *header, *after])


class EntryReplacementIncompleteError(RewriteRefusedError):
    """Some of the steps were done and not all, and the message says which file holds what.

    A ``RewriteRefusedError`` because the callers' answer is the same: they report
    it and roll nothing back.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(f"entry_replacement_incomplete: {detail}")


class EntryReplacement:
    """One edit or delete of an entry file, or of one entry of a day file: :meth:`run`."""

    def __init__(
        self,
        index_engine,
        source_file: Path,
        name: EntryFileName,
        edit: Callable[[str], str],
        *,
        chunk: Chunk,
        project_memory_dirs: list,
        deletes: bool = False,
    ) -> None:
        #: Whether the entry leaves a day file, which keeps its others.
        self.from_day_file = not name.token
        self._engine, self._old, self._name, self._edit = index_engine, source_file, name, edit
        self._chunk, self._dirs, self._deletes = chunk, project_memory_dirs, deletes
        #: The entry's place in a day file; ``None`` for a file that is one entry.
        self._span: EntrySpan | None = None
        self._line_shift = 0
        #: The new file, once it holds the whole new text, and what indexing it did.
        self.created: Path | None = None
        self.stats: IndexingStats | None = None
        #: Whether anything on disk may be different now.
        self.changed = False

    async def run(
        self,
        pre_image: PreImage,
        source_path: Path,
        before_retire: Callable[[], Awaitable[None]] | None = None,
    ) -> IndexingStats:
        """Write the new file, index it, retire the old one, index that; its stats.

        ``pre_image`` is what the surface read and judged, under the old file's
        locks, which it holds throughout. ``before_retire`` is a last check of its
        own, which raises to keep the old file as it is.

        Raises ``EntryReplacementIncompleteError`` when some of that was done, and
        otherwise what the in-place edit raises, having changed nothing.
        """
        from memtomem.context import _atomic

        try:
            text = await asyncio.to_thread(self._compose, pre_image)
            if text is None:
                await self._retire(pre_image, before_retire)
            else:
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
                        judged = await self._preflight_refusal(target, text)
                        written = await self._write_new(target, text, judged)
                        self.stats = await self._engine.index_file(
                            target,
                            namespace=self._chunk.metadata.namespace,
                            ingress_guarded=True,
                            lock_held=True,
                            written_source=written,
                        )
                        if self.stats.errors or not self.stats.current_files:
                            # Returned, not raised, by the engine: an embedding failure,
                            # an exclusion.
                            raise IndexingError(
                                "; ".join(self.stats.errors) or "it was not indexed"
                            )
                        await asyncio.to_thread(self._confirm_saved, written, text)
                        await self._retire(pre_image, before_retire)
                except (_atomic.AppendLockError, TimeoutError) as exc:
                    if self.changed:
                        raise
                    raise RewriteRefusedError(f"{target} could not be locked: {exc}") from exc
            stats = await self._engine.index_file(
                self._old,
                ingress_guarded=True,
                lock_held=True,
                purge_if_excluded=True,
                written_source=WrittenSource(source_path, pre_image.identity),
            )
            if stats.errors:
                raise IndexingError("; ".join(stats.errors))
            return stats
        except EntryReplacementIncompleteError:
            raise
        except Exception as exc:
            if not self.changed:
                raise
            # A retryable cause included: a second run would save the text twice.
            change = "delete" if self._deletes else "edit"
            saved = "" if self.created is None else f"The new text is in {self.created}. "
            raise EntryReplacementIncompleteError(
                f"the {change} did not finish. {saved}{self._old} may still hold the earlier text, "
                f"and search may still find it. Do not repeat the {change}: run `mm index` on "
                "these files, and delete the earlier entry if it is still there. "
                f"Cause: {exc}"
            ) from exc

    def _compose(self, pre_image: PreImage) -> str | None:
        """The new file's text, or ``None`` for a delete that leaves no memory."""
        try:
            base = indexer_text(pre_image.data)
        except UnicodeDecodeError as exc:
            raise StaleSourceProvenanceError("Source is no longer readable UTF-8") from exc
        if not self.from_day_file and holds_retired_line(base):
            raise RewriteRefusedError(
                f"{self._old} was replaced or deleted already, so nothing was changed. Run "
                "`mm index` on it and search again."
            )
        edited, old = self._edit(base), base
        if self.from_day_file:
            meta = self._chunk.metadata
            self._span = entry_at(base, meta.start_line, meta.end_line)
            if self._span is None:
                raise StaleSourceProvenanceError("The entry changed while it was edited")
            edited = edited[self._span.start : len(edited) - (len(base) - self._span.end)]
            old = base[self._span.start : self._span.end]
        result = successor_text(edited, old, author_tag_in(self._chunk.metadata.tags))
        if holds_retired_line(result):
            raise RewriteRefusedError(RETIRED_LINE_REFUSAL)
        if not has_searchable_text(result):
            if self._deletes:
                return None
            raise RewriteRefusedError(NO_TEXT_REFUSAL)
        self._line_shift = result.count("\n") - edited.count("\n")
        return result

    def _target(self) -> Path:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        name = self._name.successor(date_str=date_str, token=new_entry_token())
        tier = self._old.parent if self.from_day_file else self._old.parent.parent
        try:
            return resolve_entry_target(tier, name, project_memory_dirs=self._dirs)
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
            self.changed = await asyncio.to_thread(os.path.lexists, target)
            if not self.changed:
                raise RewriteRefusedError(
                    f"{target} could not be written ({exc}), so nothing was changed. Retry."
                ) from exc
            raise EntryReplacementIncompleteError(
                f"{target} could not be written completely ({exc}), so {self._old} keeps the "
                f"earlier text. Delete {target}, which holds a part of the text at most, and retry."
            ) from exc
        self.created, self.changed = target, True
        if cancelled is not None:
            raise cancelled
        return appended.source

    def _confirm_saved(self, written: WrittenSource, text: str) -> None:
        """Ask the disk for the new text, in the very file that was written, before the old goes."""
        from memtomem.context._atomic import fsync_dir

        try:
            with open_written(written) as handle:
                whole = indexer_text(handle.read()) == indexer_text(text.encode("utf-8"))
                if os.name != "nt":
                    # Windows flushes only a writable handle, and this one reads.
                    os.fsync(handle.fileno())
        except (OSError, UnicodeDecodeError):
            whole = False
        if not whole:
            raise EntryReplacementIncompleteError(
                f"{self.created} could not be confirmed to hold the new text, so {self._old} keeps "
                "the earlier text. Look at both files before you try again."
            )
        for directory in (written.source_path.parent, written.source_path.parent.parent):
            fsync_dir(directory)

    async def _retire(
        self, pre_image: PreImage, before_retire: Callable[[], Awaitable[None]] | None
    ) -> None:
        """Leave the constant line in an entry file, and a day file without the entry."""
        if before_retire is not None:
            await before_retire()
        base = indexer_text(pre_image.data)

        def _rest(text: str) -> str:
            if text != base:
                raise StaleSourceProvenanceError("The entry changed while it was edited")
            if self._span is not None:
                return text[: self._span.start] + text[self._span.end :]
            return f"{RETIRED_ENTRY_LINE}\n"

        def _write() -> None:
            try:
                rewrite_whole_file(self._old, pre_image.identity, _rest)
            except (SourceChangedError, UnsupportedSourceError):
                raise
            except OSError:
                # Cut off in the middle of our own write, as on a full disk: a day
                # file would lose its other entries.
                restore_pre_image_quietly(self._old, pre_image)
                raise

        _, cancelled = await settle_thread_write("memory entry retirement", _write)
        self.changed = True
        if cancelled is not None:
            raise cancelled

    async def edited_chunk(self, storage) -> Chunk | None:
        """The row the edited chunk became in the new file."""
        if self.created is None:
            return None
        rows = await storage.list_chunks_by_source(self.created, limit=None)
        at = self._chunk.metadata.start_line + self._line_shift
        if self._span is not None:
            at -= self._span.first_line - 1
        before = [row for row in rows if row.metadata.start_line <= at]
        return max(before, key=lambda row: row.metadata.start_line, default=None)


def entry_replacement(
    index_engine,
    chunk: Chunk,
    edit: Callable[[str], str],
    *,
    project_memory_dirs: list,
    deletes: bool = False,
) -> EntryReplacement | None:
    """How to change ``chunk``'s file by replacement, or ``None`` for a change in place.

    ``deletes`` says ``edit`` removes the chunk. When that leaves a part of a
    long memory, the part moves to a new file, because two branches that cut
    different lines out of one file would not merge.

    In the tier of a repository that opted in, an entry file is replaced, and an
    entry of a day file from before moves to a file of its own. Everything else
    is changed in place, and so is a day file's text that is not one saved entry.

    Raises:
        MemoryScopeError: The repository's marker cannot be used.
    """
    source_file, meta = chunk.metadata.source_file, chunk.metadata
    # A chunk stored read-only gets its answer from the in-place path (#3793).
    if not uses_entry_files(source_file, meta.scope or "user") or meta.source_read_only:
        return None
    name, tier = parse_entry_file(source_file), source_file.parent.parent
    if name is None and is_day_file_name(source_file.name):
        try:
            text = indexer_text(read_bound_pre_image(source_file)[0].data)
        except (OSError, UnicodeDecodeError):
            return None  # The in-place path reads it again and says what is wrong.
        if entry_at(text, meta.start_line, meta.end_line) is None:
            return None
        name, tier = (
            EntryFileName(source_file.stem[:10], source_file.stem[10:], ""),
            source_file.parent,
        )
    if name is None or (tier.name, tier.parent.name) != ("memories", ".memtomem"):
        return None
    return EntryReplacement(
        index_engine,
        source_file,
        name,
        edit,
        chunk=chunk,
        project_memory_dirs=project_memory_dirs,
        deletes=deletes,
    )
