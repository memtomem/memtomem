"""Source-line evidence, independent of the text prepared for retrieval (#2371)."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, Protocol

from memtomem.storage.sqlite_helpers import fold_path_form


# Covers both reasons a chunk's source may not be rewritten here, because the
# gates that raise it cannot always tell them apart: the chunk is a fragment or
# masked projection (no safe whole-line rewrite exists), or its file lives under
# a ``read_only_memory_dirs`` root (another tool owns those bytes). The remedy is
# the same either way, which is why one vocabulary still fits.
SOURCE_READ_ONLY_DETAIL = (
    "source_read_only: this chunk's source cannot be rewritten from here — it is a source "
    "fragment or projection, or it lives under a read-only index root. "
    "Edit the original source file and reindex it."
)


STALE_SOURCE_PROVENANCE_DETAIL = (
    "Chunk source-line provenance is stale; reindex the source and retry."
)


SOURCE_MISSING_DETAIL = (
    "source_missing: the chunk's source file is gone from disk, so there is nothing to "
    "rewrite. Nothing was written. Restore the file to change it here; under "
    "indexing.retain_missing_dirs its chunks stay searchable as an archive."
)


SOURCE_NOT_REGULAR_DETAIL = (
    "source_not_regular: the source's path holds something other than a regular file (a named "
    "pipe or a device), so it was neither read nor written. Put a regular file at that path (the "
    "original, if there was one), then retry."
)


def source_too_large_detail(limit: int) -> str:
    """The refusal for a source past ``limit``, the size the indexer stops at."""
    return (
        "source_too_large: the source file is larger than the indexer reads "
        f"(max {limit // 1024 // 1024} MB), so it cannot be rewritten from here and was left as "
        "it is. Split the file, reindex the parts, then find the entry again."
    )


def rewrite_too_large_detail(limit: int) -> str:
    """The refusal for an edit whose result would pass ``limit``; the source itself fits."""
    return (
        "source_too_large: this change would make the source file larger than the indexer "
        f"reads (max {limit // 1024 // 1024} MB), so nothing was written. A shorter change "
        "can be made; to add more, split the file first and reindex the parts."
    )


def append_source_too_large_detail(limit: int) -> str:
    """The refusal for an append to a source already past ``limit`` (#3916)."""
    return (
        "source_too_large: the source file is larger than the indexer reads "
        f"(max {limit // 1024 // 1024} MB), so an entry appended to it would not be searchable; "
        "nothing was written. Split the file and reindex the parts, then add the entry again."
    )


def append_too_large_detail(limit: int) -> str:
    """The refusal for an append that would take its source past ``limit`` (#3916)."""
    return (
        "source_too_large: this entry would make the source file larger than the indexer reads "
        f"(max {limit // 1024 // 1024} MB), so it would not be searchable; nothing was written. "
        "Split the file and reindex the parts first, or add a shorter entry."
    )


def mirror_render_too_large_detail(limit: int, mirror_target: str) -> str:
    """The refusal for a Hermes mirror render that would pass ``limit`` (#3986).

    The operation that asked for the render may already be stored, and a
    reconcile changes no entry, so the text speaks only of the file and its
    search entries. ``mirror_target`` is the validated target name.
    """
    return (
        f"source_too_large: the {mirror_target} mirror would be larger than the indexer reads "
        f"(max {limit // 1024 // 1024} MB), so the mirror file and its search entries were left "
        "unchanged. The mirror's entries are kept and the render stays pending; it renders once "
        f"they fit. Remove or shorten entries in Hermes's {mirror_target} memory."
    )


def mirror_render_excluded_detail(mirror_target: str) -> str:
    """The render error for a Hermes mirror file that indexing started skipping (#4018).

    The destination passed its exclusion check under the file's locks; an
    exclusion installed after that check (a live config change such as
    ``mem_config``) made the re-index skip the rewritten file. The operation is
    stored and the file is written, so the text does not say nothing was
    written. The skipped pass leaves the file's rows as they were, whatever
    they were. ``mirror_target`` is the validated target name.
    """
    return (
        f"source_excluded: indexing started skipping the {mirror_target} mirror file (an exclude "
        "pattern, a built-in rule, or a nested git worktree) after its destination was checked, "
        "so the file was rewritten, the index pass skipped it, and any existing search entries "
        "for it were left untouched. The mirror's entries are kept and the render stays "
        "pending. If an exclude pattern or a nested worktree matched, remove the pattern or "
        "register the worktree as its own memory directory; once the running server applies "
        "that, a reconcile or the next accepted write retries the render. While a built-in rule "
        "matches, the rewritten contents stay unindexed."
    )


def mirror_render_relinked_detail(mirror_target: str) -> str:
    """The render error for a Hermes mirror file replaced before its re-index (#4029).

    The write replaced the file under the locks and recorded its identity; when
    the re-index opened the path, it no longer held that file (replaced by a
    symlink or another file), so the engine held the mirror's rows instead of
    indexing what sits at the path now. The operation stays stored and the
    target stays pending.
    """
    return (
        f"source_relinked: the {mirror_target} mirror file was replaced at its path (by a "
        "symbolic link or another file) after it was written and before it was re-indexed, so "
        "its existing search entries were held and what the path holds now was not indexed. "
        "The mirror's entries are kept and the render stays pending. Restore or remove the "
        f"link or replacement under the memory directory's hermes-mirror/ folder, then "
        "reconcile or send the next accepted write."
    )


class UnsupportedSourceError(OSError):
    """A source read refused for what the path holds; the message is the caller-facing detail.

    Raised before anything is written. An ``OSError`` so a caller that only
    knows the broad class treats it as a source that cannot be read; built
    with a single argument because ``OSError`` remaps a two-argument call to
    another class.
    """


def hard_linked_source_detail(links: int) -> str:
    """The refusal for an in-place write to a file with ``links`` hard-linked names (#3985).

    No symlink advice: the explicit-file appenders refuse a symlinked path, and
    an edit by chunk ID refuses a stored source that became a link, so a name
    turned into a symlink would stay unwritable.
    """
    return (
        f"source_hard_linked: the source file has {links} hard-linked names, and memtomem "
        "does not keep writes through different names from overwriting each other, so nothing "
        "was written. Keep one name and remove the others, then retry through the name you "
        "kept; if the entries to change were indexed under a removed name, reindex the kept "
        "name first."
    )


class RewriteRefusedError(UnsupportedSourceError):
    """A rewrite refused at its own read or before its write, with nothing written.

    Raised inside the rewrite, after the pre-image was read, so the callers'
    rollback must not restore that pre-image: the file may have changed since,
    and restoring would overwrite what another writer put there. The callers
    catch this class; the subclasses say why.
    """


class RewriteTooLargeError(RewriteRefusedError):
    """A rewrite refused for the size limit (#3843)."""


class RewriteHardLinkedError(RewriteRefusedError):
    """A rewrite refused because the file has more than one hard-linked name (#3985)."""


class AppendRefusedError(UnsupportedSourceError):
    """An append refused at its own open, with nothing written.

    Not a ``SourceChangedError``: the file is the one that was judged, so the
    callers neither hold it as relinked nor roll anything back. The callers
    catch this class; the subclasses say why.
    """


class AppendTooLargeError(AppendRefusedError):
    """An append refused for the size limit (#3916).

    The re-index after an append skips a source past the size the indexer
    reads, so the entry would be on disk and not searchable.
    """


class AppendHardLinkedError(AppendRefusedError):
    """An append refused because the file has more than one hard-linked name (#3985)."""


EXCLUDED_SOURCE_DETAIL = (
    "source_excluded: indexing now skips this source (an exclude pattern, a built-in rule, "
    "or a nested git worktree), so an edit would not reach the index. Nothing was written. "
    "Register a nested worktree as its own memory directory or remove the matching pattern "
    "to edit it here, or run `mm purge --matching-excluded` to remove its stored chunks."
)


_EXCLUDED_MID_WRITE_REMEDY = (
    "If an exclude pattern or a nested worktree matched, remove the pattern or register the "
    "worktree as its own memory directory, then re-index the file; a file a built-in rule "
    "skips stays unindexed."
)


def excluded_after_write_notice(op: str) -> str:
    """What a by-id rewrite tells its caller when the source became excluded while it ran.

    The check before the write passed, so the exclusion was installed between it
    and the re-index. The re-index removed the file's stored chunks rather than
    leaving the pre-rewrite ones searchable beside the new bytes (#3163).
    """
    return (
        f"The {op} is on disk, but indexing started skipping this source (an exclude "
        "pattern, a built-in rule, or a nested git worktree) while it ran, so the file's "
        f"stored chunks were removed instead of re-indexed. {_EXCLUDED_MID_WRITE_REMEDY}"
    )


def relinked_after_write_notice(op: str, stored_key: str) -> str:
    """What a write tells its caller when its path stopped holding the file while it ran.

    The write refused a path that no longer held the file it read (#2923,
    #3289), so the file was replaced between the write and the re-index: by a
    symlink at the leaf, a parent directory turned into a link, or another
    file saved over it. The re-index held the rows under the written file's
    key instead of indexing what the path holds now (#3172, #3320).

    ``stored_key`` is the chunk's source key. The hold is placed under the
    folded spelling, so rows stored under a key from before Unicode folding
    are not held and stay searchable (#2907); the text says so rather than
    claiming they are hidden. No remedy is named for those rows: a re-index
    does not find them either, and opening the store moves them to the folded
    key only when no other spelling of the path holds rows or state (#2926).
    """
    lead = (
        f"The {op} was written, but the file was replaced at its path (by a symbolic link or "
        "another file) before it was re-indexed, so what the path holds now was not indexed "
        "in its place"
    )
    if stored_key != fold_path_form(stored_key):
        return (
            f"{lead}. The file's earlier chunks could not be hidden: they are stored under a "
            "path spelling from before Unicode normalization, which the hold does not match, "
            "so they stay searchable."
        )
    return (
        f"{lead} and the file's chunks are held (hidden from search). Put a regular file back "
        "at the path and re-index it to lift the hold."
    )


# What an append tells its caller when the target became excluded while it ran.
# The check before the append passed, so the exclusion was installed between it
# and the re-index, which then skipped the file. The file's earlier chunks still
# describe bytes that are there, so they stay (#3165).
EXCLUDED_AFTER_APPEND_NOTICE = (
    "The new entry is on disk, but indexing started skipping this file (an exclude "
    "pattern, a built-in rule, or a nested git worktree) while it was written, so the "
    f"entry was not indexed. {_EXCLUDED_MID_WRITE_REMEDY}"
)


READ_ONLY_TARGET_DETAIL = (
    "read_only_target: this destination is under a read-only index root "
    "(indexing.read_only_memory_dirs), so memtomem will not write it. Nothing was written. "
    "Write to a different memory directory, or remove the root from read_only_memory_dirs."
)


# ``index_file`` takes any path, and a memory directory can be unregistered
# after its files were indexed, so a chunk can name a file memtomem was only
# asked to read. Such a source stays searchable; edit and delete by chunk id
# refuse it.
UNMANAGED_SOURCE_DETAIL = (
    "source_unmanaged: this chunk's source file is not under a directory memtomem manages, so "
    "memtomem will not rewrite it. Nothing was written. Either it was indexed from an explicit "
    "path or its directory is no longer registered (edit the file itself, or register its "
    "directory as a memory directory to edit it here), or its project memory directory is a "
    "symbolic link or junction (replace the link with a real directory)."
)


#: Where the web upload route saves files. Not an index root, and still a
#: directory memtomem keeps memory files in, so their chunks stay editable by id.
UPLOAD_DIR = Path("~/.memtomem/uploads")


EXCLUDED_TARGET_DETAIL = (
    "source_excluded: indexing skips this file (an exclude pattern, a built-in rule, or a "
    "nested git worktree), so new content written to it would not be indexed. Nothing was "
    "written. Remove the matching pattern, register a nested worktree as its own memory "
    "directory, or write to a different file."
)


class StaleSourceProvenanceError(ValueError):
    """A rewrite refused before writing: its indexed source span cannot be verified."""


class ExcludedSourceError(ValueError):
    """A rewrite refused before writing: indexing skips the source, so the edit would not land.

    Writing the file and then re-indexing it would return zeroed stats without
    raising, and the old chunks would stay searchable beside the new bytes
    (#2488). Refusing first keeps the file and the index in agreement.
    """


class SourceMissingError(ValueError):
    """A rewrite refused before writing: the source file is gone from disk.

    Raised where the pre-image is read, not from an earlier existence check,
    so a file removed in between is refused the same way (#2833).
    """


class ReadOnlySourceError(ValueError):
    """A rewrite refused before writing: the source lives under a read-only index root.

    Distinct from :class:`ExcludedSourceError` because the two say opposite
    things about the index: an excluded source would not be re-indexed at all,
    whereas a read-only source is indexed and searchable — only its bytes are
    off limits, because another tool owns them.

    Raised by the shared mutation helper so a caller that reaches it without
    having consulted ``is_read_only_source`` still refuses rather than writing.
    The per-chunk ``source_read_only`` gates catch the common case earlier; this
    is the backstop that also covers a file indexed *before* its root was
    declared read-only, whose stored chunks still carry the flag unset.
    """


class UnmanagedSourceError(ValueError):
    """A rewrite refused before writing: the source is outside every memory directory.

    Raised by the shared mutation helper for the reason
    :class:`ReadOnlySourceError` is: a caller that reaches it without having
    asked ``is_managed_source`` still refuses.
    """


class WriteTargetGuard(Protocol):
    """The two configuration questions every replace-target writer must ask.

    Deliberately an object rather than the loose ``is_excluded`` callable this
    replaced: the checks are not independently optional, and a signature taking
    one predicate let a caller wire up half the protection and look complete.
    :class:`~memtomem.indexing.engine.IndexEngine` satisfies it structurally —
    callers pass the engine itself.
    """

    def is_excluded(self, file_path: Path) -> bool: ...

    def is_read_only_source(self, file_path: Path) -> bool: ...


def refuse_replace_target(
    target: Path, guard: WriteTargetGuard
) -> Literal["excluded", "symlink", "read_only"] | None:
    """Why a file about to be *replaced* must not be written, or ``None`` (#2488).

    For writers that go through ``atomic_write_text``: ``os.replace`` swaps out a
    symlink at ``target`` rather than writing through it, while ``is_excluded``
    resolves the link and judges whatever it points at. Asked of a link, the
    predicate would answer for a file the write never touches, so a link is
    refused before the predicate is consulted.

    ``read_only`` is the same refusal the chunk-mutation surfaces make, asked
    here because these writers do not go through them. It is checked on the
    target as given: ``is_read_only_source`` resolves the whole path, so a
    *parent* symlink pointing into a protected root is caught even though the
    target itself is an ordinary file — the case root-level disjointness in
    ``IndexingConfig`` cannot see, because neither configured root contains the
    other. The symlink refusal above still comes first: for a link the write
    replaces the link, so what the predicates say about its destination is not
    what the write would do.
    """
    if target.is_symlink():
        return "symlink"
    if guard.is_excluded(target):
        return "excluded"
    if guard.is_read_only_source(target):
        return "read_only"
    return None


def source_span_hash(lines: Sequence[str], start_line: int, end_line: int) -> str | None:
    """Hash a 1-based inclusive source span, or return None for unusable provenance.

    Both indexing and rewriting split the original text with ``splitlines``.
    Joining with LF follows the writer's newline semantics, including ignoring
    the final terminator. No whitespace stripping, Unicode normalization,
    heading removal, or retrieval-text transformations belong in this digest.
    """
    if not 1 <= start_line <= end_line <= len(lines):
        return None
    return hashlib.sha256("\n".join(lines[start_line - 1 : end_line]).encode("utf-8")).hexdigest()
