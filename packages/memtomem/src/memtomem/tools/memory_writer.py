"""Helpers for reading/writing markdown memory files."""

from __future__ import annotations

import errno
import hashlib
import io
import json
import logging
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import IO, cast
from uuid import uuid4


from memtomem.source_provenance import (
    SOURCE_NOT_REGULAR_DETAIL,
    AppendHardLinkedError,
    AppendTooLargeError,
    RewriteHardLinkedError,
    RewriteTooLargeError,
    StaleSourceProvenanceError,
    UnsupportedSourceError,
    append_source_too_large_detail,
    append_too_large_detail,
    hard_linked_source_detail,
    rewrite_too_large_detail,
    source_span_hash,
    source_too_large_detail,
)
from memtomem.storage.sqlite_helpers import fold_path_form, resolve_path, same_resolution


logger = logging.getLogger(__name__)

_FRONT_MATTER_RE = re.compile(r"^---\n(.*?)\n---\n", re.DOTALL)


class RestoreOutcome(StrEnum):
    """What :func:`restore_pre_image_quietly` did with the pre-image (#2347).

    Also the vocabulary the forward path refuses in: a
    :class:`SourceChangedError` carries the outcome a restore would have
    reported, so the two directions describe one condition one way (#2367).
    """

    restored = "restored"
    """The source was still the file that was read, and holds its pre-image again."""

    restored_unverified = "restored_unverified"
    """The pre-image was written back, but file identity was unavailable, so whether the path still held the same file could not be verified."""

    source_removed = "source_removed"
    """The source (or a parent component) was gone — nothing was recreated."""

    source_replaced = "source_replaced"
    """A different file now answers to the path — it was left exactly as found."""

    failed = "failed"
    """The restore failed, or was not done on a hard-linked file; logged, never raised.

    The file may hold the mutation.
    """


@dataclass(frozen=True, slots=True)
class PreImage:
    """A source file's bytes plus the filesystem identity they were read from.

    ``identity`` is ``(st_dev, st_ino)``, or ``None`` when the filesystem cannot
    answer (``st_ino == 0`` on some FUSE/SMB mounts). Both come off one open
    descriptor, so they describe the same file even if the path is re-pointed
    the instant after (the ``atomic_write_bytes`` rule, ``context/_atomic.py``).
    """

    data: bytes
    identity: tuple[int, int] | None


class SourceChangedError(OSError):
    """A line-range rewrite was refused: the path no longer holds the file the
    caller read (#2367).

    Raised *before* any byte is written, so the caller's own mutation is not on
    disk and there is nothing to roll back. An ``OSError`` subclass so a caller
    that only knows the broad class degrades to "the file could not be written"
    rather than to an internal error; every caller in this repository has a
    specific arm ahead of its broad one.

    Constructed with a single message argument on purpose: a two-argument
    ``OSError`` is remapped by the interpreter to whichever builtin subclass
    matches the errno, which would silently undo this hierarchy.
    """

    outcome: RestoreOutcome
    """What a restore would have reported for the same condition."""


class SourceRemovedError(SourceChangedError):
    """The source (or a parent component) was gone when the write was attempted."""

    outcome = RestoreOutcome.source_removed


class SourceReplacedError(SourceChangedError):
    """A different file — or a directory — now answers to the source's path."""

    outcome = RestoreOutcome.source_replaced


class SourcePathChangedError(SourceReplacedError):
    """A read could not be bound to the file its path names (#3806, #2819).

    Raised by :func:`read_bound_pre_image` and :func:`read_for_append` before
    anything they read reaches a caller: a link, a directory at the leaf or a
    non-directory on the path, or (for a stored key) a resolution after the
    read that does not name the key. The read cannot tell which, so the
    caller's refusal says only that the path could not be verified.
    """


@dataclass(frozen=True, slots=True)
class JudgedSource:
    """What a memory tool read before an append, and the preflight judged (#3289).

    :func:`append_blocks` takes it as a required keyword and writes only to the
    file it describes, so an append cannot follow a path that was replaced by a
    symlink after the preflight. Made by :func:`read_for_append`, in one worker
    call.

    ``data`` is the bytes read, ``b""`` for a file that did not exist.
    ``identity`` is the read descriptor's ``(st_dev, st_ino)``, ``None`` when
    the filesystem cannot answer or there was no file. ``existed`` is whether
    the read found a file. ``source_path`` is the path the read was bound to,
    the caller's resolution (#2819), or, where the read could not be bound,
    the path's resolution right after it: the preflight judges the bytes under
    it, and a new file is created exactly there.
    """

    data: bytes
    identity: tuple[int, int] | None
    existed: bool
    source_path: Path


@dataclass(frozen=True, slots=True)
class WrittenSource:
    """The file a memory tool wrote, for the re-index that follows its write (#3320).

    ``IndexEngine.index_file`` takes it as ``written_source`` and reads only
    that file (:func:`open_written`), so the re-index cannot follow a path
    that was replaced after the write into a file the tool never wrote, and
    index that one under the tool's namespace and tags.

    ``source_path`` is the resolution taken with the read the preflight judged
    (``JudgedSource.source_path``, or :func:`read_bound_pre_image`'s). It is
    never resolved again: the re-index opens it as given, judges the content
    under it and keys its rows by it. ``identity`` is the ``(st_dev, st_ino)``
    of the descriptor the write went through, ``None`` where the filesystem
    cannot answer.
    """

    source_path: Path
    identity: tuple[int, int] | None

    @property
    def key(self) -> str:
        """The key the store holds this source's rows under."""
        return fold_path_form(str(self.source_path))


@dataclass(frozen=True, slots=True)
class Appended:
    """What :func:`append_blocks` wrote, and the file it wrote it to.

    ``text`` is the text appended (``""`` for none), before the platform
    newline translation text mode applies, so a caller can name exactly what
    the file should hold after the write. ``source`` is that file, for the
    re-index: its identity comes off the descriptor the text was written
    through, which for a file the append created is the only place to get it.
    """

    text: str
    source: WrittenSource


@dataclass(frozen=True, slots=True)
class _Refusal:
    """How a refused open is worded: what was about to happen, and what did not."""

    before: str
    file: str
    removed: str
    replaced: str


_ENTRY = _Refusal(
    "the entry was written",
    "the file that was read",
    "nothing was recreated",
    "nothing was written",
)
_EDIT = _Refusal(
    "the edit was written", "the file that was read", "nothing was recreated", "nothing was written"
)
_REINDEX = _Refusal(
    "it was re-indexed", "the file that was written", "it was not indexed", "it was not indexed"
)


def _default_heading(now: str) -> str:
    """The auto-heading for an untitled entry — unique per entry.

    Two chunks with the same ``heading_hierarchy`` are mergeable
    (``indexing.engine._can_merge``), which is what keeps a short entry from
    being stranded from its own section. Distinct headings are the protection
    that keeps separate entries separate — the ``## Cache Decision`` vs
    ``## Database Decision`` case that rule is written against.

    A timestamp alone does not provide it. At second resolution any two
    untitled entries appended inside the same second shared a heading and were
    packed into ONE chunk: the earlier entry's text was swallowed and the
    file's chunk ids were re-minted, so an id already handed to a caller (and
    any provenance link recorded against it) pointed at nothing. Finer
    resolution only narrows that window, and does not close it at all for
    ``mem_batch_add``, which composes up to 500 blocks in a single loop.

    So the heading carries a millisecond stamp for human legibility plus a
    random suffix for uniqueness. The suffix is the FULL uuid4, not a truncated
    prefix: a 500-entry batch shares one millisecond stamp, and against 32 bits
    that is a ~3e-5 chance per batch of two entries colliding — which restores
    the exact merge and id invalidation this is meant to remove. Only the
    heading changes; the ``> created:`` line keeps its second resolution, which
    is what the parsers and the stored metadata read.
    """
    return f"## Entry {now} {uuid4().hex}"


def format_entry_block(
    content: str,
    title: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """Return the markdown block ``append_entry`` writes for one entry.

    The block always begins with a leading ``\\n``, so joining several
    blocks with ``"".join(...)`` reproduces exactly what sequential
    ``append_entry`` calls would write — this is what lets
    ``mem_batch_add`` do one atomic append instead of a per-entry loop.

    The per-entry metadata (``> created: ...`` and optional
    ``> tags: [...]``) is emitted as a single explicit blockquote group
    — every line carries a leading ``> `` so we never rely on CommonMark
    lazy continuation, and the tag list is JSON (double-quoted) so it
    parses as YAML downstream. The chunker promotes ``> tags:`` into
    ``ChunkMetadata.tags`` and strips the header from chunk content (see
    ``memtomem.chunking.markdown.MarkdownChunker``).

    ``ensure_ascii=False`` keeps non-ASCII tags (e.g. Hangul) as their
    real characters in the file rather than ``\\uXXXX`` escape text. The
    parser does not JSON-decode the array element-by-element, so escaped
    text would otherwise survive verbatim into the stored tag.

    An untitled entry gets a heading that is unique per entry rather than a
    bare timestamp — see ``_default_heading`` for why two entries must never
    share one.
    """
    return _render_entry_block(
        content,
        title,
        tags,
        created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        untitled_heading=lambda: _default_heading(
            datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        ),
    )


def _split_leading_h2(stripped: str) -> tuple[str, str]:
    """Split a ``## ``-prefixed entry into its first line and remaining body."""
    match = re.match(r"^([^\r\n]*)(?:\r\n|\r|\n)(.*)$", stripped, re.DOTALL)
    if match is None:
        return stripped, ""
    heading = match.group(1)
    body = re.sub(r"^(?:[ \t]*(?:\r\n|\r|\n))+", "", match.group(2))
    return heading, body


def _render_entry_block(
    content: str,
    title: str | None,
    tags: list[str] | None,
    *,
    created: str,
    untitled_heading: Callable[[], str],
) -> str:
    """The block for one entry, with the generated parts supplied by the caller."""
    tag_line = f"\n> tags: {json.dumps(list(tags), ensure_ascii=False)}" if tags else ""

    # Place the header under content's own leading ``## `` heading so the
    # chunker reads it for this entry rather than the preceding section (#2762).
    stripped = content.strip()
    if stripped.startswith("## "):
        heading, body = _split_leading_h2(stripped)
        if body:
            return f"\n{heading}\n\n> created: {created}{tag_line}\n\n{body}\n"
        return f"\n{heading}\n\n> created: {created}{tag_line}\n"
    heading = f"## {title}" if title else untitled_heading()
    return f"\n{heading}\n\n> created: {created}{tag_line}\n\n{stripped}\n"


#: Separates the parts :func:`entry_guard_text` joins. Not whitespace and not a
#: character any credential pattern accepts, so no match spans two parts that
#: are not next to each other in the file.
_GUARD_PART_SEPARATOR = "\n\x00\n"


def entry_guard_text(
    content: str,
    title: str | None = None,
    tags: list[str] | None = None,
) -> str:
    """The text the write guard scans for an entry ``append_entry`` will write.

    The guard must see what lands in the file, not the body alone: the title
    becomes the heading and the tags a ``> tags:`` line. So this is the block
    :func:`format_entry_block` writes for the same arguments, which carries
    the title exactly when the file does (content that already starts with
    ``## `` keeps its own heading) and the tags in their written, JSON-escaped
    form. The generated parts, the creation time and an untitled entry's
    heading, are fixed, so the text is the same on every call and holds only
    caller text and fixed markup. Each raw tag follows the block as well: the
    JSON form adds a level of escaping, and the guard resolves only so many.

    Callers pass the same ``content``, ``title`` and ``tags`` they pass to
    :func:`append_entry`.
    """
    block = _fixed_entry_block(content, title, tags)
    return _GUARD_PART_SEPARATOR.join([block, *(tags or [])])


def _fixed_entry_block(content: str, title: str | None, tags: list[str] | None) -> str:
    """The block :func:`format_entry_block` writes, with its generated parts held fixed."""
    return _render_entry_block(
        content,
        title,
        tags,
        created="1970-01-01T00:00:00+00:00",
        untitled_heading=lambda: "## Entry",
    )


def entry_open_fence(
    content: str,
    title: str | None = None,
    tags: list[str] | None = None,
) -> str | None:
    """The run of the code fence the entry ``append_entry`` writes leaves open, or ``None``.

    The Markdown chunker reads a fence that never closes as running to the end
    of the file (#3618), so every entry appended after this one would be
    indexed as code inside it: no chunk, heading or tags of its own. Every
    entry writer refuses such an entry before its privacy guard and before the
    entry is appended (:func:`open_fence_refusal` is the shared text). What a
    writer records ahead of that point stays recorded, as it does when the
    guard refuses: a Gate B consent line, and for the MCP tools that write
    through ``_mem_add_core``, what they did before calling it (a candidate
    claim, released on the refusal; a consolidation run row).

    The entry is read as the chunker will read it once written: the block
    :func:`entry_guard_text` renders (title and heading as written, a
    multi-line title included), in the indexer's text view (universal
    newlines, so a lone ``\\r`` is a line break), with wikilinks resolved, as
    ``MarkdownChunker.chunk_file`` resolves them before it looks for fences.

    Every destination is judged, whatever its name: the path a writer is given
    is not the path it resolves to, and a file that holds one entry today can
    be appended to tomorrow. Refusing an entry whose fences are open in a file
    no fence reader sees costs a retry; letting one through costs the index of
    every later entry.

    A file that already ends inside an open fence is not refused here: the
    append is written, and a Markdown file's note is given by
    ``memory_mutation.preexisting_open_fence_notice`` unless an exclusion or
    relink notice takes its place (``append_warning``, #3632).

    Callers pass the same ``content``, ``title`` and ``tags`` they pass to
    :func:`append_entry`, and call this before their privacy guard.
    """
    from memtomem.chunking.markdown import resolve_wikilinks, unclosed_fence

    return unclosed_fence(resolve_wikilinks(entry_block_view(content, title, tags)))


def entry_block_view(content: str, title: str | None, tags: list[str] | None) -> str:
    """The block ``append_entry`` writes for these arguments, as the indexer will read it."""
    from memtomem.indexing.redaction_exemption import indexer_text

    block = _fixed_entry_block(content, title, tags)
    return indexer_text(block.encode("utf-8", errors="replace"), errors="replace")


def open_fence_refusal(run: str) -> str:
    """The refusal every entry writer gives for :func:`entry_open_fence`.

    It names only the fence run, never caller text: it is shown before the
    privacy guard has read the entry.
    """
    return (
        f"The entry leaves a {run} code fence open, so every entry written to the file "
        "after it would be indexed inside that fence. Close the fence and retry; "
        "the entry was not appended."
    )


def append_blocks(file_path: Path, blocks: Sequence[str], *, judged: JudgedSource) -> Appended:
    """Append pre-formatted entry blocks to the file a preflight judged, in ONE write.

    All-or-nothing (issue #1573): a batch of entries is composed into a
    single ``write`` so a mid-batch failure can't leave a partial run of
    entries on disk. A no-op when ``blocks`` is empty (no file touched).

    ``judged`` is what the caller read before its preflight
    (:func:`read_for_append`). **The open is the decision** (#3289): the caller
    holds a sidecar that binds cooperating writers only, so another process
    can replace the path between the preflight and this write, and a plain
    ``open(path, "a")`` would follow a symlink put there into a file nobody
    judged — in another scope, past ``confirm_project_shared`` and the refusal
    of ``force_unsafe`` there. A file that existed is opened without
    ``O_CREAT`` and compared by identity on the descriptor
    (:func:`_open_judged_existing`); a file that did not is created at the
    judged path by descriptor (:func:`_create_judged`). Either raises
    :class:`SourceChangedError` before writing anything.

    Returns the text appended and the file it went to (:class:`Appended`).
    The identity is taken from the open descriptor before anything is written
    through it, so a file this call created is named by what was created, not
    by a later look at the path.

    **The result must fit the size the indexer reads** (#3916). The re-index
    skips a source past ``_MAX_INDEX_FILE_BYTES`` and says so only in its
    stats, so an entry appended to one would be on disk and not searchable,
    and so would every entry after it. A file already past the limit, or one
    this text would take past it, raises :class:`AppendTooLargeError` with
    nothing written: a new file before it is created, and either file on the
    open descriptor right before the write, since the file can have grown
    since the preflight read it. The ``fstat`` and the write are still two
    operations: a writer that does not take this source's sidecar (another
    program) can grow the file between them.

    **A file with more than one hard-linked name is not written** (#3985),
    judged on the same descriptor before the size: each name takes its own
    sidecar (:func:`~memtomem.context._atomic.memory_lock_path` resolves
    symlinks, and a hard link has nothing to resolve to), so writers through
    two names would not exclude each other. The count is the one this ``fstat``
    reads: a cooperating writer whose ``fstat`` comes after a second name
    appeared refuses, so while the names stay put no two of them write. A name
    linked and the old one removed between another writer's ``fstat`` and its
    write is not seen. This includes a file this call created, which another
    process can link before the ``fstat``; it stays, holding none of this
    append's bytes, as it does after a size refusal on that descriptor.

    An entry file of a repository that keeps one file per shared memory gets LF
    line breaks on every platform, whatever the caller's text has (ADR-0051).
    """
    # Imported here: ``memory_scope`` reaches this module through the config.
    from memtomem.memory_scope import keeps_entry_file

    if not blocks:
        return Appended("", WrittenSource(judged.source_path, judged.identity))
    text = "".join(blocks)
    lf_only = keeps_entry_file(judged.source_path, "project_shared")
    if lf_only:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    size = _written_size(text, crlf=os.name == "nt" and not lf_only)
    if judged.existed:
        handle = _open_judged_existing(file_path, judged)
    else:
        # Before the create, so a refused append leaves no empty file behind.
        _refuse_too_large_append(0, size)
        handle = _create_judged(judged.source_path)
    with handle:
        info = os.fstat(handle.fileno())
        if info.st_nlink > 1:
            raise AppendHardLinkedError(hard_linked_source_detail(info.st_nlink))
        _refuse_too_large_append(info.st_size, size)
        if lf_only:
            _keep_lf(handle)
        handle.write(text)
    identity = None if info.st_ino == 0 else (info.st_dev, info.st_ino)
    return Appended(text, WrittenSource(judged.source_path, identity))


def append_size_refusal(existing: int, size: int) -> str | None:
    """Why appending ``size`` bytes to a file of ``existing`` bytes may not be done, or ``None``.

    ``size`` is what the write puts on disk (:func:`_written_size`). The
    indexer skips only a file larger than the limit, so landing on it is fine.
    """
    # Imported here: the engine imports this module.
    from memtomem.indexing.engine import _MAX_INDEX_FILE_BYTES

    limit = _MAX_INDEX_FILE_BYTES
    if existing > limit:
        return append_source_too_large_detail(limit)
    if existing + size > limit:
        return append_too_large_detail(limit)
    return None


def _refuse_too_large_append(existing: int, size: int) -> None:
    refusal = append_size_refusal(existing, size)
    if refusal is not None:
        raise AppendTooLargeError(refusal)


def append_entry(
    file_path: Path,
    content: str,
    title: str | None = None,
    tags: list[str] | None = None,
    *,
    judged: JudgedSource,
) -> Appended:
    """Append a single new entry to the file a preflight judged, creating it if it was absent.

    Returns what was appended and where (see :func:`append_blocks`).
    """
    return append_blocks(
        file_path, [format_entry_block(content, title=title, tags=tags)], judged=judged
    )


# ``O_NONBLOCK`` on an open for writing: a FIFO put in a file's place answers
# ``ENXIO`` at once when nothing reads it, where a blocking open would wait for
# a reader while the caller holds its sidecar and its idempotency claim. It
# does nothing to a regular file. POSIX only.
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)
# A directory opened to walk through needs search permission only: ``O_RDONLY``
# would also need read permission on every ancestor, which creating a file by
# path never did (an ancestor mode ``0o111`` refuses it). Linux spells it
# ``O_PATH``, macOS ``O_SEARCH``.
_O_WALK = getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY
# Creating a file under a directory descriptor is what keeps a new file in the
# judged directory. Windows has no ``dir_fd``; there the file is created by path
# and checked afterwards (:func:`_create_judged_by_path`).
_HAS_DIR_FD = (
    os.open in os.supports_dir_fd
    and os.mkdir in os.supports_dir_fd
    and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks
)
# Whether :func:`read_bound_pre_image` walks a stored key by descriptor. Only
# with a search-only directory open: the ``O_RDONLY`` fallback would refuse a
# note under a ``0o111`` ancestor that an open by path reads today.
_WALKS = (
    _HAS_DIR_FD
    and _O_NOFOLLOW != 0
    and _O_DIRECTORY != 0
    and (hasattr(os, "O_PATH") or hasattr(os, "O_SEARCH"))
)


def _open_read_only(path: str, _flags: int) -> int:
    """An ``open`` opener for reading that a FIFO with no writer cannot block."""
    return os.open(path, os.O_RDONLY | _O_NONBLOCK | _O_BINARY)


def _open_existing(
    file_path: Path,
    mode: str,
    *,
    refusal: _Refusal,
    opener: Callable[[str, int], int] | None = None,
) -> IO:
    """``open(file_path, mode)`` for a file that must already be there, refusals typed.

    Shared by :func:`_rewrite_in_place` and :func:`_open_same_file`. The
    mode passes no ``O_CREAT`` (``"r+"``, or ``"a"`` / ``"rb"`` through an
    ``opener`` that drops it), so absence answers at the open rather than
    being raced by a probe: ``ENOENT`` / ``ENOTDIR`` raise
    :class:`SourceRemovedError`. A directory standing at the path, a FIFO with
    no reader opened for writing (``ENXIO``, under ``O_NONBLOCK``), and a
    symlink loop put at the path raise :class:`SourceReplacedError`. POSIX
    answers the loop ``ELOOP``; Windows answers ``EINVAL``, which it also
    gives for other things, so there the path must be a symlink as well.

    A text mode decodes UTF-8; a binary mode (``"b"``) gives the bytes.
    ``refusal`` words the messages for the caller's operation.
    """
    try:
        return open(file_path, mode, encoding=None if "b" in mode else "utf-8", opener=opener)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise SourceRemovedError(
            f"{file_path} was removed before {refusal.before}; {refusal.removed}"
        ) from exc
    except IsADirectoryError as exc:
        raise SourceReplacedError(
            f"{file_path} is a directory, not {refusal.file}; {refusal.replaced}"
        ) from exc
    except PermissionError as exc:
        # Windows answers a directory at the path with EACCES where POSIX
        # answers EISDIR, and a directory standing where the source was is a
        # replacement, not a permission failure. Asking what is actually there
        # is safe in a way a pre-open probe would not be: the open has already
        # failed and neither branch writes, so a stale answer costs a message
        # rather than a file. A genuine permission error still propagates.
        if os.path.isdir(file_path):
            raise SourceReplacedError(
                f"{file_path} is a directory, not {refusal.file}; {refusal.replaced}"
            ) from exc
        raise
    except OSError as exc:
        if exc.errno in (errno.ENXIO, errno.ELOOP) or (
            exc.errno == errno.EINVAL and os.path.islink(file_path)
        ):
            raise SourceReplacedError(
                f"{file_path} is no longer a regular file; {refusal.replaced}"
            ) from exc
        raise


def _open_same_file(
    file_path: Path,
    identity: tuple[int, int] | None,
    source_path: Path,
    *,
    mode: str,
    opener: Callable[[str, int], int],
    refusal: _Refusal,
) -> IO:
    """Open ``file_path`` only if it is still the file with ``identity``, or raise.

    The open is the decision, for the append after a preflight
    (:func:`_open_judged_existing`) and for the re-index after a write
    (:func:`open_written` when an inode is recorded). The ``opener`` passes no
    ``O_CREAT``, so a file removed since is not recreated. The descriptor must
    be a regular file with ``identity``: a symlink put at the path since leads
    to another inode and is refused, while a path that led through a link all
    along opens the same inode and keeps working. Same inode through another
    hard-linked name passes the open, as it does for :func:`_rewrite_in_place`;
    the append then refuses such a file on this descriptor
    (:func:`append_blocks`), while the re-index read reads it.

    Where the filesystem gives no identity (``st_ino == 0``), the path is
    required to resolve to ``source_path`` before the open and after it: the
    first sees a link put in place before the open and taken away right after
    it, the second one put in place before the open and left there. That
    narrows the window without closing it: a link put in place after the
    first resolution and taken away before the second is not seen.
    (:func:`open_written` takes :func:`_open_bound_written` instead where the
    platform walks by descriptor (:data:`_WALKS`), which binds the open itself.)

    Raises :class:`SourceRemovedError` or :class:`SourceReplacedError`.
    """
    if identity is None:
        _require_resolves_to(file_path, source_path, refusal)
    handle = _open_existing(file_path, mode, refusal=refusal, opener=opener)
    try:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or (
            identity is not None and (info.st_dev, info.st_ino) != identity
        ):
            raise SourceReplacedError(
                f"{file_path} is no longer {refusal.file}; {refusal.replaced}"
            )
        if identity is None:
            _require_resolves_to(file_path, source_path, refusal)
    except BaseException:
        handle.close()
        raise
    return handle


def _open_judged_existing(file_path: Path, judged: JudgedSource) -> IO[str]:
    """Open the file ``judged`` read for appending, or raise :class:`SourceChangedError`.

    See :func:`_open_same_file` for what is compared.
    """

    def no_create(path: str, _flags: int) -> int:
        # The flags ``"a"`` would pass, less the create: spelled out rather than
        # masked, so nothing here names a creating flag at all.
        return os.open(path, os.O_WRONLY | os.O_APPEND | _O_NONBLOCK | _O_BINARY)

    return _open_same_file(
        file_path, judged.identity, judged.source_path, mode="a", opener=no_create, refusal=_ENTRY
    )


def _has_link_on_path(path: Path) -> bool:
    """Whether ``path`` or any of its ancestors is currently a symlink (or Windows junction)."""
    win = sys.platform == "win32"
    return any(os.path.islink(p) or (win and os.path.isjunction(p)) for p in (path, *path.parents))


def _open_bound_written(file_path: Path) -> IO[bytes]:
    """Open ``file_path`` by a walk that follows no link, when no inode was recorded (#4263).

    Only where :data:`_WALKS` (:func:`open_written` decides). The descriptor
    comes from :func:`_open_walked_leaf` itself, not from
    :func:`open_bound_descriptor`, whose other branch can leave the open
    unbound: here every open is the walk, so a symlink placed on ``file_path``
    or a parent directory — even only while the open runs — raises
    :class:`SourcePathChangedError` (a :class:`SourceReplacedError`) instead of
    reading the link target.

    ``ENXIO`` (a socket at the path, or a device with nothing behind it) is a
    replacement, and a parent that is now a plain file, not a link, is a
    removal, as :func:`_open_existing` answers both: the engine then keeps the
    source's chunks as a missing source (under ``retain_missing_dirs``, shown)
    rather than holding them as relinked.
    """
    try:
        fd = _open_walked_leaf(file_path, plain_parent_is_removed=True)
    except NotADirectoryError as exc:
        raise SourceRemovedError(
            f"{file_path} was removed before {_REINDEX.before}; {_REINDEX.removed}"
        ) from exc
    except FileNotFoundError as exc:
        if _has_link_on_path(file_path):
            raise SourcePathChangedError(_CHANGED_PATH.format(key=file_path)) from exc
        raise SourceRemovedError(
            f"{file_path} was removed before {_REINDEX.before}; {_REINDEX.removed}"
        ) from exc
    except PermissionError as exc:
        if os.path.isdir(file_path):
            raise SourceReplacedError(
                f"{file_path} is a directory, not {_REINDEX.file}; {_REINDEX.replaced}"
            ) from exc
        raise
    except OSError as exc:
        if exc.errno == errno.ENXIO:
            raise SourceReplacedError(
                f"{file_path} is no longer a regular file; {_REINDEX.replaced}"
            ) from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SourceReplacedError(
                f"{file_path} is no longer {_REINDEX.file}; {_REINDEX.replaced}"
            )
        raw = io.FileIO(fd, "rb", closefd=True)
    except BaseException:
        os.close(fd)
        raise
    try:
        return io.BufferedReader(raw)
    except BaseException:
        raw.close()
        raise


def open_written(source: WrittenSource) -> IO[bytes]:
    """Open the file a memory tool wrote, for its re-index to read (#3320).

    ``source.source_path`` is opened as given, read-only, and the descriptor
    must be the regular file the write went through (:func:`_open_same_file`).
    When ``source.identity`` is ``None`` because the filesystem reports no
    inode (#4263), a platform that walks by descriptor (:data:`_WALKS`) opens
    it by that walk instead (:func:`_open_bound_written`), which refuses a link
    on the path, even one in place only while the open runs; elsewhere
    :func:`_open_same_file` requires the path to resolve to itself before the
    open and after it, which narrows that window without closing it.

    Raises :class:`SourceReplacedError` when something else answers to the
    path now — a link, another file, a directory, a FIFO (opened
    ``O_NONBLOCK`` so one with no writer does not block) — and
    :class:`SourceRemovedError` when nothing does. The caller reads the bytes
    off the handle and closes it.
    """
    if source.identity is None and _WALKS:
        return _open_bound_written(source.source_path)
    return _open_same_file(
        source.source_path,
        source.identity,
        source.source_path,
        mode="rb",
        opener=_open_read_only,
        refusal=_REINDEX,
    )


def _require_resolves_to(file_path: Path, source_path: Path, refusal: _Refusal) -> None:
    try:
        resolved = resolve_path(file_path)
    except OSError:
        resolved = None
    if resolved is None or not same_resolution(resolved, source_path):
        raise SourceReplacedError(
            f"{file_path} no longer resolves to {refusal.file}; {refusal.replaced}"
        )


def _occupied(name: str | Path, *, dir_fd: int | None = None) -> bool:
    """Whether a failed create lost the name to something already there.

    Asked only after the create failed, and of the name itself, never the
    errno: Windows answers a directory holding the name with ``EACCES``, the
    same errno as a genuine permission failure (``context.migrate``
    ``_claim_hit_an_occupied_name``). A dangling symlink occupies the name too.
    """
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    return True


def _create_judged(source_path: Path) -> IO[str]:
    """Create ``source_path`` for appending, in the directory that was judged.

    A new file has no identity to compare, so the path is the judgement: the
    preflight judged the bytes (none) under ``source_path``, the read's
    resolution, which names no symlink. The directories are walked from the
    root one component at a time by descriptor, each opened ``O_NOFOLLOW``, and
    any that is missing is made under its parent's descriptor; the file is then
    created ``O_EXCL`` under the last one. The kernel resolves each name and
    refuses a link in the same operation, so an ancestor replaced by a symlink
    since the read — and put back, or not — cannot redirect the file into
    another directory: the walk is refused instead. Nothing is written, and
    nothing needs removing.

    A name already taken (by a file another process created since the read, a
    directory, a link) is refused, not followed: retrying reads it as an
    existing file. A ``source_path`` that is not absolute (its resolution
    failed) is refused. Where there is no ``dir_fd`` (Windows), see
    :func:`_create_judged_by_path`.
    """
    if not _HAS_DIR_FD:
        return _create_judged_by_path(source_path)
    with _creation_parent(source_path) as dir_fd:
        # ``O_NOFOLLOW`` is redundant beside ``O_CREAT | O_EXCL``, which already
        # refuses a symlink in the final component on POSIX; it is kept anyway.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | _O_NOFOLLOW
        try:
            fd = os.open(source_path.name, flags, 0o666, dir_fd=dir_fd)
        except OSError as exc:
            if _occupied(source_path.name, dir_fd=dir_fd):
                raise SourceReplacedError(
                    f"{source_path} was created by another process after it was read; "
                    "nothing was written"
                ) from exc
            raise
    return _text_appender(fd)


@contextmanager
def _creation_parent(source_path: Path) -> Iterator[int]:
    """Hold the parent of a resolved append target or its adjacent lock (#2819)."""
    if not source_path.is_absolute() or ".." in source_path.parts:
        raise SourceReplacedError(
            f"{source_path} could not be resolved when it was read; nothing was written"
        )
    dir_fd = os.open(source_path.anchor, _O_WALK | _O_DIRECTORY)
    try:
        for name in source_path.parent.parts[1:]:
            child = _enter_directory(dir_fd, name, source_path)
            os.close(dir_fd)
            dir_fd = child
        yield dir_fd
    finally:
        os.close(dir_fd)


def open_append_sidecar(path: Path) -> int:
    """Open the adjacent lock under the parent the append gates judged.

    Windows lacks dir_fd and O_NOFOLLOW. Refuse visible redirects there, but
    a concurrent swap can still redirect directory or empty lock creation.
    """
    flags = os.O_RDWR | os.O_CREAT | _O_NOFOLLOW | _O_NONBLOCK
    if _HAS_DIR_FD and _O_NOFOLLOW and _O_DIRECTORY:
        with _creation_parent(path) as parent:
            fd = os.open(path.name, flags, 0o600, dir_fd=parent)
    else:
        if resolve_path(path) != path:
            raise SourcePathChangedError(_CHANGED_PATH.format(key=path))
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SourcePathChangedError(_CHANGED_PATH.format(key=path))
        return fd
    except BaseException:
        os.close(fd)
        raise


def _enter_directory(parent_fd: int, name: str, source_path: Path) -> int:
    """Open directory ``name`` under ``parent_fd``, making it if missing.

    ``parent_fd`` stays the caller's to close, whatever happens here.

    ``O_NOFOLLOW`` refuses a symlink at the open (Linux ``ELOOP``, macOS
    ``ENOTDIR``), and the descriptor is checked to be a directory as well,
    since ``O_PATH`` opens a symlink itself rather than refusing it on some
    kernels. Anything else at the name is a replacement.
    """
    try:
        try:
            child = _walk_open(parent_fd, name)
        except FileNotFoundError:
            try:
                os.mkdir(name, 0o777, dir_fd=parent_fd)
            except FileExistsError:
                pass
            child = _walk_open(parent_fd, name)
    except OSError as exc:
        if _occupied(name, dir_fd=parent_fd):
            raise SourceReplacedError(
                f"{source_path}: a directory on its path was replaced after it was read; "
                "nothing was written"
            ) from exc
        raise
    if _only_directory(child) is None:
        raise SourceReplacedError(
            f"{source_path}: a directory on its path was replaced after it was read; "
            "nothing was written"
        )
    return child


def _walk_open(parent_fd: int, name: str) -> int:
    """Open ``name`` under ``parent_fd`` as a directory without following a link: a walk step.

    A failed open raises its own ``OSError``; a link at the name answers
    ``ELOOP`` (Linux) or ``ENOTDIR`` (macOS). What opened is checked by
    :func:`_only_directory`, outside the caller's handling of a failed open.
    Shared by the create walk (:func:`_enter_directory`) and the read walk
    (:func:`read_bound_pre_image`).
    """
    return os.open(name, _O_WALK | _O_DIRECTORY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=parent_fd)


def _only_directory(fd: int) -> int | None:
    """``fd`` if it is a directory, else ``None`` with ``fd`` closed.

    ``O_PATH`` opens a symlink itself on some kernels rather than refusing it.
    An ``fstat`` that fails closes ``fd`` and raises.
    """
    try:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            return fd
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)
    return None


def _create_judged_by_path(source_path: Path) -> IO[str]:
    """:func:`_create_judged` without ``dir_fd`` (Windows): narrower, by path.

    The file is created ``O_EXCL`` at ``source_path`` and kept only if what
    was claimed is a regular file with the descriptor's identity. Windows'
    ``O_EXCL`` follows a reparse point in the final component, so a dangling
    symlink put at the name lets the create succeed at the link's target
    (``context.migrate._create_exclusive_file``): that is refused and nothing
    is written, and the empty file it made is left where it is, because no
    pathname delete can be sure it removes that file and not a replacement.
    An ancestor directory replaced since the read (a junction, say) is not
    seen here, whether it stays replaced or is put back: the file lands where
    the path leads at the create. A file that changes between the create and
    the look at it is refused too, and left where it is.
    """
    source_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | _O_BINARY
    try:
        fd = os.open(source_path, flags, 0o666)
    except OSError as exc:
        if _occupied(source_path):
            raise SourceReplacedError(
                f"{source_path} was created by another process after it was read; "
                "nothing was written"
            ) from exc
        raise
    try:
        try:
            claimed = os.lstat(source_path)
        except OSError as exc:
            # Gone, or unreachable, between the create and this look: what was
            # claimed cannot be confirmed, so nothing is written.
            raise SourceReplacedError(
                f"{source_path} changed while it was created; nothing was written"
            ) from exc
        info = os.fstat(fd)
        same = (
            claimed.st_ino == 0
            or info.st_ino == 0
            or ((claimed.st_dev, claimed.st_ino) == (info.st_dev, info.st_ino))
        )
        if not stat.S_ISREG(claimed.st_mode) or not same:
            raise SourceReplacedError(
                f"{source_path} is held by a link the create followed; nothing was written"
            )
    except BaseException:
        os.close(fd)
        raise
    return _text_appender(fd)


def _text_appender(fd: int) -> IO[str]:
    """``fd`` as ``open(path, "a", encoding="utf-8")`` would give it; owns ``fd`` either way.

    Not ``open(fd, ...)``: when that fails after making its raw file it closes
    ``fd`` itself, so closing it again on the way out could close an unrelated
    descriptor that has reused the number. ``io.FileIO`` leaves ``fd`` open
    when it fails, so each layer has one owner: the caller's ``fd`` until the
    raw file exists, the raw file after. ``"a"`` on a descriptor seeks to its
    end and creates nothing.
    """
    try:
        raw = io.FileIO(fd, "a", closefd=True)
    except BaseException:
        os.close(fd)
        raise
    try:
        return io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8")
    except BaseException:
        raw.close()
        raise


def _keep_lf(handle: IO[str]) -> None:
    """Have the text ``handle`` write LF as it is, where the platform's line break is CRLF."""
    cast(io.TextIOWrapper, handle).reconfigure(newline="\n")


def _find_body_start_index(chunk_lines: list[str]) -> int:
    """Return the index in *chunk_lines* where the entry body starts.

    Entry shape (as written by ``append_entry``):

    - Optional heading line (``## ...``)
    - Zero or more blank lines
    - Optional section-leading blockquote group (``>``-prefixed lines,
      with lazy-continuation lines accepted for legacy compatibility)
    - Zero or more blank lines
    - Body

    The index returned points to the first body line. A chunk that
    starts mid-section (an oversized section's non-first sub-chunk) has
    no heading or blockquote at its first line; the function then
    returns 0.
    """
    i = 0
    if i < len(chunk_lines) and chunk_lines[i].lstrip().startswith("#"):
        i += 1
    while i < len(chunk_lines) and not chunk_lines[i].strip():
        i += 1
    if i < len(chunk_lines) and chunk_lines[i].lstrip().startswith(">"):
        block_started = False
        while i < len(chunk_lines):
            stripped = chunk_lines[i].lstrip()
            if not stripped:
                break
            if stripped.startswith(">"):
                block_started = True
                i += 1
                continue
            if block_started:
                # Lazy continuation
                i += 1
                continue
            break
        while i < len(chunk_lines) and not chunk_lines[i].strip():
            i += 1
    return i


@dataclass(frozen=True)
class Rewrite:
    """What an in-place rewrite read and what it wrote, both as read_text sees text.

    ``base`` is the text the rewrite read through its own descriptor; it can
    differ from what the caller read earlier if somebody wrote in between.
    """

    base: str
    result: str


def _rewrite_in_place(
    file_path: Path,
    expected_identity: tuple[int, int] | None,
    edit: Callable[[str], str],
) -> Rewrite:
    """Read *file_path*, hand its text to *edit*, and write the result back — but
    only while the path still holds the file the caller was editing (#2367).

    **The open is the decision, by errno rather than a probe** — the rule #2346
    arrived at and :func:`restore_pre_image_quietly` already follows. ``"r+"``
    passes neither ``O_CREAT`` nor ``O_TRUNC``, so absence answers ``ENOENT`` /
    ``ENOTDIR`` at the open instead of being raced between a check and a write.
    A plain ``write_text`` **creates**: the CRUD span's locks bind cooperating
    memtomem writers but never an external ``rm`` / ``mv`` / editor saving via
    rename (the limit stated at ``indexing/engine.py``), so the one removal this
    path can meet was the one case where writing was wrong — it put the note the
    user deleted back on disk, with the edit applied, and reported success.

    Identity ``(st_dev, st_ino)`` is then compared on the **descriptor**, against
    the identity the caller's span already read. Existence alone is not the
    question a line-range rewrite asks: a file swapped under the path is a
    different file, and splicing it at line numbers taken from its predecessor
    corrupts it as surely as resurrection does. ``expected_identity=None`` (the
    ``st_ino == 0`` FUSE/SMB case, and the default for callers that hold no
    pre-image) falls back to existence, matching the restore's own rule.

    Both checks happen at the open, and a removal *after* it is not detected at
    all: the descriptor outlives the directory entry, so the write lands on an
    orphaned inode and the file stays deleted. That is the correct outcome and
    the reason no check is needed there — what this guards is creation, and a
    write through a descriptor cannot create. It does mean a caller is told
    about a removal only when the removal beat the open; the ones it does not
    hear about are the ones where nothing came back.

    Identity closes only the window between the caller's read and this write.
    Each edit callback also checks the indexed original span's hash against
    this descriptor's text (#2371), so a replacement before the caller's read,
    or an in-place change retaining the inode, is refused too. Neither check
    excludes an external writer changing this inode after our descriptor read;
    the sidecar only serializes cooperating writers.

    Ordering inside the ``with`` carries two of the three defects this can have:
    the identity check runs **before** ``read()``, so a non-UTF-8 replacement is
    refused rather than raising ``UnicodeDecodeError`` over the refusal; and
    ``seek(0)`` runs before ``truncate()``, since truncating at the EOF position
    a full read leaves would keep the old bytes and append. Nothing is truncated
    until *edit* has returned, so a ``ValueError`` from
    :func:`_validate_line_range` still leaves the file exactly as found.

    Text mode, unlike the byte-level restore: these helpers have always read
    with universal newlines and written with the platform's, and this is a
    refusal fix, not a newline change. An entry file gets LF on every platform,
    as in :func:`append_blocks`.

    **Both ends are held to the size the indexer reads** (#3843). The re-index
    after a rewrite skips a file past ``_MAX_INDEX_FILE_BYTES`` and reports
    that only in its stats, so a rewrite that crossed it would be reported done
    while the old chunks stayed. The source is read from this descriptor in
    bytes, at most one byte past the limit, and refused past it before *edit*
    runs: the pre-image read fit, but the file can have grown since (an append
    keeps the inode). The result's on-disk size is checked before anything is
    truncated. Both raise :class:`RewriteTooLargeError` with nothing written,
    which the callers do not roll back over.

    **A file with more than one hard-linked name is neither read nor written**
    (#3985), judged on this descriptor before the read. Each name takes its own
    sidecar, so an append through another name could land between this read
    and the truncate and be lost. The count is the one this ``fstat`` reads, as
    in :func:`append_blocks`, with the same limit for names that move while a
    writer runs. :class:`RewriteHardLinkedError`, not rolled back over either.
    """
    # Imported here: the engine imports this module.
    from memtomem.indexing.engine import _MAX_INDEX_FILE_BYTES
    from memtomem.indexing.redaction_exemption import indexer_text

    from memtomem.memory_scope import keeps_entry_file

    limit = _MAX_INDEX_FILE_BYTES
    lf_only = keeps_entry_file(file_path, "project_shared")
    handle = _open_existing(file_path, "r+", refusal=_EDIT)

    with handle:
        if lf_only:
            _keep_lf(handle)
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or (
            expected_identity is not None and (info.st_dev, info.st_ino) != expected_identity
        ):
            raise SourceReplacedError(
                f"{file_path} is no longer the file that was read; nothing was written"
            )
        if info.st_nlink > 1:
            raise RewriteHardLinkedError(hard_linked_source_detail(info.st_nlink))
        if info.st_size > limit:
            raise RewriteTooLargeError(source_too_large_detail(limit))
        data = handle.buffer.read(limit + 1)
        if len(data) > limit:
            raise RewriteTooLargeError(source_too_large_detail(limit))
        try:
            # The text a text-mode ``read()`` gives: UTF-8, universal newlines.
            text = indexer_text(data)
        except UnicodeDecodeError as exc:
            raise StaleSourceProvenanceError("Source is no longer readable UTF-8") from exc
        result = edit(text)
        if _written_size(result, crlf=os.name == "nt" and not lf_only) > limit:
            raise RewriteTooLargeError(rewrite_too_large_detail(limit))
        handle.seek(0)
        handle.truncate()
        handle.write(result)
    return Rewrite(base=text, result=result)


def _written_size(text: str, *, crlf: bool) -> int:
    """The bytes *text* takes once a UTF-8 text-mode write puts it on disk.

    The write translates each ``\\n`` to ``os.linesep``, which adds a byte per
    line on Windows (``crlf``) and none elsewhere.
    """
    return len(text.encode("utf-8")) + (text.count("\n") if crlf else 0)


@dataclass(frozen=True, slots=True)
class SourceBase:
    """The caller edited the span's source text, as :func:`chunk_source_text` gave it.

    ``body_hash`` is that text's :func:`source_text_hash`. The edit replaces
    exactly that text; nothing in the span is detected, preserved or dropped
    on the caller's behalf, because the caller saw every line it replaces.
    """

    body_hash: str


@dataclass(frozen=True, slots=True)
class IndexedBase:
    """The caller edited the chunk's indexed ``content``, not its source text.

    Indexed content is a projection of the span (wikilinks resolved, merge
    labels rebuilt, frontmatter carried over from a merged preamble), so it is
    a safe base only where it *is* the span's body: the edit is accepted only
    when saving ``content`` itself unchanged would leave the span as it is.
    """

    content: str


EditBase = SourceBase | IndexedBase

_BASE_HASH_RE = re.compile(r"[0-9a-f]{64}")


def valid_base_hash(value: object) -> bool:
    """Whether *value* has the shape :func:`source_text_hash` produces."""
    return isinstance(value, str) and _BASE_HASH_RE.fullmatch(value) is not None


class EditBaseMismatchError(StaleSourceProvenanceError):
    """The edit's base is not the span's current source text; nothing was written.

    Raised from inside the rewrite, after every gate in front of it passed and
    before a byte is written. Carries the span's current source text and its
    hash so the caller can redo the edit against what the file holds.
    """

    def __init__(self, text: str, body_hash: str) -> None:
        super().__init__("edit_base_mismatch")
        self.text = text
        self.body_hash = body_hash


class OpenFenceEditError(StaleSourceProvenanceError):
    """An edit or a delete would open a code fence over the text after it; nothing was written.

    Raised from inside the rewrite, as :class:`EditBaseMismatchError` is: after
    every gate in front of it and before a byte is written, so what those gates
    recorded stays recorded (a Gate B consent line; for an edit, the privacy
    guard's audit). Carries only the fence run, never caller text (#3633,
    #3669). The edit surfaces word it with :func:`open_fence_edit_refusal`, the
    delete surfaces with :func:`open_fence_delete_refusal`.
    """

    def __init__(self, run: str) -> None:
        super().__init__("open_fence")
        self.run = run


def open_fence_edit_refusal(run: str) -> str:
    """The refusal both edit surfaces give for :class:`OpenFenceEditError`."""
    return (
        f"The edit leaves a {run} code fence open over the text after it, so the entries "
        "there would be indexed inside the fence (or the next entry appended to the file "
        "would be). Close the fence and retry; nothing was written."
    )


def open_fence_delete_refusal(run: str) -> str:
    """The refusal both chunk delete surfaces give for :class:`OpenFenceEditError`."""
    return (
        f"Deleting this entry would leave a {run} code fence open over the text after it, "
        "so the entries there would be indexed inside the fence (or the next entry appended "
        "to the file would be). Fix the fence in the file and retry; nothing was written."
    )


class NonLfLineBreakError(StaleSourceProvenanceError):
    """The source holds a line break other than LF; nothing was written.

    Not a stale span: reindexing alone cannot clear it, because the indexer
    marks every chunk of such a file read-only (#3713). Carries only the
    separators' code points and the first one's line, never caller text. Every
    surface words it with :func:`non_lf_line_break_refusal`.
    """

    def __init__(self, separators: list[str], line: int) -> None:
        super().__init__("non_lf_line_break")
        self.separators = separators
        self.line = line


def non_lf_line_break_refusal(separators: list[str], line: int) -> str:
    """The refusal every chunk edit and delete surface gives for :class:`NonLfLineBreakError`.

    Names both repairs and leaves the choice to the caller: such a character
    can end a line of prose, where a line break is the repair, or sit inside a
    value, such as a JSON string in a data file or in a Markdown code block,
    where a literal line break would break it and the format's escape is the
    repair. Neither the file's suffix nor the span says which.
    """
    escape = "\\u" + separators[0].removeprefix("U+").lower()
    return (
        f"The source file holds {', '.join(separators)} (first on line {line}), characters "
        "the index does not count as line breaks, so its entries can no longer be changed "
        "by line. Nothing was written. Replace every one of them in the file: with an "
        "ordinary line break where it ends a line, or with the format's escape where it is "
        f"part of a value (in a JSON string, {escape}). Then reindex the file, find the "
        "entry again and retry."
    )


# What ``str.splitlines()`` splits on besides LF. Pinned to ``splitlines()``
# over every code point by ``test_line_break_refusal.py``.
_NON_LF_LINE_BREAKS = tuple(map(chr, (0x0D, 0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029)))


def stored_read_only_source_refusal() -> str:
    """What the editor's ``GET /api/chunks/{id}/source`` answers a chunk stored read-only (#3807).

    The store does not record why a chunk is read-only, and the route reads
    nothing to find out: a read bound to the stored key, with no side effects,
    is what diagnosing there would take. So it adds the line-break repair as a
    condition to the generic text, naming every character that can cause it.
    A ``PATCH`` or ``DELETE`` of the same chunk that reaches the diagnosis
    reads the file and names the ones it holds. CR is left out: the indexer
    reads with universal newlines, which turn it into LF.
    """
    from memtomem.source_provenance import SOURCE_READ_ONLY_DETAIL

    names = ", ".join(f"U+{ord(char):04X}" for char in _NON_LF_LINE_BREAKS if char != "\r")
    return (
        f"{SOURCE_READ_ONLY_DETAIL} If the file holds any of {names}, characters the index "
        "does not count as line breaks, that is enough to make every entry of it read-only: "
        "replace each one with an ordinary line break where it ends a line, or with the "
        "format's escape for that same character where it is part of a value (in a JSON "
        "string, U+2028 becomes \\u2028 and U+0085 becomes \\u0085). Then reindex the file, "
        "find the entry again and retry."
    )


def require_lf_line_breaks(text: str) -> None:
    """Raise :class:`NonLfLineBreakError` when ``splitlines()`` rows are not LF rows.

    The rewrites splice ``splitlines()`` rows, the chunker counts LF rows, and
    the indexer gives such a snapshot no span hash for that reason
    (``IndexEngine.chunk_content``). A separator written after indexing
    leaves a span's hash valid when it lies after the span, so the rewrite
    asks again: it would turn the separator into a line break and misplace the
    fence judgement of :func:`_edit_open_fence`. One before the span shifts
    the ``splitlines()`` rows, so the rewriters ask this ahead of the span
    check, which would otherwise answer the stale advice. The line reported is
    the LF row, the numbering the index shows.
    """
    # One C-level find per kind, not a scan over every match: this also runs on
    # the web event loop (``GET /api/chunks/{id}/source``), and a file can hold
    # one on every line.
    found = sorted((at, char) for char in _NON_LF_LINE_BREAKS if (at := text.find(char)) >= 0)
    if not found:
        return
    separators = [f"U+{ord(char):04X}" for _, char in found]
    raise NonLfLineBreakError(separators, text.count("\n", 0, found[0][0]) + 1)


class StoredReadOnlyError(StaleSourceProvenanceError):
    """The chunk is stored read-only and its source holds no other line break; nothing was written.

    Raised by :func:`explain_read_only_span`. The store does not record why a
    chunk is read-only, and with no separator in the file the reason is one the
    rewrite surfaces already answer with ``SOURCE_READ_ONLY_DETAIL``. A subclass
    of the stale refusal, as :class:`NonLfLineBreakError` is, so that a handler
    that does not name it still writes and restores nothing.
    """

    def __init__(self) -> None:
        super().__init__("stored_read_only")


def explain_read_only_span(data: bytes) -> None:
    """Name the line-break repair for a chunk stored read-only, when its source's bytes need it (#3793).

    Every chunk of a file indexed with a line break other than LF is stored
    read-only (``IndexEngine.chunk_content``). The rewrite surfaces stop at that
    flag, so they send such a chunk down the write path up to the pre-image
    read and call this in place of the rewrite. ``data`` is that pre-image,
    read after the gates the write itself meets. It always raises and writes
    nothing: :class:`NonLfLineBreakError` when the file holds such a break,
    whose refusal names the repair, and :class:`StoredReadOnlyError` otherwise.
    The store does not record why the chunk is read-only, so the first is not
    proof that the break is the only reason: a fragment stays read-only after
    the repair, and is then answered with the generic refusal.

    Decoded as the indexer decoded the file when it set the flag: strict UTF-8,
    or invalid bytes replaced when that fails, with universal newlines.
    """
    from memtomem.indexing.redaction_exemption import indexer_text

    try:
        text = indexer_text(data)
    except UnicodeDecodeError:
        text = indexer_text(data, errors="replace")
    require_lf_line_breaks(text)
    raise StoredReadOnlyError()


def _edit_open_fence(file_path: Path, before: str, after: str, tail_lines: int) -> None:
    """Raise :class:`OpenFenceEditError` when the edit fences the text after it.

    Only a file the Markdown chunker reads is judged: the registry picks the
    chunker by ``file_path.suffix``, and the edit surfaces re-index the path
    they rewrite. Both texts are taken in the view ``entry_open_fence`` uses,
    the indexer's newlines with wikilinks resolved.
    """
    from memtomem.chunking.markdown import (
        MARKDOWN_EXTENSIONS,
        fences_after_edit,
        resolve_wikilinks,
    )
    from memtomem.indexing.redaction_exemption import indexer_text

    if file_path.suffix not in MARKDOWN_EXTENSIONS:
        return

    def view(text: str) -> str:
        data = text.encode("utf-8", errors="replace")
        return resolve_wikilinks(indexer_text(data, errors="replace"))

    run = fences_after_edit(view(before), view(after), tail_lines)
    if run is not None:
        raise OpenFenceEditError(run)


def _source_region_end(span: list[str]) -> int:
    """Index after the span's last non-blank line: its trailing blanks stay put."""
    end = len(span)
    while end and not span[end - 1].strip():
        end -= 1
    return end


def source_text_hash(text: str) -> str:
    """Hash of a span's source text exactly as given (no normalization)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chunk_source_text(lines: list[str], start_line: int, end_line: int) -> str:
    """The span's source text a :class:`SourceBase` edit replaces.

    Every line of the span except its trailing blank lines, which separate it
    from the next section and are kept by the edit. *lines* is the file split
    with ``splitlines()``, as the writer splits it.
    """
    span = lines[start_line - 1 : end_line]
    return "\n".join(span[: _source_region_end(span)])


def _quote_group_start(span: list[str]) -> int | None:
    """Index of a section-leading ``>`` group after the heading line, if any."""
    i = 1 if span and span[0].lstrip().startswith("#") else 0
    while i < len(span) and not span[i].strip():
        i += 1
    return i if i < len(span) and span[i].lstrip().startswith(">") else None


def _certified_region(span: list[str], content: str, new_content: str) -> int | None:
    """Where an edit of indexed *content* starts replacing *span*, or ``None``.

    The edit replaces from that line to the span's last non-blank line, and is
    accepted only where *content* is exactly the span's text from some point on:

    - the body after the heading line and blockquote header. The header was
      hidden from *content*, so it is kept and *new_content* is the body.
    - the text from a blockquote group on, where the chunker left the group in
      *content* (a group without ``tags:``, such as an untagged ``mem_add``
      entry's ``> created:`` line). The caller was shown the group, so the
      edit says what to do with it: opening with the group verbatim replaces
      from the group; holding none of its lines and not opening with ``>`` is
      body-only, and keeps it (the body-only contract ``mem_edit`` documents).
      Anything else -- the group moved, changed, or partly kept -- is
      ambiguous between deleting and keeping it, and is refused, not guessed.

    Content held only through the ``## `` full-replacement rule is refused too:
    a base certified that way would switch rules as soon as an edit stopped
    starting with ``## `` and keep the heading the content already held.
    """
    if _is_header_override(content):
        return None
    region = span[: _source_region_end(span)]
    shown = content.lstrip("\n").splitlines()
    body_start = _find_body_start_index(region)
    if region[body_start:] == shown:
        return body_start
    quote_start = _quote_group_start(region)
    if quote_start is None or region[quote_start:] != shown:
        return None
    group = [line for line in region[quote_start:body_start] if line.strip()]
    edited = new_content.lstrip("\n").splitlines()
    if edited[: len(group)] == group:
        return quote_start
    opens_with_quote = bool(edited) and edited[0].lstrip().startswith(">")
    if not opens_with_quote and not set(group) & set(edited):
        return body_start
    return None


def _indexed_replacement(span: list[str], new_content: str, start: int) -> list[str]:
    """The span with lines ``start`` up to its trailing blanks replaced.

    *start* comes from :func:`_certified_region` for the content the caller
    edited, never from what the edit happens to begin with. Content starting
    with ``## `` replaces the heading and header too (the documented override).
    The span's trailing blank lines are kept.
    """
    end = _source_region_end(span)
    if _is_header_override(new_content):
        return new_content.splitlines() + span[end:]
    return span[:start] + new_content.lstrip("\n").splitlines() + span[end:]


def _is_header_override(content: str) -> bool:
    return content.lstrip("\n").lstrip().startswith("## ")


def replace_chunk_body(
    file_path: Path,
    start_line: int,
    end_line: int,
    new_content: str,
    *,
    base: EditBase,
    expected_source_span_hash: str | None,
    expected_identity: tuple[int, int] | None = None,
) -> Rewrite:
    """Replace a chunk's text in *file_path*, refusing when *base* is not the source.

    With a :class:`SourceBase`, *new_content* replaces the span's source text
    (every line but its trailing blanks) verbatim, once the text's hash still
    matches the one the caller edited.

    With an :class:`IndexedBase`, *new_content* is body-only: the heading line
    and the section-leading blockquote header (``> created: ...`` /
    ``> tags: ...``) are kept, unless *new_content* starts with ``## ``, which
    replaces them too. That rule is applied only when the indexed content is
    the span's body: saving it unchanged must reproduce the span, and through
    the body rule, not the ``## `` override. Otherwise the content is a
    projection of the span (resolved wikilinks, merged sections, frontmatter),
    and writing an edit of it would remove what the projection does not show.

    A refused base raises :class:`EditBaseMismatchError` carrying the span's
    current source text and hash, having written nothing.

    Never creates: a source removed under this call raises
    :class:`SourceRemovedError` and one swapped for another file (or an
    unrelated file at *expected_identity*'s path) raises
    :class:`SourceReplacedError`, in both cases having written nothing. See
    :func:`_rewrite_in_place`.
    """
    return _rewrite_in_place(
        file_path,
        expected_identity,
        chunk_body_edit(
            file_path,
            start_line,
            end_line,
            new_content,
            base=base,
            expected_source_span_hash=expected_source_span_hash,
        ),
    )


def chunk_body_edit(
    file_path: Path,
    start_line: int,
    end_line: int,
    new_content: str,
    *,
    base: EditBase,
    expected_source_span_hash: str | None,
) -> Callable[[str], str]:
    """The edit :func:`replace_chunk_body` makes, from the file's text to the edited text.

    Apart from the write, for an edit whose result goes to another file
    (ADR-0051). Raises the same refusals when it is called.
    """

    def edit(text: str) -> str:
        trailing_newline = text.endswith("\n")
        lines = text.splitlines()
        require_lf_line_breaks(text)
        _validate_source_span(lines, start_line, end_line, expected_source_span_hash)
        span = lines[start_line - 1 : end_line]
        source = chunk_source_text(lines, start_line, end_line)
        source_hash = source_text_hash(source)

        if isinstance(base, SourceBase):
            if base.body_hash != source_hash:
                raise EditBaseMismatchError(source, source_hash)
            replacement = new_content.splitlines() + span[_source_region_end(span) :]
        else:
            start = _certified_region(span, base.content, new_content)
            if start is None:
                raise EditBaseMismatchError(source, source_hash)
            replacement = _indexed_replacement(span, new_content, start)

        new_lines = lines[: start_line - 1] + replacement + lines[end_line:]
        result = "\n".join(new_lines)
        if trailing_newline:
            result += "\n"
        _edit_open_fence(file_path, text, result, len(lines) - end_line)
        return result

    return edit


def rewrite_whole_file(
    file_path: Path, expected_identity: tuple[int, int] | None, edit: Callable[[str], str]
) -> Rewrite:
    """Replace a file's whole text under :func:`_rewrite_in_place`'s checks."""
    return _rewrite_in_place(file_path, expected_identity, edit)


def _validate_source_span(
    lines: list[str], start_line: int, end_line: int, expected: str | None
) -> None:
    """Refuse without a write when the indexed span cannot be proved (#2371)."""
    try:
        _validate_line_range(start_line, end_line, len(lines))
    except ValueError as exc:
        raise StaleSourceProvenanceError(str(exc)) from exc
    actual = source_span_hash(lines, start_line, end_line)
    if expected is None or actual != expected:
        raise StaleSourceProvenanceError("Indexed source span is missing or no longer matches")


def _validate_line_range(start_line: int, end_line: int, total_lines: int) -> None:
    """Validate 1-based inclusive line range."""
    if start_line < 1:
        raise ValueError(f"start_line must be >= 1, got {start_line}")
    if start_line > end_line:
        raise ValueError(f"start_line ({start_line}) must be <= end_line ({end_line})")
    if end_line > total_lines:
        raise ValueError(f"end_line ({end_line}) exceeds file length ({total_lines} lines)")


def replace_lines(
    file_path: Path,
    start_line: int,
    end_line: int,
    new_content: str,
    *,
    expected_source_span_hash: str | None,
    expected_identity: tuple[int, int] | None = None,
) -> Rewrite:
    """Replace lines [start_line, end_line] (1-based, inclusive) with new_content.

    Never creates; see :func:`_rewrite_in_place` for what a removed or replaced
    source raises.
    """

    def edit(text: str) -> str:
        trailing_newline = text.endswith("\n")
        lines = text.splitlines()
        require_lf_line_breaks(text)
        _validate_source_span(lines, start_line, end_line, expected_source_span_hash)
        before = lines[: start_line - 1]
        after = lines[end_line:]
        new_lines = before + new_content.splitlines() + after
        result = "\n".join(new_lines)
        if trailing_newline:
            result += "\n"
        _edit_open_fence(file_path, text, result, len(after))
        return result

    return _rewrite_in_place(file_path, expected_identity, edit)


def without_lines(lines: list[str], start_line: int, end_line: int, trailing_newline: bool) -> str:
    """Splice a validated range identically for the dedup preview and the write."""
    new_lines = lines[: start_line - 1] + lines[end_line:]
    result = "\n".join(new_lines)
    if trailing_newline and new_lines:
        result += "\n"
    return result


def remove_lines(
    file_path: Path,
    start_line: int,
    end_line: int,
    *,
    expected_source_span_hash: str | None,
    expected_identity: tuple[int, int] | None = None,
) -> Rewrite:
    """Remove lines [start_line, end_line] (1-based, inclusive) from file.

    Never creates; see :func:`_rewrite_in_place` for what a removed or replaced
    source raises. A delete whose source somebody else already removed is not a
    failure of intent, but it is this helper's business only to say so — the
    surfaces decide what to do about it.

    The removal is judged as an edit is (#3669): a Markdown source whose removal
    would put the text after the span inside a code fence, or leave the file
    ending inside one it did not end inside, raises :class:`OpenFenceEditError`,
    and a source whose ``splitlines()`` rows are not its LF rows raises
    :class:`NonLfLineBreakError`, both having written nothing.
    """
    return _rewrite_in_place(
        file_path,
        expected_identity,
        line_removal_edit(
            file_path, start_line, end_line, expected_source_span_hash=expected_source_span_hash
        ),
    )


def line_removal_edit(
    file_path: Path, start_line: int, end_line: int, *, expected_source_span_hash: str | None
) -> Callable[[str], str]:
    """The edit :func:`remove_lines` makes, apart from the write, as :func:`chunk_body_edit` is."""

    def edit(text: str) -> str:
        lines = text.splitlines()
        require_lf_line_breaks(text)
        _validate_source_span(lines, start_line, end_line, expected_source_span_hash)
        result = without_lines(lines, start_line, end_line, text.endswith("\n"))
        _edit_open_fence(file_path, text, result, len(lines) - end_line)
        return result

    return edit


def read_pre_image(file_path: Path, *, bounded: bool = True) -> PreImage:
    """Read *file_path*'s bytes and identity for a later rollback.

    The caller holds the source's locks, so the open must not wait and the read
    must end (#3805). The open is non-blocking, so a named pipe at the path
    does not wait for a writer (POSIX), and the descriptor must be a regular
    file. ``bounded`` also refuses a file past the size the indexer
    stops at: the re-index after a rewrite would skip it, leaving the old
    chunks beside the new bytes. The size is checked on the descriptor, then
    again on what was read, since the file can grow in between. Both refusals
    raise :class:`UnsupportedSourceError`; a symlink is followed, as the
    restore follows it.

    Bytes rather than text on purpose: a rollback restores what was there. Text
    mode would translate newlines on the way back out and would raise
    ``UnicodeDecodeError`` on a file the mutation itself is about to reject —
    outside the caller's ``try``, where it could not be rolled back.
    """
    with open(file_path, "rb", opener=_open_read_only) as f:
        return _pre_image_of(f, bounded=bounded)


def _pre_image_of(f: IO[bytes], *, bounded: bool) -> PreImage:
    """The bytes and identity of the open file ``f``: :func:`read_pre_image`'s checks."""
    # Imported here: the engine imports this module.
    from memtomem.indexing.engine import _MAX_INDEX_FILE_BYTES

    limit = _MAX_INDEX_FILE_BYTES if bounded else None
    info = os.fstat(f.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise UnsupportedSourceError(SOURCE_NOT_REGULAR_DETAIL)
    if limit is not None and info.st_size > limit:
        raise UnsupportedSourceError(source_too_large_detail(limit))
    data = f.read() if limit is None else f.read(limit + 1)
    if limit is not None and len(data) > limit:
        raise UnsupportedSourceError(source_too_large_detail(limit))
    identity = None if info.st_ino == 0 else (info.st_dev, info.st_ino)
    return PreImage(data=data, identity=identity)


def read_for_append(file_path: Path) -> JudgedSource:
    """Read ``file_path`` for an append that may create it: what the preflight judges.

    ``file_path`` is the resolution the caller computed and ran its gates on
    (the scope, the tier's confirmation, the write guard). The read is bound
    to that path, never to whatever stands on it by now (#2819, #3327): a
    caller takes its locks after its gates, so another process can put a link
    on the path in between, and a read that followed it would hand the
    preflight, the append (#3289) and the re-index (#3320) a file in a scope
    nobody judged.

    - Where :data:`_WALKS`, the path is walked from its root one component at a
      time by descriptor, each opened ``O_NOFOLLOW``, and the leaf is opened
      ``O_NOFOLLOW`` under the last one, as :func:`read_bound_pre_image` reads
      a stored key. A link or a non-directory anywhere on the path raises
      :class:`SourcePathChangedError` with nothing read.
    - Otherwise (no ``dir_fd``, as on Windows) the path is opened, and the
      path of the file the descriptor holds, asked of the descriptor itself,
      must name ``file_path`` before anything is read off it
      (:func:`_read_append_by_handle`). Where the platform cannot name it, the
      read is not bound: it is the read by path this replaced, judged under
      its resolution right after.

    A directory at the leaf is a path that changed after the gates ran
    (:class:`SourcePathChangedError`, #3995). Not covered: in the descriptor
    walk, a directory with no read permission, which POSIX answers ``EACCES``
    before the type is known; that raises ``PermissionError`` as it came.

    A missing leaf, or a missing directory on the path, is a new file:
    ``b""``, no identity. The bytes and identity come off one descriptor; the
    size is not limited: the preflight judges the whole file, and a refusal
    there holds the source's chunks, which a size refusal ahead of it would
    skip. The append refuses a file past the size the indexer reads at its
    own open (:func:`append_blocks`, #3916). A path that opens as something
    other than a regular file raises ``UnsupportedSourceError``; one that is
    not absolute raises :class:`SourcePathChangedError`.

    ``source_path`` is ``file_path`` itself, the path the read was bound to
    (except in the unbound read above): no resolution is taken after the read,
    so a new file is created exactly where the caller judged it.

    What this does not bind: a link on the path only while the caller's gates
    ran and gone before this read, since the gates look the path up on their
    own; and, on Windows, a directory on the path of a new file replaced
    between this read and the create (:func:`_create_judged_by_path`).
    """
    if not file_path.is_absolute():
        raise SourcePathChangedError(
            f"{file_path.name}: the path to read is not absolute; nothing was written"
        )
    source_path = file_path
    try:
        if _WALKS:
            pre: PreImage | None = _read_by_walk(file_path, bounded=False)
        else:
            pre, source_path = _read_append_by_handle(file_path)
    except FileNotFoundError:
        pre = None
    return JudgedSource(
        data=b"" if pre is None else pre.data,
        identity=None if pre is None else pre.identity,
        existed=pre is not None,
        source_path=source_path,
    )


def _read_append_by_handle(path: Path) -> tuple[PreImage, Path]:
    """:func:`read_for_append`'s read without a walk: the bytes and the path to judge them under.

    Opened by path, so the descriptor is asked which file it holds, and that
    must name ``path`` (:func:`_path_form`) before anything is read off it.
    Where the platform cannot say, the read is the unbound read by path, and
    its resolution right after is the path returned (an ``OSError`` gives
    ``path``), so bytes that came through a link are judged and held under the
    file they came from. Unlike :func:`_read_by_handle`, which a chunk rewrite
    uses, that is not a refusal: an append must keep working on a filesystem
    that cannot name a handle.

    A directory standing at the path, which Windows answers with ``EACCES`` at
    the open, is a path that changed, as :func:`_open_existing` reads it;
    a genuine permission error raises as it came.
    """
    try:
        f = open(path, "rb", opener=_open_read_only)
    except OSError as exc:
        _refuse_changed_path(path, exc)
        if isinstance(exc, PermissionError) and os.path.isdir(path):
            raise SourcePathChangedError(_CHANGED_PATH.format(key=path.name)) from exc
        raise
    with f:
        held = _descriptor_path(f.fileno())
        if held is None:
            pre = _pre_image_of(f, bounded=False)
            try:
                return pre, resolve_path(path)
            except OSError:
                return pre, path
        if _path_form(held) != _path_form(str(path)):
            raise SourcePathChangedError(
                f"{path.name}: the file that was opened is not the one at this path; "
                "nothing was written"
            )
        return _pre_image_of(f, bounded=False), path


def read_bound_pre_image(key: Path) -> tuple[PreImage, Path]:
    """The pre-image of the file the stored key ``key`` names, and the path to judge it under.

    For a chunk rewrite (#3806). ``IndexEngine.rewrite_refusal`` has checked
    that the key resolves to itself, but a parent directory replaced by a
    symlink after that check would be followed by an open by path, and the
    privacy preflight would judge, refuse and hold another file. So the read is
    bound to the key itself, never by looking the path up again after it (a
    second lookup can be answered by a directory put back in between):

    - Where :data:`_WALKS`, the key is walked from its root one component at a
      time by descriptor, each opened ``O_NOFOLLOW`` without making anything
      (:func:`_walk_open`), and the leaf is opened ``O_NOFOLLOW`` under the last
      one. The kernel resolves each name and refuses a link in the same
      operation, so a link put on the path before the open is refused whether
      or not it is taken away after. A stored key is a ``norm_path`` form, so a
      link or a non-directory on it was not there when it was indexed. The
      key's resolution right after the read is the path returned, and it must
      still fold to the key (:func:`_walked_resolution`).
    - Otherwise (no ``dir_fd``, as on Windows; no search-only directory open)
      the key is opened by path, and the path of the file the open descriptor
      holds, asked of the descriptor itself (:func:`_descriptor_path`), must
      fold to the key before anything is read off it, the size and file-type
      refusals included (:func:`_read_by_handle`). Where the platform cannot
      say, the read is refused: nothing else binds it.

    The checks :func:`read_pre_image` makes follow on the descriptor (a
    regular file, the size bound), with its ``UnsupportedSourceError``. A key
    that is not absolute is refused: a stored key always is.

    Raises ``FileNotFoundError`` when a component or the leaf is missing, and
    :class:`SourcePathChangedError` when the read cannot be bound to the key.
    Call it as one worker-thread call, so the caller has no ``await`` between
    the read and the resolution.
    """
    if not key.is_absolute():
        raise SourcePathChangedError(f"{key} is not an absolute path; nothing was written")
    if _WALKS:
        pre = _read_by_walk(key, bounded=True)
        return pre, _walked_resolution(key)
    return _read_by_handle(key), key


def _walked_resolution(key: Path) -> Path:
    """``key``'s resolution right after a walked read, or :class:`SourcePathChangedError`.

    It must fold to ``key``, as ``stored_key_moved`` compares: the path the
    preflight judges under is the one the walk read. A resolution that raises
    ``OSError`` gives ``key`` itself, since the walk proved every component.
    """
    try:
        resolved = resolve_path(key)
    except OSError:
        return key
    if fold_path_form(str(resolved)) != fold_path_form(str(key)):
        raise SourcePathChangedError(
            f"{key} resolves to {resolved} after it was read; nothing was written"
        )
    return resolved


def _read_by_handle(key: Path) -> PreImage:
    """:func:`read_bound_pre_image`'s read without a walk: by path, bound by the descriptor's path.

    The open follows whatever stands on the path, so the descriptor is asked
    which file it holds, and that path must equal ``key`` in
    :func:`_path_form` before the descriptor is read or its type and size are
    judged. The answer comes from the open file, not from another lookup of the
    path, so a link taken away after the open does not change it. An open that
    fails because a non-directory or a link loop stands on the path is the
    same refusal as the walk's (:func:`_refuse_changed_path`).
    """
    try:
        f = open(key, "rb", opener=_open_read_only)
    except OSError as exc:
        _refuse_changed_path(key, exc)
        raise
    with f:
        held = _descriptor_path(f.fileno())
        if held is None:
            raise SourcePathChangedError(
                f"{key}: the file that was opened could not be identified; nothing was written"
            )
        if _path_form(held) != _path_form(str(key)):
            raise SourcePathChangedError(f"{key} opened {held}; nothing was written")
        return _pre_image_of(f, bounded=True)


_EXTENDED_UNC = "\\\\?\\UNC\\"
_EXTENDED = "\\\\?\\"


def _path_form(path: str) -> str:
    """``path`` as :func:`_read_by_handle` compares it, the same way on both sides.

    The Windows extended-length prefix is taken off (``\\\\?\\UNC\\server`` is
    ``\\\\server``), since a stored key may carry it where the handle's path
    does or the other way round. Case is kept: both sides come from the
    filesystem's own lookup (a stored key is ``realpath``'s, which on Windows is
    the same final-path call the handle's answer comes from), and a directory
    can be case-sensitive, where two names differing only in case are two files.
    The Unicode form is folded as stored keys fold it (:func:`fold_path_form`):
    per platform, not per volume, so on macOS a mounted volume that keeps NFC
    and NFD apart could hold a sibling that compares equal. Stored keys share
    that limit, and on macOS this comparison is not reached on CPython 3.12+,
    which has ``O_SEARCH`` and walks (:data:`_WALKS`).
    """
    if path.startswith(_EXTENDED_UNC):
        path = "\\\\" + path[len(_EXTENDED_UNC) :]
    elif path.startswith(_EXTENDED):
        path = path[len(_EXTENDED) :]
    return fold_path_form(path)


def _descriptor_path(fd: int) -> str | None:
    """The path of the file ``fd`` holds, as the platform reports it, or ``None``.

    Windows: ``GetFinalPathNameByHandleW`` on the descriptor's handle, the call
    ``os.path.realpath`` makes on a path, as it reports it. macOS:
    ``fcntl(F_GETPATH)``. Linux: ``/proc/self/fd``. Any failure is ``None``.
    """
    try:
        if sys.platform == "win32":
            return _windows_handle_path(fd)
        if sys.platform == "darwin":
            import fcntl

            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            return os.fsdecode(raw.split(b"\0", 1)[0]) or None
        return os.readlink(f"/proc/self/fd/{fd}")
    except (OSError, ValueError, AttributeError):
        return None


def _windows_handle_path(fd: int) -> str | None:
    if sys.platform != "win32":
        return None
    import ctypes
    import msvcrt
    from ctypes import wintypes

    get_final = ctypes.windll.kernel32.GetFinalPathNameByHandleW
    get_final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    get_final.restype = wintypes.DWORD
    size = 32768
    buf = ctypes.create_unicode_buffer(size)
    # 0: FILE_NAME_NORMALIZED | VOLUME_NAME_DOS, the form realpath gives.
    n = get_final(msvcrt.get_osfhandle(fd), buf, size, 0)
    if n == 0 or n >= size:
        return None
    # As reported, prefix and all: :func:`_path_form` treats both sides alike.
    return buf.value


def _open_walked_leaf(key: Path, *, plain_parent_is_removed: bool = False) -> int:
    """A read-only descriptor for ``key``'s leaf, reached by a walk that follows no link.

    The walk starts at the root and opens one component at a time by descriptor,
    each ``O_NOFOLLOW``, then the leaf ``O_NOFOLLOW`` under the last one. The
    kernel resolves each name and refuses a link in the same operation, so a
    link in place only while this runs is refused too. A link or a
    non-directory on the path raises :class:`SourcePathChangedError`
    (:func:`_refuse_changed_path`); a missing component raises
    ``FileNotFoundError``. The leaf is opened ``O_NONBLOCK``, so a pipe there
    does not wait for a writer, and what it is — a directory included — is for
    the caller to judge. The caller closes the descriptor.

    ``plain_parent_is_removed`` (:func:`_open_bound_written` only): a parent
    step that answers ``ENOTDIR`` is ambiguous, since macOS answers a link
    there with it too. With the flag, the name is looked at under the walked
    directory's descriptor without following it (:func:`_plain_non_directory`)
    and, if it is neither a link nor a directory, ``NotADirectoryError`` is
    raised: the directory the file was in is gone, as an open by path would
    answer. A link, or an answer that cannot be had, stays a
    :class:`SourcePathChangedError`. Without it every caller keeps the refusal.
    """
    try:
        dir_fd = os.open(key.anchor, _O_WALK | _O_DIRECTORY)
    except OSError as exc:
        _refuse_changed_path(key, exc)
        raise
    leaf = -1
    try:
        for name in key.parent.parts[1:]:
            try:
                opened = _walk_open(dir_fd, name)
            except OSError as exc:
                if (
                    plain_parent_is_removed
                    and exc.errno == errno.ENOTDIR
                    and _plain_non_directory(dir_fd, name)
                ):
                    raise NotADirectoryError(
                        errno.ENOTDIR, os.strerror(errno.ENOTDIR), os.fspath(key)
                    ) from exc
                _refuse_changed_path(key, exc)
                raise
            child = _only_directory(opened)
            if child is None:
                raise SourcePathChangedError(_CHANGED_PATH.format(key=key))
            # ``finally`` owns ``child`` before the parent is closed: if that close
            # fails, the child is closed there and the parent is not closed twice.
            parent, dir_fd = dir_fd, child
            os.close(parent)
        flags = os.O_RDONLY | _O_NONBLOCK | _O_NOFOLLOW | _O_BINARY
        try:
            leaf = os.open(key.name, flags, dir_fd=dir_fd)
        except OSError as exc:
            _refuse_changed_path(key, exc)
            raise
        return leaf
    finally:
        try:
            os.close(dir_fd)
        except BaseException:
            # The leaf is not the caller's until this returns.
            if leaf >= 0:
                os.close(leaf)
            raise


def _plain_non_directory(dir_fd: int, name: str) -> bool:
    """Whether ``name`` under ``dir_fd`` is, unfollowed, neither a link nor a directory.

    ``False`` when the look fails: only a confirmed answer is taken.
    """
    try:
        mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
    except OSError:
        return False
    return not stat.S_ISLNK(mode) and not stat.S_ISDIR(mode)


def open_bound_descriptor(key: Path) -> int:
    """A read-only descriptor for the file ``key`` names, or :class:`SourcePathChangedError`.

    For a read that has no inode to compare (#4206): the index pass judged the
    file at ``key``, a resolution with no link in it, and must read that file or
    nothing, however briefly a link stands on the path while it is opened.

    - Where :data:`_WALKS`, the descriptor comes from the walk
      (:func:`_open_walked_leaf`), which refuses a link in the same operation
      that would have followed it.
    - Otherwise (no ``dir_fd``, as on Windows) the path is opened, and the path
      of the file the descriptor holds, asked of the descriptor itself
      (:func:`_descriptor_path`), must be ``key`` in :func:`_path_form`.
      **Where the platform cannot name the descriptor the open is not bound**: it
      is the open by path this stands in for, and a link in place only while it
      runs, a parent directory included, is not seen. A refusal there would make
      every file on such a filesystem unreadable; the append read makes the same
      choice (:func:`_read_append_by_handle`).

    A missing component or leaf raises ``FileNotFoundError`` as an open does; the
    descriptor's type and size are the caller's to judge. ``key`` must be
    absolute. The caller closes the descriptor.
    """
    if not key.is_absolute():
        raise SourcePathChangedError(f"{key} is not an absolute path; nothing was read")
    if _WALKS:
        return _open_walked_leaf(key)
    try:
        fd = _open_read_only(os.fspath(key), 0)
    except OSError as exc:
        _refuse_changed_path(key, exc)
        raise
    try:
        held = _descriptor_path(fd)
        if held is not None and _path_form(held) != _path_form(str(key)):
            raise SourcePathChangedError(f"{key} opened {held}; nothing was read")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_by_walk(key: Path, *, bounded: bool) -> PreImage:
    """Read ``key`` by descriptor from the root, following no link.

    For :func:`read_bound_pre_image` (``bounded``, a rewrite's size limit) and
    :func:`read_for_append` (unbounded: the preflight judges the whole file).
    """
    fd = _open_walked_leaf(key)
    try:
        raw = io.FileIO(fd, "rb", closefd=True)
    except BaseException as exc:
        os.close(fd)
        # ``os.open`` of a directory with ``O_RDONLY`` succeeds; ``FileIO`` is what
        # refuses it (``EISDIR``), so a directory put at the leaf lands here (#3995).
        if isinstance(exc, OSError):
            _refuse_changed_path(key, exc)
        raise
    # Buffered, as ``open(..., "rb")`` gives it to :func:`read_pre_image`: a raw
    # ``read(n)`` is one system call and may return short of EOF, which would
    # hand the preflight and the rollback a prefix of the file.
    try:
        f = io.BufferedReader(raw)
    except BaseException:
        raw.close()
        raise
    with f:
        return _pre_image_of(f, bounded=bounded)


_CHANGED_PATH = (
    "{key}: a link, a directory at the leaf or a non-directory in a parent stands on its "
    "path; nothing was written"
)


def _refuse_changed_path(key: Path, exc: OSError) -> None:
    """Raise :class:`SourcePathChangedError` for a failed open whose errno says the path changed.

    For a walk step and for :func:`_read_by_handle`'s open by path. Judged by
    the errno, not by looking at the name afterwards: by then a directory put
    back would answer as if nothing had happened. ``ELOOP`` (a link, Linux; a
    link loop), ``ENOTDIR`` (a link, macOS; or a non-directory where a
    directory was) and ``EISDIR`` (a directory where the file was, #3995) are
    a path that changed. Windows answers a link loop with
    ``EINVAL``, which it also gives for other things, so there the key or one of
    its parents must also be a link or a directory junction (a reparse point
    ``islink`` does not report): a link taken away before that look leaves the
    error raised as it came, never read past. Anything else, ``ENOENT`` among
    them, returns, for the caller to raise.
    """
    if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR) or (
        exc.errno == errno.EINVAL
        and sys.platform == "win32"
        and any(os.path.islink(p) or os.path.isjunction(p) for p in (key, *key.parents))
    ):
        raise SourcePathChangedError(_CHANGED_PATH.format(key=key)) from exc


def restore_pre_image_quietly(file_path: Path, pre_image: PreImage) -> RestoreOutcome:
    """Put *pre_image* back at *file_path*, reporting rather than raising (#2347).

    Only ever called while another exception is propagating — the failure this
    is rolling back. So it never raises: a restore error replacing the body's
    exception is exactly the masking #2229 closed on the lock's own release path
    (``context/_atomic._release_quietly``), and it would demote the real cause to
    ``__context__`` and skip the caller's ``RetryableError`` branch. The outcome
    is returned instead, for the caller to report in its own terms.

    It also never *creates*. The L2 sidecar the caller holds excludes cooperating
    writers only; it never bound external mutation of the data file
    (``indexing/engine.py``), so an outside ``rm`` / ``mv`` / save-via-rename can
    land between the pre-image read and the failure. Writing the pre-image back
    unconditionally would recreate a file the user deleted, restoring its content
    by fiat.

    **The open is the decision, by errno rather than a probe** (the #2346 rule):
    ``"r+b"`` passes neither ``O_CREAT`` nor ``O_TRUNC``, so absence answers
    ``ENOENT`` / ``ENOTDIR`` instead of being raced between a check and a write.
    Identity is then compared on the *descriptor*, and the truncate comes after
    that check — opening with ``"wb"`` would empty a replacement file before
    refusing it.

    Where the filesystem cannot answer identity (``PreImage.identity is None``)
    the restore proceeds on existence alone and returns
    :attr:`RestoreOutcome.restored_unverified`. Refusing there would leave the
    caller's own half-applied mutation on disk — a certain corruption traded for
    a hypothetical one — and resurrection, the defect this closes, is already
    ruled out by the open; returning ``restored_unverified`` stops callers from
    claiming a verified rollback (#4057).

    Symlinks are deliberately followed on both reads (no ``O_NOFOLLOW``): a
    symlinked memory file works today, and the identity compared is the target's
    at both ends.

    **A file with more than one hard-linked name is not written back** (#3985)
    and reports ``failed``: the file may hold whatever the forward write left.
    Each name takes its own sidecar, and the truncate and the write are two
    steps, so a span through another name can read the file empty in between
    and later restore that. The rule is the forward writers' own
    (:func:`_rewrite_in_place`), applied to the only in-place write left.
    """
    try:
        handle = open(file_path, "r+b")
    except (FileNotFoundError, NotADirectoryError):
        # The file, or a parent component, is gone. Pre-#2347 this branch was
        # the masking one: ``write_text`` raised ENOENT over the body's error.
        return RestoreOutcome.source_removed
    except IsADirectoryError:
        return RestoreOutcome.source_replaced
    except PermissionError:
        # Windows answers a directory at the path with EACCES where POSIX
        # answers EISDIR, and a directory standing where the source was is a
        # replacement, not a failure to report. Asking what is actually there
        # is safe in a way a pre-open probe would not be: both branches write
        # nothing, so a stale answer costs a message rather than a file. A
        # genuine permission error on a regular file still lands in ``failed``.
        if os.path.isdir(file_path):
            return RestoreOutcome.source_replaced
        logger.warning("restoring %s failed while unwinding an error", file_path, exc_info=True)
        return RestoreOutcome.failed
    except Exception:  # noqa: BLE001 - reported, never raised over the body's error
        logger.warning("restoring %s failed while unwinding an error", file_path, exc_info=True)
        return RestoreOutcome.failed

    try:
        with handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (
                pre_image.identity is not None and (info.st_dev, info.st_ino) != pre_image.identity
            ):
                return RestoreOutcome.source_replaced
            if info.st_nlink > 1:
                logger.warning(
                    "not restoring %s while unwinding an error: it has %d hard-linked names",
                    file_path,
                    info.st_nlink,
                )
                return RestoreOutcome.failed
            handle.truncate(0)
            handle.write(pre_image.data)
    except Exception:  # noqa: BLE001 - reported, never raised over the body's error
        logger.warning("restoring %s failed while unwinding an error", file_path, exc_info=True)
        return RestoreOutcome.failed
    return (
        RestoreOutcome.restored_unverified
        if pre_image.identity is None
        else RestoreOutcome.restored
    )
