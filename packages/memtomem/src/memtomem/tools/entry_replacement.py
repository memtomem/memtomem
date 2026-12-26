"""Change an entry file so that two branches changing it still merge (ADR-0051 §2).

An edit made in place conflicts with any other change to the same lines, and so
does replacing the file: git pairs a removed file with a similar new one as a
rename. Truncating the old file to nothing and writing the new text to a new
file merges cleanly, because both sides leave the same empty file behind.

The order is what keeps the text safe. The whole edited text is on disk and
indexed before the old file loses a byte, so a failure at any point leaves the
earlier text, the edited one, or both, and never neither.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem._settlement import settle_thread_write
from memtomem.memory_scope import (
    EntryFileName,
    MemoryScopeError,
    entry_file_exists_refusal,
    new_entry_token,
    parse_entry_file,
    resolve_scope_target,
    uses_entry_files,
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
    Rewrite,
    SourceChangedError,
    append_blocks,
    read_for_append,
    rewrite_whole_file,
)

if TYPE_CHECKING:
    from memtomem.models import Chunk, IndexingStats

logger = logging.getLogger(__name__)

_REPLACES = "> replaces:"


class EntryReplacementIncompleteError(RewriteRefusedError):
    """The edited text is in its new file, but the old file was not emptied.

    A ``RewriteRefusedError`` because the callers' answer is the same: the old
    file is not rolled back, which here would write to a file this edit never
    changed.
    """


def with_replaced_token(text: str, token: str) -> str:
    """``text`` with ``> replaces: <token>`` in its first entry's header.

    The header is the blockquote after the file's first heading, the one
    ``memory_writer.format_entry_block`` writes; its other lines stay as they
    are. An earlier ``replaces`` line gives way: it named the file before the
    one being replaced. A text without a header, as an edit that replaced it
    leaves, gets one that holds only this line.
    """
    line = f"{_REPLACES} {token}"
    lines = text.split("\n")
    at = next((i for i, row in enumerate(lines) if row.strip()), len(lines))
    if at < len(lines) and lines[at] == "---" and "---" in lines[at + 1 :]:
        # Frontmatter someone added by hand has to stay the first thing in the file.
        at = lines.index("---", at + 1) + 1
        while at < len(lines) and not lines[at].strip():
            at += 1
    if at < len(lines) and lines[at].startswith("#"):
        at += 1
        while at < len(lines) and not lines[at].strip():
            at += 1
    end = at
    while end < len(lines) and lines[end].startswith(">"):
        end += 1
    header = [row for row in lines[at:end] if not row.startswith(_REPLACES)]
    if not header:
        return "\n".join([*lines[:at], line, "", *lines[end:]])
    created = next((i for i, row in enumerate(header) if row.startswith("> created:")), -1)
    header.insert(created + 1, line)
    return "\n".join([*lines[:at], *header, *lines[end:]])


class EntryReplacement:
    """One edit of an entry file, in the two steps the edit surfaces run.

    :meth:`prepare` writes and indexes the new file and :meth:`empty_old` is the
    rewrite of the old one. Both take the pre-image the surface read and judged,
    under the old file's locks, which the caller holds throughout.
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
    ) -> None:
        self._engine = index_engine
        self._source_file = source_file
        self._name = name
        self._edit = edit
        self._chunk = chunk
        self._project_memory_dirs = project_memory_dirs
        self._base = ""
        self._line_shift = 0
        #: The new file, from the moment it may hold the edited text.
        self.created: Path | None = None
        #: What indexing the new file did, once it did.
        self.stats: IndexingStats | None = None

    def _compose(self, pre_image: PreImage) -> str:
        """The new file's whole text. Raises what the in-place edit raises, before any write."""
        from memtomem.indexing.redaction_exemption import indexer_text

        try:
            self._base = indexer_text(pre_image.data)
        except UnicodeDecodeError as exc:
            raise StaleSourceProvenanceError("Source is no longer readable UTF-8") from exc
        edited = self._edit(self._base)
        result = with_replaced_token(edited, self._name.token)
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
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        name = self._name.successor(date_str=date_str, token=new_entry_token())
        try:
            target = resolve_scope_target(
                self._source_file.parent.parent,
                name,
                scope="project_shared",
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
        try:
            appended, cancelled = await settle_thread_write(
                "memory entry replacement", append_blocks, target, [text], judged=judged
            )
        except (SourceChangedError, UnsupportedSourceError) as exc:
            raise RewriteRefusedError(str(exc)) from exc
        except OSError as exc:
            # A full disk, say: the file can be there with part of the text.
            raise EntryReplacementIncompleteError(
                f"{target} could not be written completely, so the edit was not made and "
                f"{self._source_file} keeps the earlier text. Delete the new file if it is there."
            ) from exc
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

    def empty_old(self, pre_image: PreImage) -> Rewrite:
        """Truncate the old file, unless it stopped being the one the edit was made from."""

        def _empty(text: str) -> str:
            if text != self._base:
                raise StaleSourceProvenanceError("The entry changed while it was edited")
            return ""

        return rewrite_whole_file(self._source_file, pre_image.identity, _empty)

    def incomplete_detail(self) -> str:
        return (
            f"entry_replacement_incomplete: the edited text was saved to {self.created}, but the "
            f"edit did not finish, so {self._source_file} may still hold the earlier text. "
            "Nothing was lost. Do not repeat the edit: run `mm index` on the new file if search "
            "does not find it, and delete the earlier entry if it is still there."
        )

    async def edited_chunk(self, storage) -> Chunk | None:
        """The row the edited chunk became in the new file."""
        if self.created is None:
            return None
        rows = await storage.list_chunks_by_source(self.created, limit=None)
        at = self._chunk.metadata.start_line + self._line_shift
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


def entry_replacement(
    index_engine, chunk: Chunk, edit: Callable[[str], str], *, project_memory_dirs: list
) -> EntryReplacement | None:
    """How to edit ``chunk``'s file by replacement, or ``None`` for an edit in place.

    Only a file named like an entry file is replaced, in the tier of a
    repository that opted in: a day file from before it did is edited in place.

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
    if name is None or (tier.name, tier.parent.name) != ("memories", ".memtomem"):
        return None
    return EntryReplacement(
        index_engine,
        source_file,
        name,
        edit,
        chunk=chunk,
        project_memory_dirs=project_memory_dirs,
    )
