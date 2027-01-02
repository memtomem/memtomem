"""Indexing engine: orchestrates chunking, embedding, and storage."""

from __future__ import annotations

import asyncio
import json
import contextlib
import dataclasses
import inspect
import logging
import os
import sqlite3
import stat as stat_module
import time
from collections.abc import (
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from pathlib import Path
from uuid import UUID
from typing import IO, TYPE_CHECKING, Any, Literal, Protocol, TypedDict, cast

import pathspec

from memtomem.chunking.code_languages import ALL_CODE_EXTENSIONS, NEVER_INDEX_EXTENSIONS
from memtomem.chunking.registry import ChunkerRegistry, build_chunker_registry
from memtomem.constants import InvalidNameError, validate_writable_namespace
from memtomem.config import (
    IndexingConfig,
    NamespaceConfig,
    NamespacePolicyRule,
    categorize_memory_dir,
    classify_scope,
    index_excluded_filenames,
)
from memtomem import privacy
from memtomem import __version__ as _memtomem_version
from memtomem.embedding.identity import embedder_identity, embedding_mismatch_config_fix
from memtomem.embedding.probe import embed_document_probe
from memtomem.errors import (
    EmbeddingError,
    NamespaceResolutionError,
    ProjectDirUnavailable,
    RetryableError,
    StorageError,
    TransactionOwnedError,
)
from memtomem.generation import ComponentGeneration
from memtomem.indexing.differ import DiffResult, compute_diff
from memtomem.indexing.append_attribution import AppendRegion, Attribution, attribute_append
from memtomem.indexing.redaction_exemption import declared_exemption, indexer_text
from memtomem.indexing.source_receipt import chunker_versions, code_fingerprint, digest
from memtomem.memory_scope import (
    holds_retired_line,
    keeps_entry_file,
    project_tier_dir,
    project_tier_is_relinked,
    retired_entry_text,
)
from memtomem.shared_entry import stamp_entry_metadata
from memtomem.models import (
    CODE_CHUNK_TYPES,
    Chunk,
    ChunkMetadata,
    ChunkType,
    IndexingStats,
    stored_namespace,
)
from memtomem.session_provenance import chunk_context
from memtomem.storage.base import WRITER_WAIT_S
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD, RELINKED_HOLD
from memtomem.storage.sqlite_helpers import fold_path_form
from memtomem.source_provenance import UPLOAD_DIR
from memtomem.storage.sqlite_helpers import is_under_any_root as _is_under_any_root
from memtomem.storage.sqlite_helpers import leaf_names_own_key, norm_path, own_leaf_key
from memtomem.storage.sqlite_helpers import resolves_under_any_root as _resolves_under_any_root
from memtomem.storage.sqlite_helpers import resolve_path, root_relative_path
from memtomem.storage.sqlite_helpers import same_resolution as _same_resolution
from memtomem.storage.orphan_detect import RetainRule
from memtomem.tools.entity_sync import sync_entities_for_chunks
from memtomem.tools.memory_writer import (
    SourcePathChangedError,
    SourceRemovedError,
    SourceReplacedError,
    WrittenSource,
    open_bound_descriptor,
    open_written,
)
from memtomem.indexing.dir_stats import (  # noqa: F401
    IndexRoots,
    WorktreeMemo,
    _GITDIR_PREFIX,
    _GIT_MARKER_LIMIT,
    _count_files_on_disk,
    _dangling_worktree_shape,
    _dir_creation_time_iso,
    _distinct_sorted,
    _gitdir_target,
    _is_linked_worktree,
    _is_main_checkout,
    _is_worktree_checkout,
    _longest_owning_prefix,
    _memo_fact,
    _read_git_marker,
    _resolved_zero,
    _under_nested_worktree,
    memory_dir_stats,
    norm_dir_prefix,
    remove_sweeps_nothing,
    resolve_owning_memory_dir,
    stat_kind,
    swept_on_remove,
)
from memtomem.indexing.namespace_resolver import (  # noqa: F401
    NamespaceDecision,
    NamespaceDecisionReason,
    NamespaceMixedUnderForceError,
    _NamespaceTally,
    _reject_reassign_with_explicit_ns,
)
from memtomem.indexing.privacy_gate import (  # noqa: F401
    MutationBlockedError,
    MutationOutcome,
    MutationPreflight,
    PrivacyRejection,
    RemedySurface,
    _UNHIDDEN_BLOCKED_ERROR,
    _read_text_view,
    privacy_remedy,
)

if TYPE_CHECKING:
    from memtomem.embedding.base import EmbeddingProvider
    from memtomem.indexing.privacy_projection import IndexProjection
    from memtomem.llm.base import LLMProvider
    from memtomem.storage.base import StorageBackend
    from memtomem.storage.legacy_source_keys import StoredSpelling
    from memtomem.storage.sqlite_backend import SqliteBackend

logger = logging.getLogger(__name__)

PathScope = Literal["configured", "explicit"]

_MAX_INDEX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB

# Source identity for the receipt policy, read once when the engine is
# imported so that it describes the code this process loaded. Read at the
# first receipt check instead, a process still running old chunker code could
# record its chunks under the identity of files edited since it started, and
# every later process running the new code would reuse them. This is still a
# snapshot of files on disk, not proof of what was loaded: modules imported
# before or after this line are covered only if their files did not change in
# between, so a server must be restarted after its source is edited.
_CODE_FINGERPRINT = code_fingerprint()

# Versions of the third-party parsers the chunkers import lazily, read at the
# same moment and for the same reason. The same caveat applies: a parser
# installed, removed or upgraded under a running process is not seen until it
# restarts, and a chunker may already have loaded the old one.
_CHUNKER_VERSIONS = chunker_versions()

# Max files whose ``_index_file`` pipelines run concurrently in a bulk
# ``index_path`` run. Also the default and upper bound for the embedding
# concurrency below.
_FILE_CONCURRENCY = 8


def _resolve_embed_limit(embedder: object) -> int:
    """Resolve a provider's optional ``preferred_concurrency`` hint (#1783).

    Accepts only a real ``int`` (``bool`` excluded), clamped to
    ``[1, _FILE_CONCURRENCY]``; anything else — attribute absent, a Mock
    auto-attribute from ``AsyncMock`` test embedders, a malformed
    third-party value — falls back to ``_FILE_CONCURRENCY`` (the pre-#1783
    behavior). See the contract comment on ``EmbeddingProvider`` in
    ``embedding/base.py``.
    """
    hint = getattr(embedder, "preferred_concurrency", None)
    if isinstance(hint, int) and not isinstance(hint, bool):
        return max(1, min(_FILE_CONCURRENCY, hint))
    return _FILE_CONCURRENCY


def _supports_input_context(embedder: object) -> bool:
    """Return whether the concrete embed method accepts context kwargs."""
    if getattr(embedder, "supports_input_context", None) is not True:
        return False
    try:
        parameters = inspect.signature(embedder.embed_texts).parameters
    except (TypeError, ValueError, AttributeError):
        return False
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return True
    return {"source_path", "chunk_indices"}.issubset(parameters)


# Built-in exclude patterns. Always applied in addition to user
# ``IndexingConfig.exclude_patterns``; users cannot disable these. Secret and
# noise tuples are kept separate for call-site clarity — secrets are a
# long-lived security invariant, noise evolves with upstream tool layouts.
_BUILTIN_SECRET_PATTERNS: tuple[str, ...] = (
    "**/oauth_creds.json",
    "**/credentials*",
    "**/id_rsa*",
    "**/*.pem",
    "**/*.key",
    "**/.ssh/**",
    "**/.aws/**",
    "**/.gnupg/**",
)

_BUILTIN_NOISE_PATTERNS: tuple[str, ...] = (
    "**/.claude/**/*.meta.json",
    # Same target via root-relative match for when ``~/.claude/projects`` itself
    # is the auto-discovered memory_dir root and the rel path drops ``.claude/``.
    "**/subagents/*.meta.json",
)


def _build_exclude_spec(patterns: Iterable[str]) -> pathspec.GitIgnoreSpec:
    # pathspec 1.x GitIgnoreSpec has no case-sensitivity flag; lowercase
    # patterns at build time and lowercase candidate paths at match time for
    # case-insensitive matching across filesystems.
    return pathspec.GitIgnoreSpec.from_lines(p.lower() for p in patterns)


_BUILTIN_EXCLUDE_SPEC = _build_exclude_spec((*_BUILTIN_SECRET_PATTERNS, *_BUILTIN_NOISE_PATTERNS))


def _exclude_match_keys(
    resolved: Path, memory_dirs: Iterable[str | Path] | IndexRoots
) -> list[str]:
    """Build the lowercase path strings to feed an exclude spec.

    Includes the absolute path and one entry per ``memory_dirs`` parent the
    file lives under (rel-to-root). Either match counts as excluded — this
    is what prevents a built-in pattern like ``**/.claude/**/*.meta.json``
    from being silently bypassed when ``~/.claude/projects`` itself is the
    indexed root, or when ``index_file`` is invoked from the file watcher
    (which doesn't go through ``_discover_files``).

    With an :class:`IndexRoots`, each root's resolution comes from the walk's
    memo, still inside the ``try`` so a ``ValueError`` skips that root as before.
    """
    target = str(resolved)
    keys: list[str] = [resolved.as_posix().lower()]
    roots: IndexRoots | None = None
    dirs: Iterable[str | Path]
    if isinstance(memory_dirs, IndexRoots):
        roots, dirs = memory_dirs, memory_dirs.dirs
    else:
        dirs = memory_dirs
    for mem_dir in dirs:
        try:
            root = (
                roots.resolve_dir(mem_dir)
                if roots is not None
                else resolve_path(Path(mem_dir).expanduser())
            )
            rel = root_relative_path(target, str(root))
        except ValueError:
            continue
        if rel is not None:
            keys.append(Path(rel).as_posix().lower())
    return keys


class SourceRelinkedError(RetryableError):
    """The path being indexed names another source than the one its content was read from (#3180).

    Raised between the read and a write, or before any byte is read when a
    source with no inode cannot be opened under the path the pass judged
    (#4206). A path that was already a link when it was judged is indexed
    through the link, as before; a change to its resolution that the pass
    sees is refused like any other relink.
    """


def _present_without_file_lock(file_path: Path) -> TimeoutError:
    """Refusal for a pass entered without the adjacent flock that finds the source (#4296)."""
    return TimeoutError(
        f"Source became present while indexing without file lock; retry: {file_path}"
    )


def _unverified_missing_without_file_lock(file_path: Path) -> TimeoutError:
    """Refusal for a pass entered without the adjacent flock whose ``stat`` fails
    other than "missing", so absence cannot be confirmed (#4296)."""
    return TimeoutError(f"Source could not be verified missing without file lock: {file_path}")


class _LockedIndexRun(Protocol):
    async def __call__(self, *, missing_only: bool = False) -> tuple[IndexFileResult, float]: ...


def _walk_leaf_key(path: Path, roots: IndexRoots | None) -> str:
    """Like own_leaf_key, reusing a configured parent's walk resolution (#2966)."""
    if roots is not None and path.parent in roots.dirs:
        return fold_path_form(str(roots.resolve_dir(path.parent) / path.name))
    return own_leaf_key(path)


def _decision_path(file_path: Path) -> Path:
    """One resolution of ``file_path``: the path a pass judges a file under and takes its key from.

    Unfolded, so it compares with registered roots and manifest keys as they
    are written. The key a pass captures from it is
    ``fold_path_form(str(path))``, which is ``norm_path(file_path)``, fallback
    included: a resolution that raises ``OSError`` gives ``file_path`` as
    given. It is the key the pass checks and the key its chunks are stored
    under: ``upsert_chunks`` takes it as given (#3305).
    """
    try:
        return resolve_path(file_path)
    except OSError:
        return file_path


def _require_same_source(
    file_path: Path, source_key: str, *, expected: os.stat_result | None = None
) -> None:
    """Stop a pass whose path names another source than the one it read (#3173, #3180).

    Lookups use the stored key even if a link comes and goes during one
    call (#3328). Check separately for a lasting relink after an await so
    the pass can still refuse it or roll back before commit.
    """
    if norm_path(file_path) != source_key:
        raise SourceRelinkedError("Source path now names another file than the one read; retry")
    # Two spellings can still agree after both were replaced. Compare to
    # the inode checked against the opened descriptor before reading.
    if expected is not None:
        try:
            if expected.st_ino and os.path.samestat(expected, file_path.stat()):
                return
        except OSError as exc:
            raise SourceRelinkedError("Source identity unavailable during re-index; retry") from exc
        raise SourceRelinkedError("Source replaced during re-index; retry")


def _check_fold_collision(source_key: str, expected: os.stat_result) -> None:
    """A folded key need not exist on disk, but must not name a different file."""
    try:
        dest = os.lstat(source_key)
    except FileNotFoundError:
        # A form-preserving mount may have only the original NFD entry.
        return
    except OSError as exc:
        raise SourceRelinkedError("Cannot check folded source for a collision; retry") from exc
    # Two zero inodes on the same volume cannot establish identity.
    if not expected.st_ino or not os.path.samestat(expected, dest):
        raise SourceRelinkedError("Folded source path names a different file; retry")


def _require_unlinked_chunks(db: sqlite3.Connection, ids: Iterable[str]) -> None:
    linked = db.execute(
        "SELECT 1 FROM chunk_links WHERE "
        "source_id IN (SELECT value FROM json_each(?1)) OR "
        "target_id IN (SELECT value FROM json_each(?1)) LIMIT 1",
        (json.dumps(list(ids)),),
    ).fetchone()
    if linked:
        raise ValueError(
            "Reindex would remove linked chunk identities; explicit link migration is required"
        )


def _sqlite_busy(exc: BaseException) -> bool:
    """Whether ``exc`` is SQLite's busy/locked error, bare or as a ``StorageError``'s cause."""
    cause = exc if isinstance(exc, sqlite3.OperationalError) else exc.__cause__
    if not isinstance(cause, sqlite3.OperationalError):
        return False
    text = str(cause).lower()
    return "locked" in text or "busy" in text


# ``O_NONBLOCK`` so opening a FIFO put at a source's path does not wait for a
# writer (POSIX only); it does nothing to a regular file.
_SOURCE_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)


class _SourceNotRegular(Exception):
    """The descriptor of a source about to be read is not a regular file."""


class _SourceTooLarge(Exception):
    """A source holds more than the read's limit; ``size`` is the bytes seen."""

    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.size = size


def _read_regular_descriptor(
    descriptor: int, *, expected: os.stat_result | None = None, limit: int | None = None
) -> tuple[bytes, os.stat_result]:
    """The content of the regular file behind ``descriptor``, and its ``fstat``.

    The size is checked on the descriptor and again on what was read, since the
    file can grow in between; at most one byte past the limit is read. ``limit``
    is in bytes, ``_MAX_INDEX_FILE_BYTES`` when not given.
    """
    if limit is None:
        limit = _MAX_INDEX_FILE_BYTES
    info = os.fstat(descriptor)
    if not stat_module.S_ISREG(info.st_mode):
        raise _SourceNotRegular
    # A link can come and go entirely inside the open. Compare with the
    # pre-exclusion stat before consuming any bytes from this descriptor.
    if expected is not None and not os.path.samestat(expected, info):
        raise SourceRelinkedError("Source changed between stat and open; retry")
    if info.st_size > limit:
        raise _SourceTooLarge(info.st_size)
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining > 0:
        block = os.read(descriptor, min(remaining, 1 << 20))
        if not block:
            break
        chunks.append(block)
        remaining -= len(block)
    data = b"".join(chunks)
    if len(data) > limit:
        raise _SourceTooLarge(len(data))
    return data, info


def _read_source_bytes(
    path: str | Path,
    *,
    expected: os.stat_result | None = None,
    bound_to: Path | None = None,
    limit: int | None = None,
) -> bytes:
    """Read the source at ``path`` without waiting on a pipe, if it holds at most ``limit``.

    ``limit`` is in bytes, ``_MAX_INDEX_FILE_BYTES`` when not given; at most one
    byte past it is read.

    A symlink is followed. With ``expected``, a different file raises
    :class:`SourceRelinkedError` before the read. Raises ``OSError`` where the path does not open or
    read, :class:`_SourceNotRegular` or :class:`_SourceTooLarge`.

    ``expected`` is compared by ``os.path.samestat``, which says nothing where a
    filesystem reports no inode (``st_ino == 0``): any two files on the device
    are the same file to it (#4206). There, when ``bound_to`` is given, the file
    is opened by :func:`open_bound_descriptor` under that path, the resolution
    the pass judged, so that a link standing on the path only while it is opened
    is refused (:class:`SourceRelinkedError`) instead of read. Where the platform
    can neither walk nor name a descriptor that open is the one by path, and
    that exposure remains. ``samestat`` still runs on the descriptor.
    """
    if expected is None or expected.st_ino != 0 or bound_to is None:
        descriptor = os.open(path, _SOURCE_READ_FLAGS)
        try:
            return _read_regular_descriptor(descriptor, expected=expected, limit=limit)[0]
        finally:
            os.close(descriptor)
    return _read_bound_source_bytes(path, expected, bound_to, limit=limit)


def _read_bound_source_bytes(
    path: str | Path, expected: os.stat_result, bound_to: Path, *, limit: int | None = None
) -> bytes:
    """:func:`_read_source_bytes` for a source with no inode: the open is bound to ``bound_to``.

    Whatever else goes wrong with the open or the read is read in the light of
    the path: when ``path`` no longer resolves to ``bound_to``, the failure (a
    missing file, a directory, a refused read) belongs to the path the pass
    judged, which the source no longer names. That is a relink, not a property
    of the source, so no absence or read-error hold is put on a source that is
    there. When it still resolves to ``bound_to`` the failure is raised as it is.
    """
    try:
        try:
            descriptor = open_bound_descriptor(bound_to)
        except SourcePathChangedError as exc:
            raise SourceRelinkedError("Source path changed while it was opened; retry") from exc
        try:
            return _read_regular_descriptor(descriptor, expected=expected, limit=limit)[0]
        finally:
            os.close(descriptor)
    except SourceRelinkedError:
        raise
    except (OSError, _SourceNotRegular, _SourceTooLarge) as exc:
        if not _same_resolution(_decision_path(Path(path)), bound_to):
            raise SourceRelinkedError("Source path changed while it was read; retry") from exc
        raise


def _source_still_holds(path: Path, content: str) -> bool:
    """Whether the source at ``path`` still reads as ``content``.

    A path that opens as something other than a regular file, or as a file past
    the limit, does not. Blocking, but not on a pipe; ``OSError`` propagates.

    A comparison, not the read that produces what a pass stores: it opens by
    ``path`` with no ``expected``, unbound on every filesystem. Two callers:
    the receipt-hit validation (through ``IndexEngine._source_unchanged``, off
    the event loop) and the check inside the write transaction right before a
    receipt is recorded.
    """
    try:
        data = _read_source_bytes(path)
    except (_SourceNotRegular, _SourceTooLarge):
        return False
    return indexer_text(data, errors="replace") == content


def _opened_text(opened: IO[bytes], name: str) -> str:
    """The text ``Path.read_text`` would give for the file behind ``opened``, which is closed.

    For a re-index that reads the file its caller wrote off a descriptor
    (``written_source``, #3320). Read within the limit and decoded as the path
    read is: UTF-8 with universal newlines, invalid bytes replaced after a
    warning. Closed at once rather than when the pass ends, because an open
    handle keeps Windows from renaming or deleting the file.
    """
    with opened:
        data, _ = _read_regular_descriptor(opened.fileno())
    return _decoded_source(data, name)


def _decoded_source(data: bytes, name: str) -> str:
    """Decode a source's bytes as ``index_file`` reads its text, for a content hash to match."""
    try:
        return indexer_text(data)
    except UnicodeDecodeError:
        logger.warning("Non-UTF-8 content in %s, replacing invalid bytes", name)
        return indexer_text(data, errors="replace")


class StoredSourceRead(TypedDict):
    """What :func:`read_stored_source` found at a stored key."""

    text: str
    content_hash: str
    device: int
    inode: int
    links: int


def read_stored_source(source_key: str) -> StoredSourceRead | str:
    """Hash the text ``index_file`` would read at ``source_key``, or say why it cannot.

    For checking a source against its index receipt: the hash is the one the
    receipt's ``source_hash`` was computed with. Opened ``O_NONBLOCK`` so a
    FIFO at the key cannot block the open; ``fstat`` on the same descriptor
    refuses anything but a regular file, and the read is bounded by the size
    ``index_file`` skips above, so nothing larger is read into memory. The
    identity and link count come from that descriptor too. Blocking; async
    callers run it in a thread. A string return is the reason for a refusal.
    """
    from memtomem.indexing.source_receipt import content_hash

    try:
        descriptor = os.open(source_key, _SOURCE_READ_FLAGS)
    except (OSError, ValueError) as exc:
        return f"cannot be opened ({type(exc).__name__})"
    try:
        data, info = _read_regular_descriptor(descriptor)
    except _SourceNotRegular:
        return "is not a regular file"
    except _SourceTooLarge:
        return "is larger than the indexer reads"
    except OSError as exc:
        return f"cannot be read ({type(exc).__name__})"
    finally:
        os.close(descriptor)
    text = _decoded_source(data, Path(source_key).name)
    return {
        "text": text,
        "content_hash": content_hash(text),
        "device": info.st_dev,
        "inode": info.st_ino,
        "links": info.st_nlink,
    }


def _leaf_relinked(own_key: str, work_path: Path) -> bool:
    """True when the path being indexed is no longer the regular file at ``own_key``.

    Either the leaf is a symlink now, or ``work_path`` (the resolution taken
    before the locks) names another file: the leaf was a link then, and was
    replaced by a regular file while the call waited (#3164). Case is compared
    the way the platform compares it, because Windows' ``resolve()`` takes the
    leaf's on-disk case. A parent moved and linked back changes ``work_path``
    only if the move landed between the two resolutions, both taken before the
    locks; one made while the call waits is not seen (#3172).
    """
    if Path(own_key).is_symlink():
        return True
    return not leaf_names_own_key(own_key, work_path)


def _path_is_excluded(
    file_path: Path,
    memory_dirs: Iterable[str | Path] | IndexRoots,
    user_spec: pathspec.GitIgnoreSpec,
    *,
    decision_path: Path | None = None,
    worktree_cache: WorktreeMemo | None = None,
    walk_root: Path | None = None,
) -> bool:
    """True if ``file_path`` matches any exclude rule.

    A pass supplies its pre-read resolution as ``decision_path``. Keep the
    original filename for provider conventions, including a walked alias.

    Four layers, any of which excludes: (1) the provider index-file
    convention for the ``memory_dir`` root that *owns* the file — e.g. a
    ``claude-memory`` root's ``MEMORY.md``/``README.md`` is an index/meta
    file, never content; (2) the built-in secret/noise denylist; (3) the
    user's ``indexing.exclude_patterns``; (4) a nested worktree checkout
    between the file and its bound — the owning root, ``walk_root`` for an
    explicit walk, or the enclosing repository — which is a second copy of a
    tree (see :func:`_under_nested_worktree`). Layer (1) is the single
    enforcement point shared by ``_discover_files`` (dir walk),
    ``_index_file`` (per-file funnel for watcher/CLI/MCP), and
    ``mm purge`` — so the convention can't be honored on one path and
    bypassed on another (the bug where the general walk indexed
    ``MEMORY.md`` while ``mm ingest`` skipped it).

    Ownership uses :func:`resolve_owning_memory_dir` (most-specific,
    longest-prefix root), so a nested configured root overrides its
    parent's convention — a plain ``project-docs/`` root configured under
    ``~/.codex/memories`` keeps its own ``README.md`` rather than
    inheriting Codex's exclude.

    ``memory_dirs`` may be a walk's :class:`IndexRoots`, so each root is
    normalised once per walk instead of once per file (#2966); the answer, and
    every exception, is the same as for the plain list of those roots.
    """
    # A resolution failure here raises rather than answering. "Not excluded"
    # would be fail-open for the secret denylist: once, an unrelated configured
    # root that failed to resolve made a readable ``id_rsa.md`` indexable
    # (measured). A root that cannot be read (``OSError``) still raises. A root
    # that is a symlink loop is not a failure since #2843: it resolves, as on
    # 3.13+, to a path no file is under, adds no key, and the file's own
    # absolute key still meets the denylist. Batch callers that must survive
    # one bad stored row — purge, budget audit — catch per source instead.
    if decision_path is None:
        decision_path = resolve_path(file_path)
    owning = resolve_owning_memory_dir(decision_path, memory_dirs, resolved=True)
    if owning is not None and Path(file_path).name in index_excluded_filenames(
        categorize_memory_dir(owning)
    ):
        return True
    for key in _exclude_match_keys(decision_path, memory_dirs):
        if _BUILTIN_EXCLUDE_SPEC.match_file(key) or user_spec.match_file(key):
            return True
    return _under_nested_worktree(
        decision_path,
        memory_dirs,
        worktree_cache,
        walk_root=walk_root,
        owning=owning,
        resolved=True,
    )


class _IndexFileBase(TypedDict):
    total: int
    indexed: int
    skipped: int
    deleted: int
    errors: list[str]


class IndexFileResult(_IndexFileBase, total=False):
    new_chunk_ids: list[UUID]
    write_contexts: tuple[tuple[UUID, str], ...]
    # The chunks an ``append_region`` caller's append became, and how cleanly
    # (#3292). Present only on the success return of such a call.
    appended_chunk_ids: list[UUID]
    appended_attribution: Attribution
    # Ordered same-string subset of ``errors`` whose underlying exception is
    # typed retryable. Optional so every historical zero/permanent return shape
    # remains valid.
    retryable_errors: list[str]
    # Present only when at least one chunk was successfully upserted. The
    # value comes from the authoritative namespace resolution inside the
    # per-file critical section; ``None`` is the valid untagged carve-out.
    resolved_namespace: str | None
    # The authoritative in-lock namespace resolution and its reason (#2061).
    # Present once resolution ran, whether or not a write followed — the
    # "rules would have chosen differently" advisory is true for an unchanged
    # file too. ``namespace_written`` says whether a namespace-bearing upsert
    # actually committed, which is what the move counters require.
    namespace_decision: NamespaceDecision
    namespace_written: bool
    # Set to 1 by the stream path when a file is skipped by the ADR-0006
    # redaction gate; aggregated into ``IndexingStats.blocked_files``. The
    # non-stream path tracks blocks via the raised ``PrivacyRejection`` instead.
    blocked: int
    # 1 when the blocked file was ``project_shared`` (hard-refused, not
    # bypassable with force_unsafe) — aggregated into
    # ``IndexingStats.blocked_project_shared_files``.
    blocked_project_shared: int
    # True when the exclude guard skipped the file. Aggregated into
    # ``IndexingStats.excluded_files``; ``deleted`` counts the rows the opt-in
    # ``purge_key`` delete removed (#3158).
    excluded: bool
    # True when the opt-in ``relink_key`` check found the leaf replaced by a
    # symlink; the rows under that key were held, not indexed (#3164).
    relinked: bool
    # 1 when the file carried a frontmatter ``redaction: documents-patterns``
    # declaration the guard honoured (#2076). Set only on the success return,
    # after the chunk transaction commits: an exempted file whose embedding or
    # storage write then fails was not indexed under an exemption, and
    # counting it would overstate how often the valve is actually used. A file
    # whose chunks were all unchanged *does* count — it was adjudicated and
    # admitted under the declaration this run, and a standing bypass that went
    # unreported on steady-state re-indexes would be invisible exactly when
    # someone should notice it is still in force.
    exempted: int
    # Ids of the chunks this file left untouched because their content hash
    # already matched — the ``DiffResult.unchanged`` set, and the only chunks
    # a run can leave without a vector while reporting success (#2115).
    # Deliberately NOT derivable from ``skipped``: an embedding failure also
    # reports every chunk of the file as skipped, and those chunks were never
    # written at all. Collected only when the embedder is supposed to produce
    # vectors, so a BM25-only store carries no id lists.
    unchanged_chunk_ids: list[str]
    # True iff this file committed a durable, search-visible chunk write:
    # a delete, an upsert, a line-range refresh, or a metadata-only refresh
    # (tags #2124 / validity window #2140). Deliberately NOT derivable from
    # the counters: metadata-only rows are reported as ``skipped`` and the
    # line-range refresh is reported nowhere, so ``indexed + deleted > 0``
    # misses exactly the writes search filters on. Consumers use it to decide
    # whether to drop the search result cache (#2141). Absent on every path
    # that returns before the transaction commits — read it with
    # ``.get("mutated", False)``.
    mutated: bool
    # True when the source was held instead of re-indexed because its project
    # rows would have changed scope or project root (#2923).
    scope_held: bool
    retired_with_text: bool
    # True on the three returns after which the file's stored chunks describe
    # the content this call read: the committed write, the receipt hit, and the
    # emptied file whose rows were removed. Aggregated into
    # ``IndexingStats.current_files`` by ``index_file`` (#3168).
    current: bool
    # Why the file could not be read; its rows were held.
    unread: str
    # The stored key the content was read and committed under, on a receipt
    # hit or a completed write. The hold release compares it to the key it
    # snapshotted (#3180).
    source_key: str


def _too_large_result(file_path: Path, size: int) -> IndexFileResult:
    """The result for a source past ``_MAX_INDEX_FILE_BYTES``: reported, rows left as they are."""
    logger.warning("Skipping %s: file too large (%d bytes)", file_path.name, size)
    return {
        "total": 0,
        "indexed": 0,
        "skipped": 0,
        "deleted": 0,
        "errors": [
            f"{file_path.name}: file too large ({size // 1024 // 1024}MB,"
            f" max {_MAX_INDEX_FILE_BYTES // 1024 // 1024}MB)"
        ],
    }


@dataclasses.dataclass(frozen=True, slots=True)
class WriteTargetSnapshot:
    """The engine's write-target questions, answered against one fixed config.

    Built by :meth:`IndexEngine.write_target_snapshot` for work that runs on a
    worker thread (#3124). The live predicates read ``IndexEngine._config`` on
    every call, and another tool call can install new roots between two of a
    worker's reads; this object holds the roots, read-only roots and exclude
    spec from a single read, so every target of one run is judged against the
    same configuration. Both predicates call the same helpers the live ones do.
    """

    roots: tuple[Path, ...]
    read_only_roots: tuple[Path, ...]
    user_spec: pathspec.GitIgnoreSpec

    def is_excluded(self, file_path: Path) -> bool:
        return _path_is_excluded(file_path, self.roots, self.user_spec)

    def is_read_only_source(self, file_path: Path) -> bool:
        return _is_under_any_root(file_path, self.read_only_roots)


class IndexEngine:
    # A class-level default, not an ``__init__`` assignment: tests (and any
    # helper) that build an engine with ``IndexEngine.__new__`` and set only
    # ``_config`` still reach the exclusion checks.
    _user_exclude_cache: tuple[tuple[str, ...], pathspec.GitIgnoreSpec] | None = None
    # Class-level for the same reason: whether bounded chunk descriptions carry
    # the ``File:`` and ``Fragment`` lines (see ``bound_chunks``).
    _chunk_source_labels: bool = True

    def __init__(
        self,
        storage: StorageBackend,
        embedder: EmbeddingProvider,
        config: IndexingConfig,
        registry: ChunkerRegistry | None = None,
        namespace_config: NamespaceConfig | None = None,
        progress_threshold: int = 32,
        llm: "LLMProvider | None" = None,
        generation: ComponentGeneration | None = None,
        *,
        chunk_source_labels: bool = True,
    ) -> None:
        self._storage = storage
        self._embedder = embedder
        # False for a caller whose file names are its own bookkeeping
        # (langchain-memtomem's store): bounded descriptions are embedded and
        # BM25-indexed, so ``File: <name>`` would make the name searchable (#3209).
        self._chunk_source_labels = chunk_source_labels
        # The embedder/pipeline/engine generation this engine belongs to
        # (#2180); see the matching field on ``SearchPipeline``. Held for the
        # span of every entry point that can reach ``self._embedder``, so
        # ``revert_to_stored`` cannot close the embedder under a running
        # index. An engine built on its own gets a private, never-retired
        # handle.
        self._generation = generation or ComponentGeneration()
        self._config = config
        # Optional LLM provider used by the per-source AI summary pipeline.
        # ``None`` is the default — the summary path is fully gated behind
        # ``IndexingConfig.auto_summarize``, and even when that flag is
        # True the absence of a provider silently disables generation.
        self._llm = llm
        # ``chunk_progress`` SSE events are only emitted when a single file
        # produces more than this many chunks (or always when set to 0).
        # Sourced from ``EmbeddingConfig.progress_threshold`` by callers
        # (``component_factory``, ``status_config`` reset path); defaults
        # to 32 here so test-only direct constructors stay quiet.
        self._progress_threshold = progress_threshold
        self._ns_config = namespace_config or NamespaceConfig()
        self._ns_rule_specs: list[tuple[pathspec.GitIgnoreSpec, NamespacePolicyRule]] = [
            (_build_exclude_spec([rule.path_glob]), rule) for rule in self._ns_config.rules
        ]
        self._warned_empty_parent_rules: set[int] = set()
        # (source, value) pairs already logged by ``_addressable``, so a folder
        # of many files logs its refused name once.
        self._warned_unaddressable_ns: set[tuple[str, str]] = set()
        # Resolved on first use by ``_chunk_tokenizer_fingerprint``. The *path*
        # is restart-guarded so resolving once is correct; the digest at that
        # path is not, and is re-taken per call.
        self._chunk_tokenizer_path: Path | None = None
        self._registry = registry or build_chunker_registry(config)
        if self._registry.has_dynamic_fallback:
            # Bind a live provider so hot-reload / section replacement
            # (``index_engine._config = new_cfg.indexing``) updates dynamic
            # opt-in extensions immediately without a restart.
            self._registry.bind_config_provider(lambda: self._config)
        # Level L3 of the memory-file lock order (see ``context._atomic``
        # module docstring): the per-file sidecar (L2) is acquired ABOVE this
        # lock, never below, so no path ever waits on a sidecar while holding
        # ``_index_lock`` (#1587).
        #
        # Engine-wide, not per file. ``index_file`` and ``index_path_stream``
        # hold it per file; the bulk ``index_path`` path does NOT (#2105) —
        # holding it across a run would mean acquiring L2 under L3, the
        # reverse-order cycle #1587 removed, and holding it per file would
        # collapse the run's ``_FILE_CONCURRENCY``-way pipeline to one file at
        # a time. Bulk relies on L2 instead, whose layer-1 in-process
        # ``asyncio.Lock`` gives same-process same-file exclusion; it falls
        # back to L3 only where the sidecar is skipped (``lock_held`` or the
        # #1566 parent-gone case). The resource ceilings a run-wide L3 used to
        # imply now live in the engine-scoped semaphores below.
        self._index_lock = asyncio.Lock()
        # Engine-wide file / embedding concurrency ceilings (#2105). Both were
        # per-run semaphores while a run-wide ``_index_lock`` made runs
        # mutually exclusive; once runs (and runs vs. ``index_file`` / stream)
        # can overlap, per-run objects would multiply the ceiling by the number
        # of in-flight runs — including the #1783 ONNX activation-memory cap.
        # Keyed by event loop for the same reason as
        # ``context._atomic._intra_async_lock_for``: a single instance-level
        # semaphore binds to the first loop that awaits it and then raises
        # "bound to a different event loop" when reused, and pytest gives each
        # async test its own loop.
        self._file_sems: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}
        self._embed_sems: dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}
        # Observability counter for ``GET /api/indexing/active`` — independent
        # of ``_index_lock`` because runs also span discovery, gaps between
        # files, and lock-wait periods where ``asyncio.Lock.locked()`` would
        # misreport. Incremented on entry and decremented in a ``finally``
        # block by every public entry point (``index_path``, ``index_file``,
        # ``index_path_stream``).
        self._active_runs: int = 0

    @property
    def is_active(self) -> bool:
        """True while at least one indexing run is in flight on this engine.

        Drives the cross-tab / post-reload survival of the web UI's header
        indicator (#582 item 4.11). Counter, not boolean — concurrent stream
        + locked runs both keep it on.

        Scope is **broader** than the three web-triggered surfaces #602's
        ``STATE.indexing`` covered: any caller that enters ``index_path``,
        ``index_file``, or ``index_path_stream`` is counted, including the
        file watcher, MCP-tool ``mem_edit`` / ``mem_delete`` paths, and CLI
        ``mm index``. The result is that the web indicator may flicker
        briefly on watcher-triggered re-indexes — preferred over silently
        under-reporting server-side indexing activity to the UI.
        """
        return self._active_runs > 0

    @contextlib.contextmanager
    def _active_run(self) -> Iterator[None]:
        """Count one in-flight run and pin its component generation (#2180).

        The generation hold spans the same window as the ``_active_runs``
        counter — entry to exit of a public entry point — because that is
        exactly the window in which the run may await ``self._embedder``, and
        ``revert_to_stored`` retires that embedder out from under it.
        """
        self._active_runs += 1
        try:
            with self._generation.hold():
                yield
        finally:
            self._active_runs -= 1

    @staticmethod
    def _loop_local_semaphore(
        registry: dict[asyncio.AbstractEventLoop, asyncio.Semaphore], limit: int
    ) -> asyncio.Semaphore:
        """Return *registry*'s semaphore for the running loop, creating it once.

        Closed loops are pruned on the new-loop path — a contended semaphore
        strongly references its bound loop, so a ``WeakKeyDictionary`` could
        not reclaim it. Mirrors ``context._atomic._intra_async_lock_for``.
        """
        loop = asyncio.get_running_loop()
        sem = registry.get(loop)
        if sem is None:
            for dead in [lp for lp in registry if lp.is_closed()]:
                del registry[dead]
            sem = asyncio.Semaphore(limit)
            registry[loop] = sem
        return sem

    def _file_semaphore(self) -> asyncio.Semaphore:
        """Engine-wide cap on concurrently running ``_index_file`` pipelines."""
        return self._loop_local_semaphore(self._file_sems, _FILE_CONCURRENCY)

    def _embed_semaphore(self) -> asyncio.Semaphore:
        """Engine-wide cap on concurrent ``embed_texts`` calls (#1783)."""
        return self._loop_local_semaphore(self._embed_sems, _resolve_embed_limit(self._embedder))

    async def index_path(
        self,
        path: Path,
        recursive: bool = True,
        force: bool = False,
        namespace: str | None = None,
        *,
        force_unsafe: bool = False,
        path_scope: PathScope = "configured",
        reassign_namespaces: bool = False,
        new_source_namespace: str | None = None,
    ) -> IndexingStats:
        _reject_reassign_with_explicit_ns(namespace, reassign_namespaces, new_source_namespace)
        force = force or reassign_namespaces
        with self._active_run():
            # No run-wide ``_index_lock`` (#2105): each file takes its own L2
            # sidecar inside ``_bounded`` instead, which is what serializes
            # this run against another process touching the same file. Holding
            # L3 here would put every one of those L2 acquires under L3 — the
            # reverse-order cycle #1587 removed. Run-vs-run and run-vs-CRUD
            # exclusion is therefore per file, not per run; the concurrency
            # ceilings a run-wide lock used to imply live in the engine-scoped
            # semaphores.
            return await self._index_path_inner(
                path,
                recursive,
                force,
                namespace,
                force_unsafe=force_unsafe,
                path_scope=path_scope,
                reassign_namespaces=reassign_namespaces,
                new_source_namespace=new_source_namespace,
            )

    async def _count_missing_vectors(self, chunk_ids: Sequence[str]) -> int:
        """Count how many hash-matched chunks this run left without a vector.

        Takes the ids the files reported rather than deriving a scope from
        counters: ``skipped`` also covers files whose embedding failed, whose
        chunks were never written and so cannot be missing anything. One
        batched query per run, only on runs that actually skipped something
        under a vector-producing embedder — a clean run pays nothing.

        Failure is not a gap: if the count cannot be taken, report 0 rather
        than telling the operator to re-embed on a guess.
        """
        if not chunk_ids:
            return 0
        try:
            return await self._storage.count_chunks_missing_vectors(chunk_ids)
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("missing-vector count unavailable: %s", exc)
            return 0

    @staticmethod
    def _unchanged_ids(file_results: Iterable[IndexFileResult]) -> list[str]:
        """Flatten the per-file hash-matched chunk ids of a run."""
        ids: list[str] = []
        for result in file_results:
            ids.extend(result.get("unchanged_chunk_ids", ()))
        return ids

    async def _index_path_inner(
        self,
        path: Path,
        recursive: bool = True,
        force: bool = False,
        namespace: str | None = None,
        *,
        force_unsafe: bool = False,
        path_scope: PathScope = "configured",
        reassign_namespaces: bool = False,
        new_source_namespace: str | None = None,
    ) -> IndexingStats:
        start = time.monotonic()
        path = resolve_path(path)

        if path_scope == "configured" and not self._is_within_memory_dirs(path):
            message = f"path is outside configured memory directories: {path}"
            logger.warning(message)
            return IndexingStats(0, 0, 0, 0, 0, 0.0, errors=(message,))

        if not path.exists():
            message = f"index path does not exist: {path}"
            return IndexingStats(0, 0, 0, 0, 0, 0.0, errors=(message,))

        # File-set parity: route through ``discover_indexable_files`` so the
        # preview-namespace endpoint and the indexing run see the same set.
        # One memo of the configured roots for the whole run: discovery and the
        # per-file guard both judge every file against every root (#2966).
        index_roots = IndexRoots(self._config.all_index_roots())
        files = self.discover_indexable_files(
            path, recursive, path_scope=path_scope, index_roots=index_roots
        )
        if not files:
            return IndexingStats(0, 0, 0, 0, 0, 0.0)

        # Both concurrency caps are engine-scoped and applied by
        # ``_index_file_locked`` (#2105) — see the accessors on
        # ``IndexEngine``. Nothing to set up per run.

        # Per-file namespaces, resolved BEFORE the writes — the same ordering
        # the stream variant uses. Namespace preservation reads the store
        # (issue #2005), so a store that cannot answer must fail the run
        # here, before any durable write, as the typed retryable error
        # (issue #2018). The per-file write still resolves inside its own
        # critical section — a concurrent writer may have moved a file since
        # this prepass — and a lookup failure there fails that file closed,
        # keeping its type in ``retryable_errors`` below.
        prepass_namespaces = await self._resolve_namespaces_per_file(
            files,
            namespace,
            force=force,
            reassign=reassign_namespaces,
            new_source_namespace=new_source_namespace,
        )
        # The per-file guard must judge a walked file by the same bound the
        # walk did, or it would re-exclude what discovery kept (#2486).
        walk_root = path if path.is_dir() else None

        async def _bounded(fp: Path, on_mutation: Callable[[], None]) -> IndexFileResult:
            # ``engine_serialized=False``: take this file's L2 sidecar but not
            # L3, so the run stays ``_FILE_CONCURRENCY``-way parallel while
            # still serializing per file against other processes and other
            # in-process indexers (#2105). The file-concurrency slot is taken
            # inside ``_index_file_locked``, above L2, together with every
            # other entry point's.
            result, _ = await self._index_file_locked(
                fp,
                force,
                leaf_key=_walk_leaf_key(fp, index_roots),
                namespace=namespace,
                force_unsafe=force_unsafe,
                path_scope=path_scope,
                reassign_namespaces=reassign_namespaces,
                new_source_namespace=new_source_namespace,
                engine_serialized=False,
                walk_root=walk_root,
                index_roots=index_roots,
                on_mutation=on_mutation,
            )
            return result

        # A fixed set of ``_FILE_CONCURRENCY`` workers pulls files off a
        # shared cursor (#2744). One task per discovered file would queue them
        # all on the file-pipeline slot at once: 50,000 live task objects
        # (about 105 MiB traced) for eight running bodies. The result slot is
        # positional, so the per-file loop below still pairs each outcome with
        # ``files[i]`` and ``prepass_namespaces[i]`` whatever order the workers
        # finish in. Exceptions are kept per slot, as ``gather(
        # return_exceptions=True)`` kept them; cancelling the run cancels the
        # workers, as cancelling the gather did. A ``CancelledError`` is
        # recorded in its slot and then stops the worker — whether it is the
        # run being cancelled (then nothing below is reached) or one file's
        # pipeline cancelling itself (no shipped pipeline does; ``gather``
        # kept such a result silently). The workers that remain drain the
        # cursor, and the per-file loop reports any slot no worker reached,
        # so a stopped worker never drops a file without a trace.
        raw_results: list[IndexFileResult | BaseException | None] = [None] * len(files)
        cursor = 0
        unreported_mutations = False

        async def _worker() -> None:
            nonlocal cursor, unreported_mutations
            mutated = False

            def note_mutation() -> None:
                nonlocal mutated
                mutated = True

            while cursor < len(files):
                i = cursor
                cursor += 1
                mutated = False
                try:
                    raw_results[i] = await _bounded(files[i], note_mutation)
                except asyncio.CancelledError as exc:
                    raw_results[i] = exc
                    raise
                except Exception as exc:
                    raw_results[i] = exc
                finally:
                    if mutated and not isinstance(raw_results[i], dict):
                        unreported_mutations = True

        async with asyncio.TaskGroup() as workers:
            for _ in range(min(_FILE_CONCURRENCY, len(files))):
                workers.create_task(_worker())
        file_results: list[IndexFileResult] = []
        all_errors: list[str] = []
        retryable_errors: list[str] = []
        blocked_paths: list[str] = []
        blocked_project_shared = 0
        exempted_paths: list[str] = []
        applied_namespaces: list[str | None] = []
        # Keep the prepass vector positionally aligned with ``files``. A
        # successful upsert replaces its entry below with the authoritative
        # in-lock answer; no-write and failed outcomes retain this preview.
        echo_namespaces = list(prepass_namespaces)
        tally = _NamespaceTally()
        for i, r in enumerate(raw_results):
            if isinstance(r, dict):
                file_results.append(r)
                if r.get("exempted"):
                    exempted_paths.append(str(files[i]))
                all_errors.extend(r.get("errors", []))
                retryable_errors.extend(r.get("retryable_errors", []))
                decision = r.get("namespace_decision")
                if decision is not None:
                    tally.record(
                        decision,
                        written=r.get("namespace_written", False),
                        canonical=self._canonical_namespace,
                    )
                if "resolved_namespace" in r:
                    # ``None`` is a real applied value, so key presence — not
                    # truthiness — decides whether to replace the prepass.
                    echo_namespaces[i] = r["resolved_namespace"]
                    applied_namespaces.append(r["resolved_namespace"])
            elif isinstance(r, PrivacyRejection):
                # ADR-0006 PR-A: un-adjudicated bulk index hit a secret-bearing
                # file. Skip it, record it as blocked, and continue the run so a
                # single flagged file doesn't abort indexing the whole tree.
                # Preserve scope/decision so callers give correct guidance:
                # project_shared is hard-refused even with force_unsafe.
                logger.warning("Indexing blocked by redaction guard for %s: %s", files[i], r)
                blocked_paths.append(str(files[i]))
                if r.scope == "project_shared":
                    blocked_project_shared += 1
                all_errors.append(f"{files[i].name}: {r.error_detail()}")
                unhidden = r.unhidden_error()
                if unhidden is not None:
                    all_errors.append(f"{files[i].name}: {unhidden}")
                    retryable_errors.append(f"{files[i].name}: {unhidden}")
            elif isinstance(r, asyncio.CancelledError):
                logger.error("Indexing of %s was cancelled while the run went on", files[i])
                all_errors.append(f"{files[i].name}: cancelled")
            elif r is None:
                logger.error("Indexing of %s was not attempted: its worker had stopped", files[i])
                all_errors.append(f"{files[i].name}: not attempted")
            elif isinstance(r, Exception):
                logger.error("Indexing failed for %s: %s", files[i], r)
                msg = f"{files[i].name}: {r}"
                all_errors.append(msg)
                # ``gather(return_exceptions=True)`` erases types; re-read
                # this one so a transient store outage stays tellable apart
                # from a permanently broken file (issue #2018). A sidecar
                # acquire that ran out its budget is the same kind of
                # transient — the watcher already re-queues on it and
                # ``mm index`` drives its hook retry off
                # ``retryable_errors`` — but ``TimeoutError`` is not a
                # ``RetryableError`` subclass, so name it (#2105). A looping
                # registered project directory refuses the file's scope until
                # the link is repaired, so it is retried too (#3987).
                if isinstance(r, RetryableError | TimeoutError | ProjectDirUnavailable):
                    retryable_errors.append(msg)

        # Aggregate new_chunk_ids across all files — preserves per-file order
        # so callers that sort/filter by source get a consistent ordering.
        all_new_chunk_ids: list[UUID] = []
        for r in file_results:
            ids = r.get("new_chunk_ids", ())
            if ids:
                all_new_chunk_ids.extend(ids)

        duration = (time.monotonic() - start) * 1000
        missing_vectors = await self._count_missing_vectors(self._unchanged_ids(file_results))
        return IndexingStats(
            total_files=len(files),
            total_chunks=sum(r["total"] for r in file_results),
            indexed_chunks=sum(r["indexed"] for r in file_results),
            skipped_chunks=sum(r["skipped"] for r in file_results),
            deleted_chunks=sum(r["deleted"] for r in file_results),
            duration_ms=duration,
            errors=tuple(dict.fromkeys(all_errors)),
            retryable_errors=tuple(dict.fromkeys(retryable_errors)),
            new_chunk_ids=tuple(all_new_chunk_ids),
            write_contexts=tuple(
                pair for r in file_results for pair in r.get("write_contexts", ())
            ),
            resolved_namespaces=tuple(_distinct_sorted(echo_namespaces)),
            applied_namespaces=tuple(_distinct_sorted(applied_namespaces)),
            blocked_files=len(blocked_paths),
            blocked_paths=tuple(blocked_paths),
            blocked_project_shared_files=blocked_project_shared,
            exempted_files=len(exempted_paths),
            exempted_paths=tuple(exempted_paths),
            excluded_files=sum(1 for r in file_results if r.get("excluded")),
            namespaces_preserved_against_rules=tally.preserved_against_rules,
            namespaces_reassigned=tally.reassigned,
            namespace_moves=tally.summary(),
            namespaces_restored_from_name=tally.restored_from_name,
            day_file_names_undecoded=tally.undecoded_names,
            chunks_missing_vectors=missing_vectors,
            mutated=unreported_mutations or any(r.get("mutated", False) for r in file_results),
            scope_held=any(r.get("scope_held", False) for r in file_results),
            retired_files_with_text=sum(bool(r.get("retired_with_text")) for r in file_results),
            unreported_mutations=unreported_mutations,
            unread_files=tuple(r["unread"] for r in file_results if "unread" in r),
        )

    async def resolve_namespaces_for(
        self,
        files: list[Path],
        explicit_ns: str | None = None,
        *,
        force: bool = False,
        reassign: bool = False,
        new_source_namespace: str | None = None,
    ) -> list[str | None]:
        """Resolve namespaces for ``files`` in stable (sort) order, distinct.

        Public companion to ``effective_namespace_for`` for callers (preview
        route, future surfaces) that need the namespace echo without running
        the indexer. ``None`` represents the
        ``default_namespace == "default"`` carve-out (untagged).

        Async because namespace preservation reads the store: a preview that
        answered from the rules alone would promise a namespace the write
        would not use for any file that already has chunks (issue #2005).
        Pass the same ``force`` the write will use, or the preview answers
        for a different operation than the one being previewed.
        """
        _reject_reassign_with_explicit_ns(explicit_ns, reassign, new_source_namespace)
        return _distinct_sorted(
            await self._resolve_namespaces_per_file(
                files,
                explicit_ns,
                force=force,
                reassign=reassign,
                new_source_namespace=new_source_namespace,
            )
        )

    async def _resolve_namespaces_per_file(
        self,
        files: list[Path],
        explicit_ns: str | None = None,
        *,
        force: bool = False,
        reassign: bool = False,
        new_source_namespace: str | None = None,
    ) -> list[str | None]:
        """Each file's effective namespace, positionally aligned with ``files``.

        The bulk paths' pre-write prepass (issue #2018): a store that cannot
        answer fails the whole run here, before any durable write, as the
        typed retryable error. The write path re-resolves inside each file's
        critical section — that answer stays authoritative for successful
        upserts. These entries are the fallback echo for files that perform
        no namespace-bearing write or fail before returning a result.

        Only lookup failures abort the run from here. A file whose stored
        namespaces are mixed under ``force`` is refused by the *write*, not by
        this prepass (#2061) — raising here would abort the whole run before
        per-file error handling, so one unsplittable legacy file would block
        indexing every other file in the tree.
        """
        return [
            await self.effective_namespace_for(
                f,
                explicit_ns,
                force=force,
                reassign=reassign,
                new_source_namespace=new_source_namespace,
            )
            for f in files
        ]

    def discover_indexable_files(
        self,
        path: Path,
        recursive: bool = True,
        *,
        path_scope: PathScope = "configured",
        index_roots: IndexRoots | None = None,
        unchecked: list[tuple[Path, str]] | None = None,
    ) -> list[Path]:
        """Enumerate files ``index_path`` would visit for ``path``.

        Single source of truth for "which files would be indexed" — the
        ``trigger_index`` route, the ``preview-namespace`` route, and any
        future surface that needs to introspect the file set go through
        here. Mirrors the file-vs-dir branching at the top of
        ``_index_path_inner`` so the preview cannot drift from reality.

        ``unchecked`` is for a caller that has to tell "not a file" from "could
        not be checked". Given a list, an entry whose ``stat`` fails for a
        reason other than absence is appended to it as ``(path, error class
        name)`` and left out of the result, whatever the interpreter: without
        the list such an entry raises on Python 3.12 and 3.13 and is skipped on
        3.14 (#4438, #4472).
        """
        supplied = path
        path = resolve_path(path)
        if path_scope == "configured" and not self._is_within_memory_dirs(path):
            return []
        if unchecked is not None:
            # The spelling the caller gave is asked first: resolving drops a
            # component it cannot read, and what is left may be another path.
            seen = len(unchecked)
            if supplied != path:
                _stat_kind(supplied, unchecked)
            if len(unchecked) > seen:
                return []
            kind = _stat_kind(path, unchecked)
            if kind == "file":
                return [] if self.is_excluded(path) else [path]
            if kind == "dir":
                return self._discover_files(
                    path, recursive, index_roots=index_roots, unchecked=unchecked
                )
            return []
        if path.is_file():
            # The indexer refuses an excluded file whatever the scope, so a
            # preview that listed it would promise a row that never lands.
            return [] if self.is_excluded(path) else [path]
        if path.is_dir():
            return self._discover_files(path, recursive, index_roots=index_roots)
        return []

    def chunk_content(
        self,
        file_path: Path,
        content: str,
        *,
        exempt: bool = False,
        projection: IndexProjection | None = None,
        decision_path: Path | None = None,
        entry_file: bool | None = None,
    ) -> list[Chunk]:
        """Chunk ``content`` exactly as indexing would, post-processing included.

        Single source of truth for "which chunks would this file produce" — the
        companion to :meth:`discover_indexable_files`. ``_index_file`` calls it,
        and so does ``mm memory doctor``'s ``stale_index`` check, which needs
        the *same* chunk boundaries and content hashes the indexer would write
        in order to tell a real content change from a bare ``touch`` (#2078).

        Storage-free and embedder-free, so a caller holding only the doctor's
        discovery engine can use it. Returns ``[]`` for a suffix no chunker is
        registered for.

        It is not privacy-free in *shape*: the index-only masking projection
        changes the bytes that get chunked, so it runs on this side of the
        boundary or the doctor would hash different content than the indexer
        wrote. It is privacy-free in *effect* today, because that projection
        ships disabled (``privacy_projection.PROJECTION_ENABLED``) and returns
        every input unchanged — both branches below currently produce the same
        text.

        ``exempt`` says the caller already adjudicated this content and it must
        be stored verbatim: a ``force_unsafe`` valve, a file-declared
        frontmatter exemption. It is a no-op while the projection is off, and
        is threaded anyway so that turning the projection on cannot silently
        make an explicit allow-this into a lossy write — the store would hold a
        masked projection while the audit log said "bypass", and that
        projection is read-only to ``mem_edit``.

        ``projection`` is the one the gate in ``_index_file`` already judged
        for this content. Passed, it is the text that gets chunked, so the
        store holds what the gate passed; looked up here a second time, a leaf
        replaced by a symlink meanwhile would select another manifest entry or
        another scope (#3290). ``exempt`` wins over it: the gate computes a
        projection even for content it then lets through verbatim. A caller
        with no gate answer (the doctor, the budget audit) leaves it out, and
        it is looked up from one resolution of ``file_path``.

        ``decision_path`` is that one resolution (:func:`_decision_path`), the
        one ``_index_file`` took its key from. Whether the file lies under a
        read-only root is decided on it as given, so a path below a root,
        changed for the length of this call, does not make a protected file's
        chunks editable (#3306); the configured roots themselves are still
        resolved when matched. The lookup on ``file_path`` as handed over is
        asked as well, and either one answering yes makes every chunk
        read-only: it is the one that sees a link inside a read-only root that
        points out of it. Left out, ``decision_path`` is taken here from
        ``file_path``, so a caller that hands over the same spelling the indexer
        was handed, with the filesystem as it was then, gets the same answer.

        ``entry_file`` is what ``_index_file`` read of the repository's marker
        (:func:`keeps_entry_file`). The receipt records that answer, so a marker
        that changes during the pass must not give the chunks another one.
        """
        from memtomem.indexing.privacy_projection import IndexProjection

        if decision_path is None:
            decision_path = _decision_path(file_path)
        original_content = content
        if exempt:
            projection = IndexProjection(content, content)
        elif projection is None:
            _, _, _, projection = self._gate_inputs(decision_path, content)
        content = projection.content
        if entry_file is None:
            entry_file = keeps_entry_file(
                decision_path, self._resolve_scope(decision_path, resolved=True)[0]
            )
        if entry_file and holds_retired_line(content):
            # ADR-0051: a replaced or deleted shared memory, whatever else a merge
            # left in the file. The caller drops its rows as for an empty file.
            return []
        chunks = self._chunk_projected_content(file_path, content)
        if entry_file:
            stamp_entry_metadata(chunks, content)
        if projection.redaction_count:
            for chunk in chunks:
                # Keep whatever retrieval text the chunker produced. On the
                # unbounded path ``retrieval_context`` is empty and the heading
                # hierarchy is what ``Chunk.retrieval_content`` would have
                # composed, so take it explicitly: assigning a bare note here
                # sets a non-empty context, and that makes the composition
                # short-circuit and drop the headings from the embedded and
                # BM25 text — every masked chunk indexing the same sentence.
                base = chunk.metadata.retrieval_context or " > ".join(
                    chunk.metadata.heading_hierarchy
                )
                note = f"Index masking: {projection.redaction_count} source values masked."
                context = "\n".join(filter(None, (note, base)))
                chunk.metadata = dataclasses.replace(
                    chunk.metadata,
                    redaction_count=projection.redaction_count,
                    source_read_only=True,
                )
                if self._config.hard_max_chunk_tokens:
                    from memtomem.chunking.bounded import TokenBudget

                    TokenBudget(self._config).describe(chunk, context)
                else:
                    chunk.metadata = dataclasses.replace(chunk.metadata, retrieval_context=context)
        from memtomem.source_provenance import source_span_hash

        # Bind only complete, writable spans to the original source snapshot.
        # A matching line hash cannot authorize editing one slice of that line.
        source_lines = original_content.splitlines()
        # The writer uses splitlines(), whereas parsers and the token limiter
        # track LF boundaries. Unicode separators (or an untranslated CR from
        # a direct caller) can therefore make a valid hash cover only part of
        # a chunk. The writer would also normalize those separators outside
        # the edited span. Refuse source rewrites for that entire snapshot.
        lf_lines = original_content.split("\n")
        if original_content.endswith("\n"):
            lf_lines.pop()
        incompatible_lines = source_lines != lf_lines
        span_hashes: dict[tuple[int, int], str | None] = {}
        # Earlier chunkers can already have subdivided a line into pieces
        # smaller than the hard budget. No individual piece owns shared source
        # lines, even if the exact limiter did not split it again. A sweep also
        # catches partially overlapping ranges, such as a first fragment that
        # includes the section heading and later fragments on its last line.
        shared_lines: set[int] = set()
        # Hoisted out of the per-chunk loop: the answer is a property of the
        # file, not of any one chunk, and it costs a path resolve per root.
        under_read_only_root = _is_under_any_root(
            decision_path, self._config.read_only_memory_dirs, resolved=True
        ) or self.is_read_only_source(file_path)
        furthest_end = 0
        furthest_index = -1
        ranges = sorted(
            (c.metadata.start_line, c.metadata.end_line, i)
            for i, c in enumerate(chunks)
            if 1 <= c.metadata.start_line <= c.metadata.end_line
        )
        for start, end, index in ranges:
            if start <= furthest_end:
                shared_lines.update((furthest_index, index))
            if end > furthest_end:
                furthest_end, furthest_index = end, index
        for index, chunk in enumerate(chunks):
            span = (chunk.metadata.start_line, chunk.metadata.end_line)
            omits_nonblank = False
            if (
                _is_code_chunk(chunk)
                and chunk.line_map is not None
                and 1 <= span[0] <= span[1] <= len(source_lines)
            ):
                owned_lines = {ln for ln in chunk.line_map if ln > 0}
                omits_nonblank = any(
                    ln not in owned_lines and bool(source_lines[ln - 1].strip())
                    for ln in range(span[0], span[1] + 1)
                )
            read_only = (
                chunk.metadata.source_read_only
                or omits_nonblank
                or bool(chunk.metadata.redaction_count)
                or index in shared_lines
                or incompatible_lines
                or under_read_only_root
            )
            if not read_only and span not in span_hashes:
                span_hashes[span] = source_span_hash(source_lines, *span)
            chunk.metadata = dataclasses.replace(
                chunk.metadata,
                source_read_only=read_only,
                source_span_hash=None if read_only else span_hashes[span],
            )
        # After the sweep: a copy dropped first would leave its twin owning
        # the shared lines alone, writable.
        chunks = _drop_storage_key_copies(chunks)
        # ADR-0043 §5: a chunk is dated by its entry's ``> created:`` line,
        # carried here in metadata through merging and splitting. Only rows the
        # store creates take it — the update path never writes ``created_at``,
        # so a chunk whose id is reused keeps the time it was first stored.
        for chunk in chunks:
            if chunk.metadata.entry_created_at is not None:
                chunk.created_at = chunk.metadata.entry_created_at
        return chunks

    def active_extensions(self) -> frozenset[str]:
        """Lowercase extensions currently eligible for discovery, stats, and upload."""
        configured = frozenset(ext.lower() for ext in self._config.supported_extensions)
        return (self._registry.supported_extensions() & configured) - NEVER_INDEX_EXTENSIONS

    def is_unsupported_file(self, path: Path) -> bool:
        """Whether *path* is a file no chunker takes, so indexing it stores nothing.

        The lookup is the one an index run makes on the file it reads, not the
        extensions a directory walk looks for: a file named directly is indexed
        whenever its type has a chunker, configured for discovery or not.
        """
        return path.is_file() and self._registry.get(resolve_path(path).suffix) is None

    def _chunk_projected_content(self, file_path: Path, content: str) -> list[Chunk]:
        if self._config.hard_max_chunk_tokens and file_path.suffix.lower() in ALL_CODE_EXTENSIONS:
            from memtomem.chunking.bounded import chunk_code

            return chunk_code(
                file_path, content, self._config, source_labels=self._chunk_source_labels
            )
        if self._config.hard_max_chunk_tokens and file_path.suffix.lower() == ".json":
            from memtomem.chunking.bounded import chunk_json

            return chunk_json(
                file_path, content, self._config, source_labels=self._chunk_source_labels
            )
        from memtomem.chunking.base import split_source_lines

        chunks = self._registry.chunk_file(file_path, content)
        # Post-processing: merge short chunks + add overlap
        chunks = _merge_short_chunks(
            chunks,
            self._config.min_chunk_tokens,
            self._config.max_chunk_tokens,
            self._config.target_chunk_tokens,
            source_lines=split_source_lines(content),
        )
        if self._config.chunk_overlap_tokens > 0:
            chunks = _add_overlap(chunks, self._config.chunk_overlap_tokens)
        if self._config.hard_max_chunk_tokens:
            from memtomem.chunking.bounded import bound_chunks

            chunks = bound_chunks(chunks, self._config, source_labels=self._chunk_source_labels)
        return chunks

    async def _validate_source_commit(self, file_path: Path) -> None:
        """Migration seam: validate the reviewed source under the write transaction."""

    async def _record_source_commit(self, file_path: Path) -> None:
        """Migration seam: record an atomic completion receipt with the chunks."""

    async def _index_file_locked(
        self,
        path: Path,
        force: bool,
        *,
        leaf_key: str,
        namespace: str | None = None,
        on_chunk_progress: Callable[[int, int], None] | None = None,
        force_unsafe: bool = False,
        ingress_guarded: bool = False,
        valve_text: str | None = None,
        lock_held: bool = False,
        path_scope: PathScope = "configured",
        reassign_namespaces: bool = False,
        new_source_namespace: str | None = None,
        engine_serialized: bool = True,
        walk_root: Path | None = None,
        index_roots: IndexRoots | None = None,
        purge_key: str | None = None,
        relink_key: str | None = None,
        append_region: AppendRegion | None = None,
        written_source: WrittenSource | None = None,
        on_mutation: Callable[[], None] | None = None,
    ) -> tuple[IndexFileResult, float]:
        """Run ``_index_file`` under the L2 sidecar → L3 ``_index_lock`` pair.

        Single home for the per-file lock policy so ``index_file``,
        ``index_path_stream`` and the bulk ``index_path`` fan-out cannot drift
        (#1574 item 6, #2105). Returns the raw per-file result plus the
        duration (ms) of the indexing work itself — measured inside the locks,
        so lock-wait time is excluded.

        Bulk callers can observe a durable mutation even when later work
        raises before the file returns its result. The observer may run more
        than once for a file and must not raise.

        ``engine_serialized=False`` takes the sidecar (L2) but NOT
        ``_index_lock`` (L3) — the bulk path, whose files run
        ``_FILE_CONCURRENCY``-way concurrently and would otherwise serialize
        on the one engine-wide L3. L2 still supplies both halves of what that
        path needs: its layer-1 in-process ``asyncio.Lock`` excludes another
        indexer in this process on the same file, its flock excludes another
        process. The ``skip_sidecar`` branch below ignores the flag and takes
        L3 regardless, so a file with no sidecar to hold is never unlocked.

        The lock is keyed on ``path.resolve()`` while ``_index_file`` receives
        ``path`` **as given** for diagnostics. Namespace and scope policy are
        nevertheless adjudicated on the canonical target inside
        ``_index_file``: an alias must not choose a weaker namespace rule than
        the physical file it exposes. Storage identity already follows the
        same rule via ``storage.sqlite_helpers.norm_path``.

        Known limit, unchanged in kind by #2105: a symlink retargeted between
        the ``resolve()`` here and the read inside ``_index_file`` leaves us
        holding the old target's sidecar while reading the new one. The sidecar
        never bound external mutation of the data file (see
        ``context._atomic``); before #2105 this path held no lock at all.

        ADR-0011 PR-D round 11 (B2): the cross-process sidecar means the
        sibling lock taken by ``mm context memory-migrate`` is honored here
        too. Without it, a watcher firing ``index_file(target)`` mid-migrate
        races with migrate's ``shutil.move`` + DB UPDATE pair (migrate's lock
        alone is one-sided). #1587 hoists this sidecar acquire ABOVE
        ``_index_lock`` (L2 before L3) and makes it async + bounded, so it can
        never freeze the loop while a suspended holder needs it — and lets
        CRUD callers hold the sidecar across their whole read→rewrite→reindex
        span and reach here with ``lock_held=True`` instead of
        self-deadlocking.
        """

        async def _run(*, missing_only: bool = False) -> tuple[IndexFileResult, float]:
            start = time.monotonic()
            # A new watcher delete may arrive while this file is being read.
            # Release only visibility rows that preceded this indexing pass.
            # Keyed here, before the pass, and released only if the pass read
            # and committed this same key: a pass that read another source
            # through a link validated that source, not this one (#3180).
            written_key = None if written_source is None else written_source.key
            hold_key = norm_path(path) if written_key is None else written_key
            from memtomem.storage.sqlite_backend import SqliteBackend

            aliases = (
                await self._storage.source_alias_snapshot(hold_key)
                if isinstance(self._storage, SqliteBackend)
                else {}
            )
            hold_generation = await self._storage.source_hold_snapshot(
                Path(hold_key), as_stored=True
            )

            async def held_as_relinked(key: str) -> tuple[IndexFileResult, float]:
                held = await self._hold_relinked_key(key)
                relinked: IndexFileResult = {
                    "total": 0,
                    "indexed": 0,
                    "skipped": 0,
                    "deleted": 0,
                    "errors": [],
                    "mutated": held,
                    "relinked": True,
                }
                return relinked, (time.monotonic() - start) * 1000

            # A caller that wrote the file names it, and the open decides: what
            # is read below is that file or nothing (#3320). Under the locks,
            # with no ``await`` between this open and the read. Every outcome
            # is keyed by the written file's key, never by a new resolution.
            opened: IO[bytes] | None = None
            if written_source is not None and written_key is not None:
                try:
                    opened = open_written(written_source)
                except SourceReplacedError:
                    return await held_as_relinked(written_key)
                except SourceRemovedError:
                    missing = await self._delete_missing_source(
                        path, path_scope=path_scope, key=written_key
                    )
                    return missing, (time.monotonic() - start) * 1000
                except OSError as exc:
                    held = await self._hold_waiting(
                        path, f"read_error:{exc.errno}", key=written_key
                    )
                    unread: IndexFileResult = {
                        "total": 0,
                        "indexed": 0,
                        "skipped": 0,
                        "deleted": 0,
                        "errors": [],
                        "mutated": held,
                    }
                    return unread, (time.monotonic() - start) * 1000
            try:
                result = await self._index_file(
                    path,
                    force,
                    namespace=namespace,
                    on_chunk_progress=on_chunk_progress,
                    force_unsafe=force_unsafe,
                    ingress_guarded=ingress_guarded,
                    valve_text=valve_text,
                    path_scope=path_scope,
                    # Engine-scoped, so the #1783 embedding cap holds across every
                    # entry point now that a bulk run can overlap an ``index_file``
                    # or stream call (#2105).
                    embed_semaphore=self._embed_semaphore(),
                    reassign_namespaces=reassign_namespaces,
                    new_source_namespace=new_source_namespace,
                    walk_root=walk_root,
                    index_roots=index_roots,
                    leaf_key=leaf_key,
                    purge_key=purge_key,
                    relink_key=relink_key,
                    append_region=append_region,
                    written_source=written_source,
                    opened=opened,
                    read_key=hold_key,
                    aliases=aliases,
                    on_mutation=on_mutation,
                    missing_only=missing_only,
                )
            except PrivacyRejection as exc:
                await self._hold_blocked_source(path, exc)
                raise
            except SourceRelinkedError:
                # The pass rolled back its writes. A caller that wrote the
                # file gets the hold it would have got had the swap come
                # before the pass (#3164, #3180): under the written file's key
                # (#3320), or under ``relink_key`` when the leaf is no longer
                # that caller's regular file.
                if written_key is not None:
                    return await held_as_relinked(written_key)
                if relink_key is None or not _leaf_relinked(relink_key, path):
                    raise
                return await held_as_relinked(relink_key)
            finally:
                if opened is not None:
                    opened.close()
            if result.get("mutated") and on_mutation is not None:
                on_mutation()
            # A held source is visible again once the pass leaves its stored
            # chunks current under the held key (a committed write or receipt
            # hit). A post-commit AI summary refresh failure records into
            # ``errors`` after the chunks have committed, so checking
            # ``current`` instead of ``not errors`` lifts the hold (#3184);
            # failed, excluded and unreadable paths never set ``current``.
            if (
                hold_generation is not None
                and result.get("current")
                and result.get("source_key") == hold_key
            ):
                # By the key the pass read and committed, never the path: the
                # pass awaits past its commit (the AI summary), and so does
                # this transaction, so the path may name another source by now
                # (#3173, #3180).
                try:
                    async with self._storage.transaction(wait=WRITER_WAIT_S):
                        released = await self._storage.release_source_hold(
                            Path(hold_key), expected_generation=hold_generation, as_stored=True
                        )
                except TransactionOwnedError as exc:
                    # Ahead of ``StorageError``, its base class.
                    logger.warning("Indexed %s but deferred hold release: %s", path, exc)
                    released = False
                except (sqlite3.OperationalError, StorageError) as exc:
                    # Another process holding the write lock reaches here as a
                    # bare ``OperationalError`` or, at ``transaction()``'s
                    # ``BEGIN IMMEDIATE``, wrapped in a ``StorageError``.
                    if not _sqlite_busy(exc):
                        raise
                    logger.warning("Indexed %s but deferred hold release: %s", path, exc)
                    released = False
                if released:
                    result["mutated"] = True
                    if on_mutation is not None:
                        on_mutation()
            return result, (time.monotonic() - start) * 1000

        # Engine-wide file-pipeline slot, ALWAYS acquired above L2 (#2105).
        # Ordering matters: a task waiting for a slot must hold no sidecar, or
        # slot holders blocked on that sidecar could never release. That is
        # exactly why ``lock_held`` callers are exempt — they reach here
        # already holding L2 for their whole read→rewrite→reindex span, so
        # queueing them for a slot would be the one shape that closes the
        # cycle. The ceiling is therefore ``_FILE_CONCURRENCY`` slot-managed
        # pipelines (bulk fan-out, watcher, stream, single-file, importers)
        # plus however many interactive CRUD spans are mid-reindex — a
        # bounded overcommit, and the embedding cap below stays strict for
        # all of them.
        if lock_held:
            # No sidecar to key: the caller holds it, and the missing-parent
            # test short-circuits — so this branch resolves nothing.
            return await self._locked_index(
                None, lock_held=True, engine_serialized=engine_serialized, run=_run
            )
        async with self._file_semaphore():
            # Resolving happens in ``_locked_index``, inside this slot: it is a
            # synchronous stat chain, and the bulk fan-out would otherwise run
            # one per discovered file on the event loop before anything bounds
            # them — on a network-backed tree, the whole walk at once.
            return await self._locked_index(
                path,
                lock_held=False,
                engine_serialized=engine_serialized,
                run=_run,
                index_roots=index_roots,
            )

    async def _locked_index(
        self,
        path: Path | None,
        *,
        lock_held: bool,
        engine_serialized: bool,
        run: _LockedIndexRun,
        index_roots: IndexRoots | None = None,
    ) -> tuple[IndexFileResult, float]:
        """L2 → L3 half of :meth:`_index_file_locked`, slot already held.

        ``path`` is the file to key the sidecar on, or ``None`` when
        ``lock_held`` — the caller owns that sidecar already. The key is built
        here rather than by the caller so the builder and the acquire stay in
        one function: ``test_context_c0_prelude_guard`` derives lock paths by
        intra-function taint, and a key handed in as a parameter makes this
        acquire invisible to it.
        """
        # In-body import on purpose: tests monkeypatch the budget by dotted
        # path (``memtomem.context._atomic._MEMORY_SIDECAR_LOCK_BUDGET_S``);
        # a module-top ``from`` import would freeze the value.
        from memtomem.context._atomic import (
            _MEMORY_SIDECAR_LOCK_BUDGET_S,
            async_detached_source_lock,
            async_existing_memory_file_lock,
            async_noncreating_file_lock,
            memory_lock_path,
        )

        # One sidecar per physical file — ``memory_lock_path`` resolves, which
        # is what makes an alias and its target contend on one lockfile
        # (#2130). The work path stays as the caller discovered it (see
        # ``_index_file_locked``); only the key is canonical. The sidecar's
        # parent IS the file's resolved parent, so it answers #1566 too.
        source = None if path is None else resolve_path(path.expanduser())
        lock_path = None if source is None else memory_lock_path(source)

        # Skip the sidecar when the caller already holds it (lock_held) or
        # when the parent dir is gone (#1566: a delete-by-source pass for a
        # vanished file needs no flock, and no acquire may ``mkdir`` the
        # directory the user removed back into existence). The acquire below
        # never creates the parent either (#4037); this check is what spares
        # the common vanished-file pass an acquire that would only degrade.
        # ``_index_lock`` still serializes
        # in-process — including for an ``engine_serialized=False`` caller,
        # which would otherwise hold no lock at all; a migrate sidecar for a
        # missing-parent path lives in that same missing parent, so no live
        # pair-op can be mid-flight.
        if source is None or lock_path is None:
            async with self._index_lock:
                return await run()
        lock_started = time.monotonic()
        async with contextlib.AsyncExitStack() as held:
            await held.enter_async_context(
                async_detached_source_lock(source, timeout=_MEMORY_SIDECAR_LOCK_BUDGET_S)
            )
            if not lock_path.parent.is_dir():
                async with self._index_lock:
                    # An adjacent-only writer may have created the directory
                    # while we waited (#3345). Drop L3 before taking its L2.
                    if not lock_path.parent.is_dir():
                        return await run(missing_only=True)
            remaining = max(_MEMORY_SIDECAR_LOCK_BUDGET_S - (time.monotonic() - lock_started), 0.0)
            if self.can_create_source_sidecar(lock_path.parent, index_roots):
                adjacent = contextlib.AsyncExitStack()
                if not await adjacent.enter_async_context(
                    async_noncreating_file_lock(lock_path, timeout=remaining)
                ):
                    # The directory went away after the check above (#4037).
                    # Leave the degraded guard first: it is not reentrant.
                    await adjacent.aclose()
                    async with self._index_lock:
                        if lock_path.parent.is_dir():
                            # Back again: fail closed rather than run without
                            # the flock. ``TimeoutError`` is what the bulk path
                            # and the watcher already treat as retryable.
                            raise TimeoutError(
                                f"could not acquire {lock_path}: its directory was "
                                "removed and recreated while the lock was being taken"
                            )
                        # No flock: a file recreated after this check is
                        # refused, not indexed, as on the fast path (#4296).
                        return await run(missing_only=True)
                held.push_async_exit(adjacent)
            else:
                await held.enter_async_context(
                    async_existing_memory_file_lock(source, timeout=remaining)
                )
            logger.debug(
                "source_index lock_acquired pid=%d lock_ms=%.1f",
                os.getpid(),
                (time.monotonic() - lock_started) * 1000,
            )
            if not engine_serialized:
                return await run()
            async with self._index_lock:
                return await run()

    def _source_dir_is_managed(self, directory: Path, index_roots: IndexRoots | None) -> bool:
        """Whether this resolved directory belongs to a managed source root.

        :meth:`is_managed_source` asked of the source's resolved directory
        rather than of the source. For a file the two agree: a path is under a
        root exactly when the directory holding it is the root or under it.
        Asking about the directory is what lets a walk ask once per directory,
        not once per file; the predicate resolves every configured root each
        time it is called (#2966).

        A walk's memo is used only while the configured roots are the ones it
        was built from, the rule the exclusion guard in :meth:`_index_file`
        follows. That comparison is of the configured paths. It does not see a
        root that is a link and was pointed elsewhere during the walk, nor one
        path moved between ``memory_dirs`` and ``project_memory_dirs``: for the
        rest of that walk a directory the memo already called managed keeps
        that classification, as :class:`IndexRoots` keeps each root as first asked.
        Seeing either would mean resolving the roots again for every file. A
        call with no walk memo (one file, the watcher) always asks afresh.
        """
        if index_roots is not None and tuple(self._config.all_index_roots()) == index_roots.dirs:
            return index_roots.managed_dir(directory, self.is_managed_source)
        return self.is_managed_source(directory)

    def _get_user_exclude_spec(self) -> pathspec.GitIgnoreSpec:
        """The compiled ``exclude_patterns`` spec, rebuilt only when the patterns change.

        Each file indexed and each ``is_excluded`` check asks for it, so a run
        over many files compiled the same spec once per file. The key is the
        patterns themselves, so a config reload that replaces or edits the
        list in place is picked up on the next call.
        """
        key = tuple(self._config.exclude_patterns)
        cached = self._user_exclude_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        spec = _build_exclude_spec(list(key))
        self._user_exclude_cache = (key, spec)
        return spec

    def is_excluded(self, file_path: Path) -> bool:
        """True when indexing ``file_path`` on its own would skip it.

        The single-file view of :func:`_path_is_excluded` with this engine's
        configured roots and exclude patterns — no walk root, so an unowned
        file is bounded by its enclosing repository. Callers that write a
        source and then re-index it (the CRUD mutation helpers) ask this first:
        writing a file whose re-index is skipped would leave the old chunks
        searchable beside the new bytes (#2488).
        """
        user_spec = self._get_user_exclude_spec()
        return _path_is_excluded(file_path, self._config.all_index_roots(), user_spec)

    def is_read_only_source(self, file_path: Path) -> bool:
        """True when ``file_path`` lies under a configured read-only index root.

        The sibling of :meth:`is_excluded`: both answer "may this source be
        written?" from configuration alone, so a mutation surface can refuse
        *before* touching the file. Unlike ``is_excluded`` a read-only source
        is still indexed — the flag only withholds the right to rewrite it.

        Two callers, deliberately: :meth:`chunk_content` stamps
        ``source_read_only`` on new chunks (so the existing per-chunk gates
        cover them; it also matches the pass's own resolution of the path
        against the same roots, #3306), and the mutation surfaces consult this directly, which is
        what protects a source indexed *before* its root was declared
        read-only — those chunks still carry ``source_read_only=0`` and would
        otherwise stay writable until a re-index.

        Both sides canonicalise through the same pair of helpers the rest of
        the root machinery uses — :func:`~memtomem.storage.sqlite_helpers.norm_path`
        for the source and :func:`norm_dir_prefix` for each root — so ``~``
        expansion, symlink aliases, the Unicode-form fold (macOS only) and the
        trailing-separator rule (``/vault`` must not claim ``/vault2``) behave here exactly as
        they do in :func:`resolve_owning_memory_dir`. Neither helper raises on
        a path that cannot be resolved: ``norm_path`` falls back to the input
        spelling, and a missing directory still yields a usable prefix, which
        is why an unavailable mount does not turn this into an error path.
        """
        return _is_under_any_root(file_path, self._config.read_only_memory_dirs)

    def can_create_source_sidecar(
        self, directory: Path, index_roots: IndexRoots | None = None
    ) -> bool:
        """Whether indexing or a namespace change may create a lock in this directory."""
        # A root can move from writable to read-only without changing the walk's
        # combined root list. Recheck the protection even on a managed-directory cache hit.
        return self._source_dir_is_managed(directory, index_roots) and not self.is_read_only_source(
            directory
        )

    def is_managed_source(self, file_path: Path, stored: ChunkMetadata | None = None) -> bool:
        """True when ``file_path`` resolves under a directory memtomem keeps memory files in.

        Asked by the surfaces that edit or delete a chunk by id, beside
        :meth:`is_read_only_source` and before they lock or write the chunk's
        source. :meth:`index_file` accepts any path, so a chunk's
        ``source_file`` can name a file memtomem was only asked to read: an
        agent's settings, a script, another project's code. That file stays
        indexed and searchable, and a by-id write to it is refused.

        Three kinds of directory count. The configured index roots. The upload
        directory, which is outside every root and whose files stay editable.
        And, when ``stored`` is the chunk's metadata and the chunk was stored
        as project memory, that project's own tier directory: its tier may be
        unregistered by now, and a rewrite of such a row has its own refusal
        (:meth:`rewrite_refusal`), which names how to register the tier again.
        Answering no here would replace that refusal with this one.

        A project tier directory that is a link counts for nothing, registered
        or stored (:func:`~memtomem.memory_scope.project_tier_is_relinked`).
        Roots are resolved before they are matched, so a tier a checkout
        delivered as ``memories -> ..`` would make the whole project managed.
        The roots in ``memory_dirs`` and ``read_only_memory_dirs`` come from
        the user's own configuration and may be links, which is why the two
        kinds are listed apart: a directory registered as both stays managed
        through its user entry.

        Not folded into :meth:`is_read_only_source`: that predicate is also
        asked of new-file targets and of the upload directory, and it stamps
        ``source_read_only`` on chunks at index time.

        Only the resolved path counts
        (:func:`~memtomem.storage.sqlite_helpers.resolves_under_any_root`): a
        link inside one of these directories that points out of it is not
        managed.
        """
        from memtomem.indexing.scope_guard import PROJECT_SCOPES

        config = self._config
        tiers = [Path(d) for d in config.project_memory_dirs]
        if stored is not None and stored.scope in PROJECT_SCOPES and stored.project_root:
            tiers.append(project_tier_dir(stored.scope, Path(stored.project_root)))
        roots = [
            *config.memory_dirs,
            *config.read_only_memory_dirs,
            UPLOAD_DIR,
            *(tier for tier in tiers if not project_tier_is_relinked(tier)),
        ]
        return _resolves_under_any_root(file_path, roots)

    def write_target_snapshot(self) -> WriteTargetSnapshot:
        """Freeze :meth:`is_excluded` and :meth:`is_read_only_source` for a worker thread.

        Call it on the event-loop thread, right before the hand-off. Reading the
        config through one local reference does not make its three root lists one
        read; what makes the snapshot coherent is that the code which replaces
        them (the MCP root install and its rollback in ``server/context.py``, the
        web hot reload) also runs on the loop, with no ``await`` between its
        assignments.
        """
        config = self._config
        return WriteTargetSnapshot(
            roots=tuple(config.all_index_roots()),
            read_only_roots=tuple(config.read_only_memory_dirs),
            user_spec=self._get_user_exclude_spec(),
        )

    async def index_file(
        self,
        file_path: Path,
        force: bool = False,
        namespace: str | None = None,
        *,
        force_unsafe: bool = False,
        ingress_guarded: bool = False,
        valve_text: str | None = None,
        lock_held: bool = False,
        path_scope: PathScope = "configured",
        reassign_namespaces: bool = False,
        new_source_namespace: str | None = None,
        purge_if_excluded: bool = False,
        hold_if_relinked: bool = False,
        append_region: AppendRegion | None = None,
        written_source: WrittenSource | None = None,
    ) -> IndexingStats:
        """Index a single file. Convenience wrapper for external callers.

        ``lock_held=True`` tells this method the caller already holds this
        file's cross-process sidecar lock (L2) for the whole read→rewrite→
        reindex span — the memory-CRUD tools, web chunk edit/delete, web/CLI
        add, all of which mutate the file and then reindex under one
        ``async_file_lock`` (issue #1587). Re-acquiring the sidecar here would
        self-deadlock (portalocker contends between fds within one process), so
        this path skips straight to ``_index_lock`` (L3). It also stands in for
        the #1566 "parent dir gone" case, whose outermost acquirer likewise
        skips the sidecar (see below). Un-serialized callers (watcher, backfill,
        ``mm index <file>``, importers) leave it ``False`` and this method takes
        the sidecar itself, off the event loop, bounded.

        Every call runs the ADR-0006 redaction gate over the whole file; no
        caller can switch it off. A caller that scanned only the text it wrote
        cannot speak for the rest of the file, and that skip once let content
        nobody scanned be stored on the next memory-tool write. Single-file
        callers must catch the resulting :class:`PrivacyRejection`.

        ``ingress_guarded=True`` says the write being indexed was already
        counted by its own ingress guard: the gate then counts only a refusal,
        and still emits every audit line. It changes no decision.

        ``valve_text`` binds ``force_unsafe`` to the text the caller expects
        the file to hold: the valve applies only if the file the engine reads
        is that text (after the newline translation ``read_text`` performs),
        and the call is judged without it otherwise. An ``ingress_guarded``
        call must pass it to use the valve at all. Memory tools pass the file
        their preflight judged plus their own write, so the valve cannot cover
        anything another writer — memtomem or not — added in between.

        ``force=True`` re-embeds every chunk in the file but preserves chunk
        identity (UUID) and per-chunk personalization (``access_count``,
        ``use_count``, ``last_accessed_at``, ``importance_score``) for
        chunks whose content hash matches an existing row. New chunks get
        schema defaults; chunks whose hash vanished from the file are
        deleted. See ``docs/adr/0005-force-reindex-metadata-contract.md``
        for the contract and rationale. Callers that go through
        ``mem_edit`` / ``mem_delete`` / CLI ``mm index --force`` / web
        ``POST /reindex`` all use this path. It re-embeds only: a file's
        stored namespace is preserved, never re-resolved through the rules
        (#2061).

        ``new_source_namespace`` is the session-inheritance slot (#2104): a
        caller whose writes are bound to a context namespace passes it here
        instead of as ``namespace``, and it applies only to a source with no
        stored rows. An already-indexed file keeps its namespace, so a bulk
        re-index under an agent session cannot move content the session never
        wrote. Cannot be combined with ``reassign_namespaces=True``.

        ``reassign_namespaces=True`` is the opt-in that *does* re-resolve,
        overwriting stored namespaces with what the current rules say. It
        implies ``force`` — applying rules only to files that happen to have
        changed would be a silently partial migration — and cannot be
        combined with an explicit ``namespace`` (the preview helpers refuse
        the same pair, so a preview cannot describe an operation the write
        would reject).

        ``purge_if_excluded=True`` is for a caller that has just written the
        file itself: the importers, which replace it whole (#3158), and the
        by-id edit and delete paths, which rewrite lines of it (#3163). If the
        exclude guard skips the file, the chunks stored under ``file_path``'s
        own key are deleted, because they describe bytes the caller has
        already overwritten. The guard is judged once, under the file's locks.
        The key is ``file_path``'s resolved
        parent plus its name as given, so the leaf is never followed: a path
        that has become a symbolic link loses its own rows and never its
        target's. Like :func:`~memtomem.storage.sqlite_helpers.stored_key_for`,
        it does not match another spelling of the leaf, so on Windows a path
        whose case differs from the stored one purges nothing
        (``deleted_chunks == 0``). Every other caller keeps the default, where
        an excluded file's chunks stay until ``mm purge --matching-excluded``
        (#3158).

        ``hold_if_relinked=True`` is for a caller that has just written the
        regular file at ``file_path`` and holds no identity for it: the
        importers (#3164). The memory tools name the file they wrote instead
        (``written_source``, below). If that file has been replaced by a symlink,
        the rows stored under the path's own key are held with
        ``source_relinked`` and nothing is indexed, so the link's target is
        never indexed, namespaced or tagged as the caller's file. ``IndexingStats.relinked_files`` is then 1. It is
        checked before the locks, so a link into a directory whose sidecar
        cannot be taken is still held, and again under them, for a swap while
        the call waits; it precedes the exclude guard, so such a file is held
        rather than purged. A swap after the file was read is seen before the
        write commits: the write rolls back and the key is held the same way
        (#3180). Not covered: a swap between the check under the locks and the
        read reads the target and writes its rows under the target's key, the
        way any caller's index follows a link; and a swap while the call waits for
        a pipeline slot, into a directory whose sidecar cannot be taken, raises
        that ``OSError`` before the check under the locks. The watcher's relink
        hold catches the leaf afterwards. A parent directory moved and linked
        back is seen only when the move lands between the own key's resolution
        and ``file_path``'s, both taken before the locks; before both, they
        agree on the new location, and after both, the leaf is still a regular
        file. A key still stored in a form from before Unicode folding (macOS
        NFD; opening the store moves those it can, #2926) holds no rows, since
        the hold uses the folded key, and ``relinked_files`` is 1 all the same
        (#2907). Every other caller keeps the default and indexes through
        the link (#3164).

        ``written_source`` is for a memory tool that has just written the file
        under its sidecar lock (``lock_held=True`` is required) and names the
        file it wrote (``memory_writer.WrittenSource``, #3320). The pass then
        reads that file or nothing. It opens ``written_source.source_path`` as
        given, with no new resolution of ``file_path``, and the descriptor
        must be the file the write went through; the content is read off that
        descriptor, judged under that path and stored under its key, which is
        also the key a purge deletes. If something else answers to the path —
        a symlink put at the leaf, a parent directory replaced by a link,
        another file saved over it — the rows under the written file's key
        are held with ``source_relinked`` and nothing is indexed, so no other
        file is indexed, namespaced or tagged as the caller's write;
        ``IndexingStats.relinked_files`` is then 1. A file removed since the
        write is held as any missing source is, under the same key. A path
        that led through a symlink when the tool read it is indexed where the
        write landed, wherever the link points now. Replaces
        ``hold_if_relinked`` for these callers and cannot be combined with it.
        Not covered: the path replaced after the open by another regular file
        or by a link to itself resolves to the same key, so the written
        content is stored under it; and the lookups the pass makes by path
        after the read (stored chunk state, stored namespaces, exclusion, the
        AI summary) resolve it again, as they do for every caller.

        ``append_region`` is for a caller that has just appended to the file
        under its sidecar lock and needs to know which chunks its append
        became (#3292); build it with
        :func:`~memtomem.indexing.append_attribution.append_region` from the
        pre-image it read under that lock. ``new_chunk_ids`` cannot answer
        that: it covers the whole file's re-index and misses a chunk that kept
        an existing id. The answer is judged from the text this call read and
        chunked, and only when that text is the expected one, so another
        writer's bytes anywhere in the file make it ``unverified``. See
        ``IndexingStats.appended_chunk_ids``.

        If ``file_path`` is missing or inaccessible, its existing chunks are
        held outside search until recovery or explicit cleanup (#2498). A
        present nonregular replacement is positively known to be no longer an
        indexable file and is removed. One put there between the ``stat`` and
        the read is held instead, and a file that grew past the size limit in
        between gets the size error the ``stat`` gives; the read waits on
        neither (#3844).
        """
        # Defense-in-depth: the primary guard lives at the top of
        # ``_index_file`` (covers every caller — watcher, stream endpoint,
        # CLI, MCP tools). This public-entry check is kept so an excluded,
        # still-present *file* returns early with zeroed stats without entering
        # the lock. A path that is no longer a regular file — missing, or
        # replaced by a directory — falls through even when excluded, so its
        # stale chunks are purged: exclude blocks indexing, not cleanup (see the
        # missing-source branch in ``_index_file``). ``is_file`` (not
        # ``exists``) is the right predicate — a same-named directory ``exists``
        # but is not indexable, and its old chunks must still be cleaned. (#1566)
        _reject_reassign_with_explicit_ns(namespace, reassign_namespaces, new_source_namespace)
        if written_source is not None and (not lock_held or hold_if_relinked):
            raise ValueError(
                "written_source needs lock_held=True and cannot be combined with hold_if_relinked"
            )
        force = force or reassign_namespaces
        # A purge decides inside the locks instead, from the same exclusion read
        # that skips the file. Its key never follows the leaf, now or later: a
        # leaf that is, or becomes, a symlink must not redirect the delete to
        # its target's rows (#2835). Resolved parent plus the name matches the
        # key the store wrote while the leaf was a regular file, when the leaf
        # is spelled as it was stored (#2878). A caller that names the file it
        # wrote purges that file's key: resolving the parent now would follow
        # a directory replaced since the write (#3320).
        # Capture the named leaf before resolving the work path or waiting
        # for locks. Non-regular cleanup also needs this key without a purge.
        leaf_key = own_leaf_key(file_path) if written_source is None else written_source.key
        purge_key = leaf_key if purge_if_excluded else None
        # The relink check runs inside the locks too, so a hold-only call must
        # not stop at the early exclusion return below (#3164).
        relink_key = leaf_key if hold_if_relinked else None
        if (
            purge_key is None
            and relink_key is None
            and written_source is None
            and self.is_excluded(file_path)
            and file_path.is_file()
        ):
            logger.debug("Skipping excluded file %s", file_path)
            return IndexingStats(
                total_files=0,
                total_chunks=0,
                indexed_chunks=0,
                skipped_chunks=0,
                deleted_chunks=0,
                duration_ms=0.0,
                new_chunk_ids=(),
                excluded_files=1,
            )
        # The written file's path is the resolution its caller's read took. It
        # is not resolved again here: two resolutions taken now agree with each
        # other about a parent directory replaced since the write (#3320).
        work_path = (
            resolve_path(file_path) if written_source is None else written_source.source_path
        )
        with self._active_run():
            # Before the locks: the sidecar is keyed on ``work_path``, which for a
            # link is its target's, and a target whose sidecar cannot be taken
            # must not keep the leaf's rows served (#3164).
            if relink_key is not None and _leaf_relinked(relink_key, work_path):
                held = await self._hold_relinked_key(relink_key)
                return IndexingStats(
                    total_files=0,
                    total_chunks=0,
                    indexed_chunks=0,
                    skipped_chunks=0,
                    deleted_chunks=0,
                    duration_ms=0.0,
                    new_chunk_ids=(),
                    mutated=held,
                    relinked_files=1,
                )
            result, duration = await self._index_file_locked(
                work_path,
                force,
                leaf_key=leaf_key,
                namespace=namespace,
                force_unsafe=force_unsafe,
                ingress_guarded=ingress_guarded,
                valve_text=valve_text,
                lock_held=lock_held,
                path_scope=path_scope,
                reassign_namespaces=reassign_namespaces,
                new_source_namespace=new_source_namespace,
                purge_key=purge_key,
                relink_key=relink_key,
                append_region=append_region,
                written_source=written_source,
            )
        tally = _NamespaceTally()
        decision = result.get("namespace_decision")
        if decision is not None:
            tally.record(
                decision,
                written=result.get("namespace_written", False),
                canonical=self._canonical_namespace,
            )
        return IndexingStats(
            total_files=1,
            total_chunks=result["total"],
            indexed_chunks=result["indexed"],
            skipped_chunks=result["skipped"],
            deleted_chunks=result["deleted"],
            duration_ms=duration,
            errors=tuple(result.get("errors", ())),
            retryable_errors=tuple(result.get("retryable_errors", ())),
            new_chunk_ids=tuple(result.get("new_chunk_ids", ())),
            write_contexts=result.get("write_contexts", ()),
            resolved_namespaces=(
                (result["resolved_namespace"],) if "resolved_namespace" in result else ()
            ),
            applied_namespaces=(
                (result["resolved_namespace"],) if "resolved_namespace" in result else ()
            ),
            exempted_files=1 if result.get("exempted") else 0,
            exempted_paths=(str(file_path),) if result.get("exempted") else (),
            namespaces_preserved_against_rules=tally.preserved_against_rules,
            namespaces_reassigned=tally.reassigned,
            namespace_moves=tally.summary(),
            namespaces_restored_from_name=tally.restored_from_name,
            day_file_names_undecoded=tally.undecoded_names,
            chunks_missing_vectors=await self._count_missing_vectors(self._unchanged_ids([result])),
            mutated=result.get("mutated", False),
            scope_held=result.get("scope_held", False),
            retired_files_with_text=int(result.get("retired_with_text", False)),
            excluded_files=1 if result.get("excluded") else 0,
            relinked_files=1 if result.get("relinked") else 0,
            current_files=1 if result.get("current") else 0,
            unread_files=(result["unread"],) if "unread" in result else (),
            appended_chunk_ids=tuple(result.get("appended_chunk_ids", ())),
            appended_attribution=result.get("appended_attribution", "unverified"),
        )

    async def _hold_relinked_key(self, own_key: str) -> bool:
        """Hold the rows stored under ``own_key``, a leaf that is now a symlink (#3164).

        The key is held as stored, never resolved again: resolving it would
        hold the link's target. A key with no rows holds nothing. The hold
        waits for another task's write transaction the way the index's own
        write does, rather than being refused at once.
        """
        async with self._storage.transaction(wait=WRITER_WAIT_S):
            held = await self._storage.hold_source(Path(own_key), RELINKED_HOLD, as_stored=True)
        if held:
            logger.info(
                "Held a written source whose path no longer holds it: %s", Path(own_key).name
            )
        return held

    async def _hold_waiting(self, file_path: Path, reason: str, *, key: str | None = None) -> bool:
        """Hold ``file_path``'s rows for ``reason``, waiting out another task's writer (#3173).

        The key is ``norm_path(file_path)``, the one ``hold_source`` would
        compute, but resolved before the transaction: these holds fire when
        the path cannot be read or stat'ed, which is when a stale mount can
        make that resolve block, and it must not block holding the writer.
        Resolved after the wait, a path relinked meanwhile would hold another
        source. ``key`` is a key the caller already resolved, held as given.
        """
        if key is None:
            key = await asyncio.to_thread(norm_path, file_path)
        return await self._hold_stored_keys((key,), reason)

    async def _hold_stored_keys(self, keys: Iterable[str], reason: str) -> bool:
        """Hide every captured spelling together under the same writer wait."""
        from memtomem.storage.sqlite_backend import SqliteBackend

        held = False
        async with self._storage.transaction(wait=WRITER_WAIT_S):
            if reason == REDACTION_BLOCKED_HOLD and isinstance(self._storage, SqliteBackend):
                # An import can add a legacy key while we wait for the writer.
                keys = {
                    spelling
                    for source in keys
                    for spelling in (source, *self._storage.legacy_keys_for_hold(source))
                }
            for key in keys:
                if await self._storage.hold_source(Path(key), reason, as_stored=True):
                    held = True
        return held

    async def is_duplicate(
        self,
        text: str,
        *,
        namespace: str | None = None,
        threshold: float = 0.92,
        project_context_root: Path | None = None,
    ) -> bool:
        """Check if text is semantically similar to existing indexed content.

        ``project_context_root`` is threaded onto the always-on
        storage scope filter (ADR-0011 PR-D round 11). No in-tree
        callers today; the kwarg defaults to ``None`` (user-only by
        the always-on filter) and is positioned for forward-compat
        with project-aware dedup checks.
        """
        from memtomem.models import NamespaceFilter

        # Answered before the probe helper, which would raise ``EmbeddingError``
        # and have the ``except`` below log a spurious failure. An empty probe
        # would otherwise dense-search a meaningless vector. Keep the old answer.
        if not text or not text.strip():
            return False

        try:
            # Held, not counted: this is a probe, not an indexing run, so it
            # stays out of ``is_active`` — but it awaits the embedder, so it
            # pins the generation like every other embedder user (#2180).
            with self._generation.hold():
                # ``text`` is a *document*, not a query: embedding it as a query
                # under an asymmetric model (E5) would compare a query vector
                # against stored passages and push an exact re-add below
                # ``threshold``. Nor ``embed_texts`` directly — that is the
                # ingress path and refuses over-budget input, which the
                # ``except`` below turned into "not a duplicate" for any long
                # re-add (#2461).
                embedding = await embed_document_probe(self._embedder, text)
            ns_filter = NamespaceFilter.parse(namespace) if namespace else None
            results = await self._storage.dense_search(
                embedding,
                top_k=1,
                namespace_filter=ns_filter,
                project_context_root=project_context_root,
                probe_identity=embedder_identity(self._embedder),
            )
            return bool(results and results[0].score >= threshold)
        except Exception:
            logger.warning("is_duplicate failed; treating as non-duplicate", exc_info=True)
            return False

    def _chunk_tokenizer_fingerprint(self) -> str:
        """Tokenizer identity for the receipt policy.

        Only the *resolution* is cached. Building a whole ``TokenBudget`` per
        indexed file made every file pay a ``resolve_tokenizer`` hop, which for
        the pinned E5 identity is an ``hf_hub_download`` call — a per-file
        network attempt during a bulk index on a cold cache.

        The digest itself is re-taken every call. ``validate_budget_configuration``
        restart-guards the configured *path*, not the bytes at it, and
        ``TokenBudget`` picks up a tokenizer replaced in place because its digest
        is keyed on mtime/size. Remembering one fingerprint for the engine's
        lifetime would let the receipt policy keep matching while the chunker had
        already started producing different chunks. ``tokenizer_fingerprint``
        re-reads only when that metadata moves, so the steady-state cost is a
        ``stat``.
        """
        if not self._config.hard_max_chunk_tokens:
            return "legacy"
        from memtomem.chunking.bounded import tokenizer_fingerprint
        from memtomem.embedding.profiles import resolve_tokenizer

        if self._chunk_tokenizer_path is None:
            self._chunk_tokenizer_path = resolve_tokenizer(self._config.chunk_tokenizer_path)
        return tokenizer_fingerprint(self._chunk_tokenizer_path)

    async def _source_unchanged(self, file_path: Path, content: str) -> bool:
        """Whether *file_path* still holds exactly *content*.

        External writers do not hold our advisory lock, so a generation can be
        superseded mid-index and must not be treated as current. The read runs
        off the event loop, so callers must NOT be inside
        ``storage.transaction()`` — that span is owned by a single task and
        yielding inside it lets another task find the connection taken. The
        in-transaction supersede check therefore reads synchronously on purpose.

        The reread is by path with no ``expected`` stat, unbound on every
        filesystem (:func:`_source_still_holds`): a content comparison, not the
        read that produced ``content``.
        """
        return await asyncio.to_thread(_source_still_holds, file_path, content)

    def _canonical_namespace(self, namespace: str | None) -> str:
        """The spelling a namespace has once stored.

        ``None`` is the untagged carve-out, which the chunk model persists as
        ``UNTAGGED_NAMESPACE``. Comparing a resolver answer against a stored
        value without this would read a file that never moved as a move
        (``None`` vs ``"default"`` are the same state by two names). Mapping
        ``None`` to ``namespace.default_namespace`` instead reported every
        untagged file as moved to ``""`` when that setting is empty (#2738).
        """
        return stored_namespace(namespace)

    async def _namespace_decision(
        self,
        file_path: Path,
        explicit_ns: str | None = None,
        *,
        source_key: str | None = None,
        resolved_roots: frozenset[Path] | None = None,
        force: bool = False,
        reassign: bool = False,
        new_source_namespace: str | None = None,
        aliases: Mapping[str, StoredSpelling] | None = None,
    ) -> NamespaceDecision:
        """Resolve ``file_path``'s namespace and record why (issue #2061).

        | caller | stored rows | outcome |
        |---|---|---|
        | explicit namespace | any | that namespace |
        | plain or ``force`` | one, unanimous | preserved |
        | plain or ``force`` | none, day-file name decodes | the name's namespace (ADR-0043) |
        | plain or ``force`` | none | ``new_source_namespace`` if given, else rules → auto_ns → default |
        | incremental (no force or rebuild) | several | rules — only the *changed* chunks move, which is the pre-existing ADR-0032 ambiguity |
        | ``force`` or Unicode rebuild | several | refused (:class:`NamespaceMixedUnderForceError`) — rewriting *every* row would collapse the namespaces |
        | ``reassign`` | any | rules, deliberately overwriting what is stored |

        ``new_source_namespace`` is the session-inheritance slot (#2104). A
        caller whose writes are bound to a context namespace — an MCP agent
        session, a ``mem_ns_set`` current namespace — passes it *here* rather
        than as ``explicit_ns``, and it reaches only sources with no stored
        rows. That keeps the #2004 contract for new content while stopping a
        bulk re-index from restamping files the session never wrote: an
        explicit namespace is a caller naming a target for *this* call, a
        bound one is ambient context, and only the first may move rows.

        The stored lookup runs on every path, ``reassign`` included: the old
        namespace is what the move summary and the system-namespace warning
        report, so reassigning without reading it first would move rows and
        be unable to say from where.

        Raises:
            NamespaceResolutionError: the stored lookup could not answer.
                Failing is deliberate: falling back to rule resolution on a
                transient read error performs exactly the silent namespace
                move preservation exists to prevent. Retryable — the watcher
                re-queues rather than dropping.
        """
        if explicit_ns is not None:
            return NamespaceDecision(target=explicit_ns, reason="explicit")
        from memtomem.storage import sqlite_helpers
        from memtomem.storage.sqlite_backend import SqliteBackend

        try:
            # Indexing supplies the pre-read snapshot. A preview needs the same
            # key and namespace set before a caller pins an explicit namespace.
            if (
                source_key is None
                and sqlite_helpers.FOLDS_UNICODE_FORMS
                and isinstance(self._storage, SqliteBackend)
            ):
                source_key = norm_path(file_path)
                aliases = await self._storage.source_alias_snapshot(source_key)
            source = file_path if source_key is None else Path(source_key)
            stored = tuple(
                await self._storage.namespaces_for_source(source, as_stored=source_key is not None)
            )
            if aliases:
                alias_namespaces = {
                    row[2] for spelling in aliases.values() for row in spelling.rows
                }
                stored = tuple(sorted(set(stored) | alias_namespaces))
        except Exception as exc:
            raise NamespaceResolutionError(
                f"could not read the stored namespace for {file_path}: {exc}"
            ) from exc
        ruled, rule_directed = self._resolve_namespace_directed(
            file_path, None, resolved_roots=resolved_roots
        )

        if reassign:
            moved = bool(stored) and any(
                self._canonical_namespace(s) != self._canonical_namespace(ruled) for s in stored
            )
            return NamespaceDecision(
                target=ruled, stored=stored, reason="reassigned" if moved else "resolved"
            )

        if len(stored) == 1:
            # A re-index carrying no caller intent must not move a file out
            # of the namespace it is already stored under — ``force`` no
            # longer exempts itself from that (#2061): it means "re-embed
            # everything", never "re-namespace everything". Only a
            # *unanimous* stored namespace is preserved; a file holding
            # several is the ambiguity #2005 is about, and there is no
            # per-line provenance to split it by.
            #
            # Normalise the untagged carve-out back to ``None`` (``_carve_out``):
            # returning the stored spelling would make this resolver answer
            # ``None`` before a file is written and "default" after.
            target = self._carve_out(stored[0])
            # "Against the rules" requires a rule to have spoken. Without
            # ``rule_directed`` a stock config — no rules, no auto_ns — would
            # report every non-default file as one the rules disagree with,
            # and hand its owner a command that reassigns it (#2061).
            overruled = rule_directed and self._canonical_namespace(
                target
            ) != self._canonical_namespace(ruled)
            reason: NamespaceDecisionReason = (
                "preserved_against_rules" if overruled else "preserved"
            )
            return NamespaceDecision(target=target, stored=stored, reason=reason)

        # A Unicode rebuild rewrites every current chunk even on a plain pass.
        if len(stored) > 1 and (force or aliases):
            return NamespaceDecision(target=ruled, stored=stored, reason="mixed_force_refused")

        if not stored:
            return self._unstored_namespace_decision(file_path, ruled, new_source_namespace)

        # An incremental pass writes only the changed chunks.
        return NamespaceDecision(target=ruled, stored=stored, reason="resolved")

    def _unstored_namespace_decision(
        self, file_path: Path, ruled: str | None, new_source_namespace: str | None = None
    ) -> NamespaceDecision:
        """:meth:`_namespace_decision` for a source with no stored rows.

        ``ruled`` is the path rules' answer. Synchronous and storage-free, so
        ``mm memory doctor`` can ask it what a rebuild would decide
        (:meth:`rebuild_namespace_for`).
        """
        # A source the store has never seen, or one whose database is gone:
        # a day file's name still says which namespace it was written for
        # (ADR-0043). Above the session binding, so ``mem_index`` in a bound
        # session rebuilds a tree into the namespaces it was written in;
        # below stored rows, so a file whose rows were moved keeps the move.
        from memtomem.memory_scope import day_file_declaration

        declared, shaped = day_file_declaration(file_path)
        if declared is not None:
            return NamespaceDecision(target=self._carve_out(declared), reason="declared_by_name")

        if new_source_namespace is not None:
            # The only place a bound namespace applies: a source the store has
            # never seen. Deliberately *below* the preserved and mixed-force
            # branches, so binding can neither move an indexed file nor slip
            # past the refusal a mixed file earns (#2104).
            return NamespaceDecision(
                target=new_source_namespace, reason="bound_new_source", undecoded_name=shaped
            )

        return NamespaceDecision(target=ruled, reason="resolved", undecoded_name=shaped)

    def rebuild_namespace_for(
        self, file_path: Path, *, resolved_roots: frozenset[Path] | None = None
    ) -> str:
        """The namespace ``file_path``'s chunks get from an index pass into an empty database.

        As stored: the untagged carve-out is its stored spelling. No caller
        namespace and no session binding is assumed. ``file_path`` is the
        resolved path a pass decides on (:func:`_decision_path`).
        """
        ruled, _ = self._resolve_namespace_directed(file_path, None, resolved_roots=resolved_roots)
        return self._canonical_namespace(self._unstored_namespace_decision(file_path, ruled).target)

    def _carve_out(self, namespace: str) -> str | None:
        """``namespace`` as the resolver answers it: ``None`` for the untagged default.

        With the configured default at "default", ``_resolve_namespace`` answers
        ``None`` and the chunk model stores the literal "default" — one state by
        two names. A decision returning the literal would make the preview and
        the ``/api/index`` echo disagree about a file that never moved.
        """
        if namespace == "default" and self._ns_config.default_namespace == "default":
            return None
        return namespace

    async def namespace_decision_for(
        self,
        file_path: Path,
        explicit_ns: str | None = None,
        *,
        force: bool = False,
        reassign: bool = False,
        new_source_namespace: str | None = None,
    ) -> NamespaceDecision:
        """Public form of :meth:`_namespace_decision`.

        For callers that pin the namespace explicitly on a forced re-index
        (the web chunk-delete path). Pinning is what makes the pin *bypass*
        the multi-namespace refusal — an explicit namespace is caller intent
        and always wins — so a caller that pins has to ask for the reason, not
        just the value, or it silently reintroduces the collapse the refusal
        exists to prevent (#2061).
        """
        _reject_reassign_with_explicit_ns(explicit_ns, reassign, new_source_namespace)
        return await self._namespace_decision(
            file_path,
            explicit_ns,
            force=force,
            reassign=reassign,
            new_source_namespace=new_source_namespace,
        )

    async def effective_namespace_for(
        self,
        file_path: Path,
        explicit_ns: str | None = None,
        *,
        force: bool = False,
        reassign: bool = False,
        new_source_namespace: str | None = None,
    ) -> str | None:
        """The namespace ``index_file`` will stamp on ``file_path``'s chunks.

        The single answer to that question (issue #2005). Three callers need
        it and they must not disagree: ``_index_file`` itself, the add
        surfaces' mixed-namespace guard — which would otherwise refuse
        writes the indexer would have handled safely — and the
        ``resolved_namespaces`` echo, which would otherwise report a
        namespace the write did not use.

        ``None`` is the untagged carve-out (see ``_resolve_namespace``), not
        "unknown". See :meth:`_namespace_decision` for the full table and for
        the structured form the reporting surfaces read. This method answers
        the value only — including for the ``force`` + multi-namespace file
        the write refuses, so previews stay non-raising.

        Raises:
            NamespaceResolutionError: the stored lookup could not answer
                (retryable).
        """
        _reject_reassign_with_explicit_ns(explicit_ns, reassign, new_source_namespace)
        decision = await self._namespace_decision(
            file_path,
            explicit_ns,
            force=force,
            reassign=reassign,
            new_source_namespace=new_source_namespace,
        )
        return decision.target

    def _resolve_namespace(self, file_path: Path, explicit_ns: str | None) -> str | None:
        """Determine the namespace for a file.

        Priority: explicit parameter > policy rules (first valid match) >
        auto_ns (folder-based) > default_namespace. A derived candidate the
        write gate refuses is skipped (see :meth:`_addressable`). Returns None only if
        default_namespace is "default" and nothing else matched (preserves
        backward compat — chunks without namespace stay untagged).
        """
        return self._resolve_namespace_directed(file_path, explicit_ns)[0]

    def _resolve_namespace_directed(
        self,
        file_path: Path,
        explicit_ns: str | None,
        *,
        resolved_roots: frozenset[Path] | None = None,
    ) -> tuple[str | None, bool]:
        """:meth:`_resolve_namespace`, plus whether anything *chose* the answer.

        The flag is false when resolution fell through to the configured
        default because no rule matched and no folder derivation applied.
        That distinction is what keeps the "#2061" preservation advisory
        honest: a file sitting in a namespace the config never mentions has
        not had a rule overruled by preservation, so telling its owner that
        "current rules would assign differently" would be false — and, for an
        ``agent-runtime:`` file under stock config, it would be advice to run
        the very reassignment that #2061 was filed about.
        """
        if explicit_ns is not None:
            return explicit_ns, True

        if self._ns_rule_specs:
            candidate = file_path.as_posix().lower().lstrip("/")
            for i, (spec, rule) in enumerate(self._ns_rule_specs):
                if not spec.match_file(candidate):
                    continue
                ns = self._format_namespace(rule.namespace, file_path, rule_index=i)
                if ns is not None and self._addressable(ns, f"namespace rule #{i}"):
                    return ns, True

        if self._ns_config.enable_auto_ns:
            # Derive namespace from the immediate parent folder name,
            # but skip if the file sits at the root of any index root
            # (otherwise the root folder name becomes the namespace).
            # ADR-0011: include project_memory_dirs so a file at the root
            # of a registered project_shared dir does not pick up the
            # ``memories`` literal as its namespace.
            parent = file_path.parent
            if resolved_roots is None:
                parent = parent.resolve()
                resolved_roots = frozenset(
                    resolve_path(Path(d).expanduser()) for d in self._config.all_index_roots()
                )
            # A walk may reach a root under another case spelling (#2499).
            if parent not in resolved_roots and not any(
                root_relative_path(str(parent), str(root)) == "" for root in resolved_roots
            ):
                name = parent.name
                if name and name not in (".", "") and self._addressable(name, "enable_auto_ns"):
                    return name, True

        default = self._ns_config.default_namespace
        if (
            default
            and default != "default"
            and self._addressable(default, "namespace.default_namespace")
        ):
            return default, False

        return None, False

    def _addressable(self, namespace: str, source: str) -> bool:
        """True when a derived *namespace* passes the write gate (#2946).

        Rules, ``enable_auto_ns`` and ``default_namespace`` build names from
        folder names and config text, so they can produce what
        :func:`validate_writable_namespace` refuses on caller input: a comma,
        a ``*``, ``!system``, a blank name, a bad ``agent-runtime:`` name.
        Resolution skips such a candidate and falls through to the next one,
        as it already does for a placeholder that expands to nothing. The
        refusal is logged once per (source, name).
        """
        try:
            validate_writable_namespace(namespace)
        except InvalidNameError as exc:
            key = (source, namespace)
            if key not in self._warned_unaddressable_ns:
                self._warned_unaddressable_ns.add(key)
                logger.warning("%s skipped: %s", source, exc)
            return False
        return True

    def _format_namespace(self, template: str, file_path: Path, *, rule_index: int) -> str | None:
        """Substitute ``{parent}`` and ``{ancestor:N}`` in a namespace template.

        ``{parent}`` resolves to the file's immediate parent folder name;
        ``{ancestor:N}`` resolves to the folder ``N`` levels above the
        immediate parent (``N=0`` is equivalent to ``{parent}``). Returns
        ``None`` when a placeholder would expand to an empty string (root
        of filesystem) or ``N`` exceeds the available ancestors, so the
        caller can fall through to the next rule. Logs once per rule index
        to surface skips without flooding.
        """
        import string as _string

        parts: list[str] = []
        for literal, field_name, spec, _conv in _string.Formatter().parse(template):
            parts.append(literal)
            if field_name is None:
                continue
            if field_name == "parent":
                name = file_path.parent.name
                reason = "parent name empty"
                index = 0
            elif field_name == "ancestor":
                # Config validator already enforced spec is a non-negative int.
                index = int(spec) if spec else 0
                try:
                    name = file_path.parents[index].name
                except IndexError:
                    name = ""
                reason = f"ancestor:{index} out of range"
            else:
                # Unknown placeholder — validator rejects these at load time,
                # so this branch is defensive only.
                return None
            if not name:
                if rule_index not in self._warned_empty_parent_rules:
                    self._warned_empty_parent_rules.add(rule_index)
                    logger.warning(
                        "namespace rule #%d skipped for %s: %s",
                        rule_index,
                        file_path,
                        reason,
                    )
                return None
            parts.append(name)
        return "".join(parts)

    def _containing_index_root(self, path: Path) -> Path | None:
        """Return the *most-specific* resolved index root containing *path*.

        Covers user-tier ``memory_dirs`` and project-tier
        ``project_memory_dirs`` (ADR-0011). When roots are nested
        (``~/mem`` and ``~/mem/project``), the longest-prefix match wins —
        so the unmount brake in :meth:`_delete_missing_source` checks the
        nested root that actually vanished rather than a surviving parent
        that would mask it. Returns ``None`` when *path* is outside every
        root.
        """
        best: Path | None = None
        target = str(path)
        for d in self._config.all_index_roots():
            root = resolve_path(Path(d).expanduser())
            if (best is None or len(root.parts) > len(best.parts)) and root_relative_path(
                target, str(root)
            ) is not None:
                best = root
        return best

    def _is_within_memory_dirs(self, path: Path) -> bool:
        """Check that *path* is within at least one configured index root.

        Method name kept for backward compatibility with callers; the
        semantic is "any registered index root".
        """
        return self._containing_index_root(path) is not None

    async def _hold_blocked_source(self, path: Path, exc: PrivacyRejection) -> None:
        """Hide the chunks a now-refused file already had (#2629).

        The guard refuses the file's current content, so its stored chunks
        describe an older version, including text deleted in the same edit.
        Serving them would answer from content the file no longer holds. They
        are held, not deleted: the hold lifts on the next clean index pass.
        A file with no chunks gets no hold row.

        A failed hold must not mask the refusal, so it is recorded on *exc*
        for the caller to retry rather than raised.
        """
        try:
            held = await self._hold_waiting(path, REDACTION_BLOCKED_HOLD, key=exc.source_key)
        except Exception as hold_exc:
            exc.mark_unheld()
            logger.error(
                "Could not hold indexed chunks of redaction-blocked source %s: %s",
                path.name,
                hold_exc,
            )
            return
        exc.held = True
        if held:
            logger.warning(
                "Source blocked by redaction guard; holding its indexed chunks: %s", path.name
            )

    async def _delete_missing_source(
        self,
        file_path: Path,
        *,
        path_scope: PathScope = "configured",
        absent: bool = True,
        key: str | None = None,
    ) -> IndexFileResult:
        """Hold chunks for a source whose absence cannot prove deletion.

        The path may have been deleted or its mount may be unavailable. This
        applies equally to configured and explicit indexing scopes (#2498).
        ``path_scope`` remains for the public single-file/bulk call chain;
        absence no longer changes policy by scope.

        A source that is ``absent`` (nothing at the path) under
        ``retain_missing_dirs`` is shown instead: its chunks are the archive
        the user asked to keep (#2833). A path that now holds a directory is
        not absent and is held as before.

        ``key`` is the stored key of a source the caller already knows
        (``written_source``, #3320, or the one a pass took before its ``stat``,
        #3844): it is judged and held as given, where the default resolves
        ``file_path``, which a path relinked since would answer for another
        source.
        """
        if absent and self._config.retain_missing_dirs:
            if key is None:
                retained = await asyncio.to_thread(self._retained_key, file_path)
            else:
                retained = await asyncio.to_thread(self._retained_stored_key, key)
            if retained is not None:
                async with self._storage.transaction(wait=WRITER_WAIT_S):
                    shown = await self._storage.release_absence_hold(retained)
                return {
                    "total": 0,
                    "indexed": 0,
                    "skipped": 0,
                    "deleted": 0,
                    "errors": [],
                    "mutated": shown,
                }
        held = await self._hold_waiting(file_path, "source_missing", key=key)
        if held:
            logger.warning("Source unavailable; holding indexed chunks: %s", file_path)
        return {
            "total": 0,
            "indexed": 0,
            "skipped": 0,
            "deleted": 0,
            "errors": [],
            "mutated": held,
        }

    def _retained_stored_key(self, key: str) -> str | None:
        """``key`` if it is genuinely absent and a retain dir keeps it, else ``None``.

        A dangling symlink at ``key`` is a file replaced by a link rather than a
        vanished file, so it is held instead of released as an archive
        (#2904, #3937).
        """
        try:
            if Path(key).is_symlink():
                return None
        except (OSError, ValueError):
            return None
        return key if RetainRule.prepare(self._config).retains_key(key) else None

    def _retained_key(self, file_path: Path) -> str | None:
        """The stored key of ``file_path`` if a retain dir keeps it, else ``None``.

        Normalized once and judged on that key, so the key released is the one
        that passed: a parent swapped for a symlink between two resolutions
        could otherwise release a key outside every retain dir.
        """
        key = norm_path(file_path)
        return self._retained_stored_key(key)

    async def _extract_entities_for(self, chunks: Sequence[Chunk]) -> int:
        """Rewrite ``chunk_entities`` for chunks whose content was just written.

        Thin delegate to :func:`~memtomem.tools.entity_sync.sync_entities_for_chunks`,
        which carries the contract and the reasoning. Kept as a method because the
        engine is where the config knob lives and because ``_index_file`` calls it
        from inside the chunk-write transaction, so entities and their chunk commit
        together or not at all.

        Only ``diff_result.to_upsert`` belongs here. The ``unchanged`` and
        ``metadata_only`` buckets keep their stored content, so their entities are
        still accurate — and, since ``mutated`` is already true whenever
        ``to_upsert`` is non-empty, confining extraction to that bucket means the
        callers' existing cache-invalidation contract still covers every entity
        write.
        """
        return await sync_entities_for_chunks(
            self._storage, chunks, enabled=self._config.extract_entities
        )

    async def _stored_chunk_state(
        self, source_keys: tuple[str, ...]
    ) -> dict[str, tuple[str, tuple[str, ...], tuple[str, ...], int | None, int | None, str]]:
        """Read captured spellings verbatim, preferring destination IDs on equal content."""
        state = {}
        for key in source_keys:
            state.update(await self._storage.get_chunk_index_state(Path(key), as_stored=True))
        return state

    async def _summary_coverage_to_carry(
        self,
        source_keys: tuple[str, ...],
        decision_path: Path,
        existing_state: Mapping[str, object],
        diff_result: DiffResult,
    ) -> list[UUID]:
        """The originals a re-minted agent summary covers, read before its delete (#2808).

        ``consolidated_into`` edges are the marker ``mem_consolidate`` reads, and
        they cascade with the chunk they point at. Editing a summary changes its
        text, so the diff gives it a new id and the edges would go with the old
        one. Each summary has a file of its own, so the file's chunk after the
        re-index is the same summary — but only when that is unambiguous: the
        file is named like one :func:`consolidation_file_name` writes, and it held
        exactly one stored chunk, which this re-index deletes. A file stored as
        more than one chunk — a second entry appended to it, or a summary already
        split — carries nothing, so deleting the summary beside a surviving entry
        relists its originals rather than covering them with unrelated text. (A
        short entry that merged into the summary's chunk is part of that chunk,
        and the edges already pointed at it.)

        *existing_state* is the snapshot the diff was computed from, read before
        the embedding. Called inside the write transaction, this reads the
        file's rows again through the writer: a writer that does not take the
        file's lock, such as a bundle import, can add a row in between, and a
        carry judged on the old snapshot would then cover unrelated text.
        """
        from memtomem.memory_scope import is_consolidation_summary_file

        if len(existing_state) != 1 or not is_consolidation_summary_file(decision_path):
            return []
        deleted = set(diff_result.to_delete)
        (only,) = existing_state
        if UUID(only) not in deleted:
            return []
        current = await self._stored_chunk_state(source_keys)
        if set(current) != {only}:
            return []
        sources = await self._storage.get_consolidation_sources(list(deleted))
        return [sid for sid in sources if sid not in deleted]

    async def _carry_summary_coverage(
        self,
        file_path: Path,
        new_chunks: Sequence[Chunk],
        kept: Sequence[Chunk],
        persisted_upserts: Sequence[Chunk],
        sources: Sequence[UUID],
    ) -> None:
        """Re-link *sources* to the file's first stored chunk, as the apply links its first.

        Called inside the chunk-write transaction, after the upserts: an upsert
        the store ignored has no row, so the target is the first chunk in file
        order that is either kept or was written.
        """
        stored = {c.id for c in kept} | {c.id for c in persisted_upserts}
        target = next((c.id for c in new_chunks if c.id in stored), None)
        if target is None:
            logger.warning(
                "summary %s left no stored chunk; %d original(s) lose consolidation coverage",
                digest(str(file_path))[:12],
                len(sources),
            )
            return
        candidates = [sid for sid in sources if sid != target]
        linked = await self._storage.carry_consolidation_edges(candidates, target)
        if linked < len(candidates):
            logger.warning(
                "summary %s: %d of %d original(s) already had another edge to its new "
                "chunk and keep it instead of consolidation coverage",
                digest(str(file_path))[:12],
                len(candidates) - linked,
                len(candidates),
            )

    async def _index_file(
        self,
        file_path: Path,
        force: bool,
        namespace: str | None = None,
        *,
        on_chunk_progress: Callable[[int, int], None] | None = None,
        force_unsafe: bool = False,
        ingress_guarded: bool = False,
        valve_text: str | None = None,
        path_scope: PathScope = "configured",
        embed_semaphore: asyncio.Semaphore | None = None,
        reassign_namespaces: bool = False,
        new_source_namespace: str | None = None,
        walk_root: Path | None = None,
        index_roots: IndexRoots | None = None,
        leaf_key: str | None = None,
        purge_key: str | None = None,
        relink_key: str | None = None,
        append_region: AppendRegion | None = None,
        written_source: WrittenSource | None = None,
        opened: IO[bytes] | None = None,
        read_key: str | None = None,
        aliases: dict[str, StoredSpelling] | None = None,
        on_mutation: Callable[[], None] | None = None,
        missing_only: bool = False,
    ) -> IndexFileResult:
        # ``read_key`` is the source's key as ``_index_file_locked`` took it,
        # before the ``stat`` below: where ``stat`` or the read cannot open the
        # source, a key resolved only then, or after the ``stat``, would name the
        # target of a link put there since (#3844, #3937).
        #
        # ``opened`` is the descriptor of the file ``written_source`` names,
        # already checked to be that file (``_index_file_locked``, #3320). With
        # it, the stat and the read below come off the descriptor, the pass is
        # judged under ``written_source.source_path``, and every hold is keyed
        # by ``written_key``: ``file_path`` is not resolved again for any of them.
        written_key = None if written_source is None else written_source.key
        hold_key = written_key if read_key is None else read_key
        if leaf_key is None:  # Direct calls without the locking wrapper.
            leaf_key = own_leaf_key(file_path) if written_key is None else written_key

        # Return shape: total/indexed/skipped/deleted (ints), errors (list[str]),
        # new_chunk_ids (list[UUID]), and resolved_namespace (str | None) when
        # at least one chunk was successfully upserted. Early/no-write paths
        # may omit the optional keys — consumers must tolerate their absence.

        # A caller that wrote this file asks, under the locks, whether the leaf
        # is still its regular file. Before the stat, so a dangling link or a
        # link to a directory is held too, and before the exclude guard, so a
        # relinked file is held rather than purged (#3164).
        if relink_key is not None and _leaf_relinked(relink_key, file_path):
            held = await self._hold_relinked_key(relink_key)
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": 0,
                "errors": [],
                "mutated": held,
                "relinked": True,
            }

        # Existence check FIRST — before the exclude guard. A source that is
        # missing must be held even if newly excluded, so old chunks cannot
        # remain searchable. ``stat`` reads
        # only metadata (no content), so statting an excluded file first is
        # safe — its content is still never read below. (#1566)
        try:
            stat_result = file_path.stat() if opened is None else os.fstat(opened.fileno())
        except (FileNotFoundError, NotADirectoryError):
            # File deleted/renamed away (NotADirectoryError: a parent component
            # was replaced by a file, so the path cannot exist) — purge its
            # stale chunks instead of a silent no-op.
            return await self._delete_missing_source(file_path, path_scope=path_scope, key=hold_key)
        except OSError as exc:
            if missing_only:
                raise _unverified_missing_without_file_lock(file_path) from exc
            held = await self._hold_waiting(file_path, f"stat_error:{exc.errno}", key=hold_key)
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": 0,
                "errors": [],
                "mutated": held,
            }

        if missing_only:
            # Entered without the adjacent flock because the parent directory
            # was gone; a concurrent writer recreated it before stat ran, so
            # refuse and let the caller retry under L2 (#4296).
            raise _present_without_file_lock(file_path)

        mismatch = getattr(self._storage, "embedding_mismatch", None)
        if isinstance(mismatch, dict):
            config_fix = embedding_mismatch_config_fix(mismatch)
            fix = (
                f"To fix it, {config_fix}."
                if config_fix
                else "Run 'mm embedding-reset --mode apply-current', then "
                "'mm index --force <path>' (or mem_index(force=true))."
            )
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": 0,
                "errors": [
                    "Embedding configuration differs from stored vectors; indexing is "
                    f"disabled. {fix}"
                ],
            }

        # The path exists but is no longer a regular file (replaced by a
        # directory or special file) — gone *as an indexable source*, so purge
        # its stale chunks. Checked from the stat result (no extra syscall, no
        # content read) and BEFORE the exclude guard, so an excluded file that
        # was swapped for a same-named directory is still cleaned up. (#1566)
        if not stat_module.S_ISREG(stat_result.st_mode):
            # Never follow a link put in place of the directory after stat.
            async with self._storage.transaction(wait=WRITER_WAIT_S):
                deleted = await self._storage.delete_by_source(Path(leaf_key), as_stored=True)
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": deleted,
                "errors": [],
                "mutated": deleted > 0,
            }

        # Primary exclude guard — every caller (index_file, _index_path_inner
        # after _discover_files, index_path_stream single-file branch) funnels
        # through here, so a single check closes all entry points including
        # ones added later. ``_discover_files`` still filters upstream for
        # directory walks, but this guard ensures single-file callers like
        # ``index_path_stream(file)`` cannot smuggle credentials or noise. Only
        # *indexing* (adding content) is gated here; the missing-file delete
        # above runs regardless.
        # ``walk_root`` is set only by a directory walk, so a walked file is
        # judged by the bound discovery used; every other caller gets the
        # enclosing-repository bound (#2486).
        # A walk passes its memo of the roots (#2966); it is used only while
        # the configured roots are still the ones it memoised, so a root added
        # or removed mid-walk is honoured here exactly as without the memo.
        user_spec = self._get_user_exclude_spec()
        current_roots = self._config.all_index_roots()
        guard_roots = (
            index_roots
            if index_roots is not None and tuple(current_roots) == index_roots.dirs
            else IndexRoots(current_roots)
        )
        # Exclusion must precede the read. Judge all layers on one path,
        # then check it against the read below or before skipping/purging.
        guard_path = (
            resolve_path(file_path) if written_source is None else written_source.source_path
        )
        if _path_is_excluded(
            file_path, guard_roots, user_spec, walk_root=walk_root, decision_path=guard_path
        ):
            _require_same_source(file_path, fold_path_form(str(guard_path)))
            if purge_key is None:
                logger.debug("Skipping excluded file %s", file_path)
                return {
                    "total": 0,
                    "indexed": 0,
                    "skipped": 0,
                    "deleted": 0,
                    "errors": [],
                    "excluded": True,
                }
            logger.debug("Skipping excluded file %s", file_path)
            # The caller replaced this file, so its stored chunks describe bytes
            # that are gone (#3158). Delete by the key captured before the locks:
            # ``file_path`` may have become a link since, and a delete without
            # ``as_stored`` would resolve it to the link's target. Like the chunk
            # write, it waits out another task's write transaction instead of
            # being refused at once and leaving those chunks searchable (#3171).
            async with self._storage.transaction(wait=WRITER_WAIT_S):
                if written_source is None:
                    # ``purge_key`` was captured before ``work_path`` resolved
                    # ``file_path``, and the leaf can be restored while this
                    # waits for the writer. If it was linked to an excluded
                    # target, the verdict above judged that target rather than
                    # ``purge_key`` (#4181), so check right before the delete.
                    _require_same_source(Path(purge_key), fold_path_form(str(guard_path)))
                deleted = await self._storage.delete_by_source(Path(purge_key), as_stored=True)
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": deleted,
                "errors": [],
                "mutated": deleted > 0,
                "excluded": True,
            }

        if stat_result.st_size > _MAX_INDEX_FILE_BYTES:
            return _too_large_result(file_path, stat_result.st_size)

        # Universal newlines, deliberately: both reads below decode through
        # ``indexer_text``, which yields what ``read_text`` would. Every reader
        # downstream is *specified* over that text, and says so:
        # ``indexing/redaction_exemption.indexer_text`` calls that parity
        # structural rather than a second implementation of the translation
        # (#2310), and ``chunking/markdown._FRONT_MATTER_RE`` is this repo's
        # definition of frontmatter. Keeping ``\r`` in the text would make
        # every one of them silently stop matching: a
        # CRLF-authored note loses its tags, its validity window and its
        # ``redaction:`` declaration, a lone-CR source desynchronises the
        # ``\n``-built line table in ``chunking/bounded``, and every CRLF file
        # changes content hash at once. Byte fidelity, where a caller needs it,
        # is that caller's job — see ``indexer_text`` for the one that has it.
        read_started = time.monotonic()
        try:
            if opened is None:
                content = _decoded_source(
                    _read_source_bytes(file_path, expected=stat_result, bound_to=guard_path),
                    file_path.name,
                )
            else:
                content = _opened_text(opened, file_path.name)
        except _SourceTooLarge as exc:
            # Grown past the limit since the ``stat``.
            return _too_large_result(file_path, exc.size)
        except (FileNotFoundError, NotADirectoryError):
            # Unlinked between stat and read (TOCTOU). (#1566)
            return await self._delete_missing_source(file_path, path_scope=path_scope, key=hold_key)
        except _SourceNotRegular:
            # Replaced since the ``stat`` by a directory, a pipe or a device,
            # or by a link to one. Held rather than deleted, under ``hold_key``;
            # the next pass's ``stat`` judges what stands there. Something is at
            # the path, so a retain dir does not show it as an archive (#2833).
            return await self._delete_missing_source(
                file_path, path_scope=path_scope, absent=False, key=hold_key
            )
        except OSError as exc:
            held = await self._hold_waiting(file_path, f"read_error:{exc.errno}", key=hold_key)
            message = f"{file_path.name}: cannot be read ({exc.strerror or type(exc).__name__})"
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": 0,
                "errors": [],
                "unread": message,
                "mutated": held,
            }

        # One resolution of the path just read, taken before any ``await``. It
        # gives both this pass's key for the source (what ``norm_path`` returns,
        # fallback included) and the path the gate judges under, so those two
        # cannot name different files (#3290), and the chunker decides whether
        # the file is under a read-only root on it (#3306). The reads and writes below
        # either use the key as stored or are checked against it by
        # ``_require_same_source``: resolved again after an ``await``, a path
        # relinked meanwhile names another source (#3173, #3180). The chunks
        # are stored under this key as given (#3305).
        # A written file is judged under the path its caller's preflight judged
        # it under, and keyed by it: nothing is resolved here at all (#3320).
        decision_path = (
            _decision_path(file_path) if written_source is None else written_source.source_path
        )
        source_key = fold_path_form(str(decision_path))
        folded = source_key != str(decision_path)
        # Rebuilding stored aliases requires a verifiable inode. For an NFD-only
        # source without one, the bound read still checks the resolved path and
        # the collision check below requires the NFC entry to be absent.
        expected_read = stat_result if aliases or (folded and stat_result.st_ino) else None

        def check_read_source() -> None:
            _require_same_source(file_path, source_key, expected=expected_read)
            if folded:
                _check_fold_collision(source_key, stat_result)

        if aliases or folded:
            check_read_source()
        if not _same_resolution(decision_path, guard_path):
            raise SourceRelinkedError("Source path changed after exclusion check; retry")
        # Reuse the roots resolved by exclusion. A root relinked while we
        # await the namespace lookup must not turn its name into a namespace.
        resolved_roots = (
            frozenset(guard_roots.resolve_dir(d) for d in guard_roots.dirs)
            if namespace is None and self._ns_config.enable_auto_ns
            else None
        )
        read_ms = (time.monotonic() - read_started) * 1000
        # Skip binary files (null bytes indicate non-text content)
        if "\x00" in content[:8192]:
            logger.warning("Skipping %s: appears to be a binary file", file_path.name)
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": 0,
                "errors": [f"{file_path.name}: binary file detected, skipping"],
            }

        # Adjudicate on the *canonical* path (#2076). ``classify_scope``
        # pattern-matches the path string and the two bulk paths disagree on
        # what they hand us — non-stream passes the discovered leaf as found
        # (only the root was resolved), stream passes ``resolve_path(fp)``. That
        # divergence was inert while every bypass needed an explicit
        # ``force_unsafe``; a file-declared exemption makes the scope decision
        # load-bearing on its own, so a user-dir symlink pointing at a
        # ``project_shared`` note must not be adjudicated as ``user``, and an
        # ``.md`` alias to a non-Markdown target must not claim a Markdown
        # frontmatter declaration. ``decision_path`` is the resolution this
        # pass's key was taken from, above; the scope and manifest lookups
        # below take it as given and resolve nothing again.
        if self._registry.get(decision_path.suffix) is None:
            return {"total": 0, "indexed": 0, "skipped": 0, "deleted": 0, "errors": []}

        # ADR-0006 Axes A.3/B.2 — secret-redaction trust boundary. Every index
        # runs it over the whole file: bulk, watcher, single file, and the
        # re-index a memory tool performs after its write. Resolve scope first
        # (needed both here and by ``_apply_scope`` below) so a ``force_unsafe``
        # index of a ``project_shared`` file is hard-refused, then scan the raw
        # content before any chunk/embed/store work. The memory tools used to
        # skip this because their ingress had scanned the text they wrote; the
        # rest of the file was then stored unscanned. Their preflight
        # (``preflight_mutation``) now refuses a file that may not be indexed
        # before they write, so judging the whole result here re-litigates
        # nothing a clean file did not already pass.
        #
        # A file may also declare its own exemption in frontmatter (#2076,
        # ADR-0006 Axis E.5). Unlike ``force_unsafe`` — which no surface can
        # pass to the watcher, the debounce drain, or ``mem_index`` — the
        # declaration travels with the content the gate already reads, so it
        # reaches every surface at once. The guard still decides: it honours
        # the declaration only for label-shaped hits, and hard-refuses it for
        # ``project_shared`` exactly as it does the valve.
        scope_val, project_root, declared, projection = self._gate_inputs(decision_path, content)
        if force_unsafe and ingress_guarded and valve_text is None:
            # A memory tool's valve must say which bytes it covers; without
            # that it would cover whatever else the file holds by now.
            logger.warning("force_unsafe dropped for %s: no valve_text to bind it", file_path.name)
            force_unsafe = False
        if force_unsafe and valve_text is not None and content != _read_text_view(valve_text):
            # The file is no longer the text the caller guarded and forced:
            # someone wrote after it. The valve covered that caller's bytes only.
            logger.warning(
                "force_unsafe dropped for %s: the file changed after the caller guarded it",
                file_path.name,
            )
            force_unsafe = False
        # Verbatim storage is the caller's explicit decision in two cases: a
        # file that declares its own frontmatter exemption, and the
        # ``force_unsafe`` valve. Carried out of this block so the chunker below
        # gets the same answer the guard got.
        masking_exempt = bool(declared) or force_unsafe
        guard = privacy.enforce_write_guard(
            content if masking_exempt else projection.guard_content,
            surface="index",
            force_unsafe=force_unsafe,
            scope=scope_val,
            declared_exemption=declared,
            audit_context={"path": str(file_path)},
            count_outcome=not ingress_guarded,
        )
        exempted = guard.decision == "exempted"
        if guard.decision in ("blocked", "blocked_project_shared"):
            if ingress_guarded:
                # The ingress counted the text it wrote, not this refusal of
                # the whole file, which is new information.
                privacy.record(guard.decision, "index")
            # Never log the matched bytes — only the hit count.
            logger.warning(
                "redaction_blocked: %s (hits=%d, scope=%s)",
                file_path.name,
                len(guard.hits),
                scope_val,
            )
            raise PrivacyRejection(
                path=file_path,
                hit_count=len(guard.hits),
                scope=scope_val,
                decision=guard.decision,
                source_key=source_key,
            )
        if guard.decision not in ("pass", "bypassed", "exempted"):
            raise RuntimeError(f"unexpected enforce_write_guard decision: {guard.decision!r}")

        # ``force`` no longer skips preservation (#2061): it re-embeds, and only
        # ``reassign_namespaces`` re-resolves through the rules. This lookup runs
        # inside the per-file critical section on purpose: a bulk run's pre-write
        # prepass (issue #2018) answers for the run's *start*, and a concurrent
        # writer may have moved the file since — deciding the stamp from a
        # pre-lock answer would silently undo that write. A failure here fails
        # this file closed; the bulk flatten branches keep the retryable type in
        # ``stats.retryable_errors``. It sits ahead of the receipt gate because
        # ``namespace_target`` is part of the receipt policy: a reuse decision
        # must not be made against a namespace answer it never saw.
        from memtomem.storage.legacy_source_keys import (
            clear_rebuilt_source_state,
            preserve_rebuilt_chunks,
        )
        from memtomem.storage.sqlite_backend import SqliteBackend

        ns_decision = await self._namespace_decision(
            decision_path,
            namespace,
            aliases=aliases,
            source_key=source_key,
            resolved_roots=resolved_roots,
            force=force,
            reassign=reassign_namespaces,
            new_source_namespace=new_source_namespace,
        )

        # Only ordinary, independently guarded indexing can reuse a receipt.
        # Namespace reassignment and trusted/bypassed ingress are never reused.
        from memtomem.indexing.source_receipt import content_hash, digest, reusable

        # The source's stored scopes, read once under the lock and judged after
        # the diff below (#2923). Read here because a source held for losing
        # its scope must not take the receipt shortcut: an unchanged pass while
        # the tier was unregistered records a receipt under the new scope, and
        # reusing it would count as the clean pass that lifts the hold.
        from memtomem.indexing.scope_guard import (
            ScopeChange,
            key_spellings,
            scope_change,
            scope_change_detail,
        )
        from memtomem.storage.source_holds import SCOPE_LOST_HOLD

        #
        # Every index of an existing file reads here, so it waits out another
        # task's write transaction instead of being refused at once (#3173).
        # Writer reads below that follow it with no ``await`` in between (the
        # embedding info, the receipt lookup and a receipt hit's chunk ids,
        # and the diff state when enrichment is off) are covered by the same
        # wait. A writer access after an ``await`` needs a wait of its own.
        #
        # The reads and writes below that would otherwise resolve the path
        # again (scope rows, the receipt lookup and record, a receipt hit's
        # chunk ids, the empty-file delete, the scope-loss hold) use
        # ``source_key`` as stored (#3991).
        scope_db = (
            await self._storage._get_db_when_idle(wait=WRITER_WAIT_S)
            if isinstance(self._storage, SqliteBackend)
            else None
        )
        # A path relinked since the read is refused here, before the receipt
        # shortcut (#3173).
        _require_same_source(file_path, source_key)
        if aliases and source_key != hold_key:
            raise RetryableError("Source spelling changed during re-index. Retry the current file.")
        # An unverified NFD entry can still contain project memory. Consult it
        # for scope refusal without granting permission to hold or delete it.
        scope_keys = [*key_spellings(source_key), *(aliases or ())]
        stored_scopes = self._stored_scope_rows(scope_keys, db=scope_db)
        held_scope_lost = any(r[3] == SCOPE_LOST_HOLD for r in stored_scopes)

        # ADR-0051, read once for the receipt, the chunks and the result.
        entry_file = keeps_entry_file(decision_path, scope_val)
        # Empty policy certifies only the snapshot this pass indexed (#3426).
        # Dedup checks its bytes and rows afresh. Only a normal pass can
        # produce a policy digest that lets a later pass skip chunking.
        receipt_policy = ""
        # Hash the text directly. ``digest()`` exists for structured policy
        # payloads and pushes its argument through ``json.dumps`` first, which
        # on a whole source file is a full escape pass for no benefit.
        source_hash = content_hash(content)
        receipt_storage = self._storage if isinstance(self._storage, SqliteBackend) else None
        if (
            receipt_storage is not None
            and not force
            and not force_unsafe
            and not ingress_guarded
            and namespace is None
            and not reassign_namespaces
            and new_source_namespace is None
            and not self._config.enrich_chunk_context
            and not self._config.auto_summarize
            and not held_scope_lost
            # A receipt hit skips chunking, so it could not say which chunks
            # an append became.
            and append_region is None
        ):
            receipt_policy = digest(
                {
                    # Only for a file named like an entry file in a tier that
                    # keeps them (ADR-0051): whether the retired line counts
                    # there depends on the repository's marker, which is not in
                    # the file.
                    **({"entry_files": True} if entry_file else {}),
                    "version": 3,  # Re-chunk to populate Markdown section coordinates.
                    # Code identity. Without it a receipt hit returns before
                    # ``chunk_content`` ever runs, so a chunker fix shipped in
                    # a new release would never reach an unchanged source —
                    # previously every index pass re-chunked and ``compute_diff``
                    # caught the change. Deliberately coarse: a release bump
                    # costs one re-chunk pass, which is the safe direction.
                    "code": _memtomem_version,
                    # The version alone lets two builds that report the same
                    # one (a ``main`` checkout and the release it follows)
                    # reuse each other's receipts across a chunker change.
                    "source": _CODE_FINGERPRINT,
                    # Chunk output also depends on parsers outside memtomem,
                    # which a chunker silently falls back from when absent.
                    "chunkers": _CHUNKER_VERSIONS,
                    "indexing": self._config.model_dump(mode="python"),
                    # Not part of ``IndexingConfig`` but it changes every
                    # bounded description, so a receipt written under the
                    # other value must not let an unchanged source skip
                    # re-chunking.
                    "chunk_source_labels": self._chunk_source_labels,
                    "namespace": self._ns_config.model_dump(mode="python"),
                    "namespace_target": ns_decision.target,
                    # The whole effective projection, not just the guard input.
                    # All three fields drive stored state: ``content`` is what
                    # gets chunked, and ``redaction_count`` stamps
                    # ``source_read_only`` plus the masking note in every
                    # chunk's retrieval context — which in turn gates
                    # ``source_span_hash``. Two reviewed manifests can agree on
                    # every byte of text and differ only in how many spans they
                    # claim (a line already reading "# [REDACTED]" masks to
                    # itself), so digesting text alone let a receipt preserve
                    # writable chunks for a source that had become read-only.
                    "projection": digest(
                        {
                            "content": content_hash(projection.content),
                            "guard": content_hash(projection.guard_content),
                            "redactions": projection.redaction_count,
                        }
                    ),
                    "scope": scope_val,
                    "project": str(project_root),
                    "embedding": receipt_storage.stored_embedding_info,
                    "tokenizer": self._chunk_tokenizer_fingerprint(),
                }
            )
            reused = reusable(
                receipt_storage._get_db(),
                source_key,
                source_hash,
                receipt_policy,
                self._embedder.dimension,
            )
            if reused is not None and not aliases:
                receipt_storage.check_source_aliases(source_key, {})
                # Read with the receipt, under the scope read's wait: the
                # checks below await, and nothing may suspend between them
                # and the return, or the file could change after it was
                # judged unchanged (#3173).
                unchanged_chunk_ids = (
                    [
                        row[0]
                        for row in receipt_storage._get_db()
                        .execute(
                            "SELECT id FROM chunks WHERE source_file=? ORDER BY id",
                            (source_key,),
                        )
                        .fetchall()
                    ]
                    if self._embedder.dimension > 0
                    else []
                )
                await self._validate_source_commit(file_path)
                # Identity before the content verdict, so a relink to another
                # source reads as a relink however its bytes compare, or
                # whether they can be read at all.
                try:
                    unchanged = await self._source_unchanged(file_path, content)
                except OSError:
                    check_read_source()
                    raise
                check_read_source()
                if not unchanged:
                    raise RetryableError(
                        "Source changed during receipt validation; retry latest generation"
                    )
                logger.info(
                    "source_index receipt_hit pid=%d source=%s chunks=%d generation=%s policy=%s",
                    os.getpid(),
                    digest(str(decision_path))[:12],
                    reused,
                    source_hash[:12],
                    receipt_policy[:12],
                )
                return {
                    "total": reused,
                    "indexed": 0,
                    "skipped": reused,
                    "deleted": 0,
                    "errors": [],
                    "mutated": False,
                    "current": True,
                    "exempted": int(exempted),
                    "namespace_decision": ns_decision,
                    "namespace_written": False,
                    "unchanged_chunk_ids": unchanged_chunk_ids,
                    "source_key": source_key,
                }
        index_started = time.monotonic()
        new_chunks = self.chunk_content(
            file_path,
            content,
            exempt=masking_exempt,
            projection=projection,
            decision_path=decision_path,
            entry_file=entry_file,
        )
        chunk_ms = (time.monotonic() - index_started) * 1000

        # Apply the namespace resolved above (explicit > preserved >
        # bound-new-source > rules > auto_ns > default).
        resolved_ns = ns_decision.target
        if resolved_ns is not None and ns_decision.reason != "mixed_force_refused":
            new_chunks = self._apply_namespace(new_chunks, resolved_ns)

        # ADR-0011: tag every chunk with its resolved scope. Default
        # ``("user", None)`` for files outside any registered project
        # tier; scope-aware behavior lands in PR-C / PR-D once the read
        # / write surfaces are spec'd.
        #
        # A file whose project tier was unregistered classifies as ``user``
        # here. Its stored project rows are not rewritten that way: the check
        # after the diff below holds the source instead (#2923). Unchanged
        # chunks are not re-UPSERTed on a regular reindex, so they keep their
        # stored scope; changing it on purpose is ``mm context memory-migrate``.
        # ``scope_val`` / ``project_root`` were resolved above (just before the
        # redaction gate); reuse them here rather than re-resolving.
        if scope_val != "user" or project_root is not None:
            new_chunks = self._apply_scope(new_chunks, scope_val, project_root)

        change = scope_change(
            ((r[1], r[2]) for r in stored_scopes),
            scope_val,
            project_root,
            allow_nested_shared_escalation=True,
        )

        async def refuse_scope_change(change: ScopeChange) -> IndexFileResult:
            hold_keys = aliases or (source_key,)
            held = await self._hold_stored_keys(hold_keys, SCOPE_LOST_HOLD)
            logger.warning(
                "Refusing to re-index %s: its %s rows would become %s",
                file_path.name,
                change.stored_scope,
                change.new_scope,
            )
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": 0,
                "errors": [scope_change_detail(change, str(file_path))],
                # True only when every stored row is under a held key, so the
                # source's memory really is hidden: surfaces tell the caller so.
                "scope_held": bool(stored_scopes) and all(r[0] in hold_keys for r in stored_scopes),
                "mutated": held,
            }

        # Reconciliation can remove another spelling even without an
        # upsert. Check its ownership before the empty-file delete too.
        if aliases and change is not None:
            return await refuse_scope_change(change)

        if not new_chunks:
            # File exists but is empty / unparseable — delete stale chunks.
            # Ahead of the mixed-namespace refusal below on purpose: an
            # emptied source writes no namespace, so there is nothing to
            # collapse, and refusing here would strand its rows as
            # permanently searchable content for a file with no content.
            async with self._storage.transaction(wait=WRITER_WAIT_S):
                if aliases or folded:
                    check_read_source()
                if isinstance(self._storage, SqliteBackend):
                    self._storage.check_source_aliases(source_key, aliases or {})
                if aliases and scope_db is not None:
                    _require_unlinked_chunks(
                        scope_db, (row[0] for spelling in aliases.values() for row in spelling.rows)
                    )
                deleted = 0
                for key in aliases or (source_key,):
                    deleted += await self._storage.delete_by_source(Path(key), as_stored=True)
                if aliases and scope_db is not None:
                    clear_rebuilt_source_state(scope_db, source_key, aliases)
            return {
                "total": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": deleted,
                "errors": [],
                "mutated": deleted > 0,
                "current": True,
                "retired_with_text": entry_file
                and holds_retired_line(content)
                and bool(retired_entry_text(content)),
            }

        if ns_decision.reason == "mixed_force_refused":
            # Reached only when a namespace-bearing upsert would follow. The
            # absolute path goes to the log and stays out of the raised message:
            # the web complete event forwards bulk error strings verbatim.
            logger.error(
                "Refusing full re-index of %s: chunks span namespaces %s",
                file_path,
                ", ".join(sorted(ns_decision.stored)),
            )
            # No filename here: both bulk paths prefix the basename when they
            # flatten a per-file exception, and prefixing in two layers renders
            # ``mixed.md: mixed.md: …``. The single-file callers surface the
            # exception type itself, which names the file in the log above.
            # Each sentence is pinned by a test. The last one is worded after
            # ``print_missing_vector_advisory``, whose remedy leads back here.
            operation = (
                "a forced re-index" if force else "rebuilding this file under one Unicode spelling"
            )
            raise NamespaceMixedUnderForceError(
                f"chunks span several namespaces "
                f"({', '.join(sorted(ns_decision.stored))}) and {operation} "
                "would put every current chunk in one namespace, so this file was "
                "skipped. To do that on purpose, run "
                "`mm index --force --namespace <name> <file>`, or "
                "`mm index --reassign-namespaces <file>` to use the namespace the "
                "current rules give. With embeddings enabled, a successful run of "
                "either command also re-embeds the file. "
                + (
                    "A forced re-index that keeps the namespaces apart needs a separate "
                    "file for each. A plain `mm index <file>` does not restore missing "
                    "vectors for chunks it reports as unchanged."
                    if force
                    else "To keep the namespaces apart, use a separate file for each."
                )
            )

        # Always run hash-aware diff: ``compute_diff`` reuses existing chunk
        # IDs for hash-matched chunks (see ``differ.py:compute_diff``). For
        # ``force=True`` we then promote the matched ``unchanged`` chunks
        # into ``to_upsert`` so they get re-embedded — but their IDs are
        # preserved by the diff, and ``upsert_chunks`` UPDATE clause does not
        # touch ``access_count`` / ``use_count`` / ``last_accessed_at`` /
        # ``importance_score`` (sqlite_backend.py UPDATE column list). Net
        # effect: force re-indexes content but keeps per-chunk personalization
        # and chunk identity. See ``docs/adr/0005-force-reindex-metadata-contract.md``.
        if self._config.enrich_chunk_context:
            from memtomem.indexing.chunk_context import enrich_context

            await enrich_context(
                new_chunks,
                self._config,
                self._llm,
                cast("SqliteBackend", self._storage),
                source_key=source_key,
                check_source=check_read_source,
            )
        source_keys = tuple(aliases) if aliases else (source_key,)
        existing_state = await self._stored_chunk_state(source_keys)
        diff_result = compute_diff(existing_state, new_chunks)
        chunk_positions = {id(chunk): index + 1 for index, chunk in enumerate(new_chunks)}
        # ``new_chunk_ids`` in the return shape is documented as "freshly
        # created chunks" — callers like ``mem_consolidate_apply`` rely on
        # this distinction. Capture before any force-promotion so the
        # field stays accurate even when force re-embeds unchanged chunks.
        truly_new_chunk_ids = [
            c.id for c in diff_result.to_upsert if not aliases or str(c.id) not in existing_state
        ]

        # Ids of the chunks already in the store that this file matched by
        # content hash (#2115). Captured before force promotion empties the
        # list, and before the early returns below, because both paths can
        # leave those chunks vectorless:
        #
        # * a plain run skips them, and after an embedding reset they have no
        #   vector to skip back to;
        # * a *forced* run promotes them into the upsert set, so a repair whose
        #   embedding then fails leaves them exactly as broken as it found
        #   them — with no ``unchanged`` list left to read at the failure.
        #
        # Over-capturing is safe: the count is taken from the store after the
        # run, so a force that succeeds reports zero because the vectors are
        # back. Ids of chunks whose embedding failed are absent by
        # construction — they were never written, and counting them would
        # demand a re-embed that cannot help.
        #
        # Blocked files never reach here: the redaction gate raises above,
        # before the diff, so a refused file is not handed ``--force`` advice.
        # ``metadata_only`` chunks are skipped by the embedder exactly like
        # ``unchanged`` ones — they keep the vector they already had — so they
        # belong in this capture too.
        unchanged_ids = (
            [str(c.id) for c in diff_result.unchanged + diff_result.metadata_only]
            if self._embedder.dimension > 0
            else []
        )

        if aliases:
            # Rebuild at final line numbers. A legacy row can share the same
            # hash and old line with a destination row (#3409). Keep the
            # diff's one-to-one ID assignments, never move either row in place.
            diff_result = DiffResult(
                to_upsert=new_chunks, to_delete=diff_result.to_delete, unchanged=[]
            )
        elif force and (diff_result.unchanged or diff_result.metadata_only):
            # A forced run re-embeds every matched chunk, and ``upsert_chunks``
            # writes the fresh metadata along with the content, so the
            # metadata-only bucket has nothing left to do on this path.
            diff_result = DiffResult(
                to_upsert=(
                    diff_result.to_upsert + diff_result.unchanged + diff_result.metadata_only
                ),
                to_delete=diff_result.to_delete,
                unchanged=[],
            )

        # A single spelling retains the existing unchanged-file exception (#2923).
        if change is not None and (diff_result.to_upsert or held_scope_lost):
            return await refuse_scope_change(change)

        # Embed BEFORE any deletion — if embedding fails, DB stays untouched.
        # Refuse to silently produce BM25-only chunks when the configured
        # embedder reports dimension=0. NoopEmbedder ("none" provider) is
        # the explicit BM25-only opt-in and bypasses this guard;
        # anything else with dim=0 is a misconfigured embedder (init
        # failed, fastembed download timed out, etc.) and was previously
        # papered over by the silent skip — chunks landed in ``chunks`` +
        # ``chunks_fts`` while ``chunks_vec`` stayed empty, leaving
        # semantic search returning nothing with no audit trail.
        if diff_result.to_upsert and self._embedder.dimension == 0:
            model = getattr(self._embedder, "model_name", "?")
            if model != "none":
                msg = (
                    f"Embedder reports dimension=0 but model={model!r} — "
                    "configured provider failed to initialize. Refusing "
                    "to index BM25-only chunks; fix the embedder config "
                    'or set embedding.provider="none" for intentional '
                    "BM25-only mode."
                )
                logger.error("%s file=%s chunks=%d", msg, file_path, len(diff_result.to_upsert))
                return {
                    "total": len(new_chunks),
                    "indexed": 0,
                    "skipped": len(new_chunks),
                    "deleted": 0,
                    "errors": [msg],
                    "namespace_decision": ns_decision,
                    "namespace_written": False,
                    "unchanged_chunk_ids": unchanged_ids,
                }
        embed_started = time.monotonic()
        if diff_result.to_upsert and self._embedder.dimension > 0:
            texts = [c.retrieval_content for c in diff_result.to_upsert]
            # Threshold gate lives here, not inside the embedder, so callers
            # without a callback (CLI ``index_path``, direct test invocations)
            # never even compute the gating predicate. ``threshold == 0`` is
            # the explicit "always emit" debug semantic — see
            # ``EmbeddingConfig.progress_threshold`` docstring.
            emit_progress = on_chunk_progress is not None and (
                self._progress_threshold == 0 or len(texts) > self._progress_threshold
            )
            try:
                # Only the embed call queues on the embedding semaphore;
                # everything around it stays governed by the file-level
                # semaphore alone. ``_index_file_locked`` passes the
                # engine-scoped one for every entry point (#2105); ``None``
                # is left for direct calls in tests.
                async with (
                    embed_semaphore if embed_semaphore is not None else contextlib.nullcontext()
                ):
                    progress_cb = on_chunk_progress if emit_progress else None
                    if _supports_input_context(self._embedder):
                        # Optional duck-typed capability: only providers that
                        # explicitly opt in receive path/index metadata. Strict
                        # ``is True`` avoids Mock auto-attributes and keeps old
                        # third-party embedder signatures untouched.
                        contextual_embed = cast(Any, self._embedder.embed_texts)
                        embeddings = await contextual_embed(
                            texts,
                            on_progress=progress_cb,
                            source_path=str(file_path),
                            chunk_indices=[
                                chunk_positions[id(chunk)] for chunk in diff_result.to_upsert
                            ],
                        )
                    else:
                        embeddings = await self._embedder.embed_texts(
                            texts,
                            on_progress=progress_cb,
                        )
                if len(embeddings) != len(texts):
                    # Defense in depth against a short embedding array (issue
                    # #1563). The HTTP providers now assert per-batch, but a
                    # bare ``zip`` here would silently drop the trailing chunks'
                    # vectors while still committing their content_hash — the
                    # diff logic would then classify them ``unchanged`` forever
                    # and never re-embed, a permanent semantic-search hole with
                    # no audit trail. Fail loud; the ``except`` below turns this
                    # into a zero-write early return so the file stays un-hashed
                    # and re-indexes cleanly on the next trigger.
                    raise EmbeddingError(
                        f"Embedder returned {len(embeddings)} vectors for "
                        f"{len(texts)} chunks in {file_path}; refusing to index "
                        "a truncated result."
                    )
                for chunk, emb in zip(diff_result.to_upsert, embeddings):
                    chunk.embedding = emb
            except Exception as exc:
                logger.error(
                    "Embedding failed for %s (%d chunks): %s",
                    file_path,
                    len(diff_result.to_upsert),
                    exc,
                )
                message = f"Embedding failed: {exc}"
                return {
                    "total": len(new_chunks),
                    "indexed": 0,
                    "skipped": len(new_chunks),
                    "deleted": 0,
                    "errors": [message],
                    "retryable_errors": [message] if isinstance(exc, RetryableError) else [],
                    # Resolution already ran, so the decision holds even though
                    # nothing was written. ``namespace_written`` stays false —
                    # no move happened — but "this file kept a namespace the
                    # rules disagree with" is still true, and dropping it here
                    # would under-report the advisory on a partial run.
                    "namespace_decision": ns_decision,
                    "namespace_written": False,
                    "unchanged_chunk_ids": unchanged_ids,
                }

        embed_ms = (time.monotonic() - embed_started) * 1000
        database_started = time.monotonic()
        # Now safe to mutate DB — embedding succeeded.
        # Wrap delete+upsert in a single transaction for atomicity. A busy
        # writer is waited out briefly rather than throwing away the embedding.
        async with self._storage.transaction(wait=WRITER_WAIT_S):
            # Ahead of the guards below, which would otherwise report a relink
            # during the embedding or the writer wait as their own refusal.
            _require_same_source(file_path, source_key)
            await self._validate_source_commit(file_path)
            if aliases or folded:
                check_read_source()
            if isinstance(self._storage, SqliteBackend):
                self._storage.check_source_aliases(source_key, aliases or {})
            carried_sources = await self._summary_coverage_to_carry(
                source_keys, decision_path, existing_state, diff_result
            )
            if diff_result.to_delete:
                if scope_db is not None:
                    _require_unlinked_chunks(scope_db, (str(i) for i in diff_result.to_delete))
                await self._storage.delete_chunks(diff_result.to_delete)

            # Both buckets keep their stored vector, and a sibling edit can have
            # shifted either one's lines, so both need the cheap range refresh.
            hash_matched = diff_result.unchanged + diff_result.metadata_only
            ranges_changed = 0
            if hash_matched:
                ranges_changed = await self._storage.update_chunk_line_ranges(hash_matched)

            metadata_changed = 0
            if diff_result.metadata_only:
                # Content identical, retrieval metadata moved: rewrite the
                # metadata columns alone — tags (#2124) and the validity window
                # (#2140) — rather than re-embedding the chunk.
                metadata_changed = await self._storage.update_chunk_metadata(
                    diff_result.metadata_only
                )

            restore_state = None
            if aliases and scope_db is not None:
                matched = [c.id for c in new_chunks if str(c.id) in existing_state]
                if matched:
                    restore_state = preserve_rebuilt_chunks(scope_db, [str(i) for i in matched])
                    await self._storage.delete_chunks(matched)
                clear_rebuilt_source_state(scope_db, source_key, aliases)

            persisted_upserts: list[Chunk] = []
            if diff_result.to_upsert:
                persisted_count = await self._storage.upsert_chunks(
                    diff_result.to_upsert, source_key=source_key
                )
                if aliases and persisted_count != len(diff_result.to_upsert):
                    raise RetryableError(
                        "Incomplete Unicode source rebuild. Retry the current file."
                    )
                if restore_state is not None:
                    restore_state()
                if persisted_count == len(diff_result.to_upsert):
                    persisted_upserts = diff_result.to_upsert
                elif persisted_count:
                    # Reads through the *writer* connection: this runs inside
                    # the open chunk-write transaction, and the read pool's
                    # separate WAL connections cannot see rows it has not
                    # committed yet — ``get_chunks_batch`` would report every
                    # genuinely new chunk as absent and drop it from
                    # ``persisted_upserts``. A backend without the (duck-typed)
                    # helper keeps the pre-#691 behaviour: assume the whole
                    # bucket landed rather than silently discard it.
                    if hasattr(self._storage, "filter_persisted_chunk_ids"):
                        persisted = await self._storage.filter_persisted_chunk_ids(
                            [str(chunk.id) for chunk in diff_result.to_upsert]
                        )
                        persisted_upserts = [
                            chunk for chunk in diff_result.to_upsert if str(chunk.id) in persisted
                        ]
                    else:
                        persisted_upserts = list(diff_result.to_upsert)
                # Reinserted matches already have their original entities,
                # including scan results that regex extraction would erase.
                to_extract = (
                    [c for c in persisted_upserts if str(c.id) not in existing_state]
                    if aliases
                    else persisted_upserts
                )
                if to_extract:
                    await self._extract_entities_for(to_extract)
            if carried_sources:
                await self._carry_summary_coverage(
                    file_path, new_chunks, hash_matched, persisted_upserts, carried_sources
                )
            await self._record_source_commit(file_path)
            # Refuse a lasting relink after the transaction's last await,
            # before comparing content (#3180).
            check_read_source()
            if receipt_storage is not None:
                from memtomem.indexing.source_receipt import record

                # External writers do not hold our advisory lock. Never mark a
                # superseded generation complete; retry the latest snapshot.
                #
                # Read synchronously, unlike the pre-chunk check above: this runs
                # inside ``self._storage.transaction()``, which is owned by one
                # task for its whole span. Awaiting here — even on
                # ``asyncio.to_thread`` — hands the loop to another task that
                # then finds the connection taken ("SQLite transaction is owned
                # by another task"). The read is a bounded cost paid once per
                # actually-mutated file.
                # A check-only receipt pins the input already read, including
                # a CRUD write's bound descriptor. Do not reopen that path
                # here: it may now name another file (#3320).
                if receipt_policy and not _source_still_holds(file_path, content):
                    raise RetryableError("Source changed while indexing; retry latest generation")
                if len(persisted_upserts) == len(diff_result.to_upsert):
                    record(
                        receipt_storage._get_db(),
                        source_key,
                        source_hash,
                        receipt_policy,
                        self._embedder.dimension,
                    )
        # Both metadata mutators report changes, not just attempted updates.
        # Notify the bulk worker now that the transaction has committed, before
        # logging and the asynchronous summary refresh can lose the result.
        mutated = bool(
            aliases
            or diff_result.to_delete
            or persisted_upserts
            or ranges_changed
            or metadata_changed
        )
        if mutated and on_mutation is not None:
            on_mutation()

        logger.info(
            "source_index completed pid=%d source=%s generation=%s chunk_ms=%.1f "
            "total_ms=%.1f embedded=%d reused=%d read_ms=%.1f embed_ms=%.1f db_ms=%.1f policy=%s",
            os.getpid(),
            digest(str(decision_path))[:12],
            source_hash[:12],
            chunk_ms,
            (time.monotonic() - index_started) * 1000,
            len(persisted_upserts),
            len(diff_result.unchanged),
            read_ms,
            embed_ms,
            (time.monotonic() - database_started) * 1000,
            receipt_policy[:12],
        )

        # The namespace write is committed as of here. Capture the decision
        # now, before the auxiliary work below, so a failure in something that
        # is not the write cannot erase a move that actually happened.
        persisted_upsert_ids = {chunk.id for chunk in persisted_upserts}
        result: IndexFileResult = {
            "total": len(new_chunks),
            "indexed": len(persisted_upserts),
            # Metadata-only rows are reported as skipped: nothing was embedded,
            # and the counters are a documented parse target (``mm index``'s
            # summary line, the ``mem_index`` block, ``IndexResponse``), so the
            # cheap metadata write stays as silent as its sibling
            # ``update_chunk_line_ranges``.
            "skipped": len(diff_result.unchanged) + len(diff_result.metadata_only),
            "deleted": len(diff_result.to_delete),
            "errors": [],
            "mutated": mutated,
            "current": True,
            "new_chunk_ids": [
                chunk_id for chunk_id in truly_new_chunk_ids if chunk_id in persisted_upsert_ids
            ],
            "namespace_decision": ns_decision,
            "namespace_written": bool(persisted_upserts),
            "source_key": source_key,
        }
        if unchanged_ids:
            result["unchanged_chunk_ids"] = unchanged_ids
        if append_region is not None:
            # Judged against the text that was chunked. ``chunk_content`` stamps
            # every chunk of a masked projection with its redaction count, and
            # masked chunks hold other text than ``content``, so the append
            # stays unverified. Read from the chunks rather than ``projection``:
            # they are what was chunked, whichever projection produced them.
            # Only Markdown spans are judged: other chunkers decode virtual
            # lines or keep a scalar's span for every fragment of it.
            from memtomem.chunking.markdown import MarkdownChunker

            appended_ids: tuple[UUID, ...] = ()
            attribution: Attribution = "unverified"
            if isinstance(self._registry.get(file_path.suffix), MarkdownChunker) and not any(
                chunk.metadata.redaction_count for chunk in new_chunks
            ):
                committed = persisted_upsert_ids | {
                    chunk.id for chunk in diff_result.unchanged + diff_result.metadata_only
                }
                appended_ids, attribution = attribute_append(
                    content, append_region, new_chunks, committed
                )
            result["appended_chunk_ids"] = list(appended_ids)
            result["appended_attribution"] = attribution
        # Include an attributed append even if its id was reused unchanged.
        written = set(result["new_chunk_ids"])
        written.update(result.get("appended_chunk_ids", ()))
        if written:
            result["write_contexts"] = tuple(
                (c.id, chunk_context(c)) for c in new_chunks if c.id in written
            )
        if persisted_upserts:
            result["resolved_namespace"] = resolved_ns
        if exempted:
            result["exempted"] = 1

        # Per-source AI summary refresh — runs *after* the transaction so a
        # slow LLM call never holds the chunk write lock. The signature
        # check inside ``maybe_update_ai_summary`` skips files whose chunk
        # set didn't change, so steady-state reindex pays nothing.
        # ``new_chunks`` is the full current chunk set for the file (not
        # just ``diff_result.to_upsert``); the signature must hash all
        # current chunks to remain stable when only some changed.
        #
        # Fail-soft: the chunks are already durable, so letting a summary
        # failure propagate would report a committed write — including a
        # committed namespace move — as a failed file. Record it as a
        # per-file error instead and keep the write's outcome.
        from memtomem.indexing.summarizer import maybe_update_ai_summary

        try:
            await maybe_update_ai_summary(
                cast("SqliteBackend", self._storage),
                self._llm,
                Path(source_key),
                new_chunks,
                self._config,
                as_stored=True,
            )
        except Exception as exc:
            logger.error("AI summary refresh failed for %s: %s", file_path, exc)
            message = f"AI summary refresh failed: {exc}"
            result["errors"] = [message]
            if isinstance(exc, RetryableError):
                result["retryable_errors"] = [message]
        return result

    async def index_path_stream(
        self,
        path: Path,
        recursive: bool = True,
        force: bool = False,
        namespace: str | None = None,
        *,
        force_unsafe: bool = False,
        path_scope: PathScope = "configured",
        reassign_namespaces: bool = False,
        new_source_namespace: str | None = None,
    ):
        """Like index_path(), but yields progress dicts as each file is processed.

        Yields dicts with ``type`` key:
        - ``"discovery"``: emitted exactly once after the file walk has
          determined ``files_total`` and before any per-file work begins.
          Fields: ``files_total``. Lets CLI progress bars set their length
          without re-walking the tree (the helper would otherwise have to
          pre-compute ``expected_total`` via its own ``rglob``, duplicating
          I/O and undercounting non-``.md`` corpora — see issue #743).
          Skipped only when the path doesn't resolve to a file or
          directory (in which case the next event is ``complete`` with
          ``total_files=0``).
        - ``"chunk_progress"``: emitted *during* a single file's embedding
          when the file produces more chunks than
          ``EmbeddingConfig.progress_threshold``. Fields: ``file,
          chunks_done, chunks_total, files_done, files_total``. ``chunks_done``
          is a monotonically non-decreasing **count** of texts whose embeddings
          have completed — NOT a positional index, since concurrent batches
          (OpenAI/Ollama) finish in arbitrary order.
        - ``"progress"``: emitted after each file with fields
          ``file, files_done, files_total, indexed, skipped``.
        - ``"complete"``: final summary — ``total_files, total_chunks,
          indexed_chunks, skipped_chunks, deleted_chunks, duration_ms,
          errors, retryable_errors, resolved_namespaces, applied_namespaces,
          exempted_files, exempted_paths``.
          ``errors`` is a list of human-readable strings in the same loose
          shape as ``IndexingStats.errors`` so non-stream UI handlers reuse
          verbatim. ``retryable_errors`` is its same-string retryable subset.
          ``applied_namespaces`` is the authoritative subset of the hybrid
          ``resolved_namespaces`` echo. Error lists are empty when the run had
          no errors. Also carries the namespace advisory counters
          ``namespaces_preserved_against_rules``, ``namespaces_reassigned``,
          and ``namespace_moves`` (#2061) — same values the non-stream
          ``IndexingStats`` reports, so the two surfaces cannot diverge.

        Locking: each file is indexed under the same L2 sidecar →
        L3 ``_index_lock`` pair as ``index_file`` (via
        ``_index_file_locked``), taken **per file** so a stream run
        serializes against watcher/CLI/CRUD reindexes of the same file
        without holding a lock across the whole tree walk (#1574 item 6).
        The ``_active_runs`` counter is still bumped once per stream run
        so ``GET /api/indexing/active`` covers discovery and the gaps
        between files, where no lock is held.
        """
        _reject_reassign_with_explicit_ns(namespace, reassign_namespaces, new_source_namespace)
        force = force or reassign_namespaces
        with self._active_run():
            start = time.monotonic()
            path = resolve_path(path)

            if path_scope == "configured" and not self._is_within_memory_dirs(path):
                yield {
                    "type": "complete",
                    "total_files": 0,
                    "total_chunks": 0,
                    "indexed_chunks": 0,
                    "skipped_chunks": 0,
                    "deleted_chunks": 0,
                    "duration_ms": 0.0,
                    # Nothing was walked, so nothing was written. Stated
                    # rather than omitted: the key is part of the event shape
                    # now, and a consumer should not have to know which
                    # completion path it is reading (#2141).
                    "mutated": False,
                    "errors": [f"path is outside configured memory directories: {path}"],
                    "retryable_errors": [],
                    "resolved_namespaces": [],
                    "applied_namespaces": [],
                    "blocked_files": 0,
                    "blocked_paths": [],
                    "blocked_project_shared_files": 0,
                    "exempted_files": 0,
                    "exempted_paths": [],
                    "namespaces_preserved_against_rules": 0,
                    "namespaces_reassigned": 0,
                    "namespace_moves": [],
                    "chunks_missing_vectors": 0,
                }
                return

            # Same bound for the per-file guard as for the walk (#2486).
            stream_walk_root: Path | None = None
            # One memo of the roots for discovery and the per-file guard (#2966).
            stream_index_roots: IndexRoots | None = None
            if path.is_file():
                files = [] if self.is_excluded(path) else [path]
            elif path.is_dir():
                stream_index_roots = IndexRoots(self._config.all_index_roots())
                files = self._discover_files(path, recursive, index_roots=stream_index_roots)
                stream_walk_root = path
            else:
                yield {
                    "type": "complete",
                    "total_files": 0,
                    "total_chunks": 0,
                    "indexed_chunks": 0,
                    "skipped_chunks": 0,
                    "deleted_chunks": 0,
                    "duration_ms": 0.0,
                    # Nothing was walked, so nothing was written. Stated
                    # rather than omitted: the key is part of the event shape
                    # now, and a consumer should not have to know which
                    # completion path it is reading (#2141).
                    "mutated": False,
                    "errors": [f"index path does not exist: {path}"],
                    "retryable_errors": [],
                    "resolved_namespaces": [],
                    "applied_namespaces": [],
                    "blocked_files": 0,
                    "blocked_paths": [],
                    "blocked_project_shared_files": 0,
                    "exempted_files": 0,
                    "exempted_paths": [],
                    "namespaces_preserved_against_rules": 0,
                    "namespaces_reassigned": 0,
                    "namespace_moves": [],
                    "chunks_missing_vectors": 0,
                }
                return

            total_files = len(files)
            # Discovery event lets CLI progress bars set their length from the
            # actual indexable file count instead of pre-computing via a
            # duplicate ``rglob`` walk (issue #743). Emitted unconditionally
            # so the helper's lazy-bar branch fires for empty discovers too
            # (length=0 bar is still a valid render and avoids a special case
            # downstream).
            yield {"type": "discovery", "files_total": total_files}
            # Pre-compute per-file namespaces so the complete event surfaces
            # what was applied — single render across both stream and
            # non-stream paths (see ``_index_path_inner``). Resolved on the
            # same ``resolve_path(fp)`` form the write below uses, so the
            # preservation lookup and the write answer for the same path.
            # ``resolve_path`` rather than ``Path.resolve()``: a non-recursive
            # walk keeps a looping link, and 3.12's ``resolve()`` raises for
            # it, which would abort the run before any file (#2906).
            # A store that cannot answer fails the run here, before any
            # write (issue #2018); the per-file runner still resolves inside
            # its own lock, and a failure there fails that file closed with
            # its type kept in ``retryable_errors``.
            resolved_files = [resolve_path(fp) for fp in files]
            prepass_namespaces = await self._resolve_namespaces_per_file(
                resolved_files,
                namespace,
                force=force,
                reassign=reassign_namespaces,
                new_source_namespace=new_source_namespace,
            )
            echo_namespaces = list(prepass_namespaces)
            tally = _NamespaceTally()
            # Ids of chunks left untouched by a hash match, for the one
            # post-run missing-vector count (#2115). Carried as ids rather
            # than a counter because ``skipped`` also covers files whose
            # embedding failed, which wrote nothing at all.
            unchanged_ids: list[str] = []
            agg = {
                "total_chunks": 0,
                "indexed": 0,
                "skipped": 0,
                "deleted": 0,
                "blocked": 0,
                "exempted": 0,
                "blocked_project_shared": 0,
            }
            any_mutated = False
            any_scope_held = False
            retired_with_text = 0
            all_errors: list[str] = []
            retryable_errors: list[str] = []
            blocked_paths: list[str] = []
            exempted_paths: list[str] = []
            unread_files: list[str] = []
            applied_namespaces: list[str | None] = []

            for i, fp in enumerate(files, start=1):
                # Per-file queue forwards ``chunk_progress`` ticks from the
                # embedder (running inside the ``runner`` task) back to this
                # generator in real time. Without the queue+task split the
                # ``await self._index_file`` would block until the file is
                # fully embedded, defeating the purpose of mid-file progress.
                queue: asyncio.Queue = asyncio.Queue()
                DONE = object()

                # ``fp=fp, idx=i`` default-bind at definition so any future
                # refactor lifting ``runner`` out of the loop or fanning out
                # tasks won't silently regress to late-bound closure capture.
                async def runner(
                    fp: Path = fp,
                    idx: int = i,
                ) -> IndexFileResult:
                    def cb(done: int, total: int) -> None:
                        queue.put_nowait(
                            {
                                "type": "chunk_progress",
                                "file": str(fp),
                                "chunks_done": done,
                                "chunks_total": total,
                                "files_done": idx - 1,
                                "files_total": total_files,
                            }
                        )

                    try:
                        # Same L2 sidecar → L3 ``_index_lock`` policy as
                        # ``index_file``, taken per file so streaming progress
                        # survives (#1574 item 6). A sidecar timeout raises
                        # ``TimeoutError``, which the ``except Exception``
                        # below folds into this file's ``errors`` — the
                        # stream continues with the next file.
                        result, _ = await self._index_file_locked(
                            resolve_path(fp),
                            force,
                            leaf_key=_walk_leaf_key(fp, stream_index_roots),
                            namespace=namespace,
                            on_chunk_progress=cb,
                            force_unsafe=force_unsafe,
                            path_scope=path_scope,
                            reassign_namespaces=reassign_namespaces,
                            new_source_namespace=new_source_namespace,
                            walk_root=stream_walk_root,
                            index_roots=stream_index_roots,
                        )
                        return result
                    finally:
                        queue.put_nowait(DONE)

                task = asyncio.create_task(runner())
                try:
                    while True:
                        event = await queue.get()
                        if event is DONE:
                            break
                        yield event
                    try:
                        result = await task
                    except PrivacyRejection as exc:
                        # ADR-0006 PR-A: un-adjudicated bulk index hit a
                        # secret-bearing file. Skip it, record it blocked, and
                        # continue the stream (mirrors the non-stream branch in
                        # ``_index_path_inner``).
                        logger.warning(
                            "Stream indexing blocked by redaction guard for %s: %s", fp, exc
                        )
                        blocked_paths.append(str(fp))
                        result = {
                            "total": 0,
                            "indexed": 0,
                            "skipped": 0,
                            "deleted": 0,
                            "errors": [f"{fp.name}: {exc.error_detail()}"],
                            "blocked": 1,
                            "blocked_project_shared": 1 if exc.scope == "project_shared" else 0,
                        }
                        unhidden = exc.unhidden_error()
                        if unhidden is not None:
                            result["errors"].append(f"{fp.name}: {unhidden}")
                            retryable_errors.append(f"{fp.name}: {unhidden}")
                    except Exception as exc:
                        logger.error("Stream indexing failed for %s: %s", fp, exc)
                        # Same shape as non-stream's per-slot exception
                        # branch in ``_index_path_inner`` so consumers see the same
                        # error shape regardless of stream vs non-stream —
                        # including the retryable marker (issue #2018).
                        result = {
                            "total": 0,
                            "indexed": 0,
                            "skipped": 0,
                            "deleted": 0,
                            "errors": [f"{fp.name}: {exc}"],
                        }
                        # ``TimeoutError`` included for the same reason as the
                        # non-stream branch: a sidecar budget overrun is
                        # transient, and the two branches promise one error
                        # shape (#2105), and so does a looping registered
                        # project directory (#3987).
                        if isinstance(exc, RetryableError | TimeoutError | ProjectDirUnavailable):
                            retryable_errors.append(f"{fp.name}: {exc}")
                except BaseException:
                    # Generator was closed (HTTPException, client disconnect,
                    # consumer ``aclose()``). Cancel the in-flight embedding
                    # task so we don't leak an OpenAI request / ONNX inference
                    # past the lifetime of the SSE response. The outer
                    # ``finally`` below still decrements ``_active_runs``.
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
                    raise

                agg["total_chunks"] += result["total"]
                agg["indexed"] += result["indexed"]
                agg["skipped"] += result["skipped"]
                agg["deleted"] += result["deleted"]
                agg["blocked"] += result.get("blocked", 0)
                agg["blocked_project_shared"] += result.get("blocked_project_shared", 0)
                any_mutated = any_mutated or result.get("mutated", False)
                any_scope_held = any_scope_held or result.get("scope_held", False)
                retired_with_text += bool(result.get("retired_with_text"))
                if result.get("exempted"):
                    agg["exempted"] += 1
                    exempted_paths.append(str(fp))
                unchanged_ids.extend(result.get("unchanged_chunk_ids", ()))
                all_errors.extend(result.get("errors", []))
                retryable_errors.extend(result.get("retryable_errors", []))
                if "unread" in result:
                    unread_files.append(result["unread"])
                stream_decision = result.get("namespace_decision")
                if stream_decision is not None:
                    tally.record(
                        stream_decision,
                        written=result.get("namespace_written", False),
                        canonical=self._canonical_namespace,
                    )
                if "resolved_namespace" in result:
                    # ``None`` is a real applied value, so key presence — not
                    # truthiness — decides whether to replace the prepass.
                    echo_namespaces[i - 1] = result["resolved_namespace"]
                    applied_namespaces.append(result["resolved_namespace"])
                yield {
                    "type": "progress",
                    "file": str(fp),
                    "files_done": i,
                    "files_total": total_files,
                    "indexed": result["indexed"],
                    "skipped": result["skipped"],
                    # Per-file, not just on ``complete``: a client that
                    # disconnects mid-stream still needs to learn that files
                    # already committed (#2141).
                    "mutated": result.get("mutated", False),
                    "scope_held": result.get("scope_held", False),
                }

            duration = (time.monotonic() - start) * 1000
            yield {
                "type": "complete",
                "total_files": total_files,
                "total_chunks": agg["total_chunks"],
                "indexed_chunks": agg["indexed"],
                "skipped_chunks": agg["skipped"],
                "deleted_chunks": agg["deleted"],
                "duration_ms": round(duration, 1),
                "errors": list(dict.fromkeys(all_errors)),
                "retryable_errors": list(dict.fromkeys(retryable_errors)),
                "unread_files": unread_files,
                "resolved_namespaces": _distinct_sorted(echo_namespaces),
                "applied_namespaces": _distinct_sorted(applied_namespaces),
                "blocked_files": agg["blocked"],
                "blocked_paths": blocked_paths,
                "exempted_files": agg["exempted"],
                "exempted_paths": exempted_paths,
                "blocked_project_shared_files": agg["blocked_project_shared"],
                "mutated": any_mutated,
                "scope_held": any_scope_held,
                "retired_files_with_text": retired_with_text,
                "namespaces_preserved_against_rules": tally.preserved_against_rules,
                "namespaces_reassigned": tally.reassigned,
                "namespace_moves": list(tally.summary()),
                "namespaces_restored_from_name": tally.restored_from_name,
                "day_file_names_undecoded": tally.undecoded_names,
                "chunks_missing_vectors": await self._count_missing_vectors(unchanged_ids),
            }

    @staticmethod
    def _apply_namespace(chunks: list[Chunk], namespace: str) -> list[Chunk]:
        """Return new Chunk instances with the given namespace applied.

        Uses ``dataclasses.replace`` so any new ``ChunkMetadata`` fields
        (e.g. the ADR-0011 ``scope`` / ``project_root`` columns) are
        carried through automatically. The earlier explicit-constructor
        shape silently dropped fields the writer hadn't been updated to
        copy, which is the kind of bug a future field add would
        otherwise reintroduce.
        """
        result = []
        for c in chunks:
            new_meta = dataclasses.replace(c.metadata, namespace=namespace)
            result.append(
                Chunk(
                    content=c.content,
                    metadata=new_meta,
                    id=c.id,
                    content_hash=c.content_hash,
                    embedding=c.embedding,
                    created_at=c.created_at,
                    updated_at=c.updated_at,
                )
            )
        return result

    @staticmethod
    def _apply_scope(chunks: list[Chunk], scope: str, project_root: Path | None) -> list[Chunk]:
        """Return new Chunk instances with the given scope + project_root.

        ADR-0011 §2 plumbing: indexing tags every chunk with its resolved
        scope so search can scope-filter without re-classifying paths at
        query time. Mirrors :meth:`_apply_namespace`'s shape; uses
        ``dataclasses.replace`` for the same field-evolution reason.
        """
        result = []
        for c in chunks:
            new_meta = dataclasses.replace(c.metadata, scope=scope, project_root=project_root)
            result.append(
                Chunk(
                    content=c.content,
                    metadata=new_meta,
                    id=c.id,
                    content_hash=c.content_hash,
                    embedding=c.embedding,
                    created_at=c.created_at,
                    updated_at=c.updated_at,
                )
            )
        return result

    def _prepare_index_projection(
        self, path: Path, content: str, scope: str, *, resolved: bool = False
    ):
        from memtomem.indexing.reviewed_projection import prepare_reviewed_projection
        from memtomem.indexing.privacy_projection import prepare_index_content

        if self._config.index_masking_manifest_path:
            return prepare_reviewed_projection(
                path,
                content,
                self._config.index_masking_manifest_path,
                scope=scope,
                resolved=resolved,
            )
        return prepare_index_content(content, scope=scope)

    def _gate_inputs(
        self, decision_path: Path, content: str
    ) -> tuple[str, Path | None, str | None, IndexProjection]:
        """What the redaction gate judges ``content`` with: scope, root, exemption, projection.

        ``decision_path`` is one resolution of the file's path, the one a pass
        takes its key from (:func:`_decision_path`). The scope and manifest
        lookups take it as given, so a leaf replaced by a symlink after that
        resolution is judged as the file that was read, not as the link's
        target (#3191, #3290). The scope lookup still resolves the registered
        project roots when it runs.

        The gate, its two read-only twins and the chunker all get their answer
        here, so they cannot disagree about a file.
        """
        scope_val, project_root = self._resolve_scope(decision_path, resolved=True)
        declared = declared_exemption(decision_path, content)
        projection = self._prepare_index_projection(
            decision_path, content, scope_val, resolved=True
        )
        return scope_val, project_root, declared, projection

    def _judge_as_it_stands(
        self,
        file_path: Path,
        content: str,
        *,
        surface: str,
        decision_path: Path | None = None,
    ):
        """The gate's inputs for ``content`` at ``file_path``, and a recorder.

        Shared by the two read-only twins of the gate in ``_index_file`` —
        :meth:`preview_redaction_decision` and :meth:`preflight_mutation`. The
        scope, frontmatter exemption and projection come from
        :meth:`_gate_inputs`, the same call the gate makes, so the twins cannot
        drift from it. Returns the projection, the unrecorded guard result, and
        a callable that runs the same guard with recording on (counter and
        audit lines, exactly once).

        ``decision_path`` is the resolution the bytes were read under, so a
        path relinked since the read is not followed (#3191). Without it the
        path is resolved here, once, as the gate resolves it.
        """
        if decision_path is None:
            decision_path = _decision_path(file_path)
        scope_val, _, declared, projection = self._gate_inputs(decision_path, content)
        guard_input = content if declared else projection.guard_content

        def _guard(record: bool) -> privacy.WriteGuardResult:
            return privacy.enforce_write_guard(
                guard_input,
                surface=surface,
                scope=scope_val,
                declared_exemption=declared,
                audit_context={"path": str(file_path)},
                record_outcome=record,
            )

        return scope_val, projection, _guard(False), lambda: _guard(True)

    def preview_redaction_decision(self, file_path: Path, content: str) -> str:
        """What would the redaction gate decide for ``content`` at ``file_path``?

        The read-only twin of the gate in ``_index_file``: same canonical-path
        rule, same scope resolution, same frontmatter-exemption lookup, same
        :func:`privacy.enforce_write_guard`. Returns one of ``"pass"`` /
        ``"blocked"`` / ``"blocked_project_shared"`` / ``"exempted"``.

        ``mm memory doctor`` needs this to route a stale file to the finding
        whose remediation can actually work, and asked the question itself
        with a bare ``privacy.scan`` before #2076 — which is a *second*
        implementation of "is this blocked" that silently disagrees the moment
        the guard grows a branch (an exempt file read as blocked, sent to a
        remedy it does not need). Consuming the engine's own judgement is what
        keeps the two from drifting.

        Records nothing: ``record_outcome=False`` keeps a diagnostic run out of
        the audit counters and emits no bypass/exemption log line. A read-only
        command must not look like a write in the audit trail.
        """
        _, _, guard, _ = self._judge_as_it_stands(file_path, content, surface="memory_doctor")
        return guard.decision

    def preflight_mutation(
        self, file_path: Path, pre_image: bytes, *, source_path: Path
    ) -> MutationPreflight:
        """May a memory tool modify ``file_path``, whose bytes are ``pre_image``?

        Called under the caller's sidecar lock, before it writes. Judges the
        file as it stands with the gate's own rules, read-only and unrecorded:
        the text view is the engine's (UTF-8 with the same replacement fallback
        and universal newlines), so the preflight and the re-index after the
        write read the same characters. ``pre_image == b""`` is a new or empty
        file and always clean.

        A file that holds content the gate refuses must not be written to: the
        re-index after the write would refuse the whole result anyway, and the
        write itself would already be on disk. See :class:`MutationPreflight`
        for the other two answers.

        ``source_path`` is the path ``pre_image`` was read from, as the read
        bound it (``memory_writer.read_for_append`` for an append: the caller's
        resolution, #2819, or the resolution after an unbound read;
        ``memory_writer.read_bound_pre_image`` for a rewrite: the stored key's
        resolution). The bytes are judged
        under it, and a refusal holds its stored key: resolved here or later, a
        path replaced by a symlink after the read would judge the bytes under
        the link target's scope (#3191) and hold the target, leaving the refused
        source's chunks searchable (#3183).

        If ``file_path`` no longer resolves to ``source_path``, or no longer
        resolves at all, a write would reach a file nobody judged, so the answer
        is ``relinked`` and the caller writes nothing. Bytes the gate refuses are
        still refused and held under the read's key first. The judge's answer
        for a relinked path is not relied on for the hold: the registered
        project roots are resolved now, so a root directory itself replaced by a
        link since the read makes the bytes read as user scope. The caller holds
        the read's key either way (:meth:`hold_relinked_mutation`, #3291).
        """
        source_key = fold_path_form(str(source_path))
        try:
            relinked = fold_path_form(str(resolve_path(file_path))) != source_key
        except OSError:
            relinked = True
        if not pre_image or self._registry.get(file_path.suffix) is None:
            return MutationPreflight(None, False, True, relinked=relinked, source_key=source_key)
        text = indexer_text(pre_image, errors="replace")
        scope_val, projection, guard, replay = self._judge_as_it_stands(
            file_path, text, surface="index", decision_path=source_path
        )
        rejection = None
        if guard.decision in ("blocked", "blocked_project_shared"):
            rejection = PrivacyRejection(
                path=file_path,
                hit_count=len(guard.hits),
                scope=scope_val,
                decision=guard.decision,
                source_key=source_key,
            )
        masking_locked = bool(self._config.index_masking_manifest_path) and bool(
            projection.redaction_count
        )
        valve_ok = not privacy.scan(text) and not projection.redaction_count
        return MutationPreflight(
            rejection,
            masking_locked,
            valve_ok,
            replay,
            relinked=relinked,
            source_key=source_key,
        )

    async def hold_relinked_mutation(self, file_path: Path, preflight: MutationPreflight) -> bool:
        """Hold the source a preflight read when its path no longer resolves to it (#3291).

        Called by every memory tool whose preflight came back ``relinked``,
        before it asks for the ``blocker``. A relinked path gets no write, and
        the source that was read is held with ``source_relinked`` under the
        read's key, as stored, so its chunks leave search until the file is
        indexed clean again.

        The hold does not depend on what the judge said. Its scope answer can
        be wrong exactly when the path was relinked: a registered project
        directory replaced by a link makes ``project_shared`` bytes read as
        user scope, so a refusal only that scope makes does not happen and
        :meth:`refuse_mutation` is never called. Bytes the judge did refuse are
        held by that method before a caller gets here, and its
        ``redaction_blocked`` outranks this hold in the store.

        Returns whether rows were held. A source with no chunks holds nothing,
        and neither do rows stored under a key from before Unicode folding
        (macOS NFD): the hold uses the folded key, as every stored-key hold
        does, because no index pass releases one placed under the unfolded key
        (#2907). Those rows stay searchable. Opening the store moves such a
        source to the folded key when nothing else answers to that key and the
        move changes no row's visibility (#2926).
        The hold moves the store's visibility epoch, which is what makes the
        search pipeline drop its warmed answers; no caller has to. A hold that
        fails is logged and reported as ``False``: the write is refused either
        way, and the failure must not replace that refusal.
        """
        if not preflight.relinked:
            raise ValueError(
                "hold_relinked_mutation needs a preflight that found the path relinked"
            )
        if preflight.source_key is None:
            return False
        return await self.hold_relinked_source(file_path, preflight.source_key)

    async def hold_relinked_source(self, file_path: Path, source_key: str) -> bool:
        """Hold the rows stored under ``source_key``, the source a memory tool read (#3289).

        For a tool that finds, after its preflight, that the path no longer
        holds the file it read: :meth:`hold_relinked_mutation` when the
        preflight saw it, and an append whose open saw it
        (``memory_writer.SourceChangedError``). The key is the read's, as
        stored, never resolved again. Returns whether rows were held; a hold
        that fails is logged and reported as ``False``, because the write is
        refused either way and the failure must not replace that refusal.
        """
        try:
            held = await self._hold_waiting(file_path, RELINKED_HOLD, key=source_key)
        except Exception as exc:
            logger.error("Could not hold the chunks of relinked source %s: %s", file_path.name, exc)
            return False
        if held:
            logger.warning(
                "Source path relinked since it was read; holding its indexed chunks: %s",
                file_path.name,
            )
        return held

    async def refuse_mutation(
        self, file_path: Path, preflight: MutationPreflight
    ) -> PrivacyRejection:
        """Settle a preflight refusal: record it, then hold the file's chunks.

        The preflight records nothing, so this replays the same guard with
        recording on — one counter increment and every audit line it would
        have emitted on an index, under ``index``. The file's content may not
        be indexed, so its older chunks are held exactly as the index would
        hold them (#2629). The caller still holds the sidecar; nothing here
        takes it.
        """
        rejection = preflight.rejection
        if rejection is None:
            raise ValueError("refuse_mutation needs a preflight that refused")
        if preflight.replay is not None:
            preflight.replay()
        logger.warning(
            "redaction_blocked: %s (hits=%d, scope=%s)",
            file_path.name,
            rejection.hit_count,
            rejection.scope,
        )
        await self._hold_blocked_source(file_path, rejection)
        return rejection

    def _resolve_scope(self, file_path: Path, *, resolved: bool = False) -> tuple[str, Path | None]:
        """Classify ``file_path`` into ``(scope, project_root)`` (ADR-0011 §2).

        Path-based — the same ``classify_scope`` helper that the config
        module uses. Wrapped on the engine so callers stay decoupled
        from the config-module helper's signature; future enhancements
        (e.g. memoization, additional registry sources) land here
        without touching call sites.
        """
        return classify_scope(file_path, self._config.project_memory_dirs, resolved=resolved)

    def _stored_source_keys(self, *, db: sqlite3.Connection | None = None) -> list[str]:
        """Every distinct stored source key, read as :meth:`_stored_scope_rows` reads.

        One scan of the covering ``(source_file, start_line)`` index. A store
        that is not SQLite has no keys to compare.
        """
        from memtomem.storage.sqlite_backend import SqliteBackend

        if not isinstance(self._storage, SqliteBackend):
            return []
        conn = db if db is not None else self._storage._get_db()
        return [row[0] for row in conn.execute("SELECT DISTINCT source_file FROM chunks")]

    def _stored_scope_rows(
        self, keys: Iterable[str], *, db: sqlite3.Connection | None = None
    ) -> list[tuple[str, str, str | None, str | None]]:
        """``(key, scope, project_root, hold reason)`` for each distinct stored row under ``keys``.

        Read on the writer connection, which a caller holding the source's lock
        is the only one to write through for this source: ``db`` when the
        caller already waited for it, else ``_get_db()``. A store that is not
        SQLite has no rows to judge.
        """
        from memtomem.storage.sqlite_backend import SqliteBackend

        if not isinstance(self._storage, SqliteBackend):
            return []
        keys = list(dict.fromkeys(keys))
        marks = ",".join("?" for _ in keys)
        conn = db if db is not None else self._storage._get_db()
        return [
            (row[0], row[1], row[2], row[3])
            for row in conn.execute(
                "SELECT DISTINCT c.source_file, c.scope, c.project_root, h.reason "  # nosec B608
                "FROM chunks c LEFT JOIN held_sources h ON h.source_file = c.source_file "
                f"WHERE c.source_file IN ({marks})",
                keys,
            ).fetchall()
        ]

    async def rewrite_refusal(
        self, stored_key: str, *, op: str, surface: RemedySurface = "neutral"
    ) -> str | None:
        """Why a by-id rewrite of the source stored as ``stored_key`` must not run (#2923).

        Asked under the caller's source locks, before it writes. ``None`` means
        the rewrite may proceed. Four refusals: the key now resolves to another
        file, so the write would land there; the file is also stored under
        another spelling of its path, whose rows would keep serving the lines
        the rewrite removes (#3408); re-indexing the file would store the
        source's project rows under another scope or project root; or it would
        rebuild a file whose rows span several namespaces (#3409).
        """
        from memtomem.indexing.scope_guard import (
            key_spellings,
            mixed_rebuild_detail,
            relinked_detail,
            scope_change,
            scope_change_detail,
            twin_detail,
            weaker_stored_scope,
            weaker_tier_detail,
        )
        from memtomem.memory_scope import TargetTierUnknown, project_tier_owning
        from memtomem.storage.sqlite_backend import SqliteBackend
        from memtomem.storage.sqlite_helpers import (
            source_twins,
            stored_key_moved,
            twin_candidates,
        )

        name = Path(stored_key).name
        # The scope read waits out another task's write transaction instead of
        # being refused at once (#3179); the callers' locks are the ones the
        # re-index after it already waits under. The relink check runs after
        # the wait, so a key relinked while waiting is still refused before the
        # caller reads or holds through it.
        scope_db = (
            await self._storage._get_db_when_idle(wait=WRITER_WAIT_S)
            if isinstance(self._storage, SqliteBackend)
            else None
        )
        # Every read on ``scope_db`` happens here, before the first ``await``:
        # the idle writer is handed out only for reads that run before the next
        # suspension, and after it another task may own an open transaction.
        rows = self._stored_scope_rows(key_spellings(stored_key), db=scope_db)
        candidates = twin_candidates(stored_key, self._stored_source_keys(db=scope_db))
        if await asyncio.to_thread(stored_key_moved, stored_key):
            return relinked_detail(name, op=op)
        # Before ``if not rows``: an index-only delete takes no sidecar lock, so
        # this key's own rows can be gone while the caller still holds the chunk
        # it fetched, and the twin's rows would still serve the lines.
        if candidates:
            twins = await asyncio.to_thread(source_twins, stored_key, candidates)
            if twins:
                return twin_detail(stored_key, twins[0], op=op, surface=surface)
        if not rows:
            return None
        decision_path = await asyncio.to_thread(resolve_path, Path(stored_key))
        scope_val, project_root = self._resolve_scope(decision_path)
        try:
            owning_tier = project_tier_owning(decision_path, self._config.project_memory_dirs)
        except TargetTierUnknown as exc:
            return f"{op} refused: {exc} Nothing was written."
        weaker = weaker_stored_scope(((r[1], r[2]) for r in rows), owning_tier)
        if weaker is not None:
            return weaker_tier_detail(
                weaker[0],
                weaker[1],
                stored_key,
                op=op,
                surface=surface,
                can_reindex_in_place=(scope_val == owning_tier),
            )
        change = scope_change(((r[1], r[2]) for r in rows), scope_val, project_root)
        if change is not None:
            return scope_change_detail(change, stored_key, op=op, surface=surface)
        # A plain pass refuses a mixed file only when it has to rebuild it.
        decision = await self._namespace_decision(decision_path)
        if decision.reason == "mixed_force_refused":
            return mixed_rebuild_detail(stored_key, decision.stored, op=op, surface=surface)
        return None

    _EXCLUDED_DIRS = frozenset(
        {
            ".venv",
            "venv",
            ".git",
            "node_modules",
            "__pycache__",
            ".pytest_cache",
            ".ruff_cache",
            ".mypy_cache",
            "dist",
            "build",
            ".tox",
            ".eggs",
            ".idea",
            ".vscode",
            # Directory-level secret stores. Never traverse even if a parent
            # is added to memory_dirs.
            ".aws",
            ".ssh",
            ".gnupg",
        }
    )

    _EXCLUDED_SUFFIXES = (".egg-info",)

    @classmethod
    def _is_excluded_part(cls, part: str) -> bool:
        """Check if a path component should be excluded."""
        if part in cls._EXCLUDED_DIRS:
            return True
        return any(part.endswith(suffix) for suffix in cls._EXCLUDED_SUFFIXES)

    def _discover_files(
        self,
        directory: Path,
        recursive: bool,
        *,
        index_roots: IndexRoots | None = None,
        unchecked: list[tuple[Path, str]] | None = None,
    ) -> list[Path]:
        supported = self.active_extensions()
        user_spec = self._get_user_exclude_spec()
        # Every candidate is judged against every root, so normalise each root
        # once for this walk, not once per file (#2966). A caller that also
        # runs the per-file guard passes its own memo so both share it.
        memory_dirs = (
            index_roots if index_roots is not None else IndexRoots(self._config.all_index_roots())
        )

        # One memo per walk: ``_under_nested_worktree`` probes the filesystem
        # for each directory between the bound and the file, and a walk
        # visits the same directories once per file in them.
        worktree_cache: WorktreeMemo = {}

        def is_excluded(fp: Path, rel: Path | None) -> bool:
            # User negation cannot override built-in exclusions.
            # ``_path_is_excluded`` checks both the absolute path and the rel
            # path under each memory_dir, which keeps built-in patterns
            # (e.g. ``**/.claude/**/*.meta.json``) effective even when
            # ``directory`` is the auto-discovered ``~/.claude/projects`` root
            # and the rel path no longer contains ``.claude/``.
            # ``walk_root``: a walk outside every configured root is bounded by
            # where it started, so a worktree nested below it is skipped (#2486).
            return _path_is_excluded(
                fp, memory_dirs, user_spec, worktree_cache=worktree_cache, walk_root=directory
            )

        def wanted(fp: Path) -> bool:
            if fp.suffix.lower() not in supported:
                return False
            rel = fp.relative_to(directory)
            if any(self._is_excluded_part(part) for part in rel.parts):
                return False
            return not is_excluded(fp, rel)

        files: list[Path] = []
        if recursive and unchecked is not None:
            # The ``stat`` comes first, as ``is_file()`` does below: the filters
            # resolve the entry, and only a file has been resolved here before.
            # An entry that could not be checked is named only if the walk
            # would otherwise take it.
            walk = directory.rglob("*")
            while True:
                try:
                    fp = next(walk)
                except StopIteration:
                    break
                except OSError as exc:
                    # The walk itself can raise part way. What it had not
                    # reached yet is unknown, and the caller is told so.
                    unchecked.append((directory, type(exc).__name__))
                    break
                refused: list[tuple[Path, str]] = []
                kind = _stat_kind(fp, refused)
                if refused:
                    if wanted(fp):
                        unchecked.extend(refused)
                elif kind == "file" and wanted(fp):
                    files.append(fp)
        elif recursive:
            for fp in directory.rglob("*"):
                if not fp.is_file():
                    continue
                if wanted(fp):
                    files.append(fp)
        else:
            # Non-recursive walk intentionally lists every entry matching a
            # supported extension without filtering via ``is_file()``, matching
            # ``directory.glob(f"*{ext}")`` so symlink loops and replaced
            # directories still reach the bulk paths and are held (#2906).
            for fp in directory.iterdir():
                if fp.suffix.lower() not in supported:
                    continue
                if is_excluded(fp, fp.relative_to(directory)):
                    continue
                files.append(fp)
        return sorted(files)


def _stat_kind(path: Path, unchecked: list[tuple[Path, str]]) -> Literal["file", "dir", "other"]:
    """``file``, ``dir`` or neither; an entry that cannot be checked goes to *unchecked*."""
    kind, error = stat_kind(path)
    if error is not None:
        unchecked.append((path, error))
    return kind if kind in ("file", "dir") else "other"  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Post-processing: merge short chunks + add overlap
# ---------------------------------------------------------------------------


def _estimate_tokens(text: str) -> int:
    """Rough token estimate: ~4 chars per token for English, ~2 for Korean."""
    korean = sum(1 for c in text if "\uac00" <= c <= "\ud7a3")
    ratio = 2 if korean > len(text) * 0.3 else 4
    return max(1, len(text) // ratio)


def _is_strict_prefix(shorter: tuple[str, ...], longer: tuple[str, ...]) -> bool:
    """True when ``shorter`` is a proper prefix of ``longer`` (ancestor→descendant)."""
    return len(shorter) < len(longer) and longer[: len(shorter)] == shorter


def _heading_level(heading: str) -> int:
    """Return the markdown heading level (``# X`` → 1, ``## X`` → 2), else 0.

    Non-markdown heading tokens (plain strings like ``"H1"``, ``"Section"``)
    return 0 so heuristics keyed on level only fire when the chunker really
    produced a markdown heading.
    """
    stripped = heading.lstrip()
    level = 0
    for ch in stripped:
        if ch == "#":
            level += 1
        else:
            break
    if level == 0 or level > 6:
        return 0
    if len(stripped) <= level or stripped[level] != " ":
        return 0
    return level


_SYMBOL_CODE_CHUNK_TYPES: frozenset[ChunkType] = frozenset(
    {
        ChunkType.PYTHON_CLASS,
        ChunkType.CODE_CLASS,
        ChunkType.PYTHON_FUNCTION,
        ChunkType.JS_FUNCTION,
        ChunkType.CODE_FUNCTION,
    }
)


def _is_code_chunk(chunk: Chunk) -> bool:
    """True when *chunk* comes from a source-code file or carries a code ChunkType."""
    return (
        chunk.metadata.source_file.suffix.lower() in ALL_CODE_EXTENSIONS
        or chunk.metadata.chunk_type in CODE_CHUNK_TYPES
    )


def _has_merged_code_symbols(chunk: Chunk) -> bool:
    """True when *chunk* already collapsed sibling leaf symbol names into ``retrieval_context``."""
    ctx = chunk.metadata.retrieval_context
    if not ctx:
        return False
    from memtomem.chunking.base import split_source_lines

    return any(line.strip().startswith("Symbols:") for line in split_source_lines(ctx))


def _code_symbol_parent_scope(chunk: Chunk) -> tuple[str, ...]:
    """Return the enclosing module/class scope of a symbol code chunk.

    An unmerged function or class ``("m", "Sym")`` has parent ``("m",)`` and a
    member ``("m", "A", "sym")`` has parent ``("m", "A")``. Once ``_merge_pair``
    collapses two homogeneous siblings, ``heading_hierarchy`` already *is* that
    common parent (``("m",)`` or ``("m", "A")``) and ``retrieval_context``
    records ``Symbols: ...`` — returning ``h`` directly lets 3+ short sibling
    functions or short sibling classes (e.g. one-line exception classes)
    continue packing while preventing ``("m", "A")`` merged members from
    crossing into a top-level ``("m", "Top")`` symbol.
    """
    h = chunk.metadata.heading_hierarchy
    if _has_merged_code_symbols(chunk):
        return h
    return h[:-1] if len(h) >= 2 else h


def _can_merge(current: Chunk, nxt: Chunk, *, current_is_short: bool = False) -> bool:
    """Check if two chunks can be merged.

    Guiding principle: "작을 때 관대, 클 때 엄격" — short chunks relax the
    hierarchy gate; larger chunks still need structural kinship
    (identical / headingless / sibling / same-path ancestor-descendant).

    For source-code chunks, merging obeys strict homogeneity invariants so
    ``chunk_type`` filters and symbol hierarchies never degrade:
    1. Distinct ``chunk_type`` values never merge (blocks ``CODE_BLOCK`` +
       symbol and ``class`` + ``function`` cross-merges).
    2. Homogeneous symbol chunks (classes with classes, functions with
       functions) only merge within the same enclosing module/class scope
       (:func:`_code_symbol_parent_scope`), preserving dropped names in
       ``Symbols: ...`` and blocking cross-scope merges.
    """
    if current.metadata.source_file != nxt.metadata.source_file:
        return False
    if _is_code_chunk(current) or _is_code_chunk(nxt):
        if current.metadata.chunk_type != nxt.metadata.chunk_type:
            return False
        ch = current.metadata.heading_hierarchy
        nh = nxt.metadata.heading_hierarchy
        ctype = current.metadata.chunk_type
        if ctype in _SYMBOL_CODE_CHUNK_TYPES:
            if not ch or not nh:
                return False
            if (
                ch == nh
                and not _has_merged_code_symbols(current)
                and not _has_merged_code_symbols(nxt)
            ):
                return True
            cur_parent = _code_symbol_parent_scope(current)
            nxt_parent = _code_symbol_parent_scope(nxt)
            return bool(cur_parent) and cur_parent == nxt_parent
        if ch == nh or not ch:
            return True
        if len(ch) >= 2 and len(nh) >= 2 and ch[:-1] == nh[:-1]:
            return True
        return bool(current_is_short and nh and ch[0] == nh[0])
    if current.metadata.heading_hierarchy == nxt.metadata.heading_hierarchy:
        return True
    # Allow headingless short chunk to merge forward into the next section
    if not current.metadata.heading_hierarchy:
        return True
    ch = current.metadata.heading_hierarchy
    nh = nxt.metadata.heading_hierarchy
    # Sibling: same direct parent, depth >= 2
    if len(ch) >= 2 and len(nh) >= 2 and ch[:-1] == nh[:-1]:
        return True
    # Same-path ancestor-descendant: parent section body next to its own
    # subsection (e.g. ``## 4`` intro body + ``## 4 > ### X``).
    if _is_strict_prefix(ch, nh) or _is_strict_prefix(nh, ch):
        return True
    if current_is_short and nh:
        # Tier 1: identical top-level root
        if ch[0] == nh[0]:
            return True
        # Tier 2: heading inversion (current deeper than next's root).
        cur_level = _heading_level(ch[0])
        nxt_level = _heading_level(nh[0])
        if cur_level and nxt_level and cur_level > nxt_level:
            return True
    return False


def _merged_hierarchy(current: Chunk, nxt: Chunk) -> tuple[str, ...]:
    """Pick the heading hierarchy for a merged chunk.

    - Identical / headingless: use the more specific one.
    - Otherwise: keep the common prefix; diverging leaves on either side are
      dropped from the hierarchy and restored inline via
      ``_build_merged_content``.

    Common-prefix unification (rather than descendant promotion) keeps chained
    merges honest: once a sibling-merge has already collapsed a hierarchy to
    its common ancestor, a later ancestor→descendant step could otherwise
    relabel the merged chunk with just one child's heading.
    """
    ch = current.metadata.heading_hierarchy
    nh = nxt.metadata.heading_hierarchy
    if ch == nh or not ch:
        return nh or ch
    common: list[str] = []
    for a, b in zip(ch, nh):
        if a == b:
            common.append(a)
        else:
            break
    return tuple(common) if common else nh


def _prepend_dropped_headings(content: str, dropped: tuple[str, ...]) -> str:
    """Prefix ``content`` with heading lines that would otherwise be lost.

    Used on sibling merges where the common-prefix resolution drops each
    chunk's diverging leaf heading(s).
    """
    if not dropped:
        return content
    header = "\n".join(dropped)
    return f"{header}\n\n{content}"


def _strip_chunk_overlap_sides(
    chunk: Chunk,
    *,
    strip_before: bool,
    strip_after: bool,
) -> tuple[str, tuple[int, ...]]:
    """Strip borrowed ``overlap_before`` / ``overlap_after`` text and rebuild ``line_map``."""
    content = chunk.content
    src_map = chunk.source_line_map()
    ob = chunk.metadata.overlap_before if strip_before else 0
    oa = chunk.metadata.overlap_after if strip_after else 0
    if ob <= 0 and oa <= 0:
        return content, src_map
    total = len(content)
    start = max(0, min(ob, total))
    end = max(start, total - max(0, oa))
    if ob > 0:
        while start < end and content[start] in ("\r", "\n"):
            start += 1
    if oa > 0:
        while end > start and content[end - 1] in ("\r", "\n"):
            end -= 1
    stripped = content[start:end]
    if not stripped:
        return "", (0,)
    first_line_idx = content.count("\n", 0, start)
    kept_line_count = stripped.count("\n") + 1
    rebuilt_map = src_map[first_line_idx : first_line_idx + kept_line_count]
    if len(rebuilt_map) < kept_line_count:
        rebuilt_map = rebuilt_map + (0,) * (kept_line_count - len(rebuilt_map))
    return stripped, rebuilt_map


def _build_merged_non_code_parts(
    current: Chunk,
    nxt: Chunk,
    merged_hierarchy: tuple[str, ...],
) -> tuple[str, tuple[int, ...], int, int, str]:
    """Merge two non-code chunks while stripping interior or heading-displaced borrowed overlap.

    Returns ``(content, line_map, overlap_before, overlap_after, open_code_fence)``.
    Whenever a dropped heading is restored in front of ``current``, ``current``'s
    borrowed ``overlap_before`` prefix is stripped before prepending the heading so
    borrowed text (such as a trailing closing fence from a prior sub-chunk) never
    becomes owned body content with ``overlap_before=0``. Interior ``current.overlap_after``
    and ``nxt.overlap_before`` are likewise stripped at the merge seam.
    """
    ch = current.metadata.heading_hierarchy
    nh = nxt.metadata.heading_hierarchy
    dropped_cur = ch[len(merged_hierarchy) :]
    dropped_nxt = nh[len(merged_hierarchy) :]

    cur_body, cur_map = _strip_chunk_overlap_sides(
        current,
        strip_before=bool(dropped_cur),
        strip_after=True,
    )
    if dropped_cur and current.metadata.open_code_fence:
        if cur_body:
            cur_body = f"{current.metadata.open_code_fence}\n{cur_body}"
            cur_map = (0,) + cur_map
        else:
            cur_body = current.metadata.open_code_fence
            cur_map = (0,)

    left = _prepend_dropped_headings(cur_body, dropped_cur)
    inherited_open_fence = "" if dropped_cur else current.metadata.open_code_fence

    nxt_body, nxt_map = _strip_chunk_overlap_sides(
        nxt,
        strip_before=True,
        strip_after=False,
    )
    if nxt.metadata.open_code_fence:
        from memtomem.chunking.markdown import unclosed_fence

        probe_left = f"{inherited_open_fence}\n{left}" if inherited_open_fence else left
        if dropped_nxt or unclosed_fence(probe_left) is None:
            if nxt_body:
                nxt_body = f"{nxt.metadata.open_code_fence}\n{nxt_body}"
                nxt_map = (0,) + nxt_map
            else:
                nxt_body = nxt.metadata.open_code_fence
                nxt_map = (0,)

    right = _prepend_dropped_headings(nxt_body, dropped_nxt)
    content = f"{left}\n\n{right}"
    labels = [
        (0,) * ("\n".join(dropped).count("\n") + 2) if dropped else ()
        for dropped in (dropped_cur, dropped_nxt)
    ]
    line_map = labels[0] + cur_map + (0,) + labels[1] + nxt_map
    kept_ob = 0 if dropped_cur else current.metadata.overlap_before
    kept_oa = nxt.metadata.overlap_after
    return content, line_map, kept_ob, kept_oa, inherited_open_fence


def _build_merged_content(current: Chunk, nxt: Chunk, merged_hierarchy: tuple[str, ...]) -> str:
    """Concatenate two chunks' bodies, restoring any headings dropped by
    hierarchy resolution so retrieval keeps the breadcrumb signal.
    """
    content, _, _, _, _ = _build_merged_non_code_parts(current, nxt, merged_hierarchy)
    return content


def _merge_code_retrieval_context(
    current: Chunk,
    nxt: Chunk,
    hierarchy: tuple[str, ...],
    *,
    cur_symbols: tuple[str, ...] = (),
    nxt_symbols: tuple[str, ...] = (),
) -> tuple[str, tuple[str, ...]]:
    """Build ``retrieval_context`` and structured symbol list for a merged code chunk.

    Carries merged symbol names as a structured ``tuple[str, ...]`` across
    merge passes rather than re-parsing ``Symbols: ...`` text, so Rust
    lifetimes (``Foo<'a>``), C++ operators (``operator<``), and multi-arg
    generics (``Foo<A, B>``) deduplicate losslessly.
    """
    cur_dropped = tuple(s for s in current.metadata.heading_hierarchy[len(hierarchy) :] if s)
    nxt_dropped = tuple(s for s in nxt.metadata.heading_hierarchy[len(hierarchy) :] if s)

    existing_contexts = [
        ctx.strip()
        for ctx in (current.metadata.retrieval_context, nxt.metadata.retrieval_context)
        if ctx and ctx.strip()
    ]
    if (
        not cur_dropped
        and not nxt_dropped
        and not cur_symbols
        and not nxt_symbols
        and not existing_contexts
    ):
        return "", ()

    from memtomem.chunking.base import split_source_lines

    breadcrumb = " > ".join(hierarchy)
    lines: list[str] = [breadcrumb] if breadcrumb else []
    symbols: list[str] = []
    for sym in (*cur_symbols, *cur_dropped, *nxt_symbols, *nxt_dropped):
        if sym and sym not in symbols:
            symbols.append(sym)
    extra_lines: list[str] = []
    for idx_ctx, raw_ctx in enumerate(
        (current.metadata.retrieval_context, nxt.metadata.retrieval_context)
    ):
        if not raw_ctx or not raw_ctx.strip():
            continue
        has_structured = bool(cur_symbols if idx_ctx == 0 else nxt_symbols)
        for raw_line in split_source_lines(raw_ctx.strip()):
            stripped = raw_line.strip()
            if not stripped or stripped == breadcrumb:
                continue
            if stripped.startswith("Symbols:"):
                if not has_structured:
                    for item in stripped.removeprefix("Symbols:").split(","):
                        name = item.strip()
                        if name and name not in symbols:
                            symbols.append(name)
            elif stripped not in extra_lines:
                extra_lines.append(stripped)
    if symbols:
        lines.append(f"Symbols: {', '.join(symbols)}")
    lines.extend(extra_lines)
    return "\n".join(lines), tuple(symbols)


def _merge_non_code_retrieval_context(
    current: Chunk,
    nxt: Chunk,
    hierarchy: tuple[str, ...],
    merged_content: str,
    *,
    overlap_before: int = 0,
    overlap_after: int = 0,
    open_code_fence: str = "",
) -> str:
    """Merge ``retrieval_context`` across two non-code chunks while refreshing breadcrumbs.

    Returns ``""`` when neither chunk carries ``retrieval_context`` (default).
    When Markdown code-fence enrichment populated either side, recomputes fence
    cues directly over *merged_content* (with its retained outer *overlap_before* /
    *overlap_after* stripped and *open_code_fence* honored) so enrichment always
    matches the stored merged body, including synthesized fence openers inserted
    when restoring dropped sibling headings.
    """
    cur_ctx = current.metadata.retrieval_context
    nxt_ctx = nxt.metadata.retrieval_context
    if not cur_ctx and not nxt_ctx:
        return ""

    from memtomem.chunking.base import split_source_lines
    from memtomem.chunking.markdown import (
        build_markdown_fence_retrieval_context,
        is_markdown_fence_cue_line,
        locate_markdown_fences_with_continuation,
    )

    old_breadcrumbs = {
        " > ".join(h)
        for h in (current.metadata.heading_hierarchy, nxt.metadata.heading_hierarchy)
        if h
    }
    had_fence_cue = False
    custom_lines: list[str] = []
    for raw_ctx in (cur_ctx, nxt_ctx):
        if not raw_ctx:
            continue
        for raw_line in split_source_lines(raw_ctx):
            stripped = raw_line.strip()
            if not stripped or stripped in old_breadcrumbs:
                continue
            if is_markdown_fence_cue_line(stripped):
                had_fence_cue = True
            elif stripped not in custom_lines:
                custom_lines.append(stripped)

    fence_ctx = ""
    if had_fence_cue:
        total = len(merged_content)
        own_s = max(0, min(overlap_before, total))
        own_e = max(own_s, total - max(0, overlap_after))
        if overlap_before > 0:
            while own_s < own_e and merged_content[own_s] in ("\r", "\n"):
                own_s += 1
        if overlap_after > 0:
            while own_e > own_s and merged_content[own_e - 1] in ("\r", "\n"):
                own_e -= 1
        owned_merged = merged_content[own_s:own_e]
        merged_fences = locate_markdown_fences_with_continuation(
            owned_merged,
            inherited_fence=open_code_fence,
        )
        fence_ctx = build_markdown_fence_retrieval_context(
            owned_merged,
            hierarchy,
            precomputed_fences=merged_fences,
        )
    if fence_ctx and not custom_lines:
        return fence_ctx
    if not fence_ctx and not custom_lines:
        return ""

    breadcrumb = " > ".join(hierarchy)
    lines: list[str] = []
    if fence_ctx:
        lines.extend(split_source_lines(fence_ctx))
    elif breadcrumb:
        lines.append(breadcrumb)
    for line in custom_lines:
        if line not in lines:
            lines.append(line)
    return "\n".join(lines)


def _merge_pair(
    current: Chunk,
    nxt: Chunk,
    *,
    symbol_store: dict[int, tuple[str, ...]] | None = None,
    source_lines: Sequence[str] | None = None,
) -> Chunk:
    """Produce a single Chunk by merging ``current`` and ``nxt``.

    Uses ``dataclasses.replace`` so any ``ChunkMetadata`` field added
    after this code was written carries through the merge automatically
    — explicit constructor arguments would silently drop new fields.
    Today this matters for ``scope`` / ``project_root`` (ADR-0011) and
    ``valid_from_unix`` / ``valid_to_unix`` (temporal-validity RFC),
    all of which need to survive merge so search still respects scope
    boundaries and validity windows on merged output. Mirrors
    :meth:`_apply_namespace` / :meth:`_apply_scope`.
    """
    hierarchy = _merged_hierarchy(current, nxt)
    entry_times = [
        t for t in (current.metadata.entry_created_at, nxt.metadata.entry_created_at) if t
    ]
    if _is_code_chunk(current) or _is_code_chunk(nxt):
        content = f"{current.content}\n\n{nxt.content}"
        cur_syms = symbol_store.pop(id(current), ()) if symbol_store is not None else ()
        nxt_syms = symbol_store.pop(id(nxt), ()) if symbol_store is not None else ()
        merged_ctx, merged_syms = _merge_code_retrieval_context(
            current,
            nxt,
            hierarchy,
            cur_symbols=cur_syms,
            nxt_symbols=nxt_syms,
        )
        omits_nonblank_gap = False
        if (
            source_lines is not None
            and 1 <= current.metadata.end_line < nxt.metadata.start_line - 1
        ):
            gap = source_lines[
                current.metadata.end_line : min(len(source_lines), nxt.metadata.start_line - 1)
            ]
            omits_nonblank_gap = any(line.strip() for line in gap)
        new_meta = dataclasses.replace(
            current.metadata,
            heading_hierarchy=hierarchy,
            end_line=nxt.metadata.end_line,
            retrieval_context=merged_ctx,
            tags=tuple(set(current.metadata.tags) | set(nxt.metadata.tags)),
            source_read_only=(
                current.metadata.source_read_only
                or nxt.metadata.source_read_only
                or omits_nonblank_gap
            ),
            entry_created_at=min(entry_times) if entry_times else None,
        )
        line_map = current.source_line_map() + (0,) + nxt.source_line_map()
        merged_chunk = Chunk(content=content, metadata=new_meta, line_map=line_map)
        if symbol_store is not None and merged_syms:
            symbol_store[id(merged_chunk)] = merged_syms
        return merged_chunk

    content, line_map, kept_ob, kept_oa, kept_open_fence = _build_merged_non_code_parts(
        current, nxt, hierarchy
    )
    merged_non_code_ctx = _merge_non_code_retrieval_context(
        current,
        nxt,
        hierarchy,
        content,
        overlap_before=kept_ob,
        overlap_after=kept_oa,
        open_code_fence=kept_open_fence,
    )
    new_meta = dataclasses.replace(
        current.metadata,
        heading_hierarchy=hierarchy,
        # Packing distinct sections gives the result no single occurrence.
        section_start_line=(
            current.metadata.section_start_line
            if current.metadata.section_start_line == nxt.metadata.section_start_line
            else None
        ),
        end_line=nxt.metadata.end_line,
        retrieval_context=merged_non_code_ctx,
        tags=tuple(set(current.metadata.tags) | set(nxt.metadata.tags)),
        overlap_before=kept_ob,
        overlap_after=kept_oa,
        open_code_fence=kept_open_fence,
        # A merged chunk was written when its earliest entry was (ADR-0043 §5).
        entry_created_at=min(entry_times) if entry_times else None,
    )
    return Chunk(content=content, metadata=new_meta, line_map=line_map)


def _drop_storage_key_copies(chunks: list[Chunk]) -> list[Chunk]:
    """Keep the first chunk of each storage key ``(content_hash, start_line)``.

    Identical text can sit twice on one line: two declarations on one line of
    code each take the whole line, and a structured value can hold a separator
    PyYAML breaks on but ``\\n`` does not. Storage keys rows on that pair: an
    insert keeps one of the two and a line-range refresh fails on the unique
    index. The bytes dropped stay at that line in the chunk kept.
    """
    seen: set[tuple[str, int]] = set()
    kept: list[Chunk] = []
    for chunk in chunks:
        key = (chunk.content_hash, chunk.metadata.start_line)
        if key not in seen:
            seen.add(key)
            kept.append(chunk)
    return kept


def _merge_short_chunks(
    chunks: list[Chunk],
    min_tokens: int,
    max_tokens: int = 0,
    target_tokens: int = 0,
    *,
    source_lines: Sequence[str] | None = None,
) -> list[Chunk]:
    """Merge consecutive same-source chunks into semantically coherent groups.

    Three passes:
    - Pass 1 (min enforcement): forward-merge while cur < min_tokens, ignoring
      the hierarchy gate so orphan micro-chunks (frontmatter, stray short
      sections) always get absorbed.
    - Pass 2 (greedy packing): when ``target_tokens`` > 0, keep packing adjacent
      hierarchy-compatible siblings/descendants while cur < target AND
      combined <= max. Set ``target_tokens=0`` to disable.
    - Pass 3 (tail backward sweep): if the final chunk is still < min, try
      merging it into its predecessor once.

    ``max_tokens`` caps every merge; ``min_tokens <= 0`` skips all passes.
    """
    if min_tokens <= 0 or len(chunks) <= 1:
        return chunks

    if max_tokens <= min_tokens:
        max_tokens = max(min_tokens * 4, 512)

    # Keep the pieces of a heading path that occurs more than once apart from
    # their neighbours, including a sibling or preamble that would otherwise
    # swallow the first one. One long section split into pieces is not that: its
    # short tail still packs with the next section.
    path_starts: dict[tuple[Path, tuple[str, ...]], set[int]] = {}
    for c in chunks:
        if c.metadata.section_start_line is not None:
            path = (c.metadata.source_file, c.metadata.heading_hierarchy)
            path_starts.setdefault(path, set()).add(c.metadata.section_start_line)

    def has_repeated_path(meta: ChunkMetadata) -> bool:
        # Packed siblings inherit their parent's path without belonging to
        # any one occurrence of that parent.
        return (
            meta.section_start_line is not None
            and len(path_starts.get((meta.source_file, meta.heading_hierarchy), ())) > 1
        )

    def can_pack(left: Chunk, right: Chunk, *, current_is_short: bool = False) -> bool:
        a, b = left.metadata, right.metadata
        if a.section_start_line != b.section_start_line and (
            has_repeated_path(a) or has_repeated_path(b)
        ):
            return False
        return _can_merge(left, right, current_is_short=current_is_short)

    symbol_store: dict[int, tuple[str, ...]] = {}

    # ---- Pass 1: min enforcement (hierarchy-agnostic) ----
    pass1: list[Chunk] = []
    i = 0
    while i < len(chunks):
        c = chunks[i]
        cur_tokens = _estimate_tokens(c.content)
        while (
            cur_tokens < min_tokens
            and i + 1 < len(chunks)
            and can_pack(c, chunks[i + 1], current_is_short=True)
        ):
            nxt = chunks[i + 1]
            nxt_tokens = _estimate_tokens(nxt.content)
            merged_tokens = cur_tokens + nxt_tokens + 1
            # Honor the max_tokens ceiling, except when it was already
            # breached upstream (the chunker uses a 4 char/token ratio
            # while Korean-heavy text re-estimates at 2 char/token, so
            # already-emitted chunks can sit above max). Merging a short
            # orphan into an over-ceiling neighbour does not meaningfully
            # worsen the chunk size, and preserves the orphan's context.
            if merged_tokens > max_tokens and nxt_tokens <= max_tokens:
                break
            c = _merge_pair(c, nxt, symbol_store=symbol_store, source_lines=source_lines)
            cur_tokens = _estimate_tokens(c.content)
            i += 1
        pass1.append(c)
        i += 1

    # ---- Pass 2: greedy packing (hierarchy-respecting) ----
    if target_tokens > min_tokens and len(pass1) > 1:
        pass2: list[Chunk] = []
        i = 0
        while i < len(pass1):
            c = pass1[i]
            cur_tokens = _estimate_tokens(c.content)
            while cur_tokens < target_tokens and i + 1 < len(pass1) and can_pack(c, pass1[i + 1]):
                nxt = pass1[i + 1]
                merged_tokens = cur_tokens + _estimate_tokens(nxt.content) + 1
                if merged_tokens > max_tokens:
                    break
                c = _merge_pair(c, nxt, symbol_store=symbol_store, source_lines=source_lines)
                cur_tokens = _estimate_tokens(c.content)
                i += 1
            pass2.append(c)
            i += 1
    else:
        pass2 = pass1

    # ---- Pass 3: tail backward sweep ----
    if len(pass2) >= 2:
        last = pass2[-1]
        last_tokens = _estimate_tokens(last.content)
        if last_tokens < min_tokens:
            prev = pass2[-2]
            prev_tokens = _estimate_tokens(prev.content)
            combined = prev_tokens + last_tokens + 1
            # Broken-ceiling rescue (same rationale as Pass 1): if prev was
            # already above max, absorbing the tail orphan is fine.
            within_ceiling = combined <= max_tokens or prev_tokens > max_tokens
            if within_ceiling and can_pack(prev, last, current_is_short=True):
                pass2[-2] = _merge_pair(
                    prev, last, symbol_store=symbol_store, source_lines=source_lines
                )
                pass2.pop()

    return pass2


def _add_overlap(chunks: list[Chunk], overlap_tokens: int) -> list[Chunk]:
    """Add token overlap between adjacent chunks from the same source file.

    Each chunk gets a suffix from the previous chunk (overlap_before)
    and a prefix from the next chunk (overlap_after).
    overlap_before/overlap_after in metadata record the char count of overlap
    so consumers can strip it for deduplication (e.g., document reconstruction).
    """
    if overlap_tokens <= 0 or len(chunks) <= 1:
        return chunks

    overlap_chars = min(overlap_tokens * 3, 5000)  # rough token→char, capped

    result: list[Chunk] = []
    for i, c in enumerate(chunks):
        prefix = ""
        suffix = ""
        ob = 0  # overlap_before char count
        oa = 0  # overlap_after char count

        prefix_map: tuple[int, ...] = ()
        suffix_map: tuple[int, ...] = ()

        # Borrow from previous chunk (same file)
        if i > 0 and chunks[i - 1].metadata.source_file == c.metadata.source_file:
            prev_content = chunks[i - 1].content
            prefix = (
                prev_content[-overlap_chars:] if len(prev_content) > overlap_chars else prev_content
            )
            ob = len(prefix)
            first = prev_content.count("\n", 0, len(prev_content) - ob)
            prefix_map = tuple(-abs(n) for n in chunks[i - 1].source_line_map()[first:])

        # Borrow from next chunk (same file)
        if i + 1 < len(chunks) and chunks[i + 1].metadata.source_file == c.metadata.source_file:
            next_content = chunks[i + 1].content
            suffix = (
                next_content[:overlap_chars] if len(next_content) > overlap_chars else next_content
            )
            oa = len(suffix)
            suffix_map = tuple(
                -abs(n) for n in chunks[i + 1].source_line_map()[: suffix.count("\n") + 1]
            )

        if ob == 0 and oa == 0:
            result.append(c)
            continue

        parts = []
        if prefix:
            parts.append(prefix)
        parts.append(c.content)
        if suffix:
            parts.append(suffix)

        new_content = "\n".join(parts)
        body_len = len(c.content)
        prev_ob = max(0, min(c.metadata.overlap_before, body_len))
        prev_oa = max(0, min(c.metadata.overlap_after, body_len - prev_ob))
        if prev_ob > 0:
            inner_sep = 0
            while prev_ob + inner_sep < body_len - prev_oa and c.content[prev_ob + inner_sep] in (
                "\r",
                "\n",
            ):
                inner_sep += 1
            total_ob = (ob + 1 + prev_ob + inner_sep) if ob > 0 else prev_ob
        else:
            total_ob = ob
        if prev_oa > 0:
            inner_tail_sep = 0
            while body_len - prev_oa - inner_tail_sep > prev_ob and c.content[
                body_len - prev_oa - inner_tail_sep - 1
            ] in ("\r", "\n"):
                inner_tail_sep += 1
            total_oa = (oa + 1 + prev_oa + inner_tail_sep) if oa > 0 else prev_oa
        else:
            total_oa = oa
        # ``dataclasses.replace`` so future ``ChunkMetadata`` fields
        # (scope / project_root / valid_from_unix / valid_to_unix /
        # next-RFC additions) carry through automatically. Explicit
        # constructor args would silently drop fields the merger
        # doesn't know about — same rationale as :meth:`_merge_pair`.
        new_meta = dataclasses.replace(c.metadata, overlap_before=total_ob, overlap_after=total_oa)
        # Borrowed lines keep the source lines they came from, negated.
        line_map = prefix_map + c.source_line_map() + suffix_map
        result.append(Chunk(content=new_content, metadata=new_meta, line_map=line_map))
    return result
