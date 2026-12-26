"""Change an entry file so that two branches changing it still merge (ADR-0051 §2).

An edit made in place conflicts with any other change to the same lines, and so
does replacing the file: git pairs a removed file with a similar new one as a
rename. So the new text goes to a new file and the old file becomes one constant
line (``memory_scope.RETIRED_ENTRY_LINE``), the same bytes whoever changed it and
whether it was edited or deleted. Both sides of a merge then hold the same file.

The order is what keeps the text safe. The whole new text is on disk and indexed
before the old file loses a byte, so a failure at any point leaves the earlier
text, the new one, or both, and never neither.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem._settlement import settle_thread_write
from memtomem.chunking.markdown import MarkdownChunker
from memtomem.memory_scope import (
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
from memtomem.shared_entry import author_tag_in
from memtomem.source_provenance import (
    EXCLUDED_TARGET_DETAIL,
    READ_ONLY_TARGET_DETAIL,
    RewriteRefusedError,
    StaleSourceProvenanceError,
    UnsupportedSourceError,
)
from memtomem.tools.day_files import CREATED_LINE_RE, EntrySpan, entry_at
from memtomem.tools.memory_writer import (
    PreImage,
    Rewrite,
    SourceChangedError,
    WrittenSource,
    append_blocks,
    read_bound_pre_image,
    read_for_append,
    rewrite_whole_file,
)

if TYPE_CHECKING:
    from memtomem.models import Chunk, IndexingStats

logger = logging.getLogger(__name__)

# The header lines ``memory_writer`` and this module generate. Only an exact one is
# taken for generated: a quotation the author opens with is text.
_CREATED_RE = CREATED_LINE_RE
_REPLACES_RE = re.compile(r"> replaces: [0-9a-f]{12}")
_TAGS = "> tags: "


@dataclass(frozen=True, slots=True)
class CreatedEntry:
    """An entry file this process created: what may be removed again, and nothing else.

    ``identity`` comes off the descriptor of the exclusive create.
    """

    path: Path
    identity: tuple[int, int] | None
    text: str

    def remove(self) -> bool:
        """Remove the file; whether it is gone.

        Only the created file, holding the bytes written to it or, after a write
        that failed, their beginning. One somebody has replaced or added to is
        theirs, and one the filesystem gave no identity is not provably ours.
        """
        try:
            info = self.path.lstat()
            if self.identity is None or (info.st_dev, info.st_ino) != self.identity:
                return False
            # As the text-mode write put it on disk.
            written = self.text.replace("\n", os.linesep).encode("utf-8")
            if not written.startswith(self.path.read_bytes()):
                return False
            self.path.unlink()
        except FileNotFoundError:
            return True
        except OSError:
            logger.warning("Could not remove the new entry file %s", self.path, exc_info=True)
            return False
        return True


def is_written_entry(data: bytes, content: str, title: str | None, tags: list[str] | None) -> bool:
    """Whether an entry file holds the entry ``append_entry`` writes for these arguments.

    Its creation time, and an untitled entry's heading, are taken from the file.
    A retired one counts: the entry was written, and changed since. The author is
    not compared, as another setting can apply by now.
    """
    from memtomem.indexing.redaction_exemption import indexer_text
    from memtomem.tools.memory_writer import _render_entry_block

    text = indexer_text(data, errors="replace")
    if holds_retired_line(text):
        return True
    lines = text.split("\n")
    heading, at, end = _entry_head(lines)
    created = next((r for r in lines[at:end] if _CREATED_RE.fullmatch(r)), None)
    if created is None:
        return False
    in_file = MarkdownChunker._extract_section_blockquote_tags("\n".join(lines[at:]))[0]
    author = author_tag_in(in_file)
    # The caller's tags, with the author the file names in the author's place.
    kept = [author if author_tag_in([tag]) else tag for tag in tags or []]
    if author is not None and author not in kept:
        kept.append(author)
    expected = _render_entry_block(
        content,
        title,
        [tag for tag in kept if tag is not None],
        created=created.removeprefix("> created: "),
        untitled_heading=lambda: lines[heading],
    )
    return indexer_text(expected.encode("utf-8", errors="replace"), errors="replace") == text


def _entry_head(lines: list[str]) -> tuple[int, int, int]:
    """``(heading, header, end)`` rows of a file's first entry.

    ``heading`` is the row of its heading, or ``header`` without one. ``header``
    to ``end`` is the generated blockquote header, empty when there is none.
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
    if at < len(lines) and (_CREATED_RE.fullmatch(lines[at]) or _REPLACES_RE.fullmatch(lines[at])):
        while end < len(lines) and lines[end].startswith(">"):
            end += 1
    return heading, at, end


def successor_text(edited: str, old: str, token: str | None, author_tag: str | None) -> str:
    """The text of the file that replaces ``old``, from the ``edited`` text of its entry.

    The one place a successor's header is made. It is the edited one, and always
    says which file it replaces (``token``), when the entry was created, and who
    wrote it: an edit that replaced the heading and header, or a delete that took
    the lines they were on, does not change those facts. A delete that took the
    heading gets it back, since the rest is still that memory.
    """
    old_lines, lines = old.split("\n"), edited.split("\n")
    old_heading, old_at, old_end = _entry_head(old_lines)
    heading, at, end = _entry_head(lines)
    header = [row for row in lines[at:end] if not _REPLACES_RE.fullmatch(row)]
    if not any(_CREATED_RE.fullmatch(row) for row in header):
        header[:0] = [row for row in old_lines[old_at:old_end] if _CREATED_RE.fullmatch(row)][:1]
    if token is not None:
        # An entry that leaves a day file replaces no file.
        at_created = bool(header) and _CREATED_RE.fullmatch(header[0]) is not None
        header.insert(int(at_created), f"> replaces: {token}")
    if author_tag is not None:
        row = next((i for i, text in enumerate(header) if text.startswith(_TAGS)), None)
        tags = [] if row is None else MarkdownChunker._parse_tags_value(header[row][7:], [])
        if author_tag_in(tags) is None:
            line = _TAGS + json.dumps([*tags, author_tag], ensure_ascii=False)
            header[
                len(header) if row is None else row : len(header) if row is None else row + 1
            ] = [line]
    before = lines[:at]
    if heading == at and old_heading != old_at:
        before += [old_lines[old_heading], ""]
    after = lines[end:]
    if after and after[0].strip():
        after.insert(0, "")
    return "\n".join([*before, *header, *after])


class EntryReplacementIncompleteError(RewriteRefusedError):
    """The new file holds its text, but the old file was not retired.

    A ``RewriteRefusedError`` because the callers' answer is the same: the old
    file is not rolled back, which here would write to a file this edit never
    changed.
    """


class EntryReplacement:
    """One edit or partial delete of an entry file, in the two steps the surfaces run.

    :meth:`prepare` writes and indexes the new file and :meth:`retire_old` is the
    rewrite of the old one. Both take the pre-image the surface read and judged,
    under the old file's locks, which the caller holds throughout. A delete that
    leaves no text writes no new file.
    """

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
        self._deletes = deletes
        self._written: CreatedEntry | None = None
        self._engine = index_engine
        self._source_file = source_file
        self._name = name
        self._tier = source_file.parent if self.from_day_file else source_file.parent.parent
        self._edit = edit
        self._chunk = chunk
        self._project_memory_dirs = project_memory_dirs
        self._base = ""
        self._line_shift = 0
        #: The entry's place in a day file; ``None`` for a file that is one entry.
        self._span: EntrySpan | None = None
        #: The new file, from the moment it may hold the edited text.
        self.created: Path | None = None
        #: What indexing the new file did, once it did.
        self.stats: IndexingStats | None = None

    @property
    def from_day_file(self) -> bool:
        """Whether the entry leaves a day file, which keeps its others."""
        return not self._name.token

    def _compose(self, pre_image: PreImage) -> str | None:
        """The new file's whole text, ``None`` for a delete that leaves none. Raises what the in-place edit raises, before any write."""
        from memtomem.indexing.redaction_exemption import indexer_text

        try:
            self._base = indexer_text(pre_image.data)
        except UnicodeDecodeError as exc:
            raise StaleSourceProvenanceError("Source is no longer readable UTF-8") from exc
        edited, old = self._edit(self._base), self._base
        if self.from_day_file:
            meta = self._chunk.metadata
            self._span = entry_at(self._base, meta.start_line, meta.end_line)
            if self._span is None:
                raise StaleSourceProvenanceError("The entry changed while it was edited")
            tail = len(self._base) - self._span.end
            edited = edited[self._span.start : len(edited) - tail]
            old = self._base[self._span.start : self._span.end]
        if self._deletes and not edited.strip():
            return None
        if holds_retired_line(edited):
            raise RewriteRefusedError(RETIRED_LINE_REFUSAL)
        result = successor_text(
            edited, old, self._name.token or None, author_tag_in(self._chunk.metadata.tags)
        )
        self._line_shift = result.count("\n") - edited.count("\n")
        return result

    async def prepare(self, pre_image: PreImage) -> None:
        """Write the edited text to a new entry file and index it.

        Raises:
            EntryReplacementIncompleteError: The new file is there and was not
                indexed, so the old one keeps its text.
            RewriteRefusedError: The new file could not be written; nothing was.
            StaleSourceProvenanceError: The edit itself was refused; nothing was
                written.
            PrivacyRejection: The edited file may not be indexed; nothing was
                written.
        """
        from memtomem.context._atomic import (
            _CRUD_SIDECAR_LOCK_BUDGET_S,
            AppendLockError,
            async_writable_memory_file_lock,
        )

        text = await asyncio.to_thread(self._compose, pre_image)
        if text is None:
            return
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        name = self._name.successor(date_str=date_str, token=new_entry_token())
        try:
            target = resolve_entry_target(
                self._tier,
                name,
                project_memory_dirs=self._project_memory_dirs,
            )
        except MemoryScopeError as exc:
            raise RewriteRefusedError(str(exc)) from exc
        if self._engine.is_read_only_source(target):
            raise RewriteRefusedError(READ_ONLY_TARGET_DETAIL)
        if self._engine.is_excluded(target):
            raise RewriteRefusedError(EXCLUDED_TARGET_DETAIL)
        try:
            # A second file lock inside the caller's. No other holder can be
            # waiting for this one: the name is not on disk yet, so nobody knows it.
            async with async_writable_memory_file_lock(
                target, resolved_append=True, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S
            ):
                await self._create(target, text)
        except AppendLockError as exc:
            raise RewriteRefusedError(str(exc)) from exc
        except TimeoutError as exc:
            if self.created is not None:
                raise EntryReplacementIncompleteError(self.incomplete_detail()) from exc
            raise RewriteRefusedError(
                f"{target} could not be locked; nothing was written. Retry."
            ) from exc

    async def _create(self, target: Path, text: str) -> None:
        try:
            judged = await asyncio.to_thread(read_for_append, target)
        except (SourceChangedError, UnsupportedSourceError) as exc:
            raise RewriteRefusedError(str(exc)) from exc
        if judged.existed:
            raise RewriteRefusedError(entry_file_exists_refusal(target))
        # The whole file is judged, as the index will judge it, while it is not
        # on disk yet: a git-tracked directory must not hold a refused text.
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

        def _own(source: WrittenSource) -> None:
            self._written = CreatedEntry(source.source_path, source.identity, text)

        try:
            appended, cancelled = await settle_thread_write(
                "memory entry replacement",
                append_blocks,
                target,
                [text],
                judged=judged,
                on_created=_own,
            )
        except (SourceChangedError, UnsupportedSourceError, OSError) as exc:
            # The old file is as it was; what may be left is part of the new one.
            if self._written is not None and not await asyncio.to_thread(self._written.remove):
                raise EntryReplacementIncompleteError(
                    f"{target} could not be written completely, so nothing was changed and "
                    f"{self._source_file} keeps the earlier text. Delete the new file."
                ) from exc
            detail = (
                str(exc)
                if isinstance(exc, (SourceChangedError, UnsupportedSourceError))
                else (f"{target} could not be written, so nothing was changed. Retry.")
            )
            raise RewriteRefusedError(detail) from exc
        self.created = target
        if cancelled is not None:
            raise cancelled
        try:
            self.stats = await self._engine.index_file(
                target,
                namespace=self._chunk.metadata.namespace,
                ingress_guarded=True,
                lock_held=True,
                written_source=appended.source,
            )
        except Exception as exc:
            logger.warning("Indexing the edited entry %s failed", target, exc_info=True)
            raise EntryReplacementIncompleteError(self.incomplete_detail()) from exc
        if self.stats.errors or not self.stats.current_files:
            raise EntryReplacementIncompleteError(self.incomplete_detail())

    def retire_old(self, pre_image: PreImage) -> Rewrite:
        """Leave the constant line in an entry file, and a day file without the entry.

        Refused when the file changed since it was read.
        """

        def _retire(text: str) -> str:
            if text != self._base:
                raise StaleSourceProvenanceError("The entry changed while it was edited")
            if self._span is not None:
                return text[: self._span.start] + text[self._span.end :]
            return f"{RETIRED_ENTRY_LINE}\n"

        return rewrite_whole_file(self._source_file, pre_image.identity, _retire)

    async def run(self, pre_image: PreImage, storage) -> None:
        """Both steps, for a surface that re-indexes the old file itself."""
        try:
            await self.prepare(pre_image)
            _, cancelled = await settle_thread_write(
                "memory entry replacement", self.retire_old, pre_image
            )
        except EntryReplacementIncompleteError:
            if await self.undo_delete(storage):
                raise RewriteRefusedError(
                    "The rest of the memory could not be indexed in a new file; nothing was "
                    "deleted. Retry."
                ) from None
            raise
        except Exception as exc:
            if self.created is None or await self.undo_delete(storage):
                raise
            raise EntryReplacementIncompleteError(self.incomplete_detail()) from exc
        if cancelled is not None:
            raise cancelled

    async def undo_delete(self, storage) -> bool:
        """Remove the new file of a partial delete that did not finish; whether it is gone.

        It holds only text the old file still has, so with the old file as it
        was the delete has simply not happened. An edit's new file is the only
        copy of the edited text and is never removed.
        """
        if not self._deletes or self._written is None:
            return False
        created = self._written

        def _undo() -> bool:
            from memtomem.indexing.redaction_exemption import indexer_text

            try:
                intact = indexer_text(self._source_file.read_bytes()) == self._base
            except (OSError, UnicodeDecodeError):
                return False
            return intact and created.remove()

        if not await asyncio.to_thread(_undo):
            return False
        await storage.delete_by_source(created.path)
        self.created = self._written = None
        return True

    def incomplete_detail(self) -> str:
        saved, change = (
            ("rest of the memory", "delete") if self._deletes else ("edited text", "edit")
        )
        return (
            f"entry_replacement_incomplete: the {saved} was saved to {self.created}, but the "
            f"{change} did not finish, so {self._source_file} may still hold the earlier text. "
            f"Nothing was lost. Do not repeat the {change}: run `mm index` on the new file if search "
            "does not find it, and delete the earlier entry if it is still there."
        )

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


@contextmanager
def incomplete_once_created(replacement: EntryReplacement | None) -> Iterator[None]:
    """Turn a failure from after the new file was written into one that says so.

    Whatever stopped the edit then, a retryable cause included, the caller must
    not send it again: the text is saved, and a second run would save it twice.
    """
    try:
        yield
    except EntryReplacementIncompleteError:
        raise
    except Exception as exc:
        if replacement is None or replacement.created is None:
            raise
        raise EntryReplacementIncompleteError(replacement.incomplete_detail()) from exc


def _is_one_entry(chunk: Chunk) -> bool:
    """Whether a day file's chunk is one saved entry or a part of one."""
    from memtomem.indexing.redaction_exemption import indexer_text

    try:
        text = indexer_text(read_bound_pre_image(chunk.metadata.source_file)[0].data)
    except (OSError, UnicodeDecodeError):
        # The in-place path reads it again and says what is wrong.
        return False
    return entry_at(text, chunk.metadata.start_line, chunk.metadata.end_line) is not None


def entry_replacement(
    index_engine,
    chunk: Chunk,
    edit: Callable[[str], str],
    *,
    project_memory_dirs: list,
    deletes: bool = False,
) -> EntryReplacement | None:
    """How to change ``chunk``'s file by replacement, or ``None`` for a change in place.

    ``deletes`` says ``edit`` removes the chunk: one that leaves no text retires
    the file without a new one, and one that leaves some (a long memory is
    several chunks) moves the rest, because two branches that cut different
    lines out of one file would not merge.

    In the tier of a repository that opted in, an entry file is replaced, and an
    entry of a day file from before moves to a file of its own. Everything else
    is changed in place, and so is a day file's text that is not one saved entry.

    Raises:
        MemoryScopeError: The repository's marker cannot be used.
    """
    source_file = chunk.metadata.source_file
    if not uses_entry_files(source_file, chunk.metadata.scope or "user"):
        return None
    if chunk.metadata.source_read_only:
        # Its answer comes from the in-place path, which writes nothing (#3793).
        return None
    name = parse_entry_file(source_file)
    tier = source_file.parent.parent
    if name is None and is_day_file_name(source_file.name):
        # One entry of many: it moves out, and the day file keeps the rest.
        if not _is_one_entry(chunk):
            return None
        stem = source_file.stem
        name, tier = EntryFileName(stem[:10], stem[10:], ""), source_file.parent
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
