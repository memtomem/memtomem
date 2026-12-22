"""Atomic write primitives for context-gateway fan-out targets.

A crash, SIGKILL, or OOM between the truncate and the flush of a plain
``Path.write_text`` leaves the target file empty or half-written — which, for
``~/.claude/settings.json`` or ``.claude/agents/<name>.md``, reloads on the
next runtime start as "no hooks / no agents configured". Every gateway write
site funnels through the helpers in this module so the worst a crash can do
is leave a ``.<name>.*.tmp`` sibling that the next successful write will
overwrite.

The pattern is ``tempfile.mkstemp`` in the same directory + ``os.replace``,
which is an atomic rename on POSIX and Windows.

Threat model is **accidental** (crash / kill), not adversarial — the
``context/`` package is the boundary where that hardening lives.

See also: :func:`memtomem.config._atomic_write_json`, which predates this
module and covers ``~/.memtomem/config.json`` specifically.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
import stat
import sys
import tempfile
import time
import unicodedata
from collections.abc import Iterable, Sequence
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import IO, AsyncIterator, Callable, Iterator

import portalocker

from memtomem._lock_errors import (
    LOCK_CALL_ERRORS_WIDE,
    is_lock_contention,
    raise_lock_io_failure,
)
from memtomem.storage.sqlite_helpers import resolve_path

logger = logging.getLogger(__name__)

__all__ = [
    "AppendLockError",
    "COPY_SKIP_NAMES",
    "DIRTY_SKIP_SUFFIXES",
    "StrictTreeError",
    "async_detached_source_lock",
    "async_existing_memory_file_lock",
    "async_file_lock",
    "async_memory_file_lock",
    "async_noncreating_file_lock",
    "async_writable_memory_file_lock",
    "atomic_write_bytes",
    "atomic_write_text",
    "copy_tree_atomic",
    "copy_tree_strict",
    "detached_source_lock_key",
    "fsync_dir",
    "hardlink_tree_strict",
    "installed_at_from_dest",
    "is_copy_skipped_rel",
    "iter_installed_files",
    "link_or_copy_file",
    "memory_lock_path",
    "observe_lock_contention",
    "ordered_detached_sources",
    "writable_memory_file_lock",
    "rename_no_replace",
    "validate_tree_strict",
    "write_tree_payload",
]


COPY_SKIP_NAMES: frozenset[str] = frozenset({".git", ".DS_Store", "__pycache__"})
"""Entry names :func:`copy_tree_atomic` refuses to mirror.

- ``.git`` — wiki asset trees should never carry a nested git dir, but a
  stray one would otherwise get copied verbatim into ``<project>/.memtomem/``.
- ``.DS_Store`` — macOS Finder side-effect; quietly skipped so wikis stay
  clean even when curated through the GUI.
- ``__pycache__`` — Python bytecode caches that test/automation runs may
  drop into a wiki tree; never wanted in a project's canonical surface.
"""


DIRTY_SKIP_SUFFIXES: frozenset[str] = frozenset({".bak"})
"""Suffix patterns the installed-file walker excludes.

Shared by :func:`iter_installed_files` (the filter for
:func:`memtomem.context.dirty.is_asset_dirty` and the install-time
capture helper) and, via ``skip_suffixes``, by the wiki-install
``copy_tree_atomic`` call sites — so the installed surface equals the
tracked surface and a wiki-shipped ``*.bak`` can neither dodge dirty
tracking nor collide with the ``--force`` preservation namespace
(#1247).

``.bak`` — sibling files created by ``mm context update --force`` to
preserve user edits before overwriting with wiki bytes. They live in the
dest tree by design and carry the user's pre-update mtime, so without
this skip they would trip the next ``mm context update`` into
``reason="dirty"`` purely on the prior backup, refusing every future
update until the user manually deletes the ``.bak``.
"""


_lock_contention_hook: Callable[[Path], None] | None = None


@contextmanager
def observe_lock_contention(callback: Callable[[Path], None]) -> Iterator[None]:
    """Invoke *callback(lock_path)* after each failed ``LOCK_EX | LOCK_NB`` poll.

    Test seam for proving that two callers actually contended at the OS lock
    primitive before the current holder releases. Refuses nesting so concurrent
    observers cannot silently drop each other's callback.
    """
    global _lock_contention_hook
    if _lock_contention_hook is not None:
        raise RuntimeError("lock contention observer is already installed")
    _lock_contention_hook = callback
    try:
        yield
    finally:
        _lock_contention_hook = None


def _notify_lock_contention(lock_path: Path) -> None:
    if _lock_contention_hook is not None:
        _lock_contention_hook(lock_path)


def _release_quietly(fp: IO[bytes], lock_path: Path) -> None:
    """Unlock *fp* on a failing exit, swallowing (but logging) an unlock error.

    Only ever called while another exception is propagating. Suppressing here
    is not "ignoring the error": ``portalocker.unlock`` raises a raw ``OSError``
    on POSIX and a ``LockException`` on Windows, and either one replacing the
    body's exception is exactly the masking #2229 is about — a caller's
    ``except WikiTargetChangedError`` arm would instead see a release failure it
    has no branch for. The lock is dropped anyway by the
    :func:`_close_quietly` that follows — closing the descriptor releases it —
    so the only thing lost is the report, which the warning below preserves.
    """
    try:
        portalocker.unlock(fp)
    except Exception:  # noqa: BLE001 - reported, never raised over the body's exception
        logger.warning("releasing %s failed while unwinding an error", lock_path, exc_info=True)


def _close_quietly(fp: IO[bytes], lock_path: Path) -> None:
    """Close *fp* while another exception propagates, reporting any failure.

    The release twin of :func:`_release_quietly` — closing is what actually
    drops the lock, so it must still happen, but a ``close`` that raises on
    the way out would mask the error the caller is already handling (#2229).
    On the success path the close is left bare, where its failure is the only
    thing that went wrong and belongs to the caller.

    Swallowing it does not strand the descriptor: a buffered ``close`` shuts
    its raw stream even when the flush that precedes it raises, and ``close``
    (2) releases the descriptor whether or not it reports an error. There is
    deliberately no ``os.close(fd)`` fallback — after a partial close that fd
    number can already belong to something else, and closing it would be a
    far worse bug than the one being reported.
    """
    try:
        fp.close()
    except Exception:  # noqa: BLE001 - reported, never raised over the body's exception
        logger.warning("closing %s failed while unwinding an error", lock_path, exc_info=True)


# One name chooses the branch of :func:`_open_creating_sidecar` and supplies its
# flag, so a test that sets it to 0 runs the branch a platform without the flag runs.
_SIDECAR_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _sidecar_link_refusal(lock_path: Path) -> OSError:
    return OSError(
        errno.ELOOP,
        "lock file is a symbolic link, or its path has a symbolic link loop",
        str(lock_path),
    )


def _sidecar_kind_refusal(lock_path: Path) -> OSError:
    return OSError(errno.EINVAL, "lock file is not a regular file", str(lock_path))


def _open_creating_sidecar(lock_path: Path) -> int:
    """Open the lock file at *lock_path*, creating it, and refuse a link at that name.

    A link at a lock file's name would otherwise have its target created and
    locked, wherever it points: inside a ``read_only_memory_dirs`` root, or any
    directory the link names (#4037). A link there is refused with ``ELOOP``.
    Something else that is not a regular file either fails the open with the
    open's own error (a directory, on POSIX) or, once opened or seen before
    the open, is refused with ``EINVAL``. All are plain ``OSError``: the lock
    could not be established (#2229).

    Where the platform has ``O_NOFOLLOW`` the open itself refuses a link, with
    nothing in between. Where it does not (Windows), the name is looked at
    first and a link or junction there is refused before the open. A link
    swapped in between that look and the open is still followed: its target can
    be created and locked, and the caller's body runs holding that lock.
    Closing it needs a reparse-point-aware ``CreateFileW``. The append writers'
    opener has the same race, but they resolve the whole path before the open
    and check the held descriptor against the name afterwards
    (:func:`_require_sidecar_still_named`); this open does neither.

    Absence keeps its own type only when the open raises it: a parent that is
    gone answers ``FileNotFoundError`` / ``NotADirectoryError`` here exactly as
    the bare open did, which is what ``degrade_on_missing_parent`` decides on.
    Once a descriptor exists, every failure to check it is the ``EINVAL``
    refusal, so nothing after a successful open reads as a missing parent.

    ``O_NONBLOCK`` lets a FIFO at the name reach the type check instead of
    waiting in the open for a peer.
    """
    if not _SIDECAR_O_NOFOLLOW:
        try:
            found = os.stat(lock_path, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            pass  # nothing there to look at: the open answers for it
        else:
            # A junction keeps a directory's mode bits, so it is asked first.
            if stat.S_ISLNK(found.st_mode) or lock_path.is_junction():
                raise _sidecar_link_refusal(lock_path)
            if not stat.S_ISREG(found.st_mode):
                raise _sidecar_kind_refusal(lock_path)
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | _SIDECAR_O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        # ``ELOOP`` is the usual answer to ``O_NOFOLLOW`` on a link; FreeBSD
        # says ``EMLINK``.
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise _sidecar_link_refusal(lock_path) from exc
        raise
    try:
        try:
            opened = os.fstat(fd)
        except OSError as exc:
            raise _sidecar_kind_refusal(lock_path) from exc
        if not stat.S_ISREG(opened.st_mode):
            raise _sidecar_kind_refusal(lock_path)
    except BaseException:
        # The refusal is what the caller acts on; a failed close must not
        # replace it (an ``ENOENT`` from it would read as a missing parent).
        try:
            os.close(fd)
        except OSError:
            logger.warning("closing the refused lock file %s failed", lock_path, exc_info=True)
        raise
    return fd


@contextmanager
def _file_lock(
    lock_path: Path,
    *,
    timeout: float | None = None,
    create_parent: bool = True,
    prepare: Callable[[], None] | None = None,
) -> Iterator[None]:
    """Cross-process exclusive lock on a sidecar lockfile.

    Locking the data file directly does **not** survive ``os.replace`` —
    the lock is on the inode, and the rename swaps the inode mid-operation
    so concurrent writers race on stale fds. The fix is to lock a sibling
    (``feedback_sidecar_lockfile_for_replaced_files.md``, PR #548). The
    lockfile itself is never renamed, so its inode is stable.

    Cross-platform via ``portalocker`` (POSIX ``fcntl.flock`` / Windows
    ``msvcrt.locking``, portalocker's default exclusive-lock backend since
    3.2). Locks attach per open file description (POSIX) / per open handle
    (Windows), so two acquisitions in the *same* process (separate
    ``os.open`` fds) still contend — which is what makes the in-process
    contention tests meaningful — including on Windows, where those
    timeout tests run unskipped in CI.

    ``timeout`` (seconds): ``None`` (default) hands ``LOCK_EX`` to the
    backend's own blocking mode — an unbounded wait on POSIX; on Windows
    ``msvcrt.locking`` detects contention and can raise ``AlreadyLocked``
    instead of waiting (#759), so callers that must not fail on contention
    pass a bound and retry. Correct as-is for the narrow
    ``load → mutate → atomic_write_bytes`` windows in
    :mod:`memtomem.context.lockfile` / :mod:`memtomem.context.projects`. Pass a
    bound when the lock is acquired from a context that must not block forever
    — e.g. an async web handler offloading to a worker thread, where an
    unbounded wait would leave an un-cancellable thread writing after the
    handler's own timeout already returned (#1145 review). On expiry we raise
    ``TimeoutError`` having acquired nothing, so the caller can surface a
    clean "aborted, retry" instead of orphaning the thread.

    Failure contract (#2229), three outcomes a caller can classify:

    * ``TimeoutError`` — *contention*, on the bounded path. Someone holds the
      lock; retrying is the right advice ("busy", HTTP 503). Unbounded
      (``timeout=None``) there is no budget to convert against, so contention
      keeps whatever type the backend gave it — on POSIX it simply waits, and
      on Windows it can surface as ``portalocker.AlreadyLocked`` (#759), which
      is why a caller that must not fail on contention passes a bound.
    * ``OSError`` — the lock could not be *established or acquired*: its
      directory/file could not be made or opened, or the lock call itself
      failed (``EIO``, ``ENOLCK``, an NFS ``EOFError``, a non-lock-violation
      Win32 error). Retry-proof, and raised as soon as it is seen rather
      than after the budget expires. ``wiki.commit`` turns it into
      :class:`~memtomem.wiki.commit.WikiLockUnavailableError` (#2227); the
      destructive CLIs route it to their repair-the-path remediation.
    * Whatever the caller's own body raised — never replaced by a failure to
      unlock or to close on the way out. Both are still attempted and their
      failures logged; releasing the descriptor is what drops the lock, and
      the OS reclaims it even when ``close`` itself reports an error.

    ``prepare`` runs before ``os.open`` when provided so callers can validate
    or create the parent with stricter checks than ``mkdir(parents=True)``.
    """
    if prepare is not None:
        prepare()
    try:
        if create_parent:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
    except FileExistsError as exc:
        # ``exist_ok=True`` swallows this only when what is already there IS a
        # directory; a plain file or a dangling symlink on the store's own path
        # still raises (#2319). Letting a bare ``FileExistsError`` out of the
        # LOCK is worse than it looks: every canonical mutation enters through
        # here, and several of them use that exact type as their own "the
        # destination is taken" signal — so an unusable store path arrives at
        # the caller wearing the costume of a routine collision, pointing the
        # operator at an artifact that does not exist. It also lands before any
        # guard in the caller's body, which is why translating it there is not
        # enough. ``ENOTDIR`` says what is actually wrong and is not a
        # ``FileExistsError``, so no collision arm catches it.
        raise NotADirectoryError(
            errno.ENOTDIR,
            f"lock directory is not a directory: {lock_path.parent}",
            str(lock_path),
        ) from exc
    # os.open + os.fdopen: pin 0o600 mode while still handing portalocker
    # a file object — its Windows backend calls .fileno() on the argument,
    # so a bare fd int won't do.
    fd = _open_creating_sidecar(lock_path)
    try:
        fp = os.fdopen(fd, "rb+")
    except BaseException:
        os.close(fd)
        raise
    try:
        if timeout is None:
            try:
                portalocker.lock(fp, portalocker.LOCK_EX)
            except LOCK_CALL_ERRORS_WIDE as exc:
                # No budget to burn on this branch, but the classification
                # still has to hold: a lock-call I/O failure arrives as
                # ``OSError`` here exactly as it does on the bounded one
                # (#2229). Contention keeps its own type — Windows'
                # ``msvcrt.locking`` can report a held lock instead of waiting
                # (#759) and an unbounded caller has no timeout to convert it
                # into.
                if not is_lock_contention(exc):
                    raise_lock_io_failure(exc, lock_path, label="file")
                raise
        else:
            # Non-blocking poll with exponential backoff until the deadline.
            # On expiry we have NOT acquired the lock (every attempt used
            # ``LOCK_NB``), so raising here skips the ``yield``/``unlock`` pair
            # below — no spurious unlock of a lock we never held.
            deadline = time.monotonic() + timeout
            delay = 0.05
            while True:
                try:
                    portalocker.lock(fp, portalocker.LOCK_EX | portalocker.LOCK_NB)
                    break
                except LOCK_CALL_ERRORS_WIDE as exc:
                    # Only genuine contention is worth polling. A lock-call
                    # I/O failure (``EIO``, ``ENOLCK``, an NFS ``EOFError``, a
                    # non-lock-violation Win32 error) is retry-proof, so
                    # waiting out the budget and then reporting "held by
                    # another process" would burn the caller's time and point
                    # it at a holder that does not exist (#2229).
                    if not is_lock_contention(exc):
                        raise_lock_io_failure(exc, lock_path, label="file")
                    _notify_lock_contention(lock_path)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"could not acquire {lock_path} within {timeout:g}s "
                            f"(held by another process)"
                        ) from None
                    time.sleep(min(delay, remaining))
                    delay = min(delay * 2, 0.5)
        try:
            yield
        except BaseException:
            # The body already failed; an unlock failure must not replace its
            # exception, or a caller's classified ``except`` arms see a raw
            # ``OSError`` from the release instead of what actually went wrong
            # (#2229). ``fp.close()`` below drops the lock regardless.
            # ``BaseException`` on purpose: ``CancelledError`` and
            # ``KeyboardInterrupt`` must survive this too.
            _release_quietly(fp, lock_path)
            raise
        portalocker.unlock(fp)
    except BaseException:
        # Same rule for the descriptor: a failing ``close`` must not become
        # the exception the caller sees, whether that is the body's error, a
        # classified acquisition failure, or a success-path unlock error.
        _close_quietly(fp, lock_path)
        raise
    fp.close()


def _lock_path_for(data_path: Path) -> Path:
    """Sidecar lockfile path for *data_path* (``.{name}.lock`` next to it)."""
    return data_path.parent / f".{data_path.name}.lock"


def memory_lock_path(data_path: Path, *, resolved: bool = False) -> Path:
    """L2 sidecar path for a MEMORY file — always keyed on the resolved path.

    The memory-file domain's invariant is **one resolved path, one sidecar**,
    so a symlinked alias shares its target's sidecar (hard links do not, see
    below). ``IndexEngine`` resolves before keying (``_index_file_locked``), so a
    caller that keys on an unresolved path takes a *different* lockfile for the
    same file whenever a symlink is involved: a CRUD span holding
    ``.alias.md.lock`` does not exclude an indexer holding ``.target.md.lock``,
    and since #2105 the bulk path holds no ``_index_lock`` either, so nothing
    else stands between them (#2130).

    Use this — never bare ``_lock_path_for`` — for every memory-file (L2)
    acquire. ``test_context_c0_prelude_guard`` enforces that on every site it
    classifies ``MEMORY_L2``. ``expanduser`` because config-derived memory dirs
    may still carry a ``~``; ``resolve`` is non-strict, so a day file that does
    not exist yet still gets its parents resolved. Pass ``resolved=True`` only
    for a path already resolved by the writer, to preserve that decision.

    **Hard links are not unified.** A hard-linked name has no target to resolve
    to, so each name of such a file gets its own sidecar and writers through
    two names do not exclude each other. The in-place writers refuse a file
    whose descriptor reports more than one link instead (``append_blocks``,
    ``_rewrite_in_place`` and ``restore_pre_image_quietly`` in
    ``tools/memory_writer.py``, #3985).

    NOT for the context-artifact domain: ``canonical_lock_path`` deliberately
    resolves only the root and keys on the artifact NAME, so flat ``<name>.md``
    and dir ``<name>/`` share one lock (ADR-0030 §6).
    """
    return _lock_path_for(data_path if resolved else resolve_path(data_path.expanduser()))


# --- Memory-file cross-process CRUD serialization (issue #1587) -------------
#
# Lock-ordering invariant for the memory-file domain. Levels are acquired
# low→high; NEVER acquire a lower level while holding a higher one; within a
# level, multi-acquires MUST use sorted key order.
#
#   L0  debounce queue _Lock (indexing/debounce.py) — CLI hook path only.
#   L1  per-file asyncio.Lock — AppContext.get_memory_file_lock. Multi: sorted
#       keys. In-process, MCP-server-scope only.
#   L2  cross-process sidecar lock — ``async_file_lock(memory_lock_path(f))``
#       for memory files; ``_lock_path_for`` direct only in the disjoint
#       domains below (config.json, settings, projects).
#       Multi: sorted by str(lock_path) (memory-migrate). From ANY event loop
#       acquire ONLY via ``async_file_lock`` (never the blocking ``_file_lock``
#       synchronously on a loop): a sync ``LOCK_EX`` here can block the loop
#       while the current holder is a *suspended task on the same loop*
#       (portalocker/flock contends between fds within one process) = permanent
#       deadlock. ``async_file_lock`` is itself two-layered — an in-process
#       asyncio guard THEN the cross-process flock — so same-process callers
#       queue in memory instead of burning the flock's bounded poll budget
#       against each other (``debounce._Lock`` pairs a threading.Lock with
#       the flock for the same reason). #1566: if the parent dir is gone,
#       the sidecar is SKIPPED (never mkdir-resurrect it); that decision
#       is made once by the outermost acquirer and flows down as
#       ``index_file(lock_held=True)``. There are two degradation targets,
#       because the two outermost acquirers have different things to fall
#       back to: ``IndexEngine._locked_index`` skips the adjacent lock and takes
#       L3, while the memory-CRUD spans have no L3 and instead take
#       ``async_memory_file_lock``, which keeps L2's own layer 1 (the same
#       per-path in-process lock the full acquire takes first) and drops
#       only the flock (#2346). The memory helper does not PROBE for the
#       missing parent, it opens the sidecar without creating parents and
#       reads ENOENT/ENOTDIR as the answer: a probe leaves a window in
#       which the dir is removed after the check and recreated by the
#       acquire's own ``mkdir``, which is the failure the rule exists to
#       prevent, only rarer. ``_locked_index`` and the namespace service
#       still probe first, but their writable acquire is
#       ``async_noncreating_file_lock``, which never creates the parent
#       either (#4037). On its ``False`` the engine leaves it, takes L3 and
#       rechecks: still gone runs the vanished-file pass under L3; back
#       again is a ``TimeoutError`` (retryable) instead of a run without the
#       flock. Like the missing-parent fast path, that pass is
#       ``missing_only``: a file recreated after the recheck is refused with
#       a retryable ``TimeoutError`` rather than read (#4296). The namespace
#       service skips ``apply`` and retargets. These
#       are the writable branch's guarantees only. The missing-parent fast
#       path and an existing-only acquire that yields ``False`` run without
#       this file's flock by design, and ``lock_held=True`` takes none of
#       its own because its caller owns that decision.
#   L3  IndexEngine._index_lock. ``index_file(lock_held=True)`` asserts the
#       caller already holds (or #1566-skipped) this file's L2 sidecar and
#       enters at L3 directly; the sidecar is HOISTED above ``_index_lock`` so
#       no path ever acquires L2 while holding L3. #2105: the bulk
#       ``index_path`` fan-out holds L2 ONLY (``engine_serialized=False``),
#       falling back to L3 where the sidecar is skipped — L3 is engine-wide,
#       so holding it per file would serialize the run and holding it across
#       the run would put every L2 acquire under it. Every L2 acquire in this
#       domain keys on the RESOLVED path via ``memory_lock_path``, so a file
#       has one sidecar even when a caller reaches it through a symlinked
#       alias (#2130); the prelude guard enforces that on every site
#       it classifies MEMORY_L2. Hard-linked names are NOT unified by that key
#       (each resolves to itself); the in-place memory writers refuse a file
#       with more than one link instead (#3985, ``memory_lock_path``).
#   L4  storage / embedder / LLM — leaves; must never acquire L0–L3.
#
# L2d precedes L2 for memory files. Every participant takes the same per-user
# runtime lock, keyed by the folded, resolved source path, including a writer
# creating its first adjacent sidecar. Root configuration controls only whether
# the adjacent open may create. Indexing and namespace changes in a read-only
# or unmanaged directory take the adjacent sidecar only when it already exists.
# The runtime lock alone never authorizes a write to the source.
#
# Take all runtime locks in key order (once per key), then all adjacent
# sidecars in path order. A lock_held reindex joins neither queue. Keep both
# phases within one wait budget. Older writers and peers with a different
# runtime share only the adjacent lock. Where they can write, an adjacent
# sidecar must already exist before a protected read starts; see ADR-0047.
# An append opens its adjacent sidecar before it waits for the flock, so once
# the flock is held it confirms that descriptor is still the file at the path
# (#4162): a missing or different adjacent sidecar, as a parent replaced during
# the wait leaves, is refused. Where the filesystem gives no inode it cannot tell.
#
# Disjoint domains (config.json sidecar, web _gateway_lock/_config_lock) never
# nest with this memory-file domain.
#
# The context-artifact domain has its OWN two-level order (ADR-0030 §6,
# ``context/_canonical_txn.py``), also disjoint from this one:
#
#   C0  canonical name-keyed sidecar — ``<canonical_root>/.{name}.lock`` (the
#       layout-independent identity: flat ``<name>.md`` and dir ``<name>/``
#       share it). Multi: sorted by str(lock_path) (cross-scope transfer).
#       Held across resolve → snapshot → write so a concurrent flat→dir migrate
#       can't strand a stale-path write.
#   C1  the child sidecar the op needs — ``versions.json`` (version/label ops)
#       or the wiki ``lock.json`` (install/update). NEVER acquire a canonical
#       sidecar (C0) while holding a child (C1); the two children never nest
#       with each other. ``create_version``/``promote_label``/``Lockfile`` take
#       C1 internally, so callers hold C0 first.

# Per-hold-span acquisition budgets (seconds). Monkeypatchable by dotted path
# in tests, matching the ``config._CONFIG_LOCK_BUDGET_S`` convention. Fail-fast
# for interactive CRUD, longer for the internal reindex acquire (which may wait
# behind one CRUD span), longest for a whole migrate batch.
_CRUD_SIDECAR_LOCK_BUDGET_S: float = 5.0
_MEMORY_SIDECAR_LOCK_BUDGET_S: float = 10.0
_MIGRATE_SIDECAR_LOCK_BUDGET_S: float = 30.0

# Layer-1 (in-process) guard for ``async_file_lock``: per-lockfile-path, keyed
# by event loop. A bare module-level ``asyncio.Lock`` binds to the first loop
# that acquires it and then raises "bound to a different event loop" when reused
# from another loop — production runs one loop, but pytest gives each async test
# its own. Keying by (path, loop) keeps same-loop callers sharing one lock while
# distinct loops get distinct locks; closed loops are pruned on the new-loop
# path (a WeakKeyDictionary can't reclaim them — a contended lock strongly refs
# its bound loop). Mirrors ``web/routes/_locks._LoopLocalLock``, inlined here to
# keep ``context`` free of a ``web`` import.
_intra_async_locks: dict[str, dict[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


def _intra_async_lock_for(lock_path: Path) -> asyncio.Lock:
    """Return the in-process asyncio guard for *lock_path* on the running loop."""
    loop = asyncio.get_running_loop()
    per_loop = _intra_async_locks.setdefault(str(lock_path), {})
    lock = per_loop.get(loop)
    if lock is None:
        for dead in [lp for lp in per_loop if lp.is_closed()]:
            del per_loop[dead]
        lock = asyncio.Lock()
        per_loop[loop] = lock
    return lock


@asynccontextmanager
async def async_file_lock(
    lock_path: Path,
    *,
    timeout: float,
    create_parent: bool = True,
    prepare: Callable[[], None] | None = None,
) -> AsyncIterator[None]:
    """Async, bounded, two-layer sidecar lock — the L2 primitive of the
    memory-file lock order above.

    Unlike :func:`_file_lock`, this never blocks the event loop: the
    cross-process ``portalocker`` acquire polls ``LOCK_NB`` and yields with
    ``await asyncio.sleep`` between attempts, so a task waiting here (or another
    process holding the sidecar) can never freeze the loop that a suspended
    lock-holder needs to make progress on. The waiting is bounded by a single
    ``timeout`` budget shared across both layers. A layer that is free is taken
    even when the budget is already spent; a layer still being waited for when
    it runs out raises ``TimeoutError``, and no lock is held when that reaches the caller
    (the first layer may have been taken and released on the way).

    Two layers, released in reverse order:

    1. **In-process** per-path ``asyncio.Lock`` (``_intra_async_lock_for``).
       Acquired first with the shared deadline. Required so same-process
       callers queue in memory rather than spending the shared timeout
       budget polling the flock against each other — two concurrent
       in-process handlers (e.g. two ``mm web`` chunk-edit requests) would
       otherwise race for it. This is also what gives
       web/CLI callers — which hold no L1 ``AppContext`` lock — in-process
       serialization.
    2. **Cross-process** ``portalocker.LOCK_EX`` on the sidecar. Acquired
       second; serializes against other processes (a second server, the CLI,
       ``memory-migrate``).

    The caller passes the sidecar path (``memory_lock_path(data_file)`` in the
    memory-file domain, ``_lock_path_for(data_file)`` elsewhere), not the
    data file. ``**Never**`` unlink the sidecar — deleting it reintroduces the
    ``os.replace`` inode race (see
    ``feedback_sidecar_lockfile_for_replaced_files``).

    Memory-file callers whose span can run on a source whose parent directory
    is gone must take :func:`async_memory_file_lock` instead — this entry point
    creates the parent by default, which is correct for a span that is about to
    write the file and wrong for one that is only removing its index rows
    (#2346). Pass ``create_parent=False`` with ``prepare`` when the parent must
    be validated/created after acquiring the in-process guard (#4236).
    """
    async with _sidecar_lock(
        lock_path,
        timeout=timeout,
        create_parent=create_parent,
        prepare=prepare,
    ):
        yield


@asynccontextmanager
async def async_noncreating_file_lock(lock_path: Path, *, timeout: float) -> AsyncIterator[bool]:
    """:func:`async_file_lock` for a coordinator that may create the sidecar but never its parent.

    Takes the sidecar path, as :func:`async_file_lock` does, and opens it without
    creating the directory it lives in. Yields whether the flock was taken:
    ``False`` means the directory was gone at the open, decided by errno as in
    :func:`async_memory_file_lock`, and only the in-process guard is held. A
    directory that is back by the time that answer is confirmed raises the
    open's error instead (fail closed).

    For the two coordinators that keep their own policy for a missing directory
    (``IndexEngine._locked_index`` and the namespace service): before this, their
    creating acquire could ``mkdir`` a directory removed after their own check of
    it (#4037). They leave this context on ``False`` before deciding what to do.
    """
    async with _sidecar_lock(
        lock_path,
        timeout=timeout,
        create_parent=False,
        degrade_on_missing_parent=True,
    ) as cross_process_held:
        yield cross_process_held


@asynccontextmanager
async def async_memory_file_lock(data_path: Path, *, timeout: float) -> AsyncIterator[bool]:
    """Lock a memory file without recreating its parent (#1566 / #2346).

    Takes the **data** path and builds the sidecar key itself, so the "one
    physical file, one sidecar" rule (#2130) cannot be got wrong by a caller;
    passing an already-built sidecar path in here would key
    ``..note.md.lock.lock``, a silently different lock.

    The L2 paragraph of the lock-order invariant above requires the outermost
    acquirer of a memory-file span to decide, once, whether the sidecar can be
    taken at all: a span that only removes index rows for a file that is
    already gone must not ``mkdir`` the deleted directory back into existence
    just to lock a delete. ``IndexEngine._locked_index`` makes that decision
    for the indexer and falls back to the engine-wide ``_index_lock``; this is
    the same decision for the memory-CRUD spans, which have no L3 to fall back
    to.

    **The decision is made by errno, not by a probe.** A ``parent.is_dir()``
    check before the acquire leaves a window in which the directory is removed
    after the check and recreated by the acquire's own ``mkdir`` — the very
    failure this exists to prevent, only rarer. So the sidecar is opened
    *without* creating its parent and ``ENOENT`` / ``ENOTDIR`` from that open
    IS the degraded path. Errors that are not absence (``EACCES`` on an
    unwritable parent, and every other ``OSError``) propagate exactly as they
    do from :func:`async_file_lock`; this helper answers absence, not
    permissions.

    **Yields whether the adjacent flock was taken.** Both outcomes hold the
    runtime lock. ``False`` means the file's directory was gone and the
    adjacent lock contributes only its in-process guard — the *same*
    ``_intra_async_lock_for`` object the full acquire takes first, so a
    degraded span and a full one still exclude each other in both directions
    within one loop.

    **A caller that yields on ``False`` must not write bytes to the source.**
    Not "must check whether the file came back" — that check is a race by
    construction, since the directory can be recreated in the instant after
    it answers. What is *not* a race is the bit itself: whether this span
    holds the flock was settled at the acquire and no other process can change
    it. So the rule is stated on the bit and nothing else, and the surfaces
    enforce it by refusing the write outright (edit paths) or by taking their
    index-only branch unconditionally (the delete route). Row-level work is
    always allowed: at worst a re-index re-adds what it removed.

    The runtime lock still excludes updated peers even on the degraded path.
    An adjacent-only peer can hold a lock on an unlinked inode if it acquired
    before the parent was removed. No new adjacent open can reach that inode.
    A vanished symlinked ancestor can also change the resolved runtime key.
    """
    source = resolve_path(data_path.expanduser())
    sidecar = memory_lock_path(source)
    deadline = time.monotonic() + timeout
    async with async_detached_source_lock(source, timeout=timeout):
        async with _sidecar_lock(
            sidecar,
            timeout=max(0.0, deadline - time.monotonic()),
            create_parent=False,
            degrade_on_missing_parent=True,
        ) as cross_process_held:
            yield cross_process_held


_DETACHED_LOCK_DIRNAME = "source-locks"


def detached_source_lock_key(data_path: Path, *, resolved: bool = False) -> str:
    """Name of the detached lock for *data_path*: a digest of its resolved path.

    The adjacent sidecar needs no folding, because two spellings of one file
    open one inode. A name derived from the path text has no inode to share,
    so the text is folded before it is hashed: Unicode NFC, then ``casefold``,
    on every platform. On a volume that keeps case or the Unicode forms apart
    this gives two distinct files one lock, which costs them a wait; it never
    gives one file two locks. ``AppContext.memory_file_lock_key`` folds case
    for the same reason.

    Two sources can share a key. A caller that takes several of these locks
    takes each KEY once: the lock is not reentrant.
    """
    source = data_path if resolved else resolve_path(data_path.expanduser())
    folded = unicodedata.normalize("NFC", str(source)).casefold()
    return hashlib.sha256(folded.encode("utf-8", "surrogatepass")).hexdigest()


def ordered_detached_sources(sources: Iterable[Path], *, resolved: bool = False) -> list[Path]:
    """One representative per runtime key, in the order all multi-file callers take them.

    ``resolved`` as in :func:`detached_source_lock_key`: the paths are already resolved.
    """
    by_key = {detached_source_lock_key(source, resolved=resolved): source for source in sources}
    return [by_key[key] for key in sorted(by_key)]


class AppendLockError(OSError):
    """An append was refused before its body was entered, over its adjacent lock.

    Raised while opening the lock, and again once the flock is held, when the lock turns
    out not to be the file now at its path (:func:`_require_sidecar_still_named`). The
    flock is released and nothing was written, so a retry takes the lock where it is now.
    """


def _require_sidecar_still_named(fd: int, lock_path: Path) -> None:
    """Refuse unless the held descriptor ``fd`` is the regular file now at ``lock_path`` (#4162).

    The append lock is opened by a walk of the gated parent before the flock is waited
    for, and the preflight and the append resolve the path again on their own. A parent
    renamed away and replaced in between leaves the flock on an inode in the moved
    directory while the write lands in the replacement, where a peer that locks the
    replacement's adjacent sidecar is not excluded. Run after the flock is taken, this
    sees that: the path holds no file, a link, a directory, or another inode.

    Where either side reports ``st_ino`` 0 the filesystem gives no identity and nothing
    can be compared, as for ``PreImage.identity``; that is not refused. A lookup that
    fails for any reason is the same refusal.

    Not covered: a parent replaced after this check, before the preflight's read and the
    append's open, which each resolve the path by themselves.
    """
    try:
        held = os.fstat(fd)
        named = os.stat(lock_path, follow_symlinks=False)
    except OSError as exc:
        raise AppendLockError(_LOCK_MOVED) from exc
    if not stat.S_ISREG(named.st_mode) or (
        held.st_ino != 0
        and named.st_ino != 0
        and (held.st_dev, held.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise AppendLockError(_LOCK_MOVED)


# No path: the web routes return ``str(exc)`` to the client, as for ``_open_append_lock``'s.
_LOCK_MOVED = (
    "The memory file lock could not be confirmed to be the one in the file's directory (the "
    "directory may have been replaced while waiting for it); nothing was written. Retry."
)


def _open_append_lock(path: Path) -> int:
    from memtomem.tools.memory_writer import open_append_sidecar

    try:
        return open_append_sidecar(path)
    except OSError as exc:
        raise AppendLockError(
            "Could not open the memory file lock safely; nothing was written."
        ) from exc


@asynccontextmanager
async def async_writable_memory_file_lock(
    data_path: Path, *, timeout: float, resolved_append: bool = False
) -> AsyncIterator[None]:
    """Lock a writable memory file across both read-only and adjacent-sidecar peers.

    Append callers pass the absolute path their gates judged. Resolving it
    again here could put the sidecar beside a newly substituted link target.
    Other writers keep sharing the resolved target's lock through aliases.
    """
    source = data_path if resolved_append else resolve_path(data_path.expanduser())
    deadline = time.monotonic() + timeout
    sidecar = memory_lock_path(source, resolved=True)
    async with async_detached_source_lock(source, timeout=timeout, resolved=True):
        remaining = max(0.0, deadline - time.monotonic())
        if resolved_append:
            async with _sidecar_lock(
                sidecar,
                timeout=remaining,
                create_parent=False,
                opener=_open_append_lock,
                held_check=_require_sidecar_still_named,
            ):
                yield
        else:
            async with async_file_lock(sidecar, timeout=remaining):
                yield


@contextmanager
def writable_memory_file_lock(data_path: Path) -> Iterator[None]:
    """Synchronous counterpart for the memory doctor's repair operation."""
    source = resolve_path(data_path.expanduser())
    sidecar = memory_lock_path(source)
    _prepare_detached_lock_dir()
    with _file_lock(_detached_lock_path(source), create_parent=False), _file_lock(sidecar):
        yield


def _detached_lock_path(data_path: Path, *, resolved: bool = False) -> Path:
    from memtomem._runtime_paths import runtime_dir

    name = f"{detached_source_lock_key(data_path, resolved=resolved)}.lock"
    return runtime_dir() / _DETACHED_LOCK_DIRNAME / name


def _prepare_detached_lock_dir() -> None:
    """Make sure the detached locks' directory exists and is a real directory.

    Runs inside the acquire, after the wait for the in-process guard, so what
    it finds is what the open that follows uses. The runtime directory comes
    from ``ensure_runtime_dir`` alone, which validates an existing one and
    creates a missing one with its own checks; nothing here creates a parent.
    The leaf gets the redirect checks the runtime directory gets: a symlink or
    a junction keeps a directory's place and would move every lock under it.
    """
    from memtomem._runtime_paths import ensure_runtime_dir

    target = ensure_runtime_dir() / _DETACHED_LOCK_DIRNAME
    try:
        os.mkdir(target, 0o700)
    except FileExistsError:
        pass
    else:
        # ``mkdir``'s mode passes through the umask; a restrictive one would
        # leave a directory its own owner cannot enter.
        os.chmod(target, 0o700)
    if not stat.S_ISDIR(os.stat(target, follow_symlinks=False).st_mode) or target.is_junction():
        raise NotADirectoryError(
            errno.ENOTDIR, "detached lock directory is not a directory", str(target)
        )


@asynccontextmanager
async def async_detached_source_lock(
    data_path: Path, *, timeout: float, resolved: bool = False
) -> AsyncIterator[None]:
    """L2d: the runtime lock shared by memory-file readers and writers.

    See the lock-order block above for who takes it and in what order. Takes
    the DATA path and names the lock file itself, like
    :func:`async_memory_file_lock`.

    Raises what :func:`async_file_lock` raises. An unusable runtime directory
    is an ``OSError`` (``PermissionError`` with the directory's remediation
    text when it fails validation): the caller's operation fails, and nothing
    falls back to creating a sidecar beside the source.
    """
    async with _sidecar_lock(
        _detached_lock_path(data_path, resolved=resolved),
        timeout=timeout,
        create_parent=False,
        prepare=_prepare_detached_lock_dir,
    ):
        yield


@asynccontextmanager
async def async_existing_memory_file_lock(
    data_path: Path, *, timeout: float
) -> AsyncIterator[bool]:
    """L2 for a source where no adjacent lock may be created: open an existing sidecar.

    Never creates ``.<name>.lock``, and never locks through a link at that
    name (:func:`_open_existing_sidecar` has the one case in which a link's
    target is opened at all, and what happens to it).
    Yields whether the cross-process half was taken. ``False`` means there was
    no sidecar to take (absent, a link, or anything that is not a regular
    file) and only the in-process layer for that sidecar path is held, the
    layer a creating acquirer in this process takes first.

    The caller holds :func:`async_detached_source_lock` for the same file
    already; that one is what it relies on when this yields ``False``.
    """
    async with _sidecar_lock(
        memory_lock_path(data_path),
        timeout=timeout,
        create_parent=False,
        existing_only=True,
    ) as cross_process_held:
        yield cross_process_held


def _open_existing_sidecar(lock_path: Path) -> int | None:
    """Open the sidecar at *lock_path* if it is a regular file; ``None`` otherwise.

    ``O_NOFOLLOW`` refuses a link where the platform has the flag. Where it
    does not (Windows), a link swapped in between the ``stat`` and the open
    is followed by the open, so the descriptor is compared with a second
    no-follow ``stat`` of the path before anything locks it: a link has an
    inode of its own, whatever it points at. The target was then opened
    read-only, with no ``O_CREAT``, and is closed again untouched. Preventing
    that open needs a reparse-point-aware ``CreateFileW``; the swap needs
    another process writing in the source's directory at that instant.
    """
    try:
        if not stat.S_ISREG(os.stat(lock_path, follow_symlinks=False).st_mode):
            return None
        # A concurrent replacement with a FIFO must reach fstat without
        # waiting for a writer on the read-only open.
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        fd = os.open(lock_path, flags)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        # ``ELOOP`` is the usual answer to ``O_NOFOLLOW`` on a link; FreeBSD
        # says ``EMLINK``.
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            return None
        raise
    try:
        opened = os.fstat(fd)
        try:
            named = os.stat(lock_path, follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            named = None
        same = (
            named is not None
            and stat.S_ISREG(opened.st_mode)
            and (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino)
        )
    except BaseException:
        os.close(fd)
        raise
    if not same:
        os.close(fd)
        return None
    return fd


@asynccontextmanager
async def _sidecar_lock(
    lock_path: Path,
    *,
    timeout: float,
    create_parent: bool,
    degrade_on_missing_parent: bool = False,
    prepare: Callable[[], None] | None = None,
    existing_only: bool = False,
    opener: Callable[[Path], int] | None = None,
    held_check: Callable[[int, Path], None] | None = None,
) -> AsyncIterator[bool]:
    """Shared body of :func:`async_file_lock` and :func:`async_memory_file_lock`.

    Yields whether the CROSS-PROCESS half was taken: ``True`` with the flock
    held, ``False`` on the degraded path.

    Private on purpose: the public entry points above are the whole
    supported surface, and another caller reaching in here would be choosing
    the parent policy without the lock-order paragraph that justifies it.
    ``test_context_c0_prelude_guard`` pins that no other module names it.

    ``create_parent`` and ``degrade_on_missing_parent`` are independent: the
    first says whether a missing parent should be created, the second whether
    a missing parent is an answer (hold layer 1 alone) rather than an error.

    ``prepare`` runs once the in-process guard is held and before the open.
    It is how a caller readies the lock's directory under that guard: the
    guard is taken here and is not reentrant, so a caller that took it first
    would wait for itself.

    ``opener`` lets append writers create the parent and lock in one descriptor walk.

    ``held_check`` runs with the descriptor and the path once the flock is held, before
    the body: a raise releases the flock and the in-process guard, and the body is not
    entered. The open happens before the wait for the flock, so only a check made after
    it sees a path that changed during the wait.

    ``existing_only`` opens the lock file without creating it and without
    following a link. No file there is an answer, not an error: layer 1 alone
    is held and ``False`` is yielded.

    ``timeout`` bounds the waiting, not the taking: a budget already spent
    still takes each layer that is free, and a refusal names the layer it timed
    out waiting for — "in-process contention" or "held by another process".
    """
    deadline = time.monotonic() + timeout
    intra = _intra_async_lock_for(lock_path)
    try:
        # Not ``wait_for``: with a budget of zero or less it cancels the
        # acquire before it starts, refusing a guard nobody holds (#3849). An
        # uncontended ``acquire()`` returns without suspending, so this takes a
        # free guard whatever is left of the budget.
        async with asyncio.timeout(timeout):
            await intra.acquire()
    except (asyncio.TimeoutError, TimeoutError):
        raise TimeoutError(
            f"could not acquire {lock_path} within {timeout:g}s (in-process contention)"
        ) from None
    try:
        if prepare is not None:
            prepare()
        if create_parent:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        existing = _open_existing_sidecar(lock_path) if existing_only else None
        if existing_only and existing is None:
            yield False
            return
        try:
            if existing is not None:
                fd = existing
            elif opener is not None:
                fd = opener(lock_path)
            else:
                fd = _open_creating_sidecar(lock_path)
        except (FileNotFoundError, NotADirectoryError):
            # Deciding here rather than on a prior ``is_dir()`` is what keeps
            # this race-free in the direction that matters: nothing is ever
            # created, so no window can end in a resurrected directory.
            if not degrade_on_missing_parent:
                raise
            # ``ENOENT``/``ENOTDIR`` do not by themselves prove the parent is
            # gone, and degrading on a live directory would drop the flock on
            # a file that still exists. (A link at the sidecar's own name is
            # refused before this, with ``ELOOP``.) So confirm the premise, and
            # fail CLOSED when it does not hold: re-raise rather than run
            # unlocked. A parent that came back between the open and this
            # check re-raises too, which is the same answer for the same
            # reason — the caller retries and gets the full sidecar.
            if lock_path.parent.is_dir():
                raise
            yield False
            return
        try:
            fp = os.fdopen(fd, "rb" if existing_only else "rb+")
        except BaseException:
            os.close(fd)
            raise
        try:
            delay = 0.05
            while True:
                try:
                    portalocker.lock(fp, portalocker.LOCK_EX | portalocker.LOCK_NB)
                    break
                except LOCK_CALL_ERRORS_WIDE as exc:
                    # Same split as :func:`_file_lock` (#2229) — see there.
                    if not is_lock_contention(exc):
                        raise_lock_io_failure(exc, lock_path, label="file")
                    _notify_lock_contention(lock_path)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(
                            f"could not acquire {lock_path} within {timeout:g}s "
                            f"(held by another process)"
                        ) from None
                    await asyncio.sleep(min(delay, remaining))
                    delay = min(delay * 2, 0.5)
            try:
                if held_check is not None:
                    held_check(fd, lock_path)
                yield True
            except BaseException:
                # See :func:`_file_lock` — the body's exception wins, and here
                # that includes the ``CancelledError`` an awaiting caller was
                # cancelled with (#2229).
                _release_quietly(fp, lock_path)
                raise
            portalocker.unlock(fp)
        except BaseException:
            _close_quietly(fp, lock_path)
            raise
        fp.close()
    finally:
        intra.release()


def _fsync_fd(fd: int, *, full: bool) -> None:
    """``os.fsync`` on *fd*, upgraded to ``F_FULLFSYNC`` on macOS when *full*.

    Darwin's ``fsync(2)`` hands the data to the drive but does NOT flush the
    drive's own write cache, so a power loss can lose bytes an ``fsync``
    already acknowledged. ``F_FULLFSYNC`` is Apple's documented barrier for
    "must survive a power cut". It is not implemented on every filesystem
    (``ENOTSUP``/``EINVAL`` on some network mounts), so a rejection degrades
    to the plain ``fsync`` we would have done anyway rather than failing a
    write whose data is already correct.

    Only meaningful for FILE descriptors — see :func:`fsync_dir` for the
    directory-entry barrier, which deliberately never asks for ``F_FULLFSYNC``.
    """
    if full and sys.platform == "darwin":
        import fcntl

        # <sys/fcntl.h>: F_FULLFSYNC = 51. Not exposed by Python's fcntl on
        # every build, so read it defensively.
        f_fullfsync = getattr(fcntl, "F_FULLFSYNC", 51)
        try:
            fcntl.fcntl(fd, f_fullfsync, 0)
            return
        except OSError as exc:
            logger.debug("F_FULLFSYNC unavailable (%s); falling back to fsync", exc)
    os.fsync(fd)


def fsync_dir(path: Path) -> bool:
    """Best-effort durable flush of a DIRECTORY entry. ``True`` iff flushed.

    A ``rename`` into a directory is only durable once that directory's own
    entry reaches stable storage; without this barrier a power cut can leave a
    freshly promoted tree invisible even though every byte inside it was
    fsynced. Callers that promote by rename (the version-store snapshot) call
    this on the parent afterwards.

    **Never raises.** Windows cannot open a directory for ``fsync`` at all, and
    network/tmpfs mounts may reject it (``EINVAL``/``EPERM``/``EACCES``/
    ``ENOTSUP``/``EBADF``); there the guarantee degrades to process-crash
    consistency — exactly the posture :func:`atomic_write_bytes` already ships
    with. Returning a bool instead of raising is deliberate: the rename has
    already succeeded, and aborting a completed, correct operation because we
    could not *prove* its durability would trade a real failure for a
    hypothetical one. Tests assert the return value; production callers ignore
    it.

    Deliberately never ``F_FULLFSYNC``: it is defined for files and ``EINVAL``s
    on directory descriptors on several Darwin filesystems.
    """
    if sys.platform == "win32":
        return False
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        logger.debug("fsync_dir: cannot open %s (%s)", path, exc)
        return False
    try:
        os.fsync(fd)
        return True
    except OSError as exc:
        logger.debug("fsync_dir: fsync rejected for %s (%s)", path, exc)
        return False
    finally:
        os.close(fd)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    mode: int = 0o600,
    *,
    full_fsync: bool = False,
    before_replace: Callable[[], None] | None = None,
) -> tuple[int, int]:
    """Atomically write *data* to *path* with an explicit file mode.

    ``before_replace`` runs in the last instant before ``os.replace``, after
    the tempfile is written and flushed, and may raise to abort the write —
    nothing is replaced and the tempfile is removed. It exists because the
    replace is a CONSUMER of whatever currently occupies *path*: a caller that
    checked its ownership earlier in the function has a whole write's worth of
    window behind that answer, and this is the only place a fresher check can
    be taken (#2314). It does not close the gap between the check and the
    ``os.replace`` one line below it; nothing portable does.

    Returns ``(st_dev, st_ino)`` of the object it placed at *path*, read off
    the tempfile's own descriptor BEFORE the rename. Callers that track a
    staging entry by identity need that number and cannot recover it
    afterwards: this function replaces the inode at *path*, and re-reading the
    pathname to find out what is there now would adopt whatever else may have
    landed on it (#2314). Every other caller ignores the value.

    ``mode`` is applied via ``os.fchmod`` on the tempfile before the rename
    where available, so the result is independent of the process umask.
    Windows Python < 3.13 lacks ``os.fchmod``; on those interpreters the
    file is created with the process default permissions, which NTFS
    largely ignores beyond the read-only flag. The user-private intent of
    ``mode=0o600`` for state files (e.g. ``~/.memtomem/config.json``) is
    preserved on Windows in practice via NTFS ACL inheritance from
    user-private parents like ``%LOCALAPPDATA%`` — the on-disk ACL is
    user-only by default in those locations, providing functionally
    equivalent access control.

    ``full_fsync`` (default OFF, so every existing call site keeps its current
    bytes and latency) upgrades the pre-rename flush to ``F_FULLFSYNC`` on
    macOS for content that must survive a power cut rather than merely a
    process crash — the immutable version snapshots, which are the only copy
    of history a later Pull can roll back to.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(tmp_fd, mode)
        with os.fdopen(tmp_fd, "wb") as f:
            f.write(data)
            f.flush()
            _fsync_fd(f.fileno(), full=full_fsync)
            # Off the descriptor we own, while we still own it — the only
            # moment this identity is knowable without a second lookup.
            placed = os.fstat(f.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return (placed.st_dev, placed.st_ino)


def atomic_write_text(
    path: Path,
    text: str,
    mode: int = 0o600,
    encoding: str = "utf-8",
) -> tuple[int, int]:
    """Atomically write *text* to *path* with an explicit file mode.

    Returns ``(st_dev, st_ino)`` of the placed file from
    :func:`atomic_write_bytes`.
    """
    return atomic_write_bytes(path, text.encode(encoding), mode=mode)


def copy_tree_atomic(
    src: Path,
    dst: Path,
    *,
    mode: int = 0o644,
    skip_top_level: frozenset[str] | None = None,
    skip_top_level_pred: Callable[[str], bool] | None = None,
    skip_suffixes: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Recursively mirror *src* → *dst*, each file via :func:`atomic_write_bytes`.

    Returns ``{posix_relpath: sha256_hex}`` over the files written, relpaths
    relative to this call's *dst*. The digest is computed from the same
    in-memory ``bytes`` object handed to ``atomic_write_bytes`` — never from
    a re-read of *dst*, which would bless a concurrent edit landing between
    write and hash (the #1247 id 15 TOCTOU this map exists to close). The
    map IS the written set: ``len(map)`` == files written, skipped entries
    never appear. ``mode`` (default ``0o644``) is the permission bits
    applied to copied files — ``0o644`` matches the convention for content
    meant to be read by other tools (e.g. fan-out target runtimes), unlike
    the ``0o600`` default of ``atomic_write_bytes`` which is tuned for
    state files.

    Entries named in :data:`COPY_SKIP_NAMES` are skipped silently at every
    depth. ``skip_top_level`` names additional entries skipped ONLY at the
    root of this call (it is deliberately not propagated into the recursion),
    so e.g. a skill's top-level ``overrides/`` source can be excluded without
    also dropping a legitimate nested ``scripts/overrides/``.
    ``skip_top_level_pred`` is the same root-only exclusion expressed as a
    predicate over the entry NAME (skip when it returns ``True``), for callers
    whose exclusion set is not a fixed name list — the skills fan-out skips the
    version store's ``.versions.json.<rand>.tmp`` siblings, which no frozenset
    can enumerate, and pre-listing ``src`` to build one would leave a TOCTOU
    window against a concurrent version write. Both may be passed; an entry is
    skipped if either matches. ``skip_suffixes``
    excludes entries by suffix at every depth — the wiki-install copies pass
    :data:`DIRTY_SKIP_SUFFIXES` so the installed surface equals the tracked
    surface (a wiki-shipped ``*.bak`` would be invisible to the dirty walk,
    the manifest, and reconcile, and would collide with the ``--force``
    preservation namespace; #1247). The skills staging mirror deliberately
    passes nothing — its diff parity compares full trees. Skipping during
    the copy (rather than deleting afterwards) means those bytes never touch
    *dst* — no crash window where they exist, no silent leak if a later delete
    fails. Symlinks are skipped with a warning — this helper promises a
    *byte-for-byte tree mirror*, and silently dereferencing a symlink to
    ``/etc/passwd`` (or any out-of-tree target) would violate that contract.
    Callers who want to mirror symlinks must do so explicitly.
    """
    digests: dict[str, str] = {}
    _copy_tree_collect(
        src,
        dst,
        "",
        digests,
        mode=mode,
        extra_skip=skip_top_level or frozenset(),
        extra_skip_pred=skip_top_level_pred,
        skip_suffixes=skip_suffixes,
    )
    return digests


def _copy_tree_collect(
    src: Path,
    dst: Path,
    rel_prefix: str,
    digests: dict[str, str],
    *,
    mode: int,
    extra_skip: frozenset[str],
    extra_skip_pred: Callable[[str], bool] | None = None,
    skip_suffixes: frozenset[str],
) -> None:
    """Recursive body of :func:`copy_tree_atomic`.

    Threads the accumulating rel→digest map and the rel prefix (the old
    self-recursion restarted relpaths at each level, which was fine for a
    count but not for a map keyed by root-relative paths). ``extra_skip``
    and ``extra_skip_pred`` are passed empty/``None`` on recursion —
    ``skip_top_level``/``skip_top_level_pred`` are root-only by contract.
    """
    dst.mkdir(parents=True, exist_ok=True)
    for entry in src.iterdir():
        if entry.name in COPY_SKIP_NAMES or entry.name in extra_skip:
            continue
        if extra_skip_pred is not None and extra_skip_pred(entry.name):
            continue
        if entry.suffix in skip_suffixes:
            continue
        if entry.is_symlink():
            logger.warning("copy_tree_atomic: skipping symlink %s", entry)
            continue
        target = dst / entry.name
        rel = f"{rel_prefix}{entry.name}"
        if entry.is_file():
            data = entry.read_bytes()
            atomic_write_bytes(target, data, mode=mode)
            digests[rel] = hashlib.sha256(data).hexdigest()
        elif entry.is_dir():
            _copy_tree_collect(
                entry,
                target,
                f"{rel}/",
                digests,
                mode=mode,
                extra_skip=frozenset(),
                extra_skip_pred=None,
                skip_suffixes=skip_suffixes,
            )


def _validate_payload_relpath(rel: str) -> PurePosixPath:
    """Validate one ``write_tree_payload`` relpath or raise ``ValueError``.

    Containment lives at the write primitive so no caller can forget it: every
    relpath must be a non-empty POSIX-relative path with no ``..`` / ``.`` /
    empty segment, no backslash and no colon-bearing segment.

    The last two are cross-platform containment, not pedantry. A backslash is a
    legal filename character on POSIX but a separator on Windows, so accepting
    one would land the same payload as a single file here and a nested tree
    there. A colon segment looks like an ordinary (if odd) directory name to
    ``PurePosixPath``, but Windows reads ``C:escape.txt`` as a DRIVE-RELATIVE
    path and ``joinpath`` discards the destination base entirely — the write
    escapes with no ``..`` anywhere in the string (see
    :data:`_COLON_SEGMENT_RE`). Both are refused on every platform, so a
    payload that validates here is safe everywhere — the check must not become
    ``sys.platform``-conditional, or a payload built on Linux would land
    unvalidated on Windows.
    """
    if not rel:
        raise ValueError("payload relpath is empty")
    if "\0" in rel:
        # No OS accepts a NUL in a filename, so this would raise from deep
        # inside the write loop — AFTER earlier entries already landed, which
        # is precisely the half-populated destination this preflight exists to
        # prevent. Reject it here, where nothing has been written yet.
        raise ValueError(f"payload relpath {rel!r} contains a NUL byte")
    if "\\" in rel:
        raise ValueError(f"payload relpath {rel!r} contains a backslash")
    pure = PurePosixPath(rel)
    if pure.is_absolute() or pure.drive or pure.root:
        raise ValueError(f"payload relpath {rel!r} is not relative")
    parts = pure.parts
    if not parts:
        raise ValueError(f"payload relpath {rel!r} has no path segments")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"payload relpath {rel!r} contains a '.' or '..' segment")
    # ANY colon anywhere in a segment, deliberately broader than a ``^[A-Za-z]:$``
    # drive test. Windows also honors the DRIVE-RELATIVE form ``C:escape.txt``
    # (no separator, no ``..``), where ``joinpath`` discards the destination base
    # outright; ``file:stream`` is an NTFS alternate-data-stream reference rather
    # than a filename. A colon is not a legal filename character on Windows at
    # all, so refusing the whole class costs nothing and closes both holes.
    if any(":" in part for part in parts):
        raise ValueError(f"payload relpath {rel!r} contains a ':' in a path segment")
    # ``PurePosixPath`` collapses ``a//b`` and a trailing slash; compare against
    # the round-trip so a caller cannot smuggle a non-canonical form whose
    # written path differs from the key it believes it wrote.
    if pure.as_posix() != rel:
        raise ValueError(f"payload relpath {rel!r} is not canonical (got {pure.as_posix()!r})")
    return pure


def write_tree_payload(
    dst_dir: Path,
    payload: Sequence[tuple[str, bytes]],
    *,
    mode: int = 0o644,
    durable: bool = False,
) -> None:
    """Materialize a ``(posix_relpath, bytes)`` payload under *dst_dir*.

    The captured-bytes twin of :func:`copy_tree_atomic`: it writes the bytes
    the caller already read and judged (privacy-scanned, digested), never
    re-reading a source that a concurrent editor could have changed since. That
    is what lets a version snapshot promise "these exact bytes" — and why the
    snapshot path uses this instead of a tree copy.

    Files land through :func:`atomic_write_bytes` at *mode* (``0o644`` — the
    copier's content mode, which is also why the ADR-0030 §10 tree digest
    excludes the executable bit: preserving a bit the copier drops would make
    digests unreproducible).

    EVERY relpath is validated (see :func:`_validate_payload_relpath`) and
    duplicates rejected BEFORE anything is written, so a bad payload leaves
    *dst_dir* untouched rather than half-populated.

    ``durable=True`` adds the power-cut barrier: ``full_fsync`` per file, then
    an ``fsync`` of every directory this call created, deepest first, and
    finally *dst_dir* — so the file entries are on stable storage before the
    caller renames the tree into place. Directory-fsync failures degrade
    silently (:func:`fsync_dir`).
    """
    seen: set[str] = set()
    validated: list[tuple[PurePosixPath, bytes]] = []
    for rel, data in payload:
        pure = _validate_payload_relpath(rel)
        if rel in seen:
            raise ValueError(f"duplicate payload relpath {rel!r}")
        seen.add(rel)
        validated.append((pure, data))

    dst_dir.mkdir(parents=True, exist_ok=True)
    created_dirs: set[Path] = set()
    for pure, data in validated:
        target = dst_dir.joinpath(*pure.parts)
        # EVERY intermediate ancestor, not just the immediate parent: for
        # ``a/b/c.md``, syncing only ``a/b`` leaves ``a``'s entry for ``b``
        # unflushed, so a power cut can lose ``b`` (and everything under it)
        # from a tree the caller has already been told is complete.
        for depth in range(1, len(pure.parts)):
            created_dirs.add(dst_dir.joinpath(*pure.parts[:depth]))
        atomic_write_bytes(target, data, mode=mode, full_fsync=durable)

    if not durable:
        return
    # Deepest first: a child's entry must be durable before the parent that
    # names it, or a power cut could leave a synced parent pointing at an
    # unsynced child.
    for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
        fsync_dir(directory)
    fsync_dir(dst_dir)


class StrictTreeError(Exception):
    """A tree an exclusive transaction must carry contains an entry it refuses
    to move: a symlink (even to a directory) or a non-regular special file
    (FIFO, socket, device node), at any depth.

    Deliberately NOT an ``OSError``: a caller maps it to a domain refusal
    (``target_conflict``, naming the offender) while still catching genuine
    I/O errors — disk full, ``EACCES`` — as a separate ``write_failed``. If it
    subclassed ``OSError`` the two would collapse into one ``except`` and the
    wrong result would ship. Carries the offending path.
    """

    def __init__(self, path: Path, detail: str) -> None:
        super().__init__(f"{detail}: {path}")
        #: The first offending entry, so a refusal can name it.
        self.path = path


#: ``os.link`` errnos that mean "linking is impossible here, copy instead" —
#: a cross-device link (``EXDEV``, which a Linux bind mount returns even though
#: it reports the SAME ``st_dev``, so an ``st_dev`` pre-check would wrongly
#: attempt the link) or a filesystem that forbids hardlinks outright
#: (``EPERM`` on some FUSE/overlay mounts, ``ENOTSUP`` / ``EOPNOTSUPP``).
_HARDLINK_FALLBACK_ERRNOS: frozenset[int] = frozenset(
    {errno.EXDEV, errno.EPERM, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP)}
)


def _full_fsync_file(path: Path) -> None:
    """``F_FULLFSYNC`` (macOS) / ``fsync`` a file so its bytes survive a power cut.

    Opened ``O_RDWR``, not ``O_RDONLY``: on Windows ``os.fsync`` is
    ``_commit`` → ``FlushFileBuffers``, which requires a writable handle
    (``GENERIC_WRITE``) and raises ``PermissionError`` on a read-only one. The
    only caller (:func:`link_or_copy_file`'s copy fallback) has just created a
    fresh file it owns, so requesting write access is always available and
    changes nothing on POSIX.
    """
    fd = os.open(path, os.O_RDWR)
    try:
        _fsync_fd(fd, full=True)
    finally:
        os.close(fd)


def link_or_copy_file(src: Path, dst: Path, *, durable: bool = False) -> None:
    """Hardlink *src* → *dst*, falling back to :func:`shutil.copy2` on a
    cross-device or link-unsupported errno.

    NO ``st_dev`` pre-check: a Linux bind mount reports the same ``st_dev`` as
    its origin yet ``os.link`` across it returns ``EXDEV``, so the only reliable
    signal is the syscall's own errno. Any other ``OSError`` propagates.

    A hardlink needs no per-file flush — it shares the source inode, whose data
    is already durable. The COPY fallback writes a fresh inode, so ``durable``
    fsyncs it: without that, a caller that fsyncs only directories afterward
    (the version-store carry) could lose the copied bytes to a power cut once
    the original is deleted by the swap.
    """
    try:
        os.link(src, dst)
    except OSError as exc:
        if exc.errno in _HARDLINK_FALLBACK_ERRNOS:
            import shutil

            shutil.copy2(src, dst)
            if durable:
                _full_fsync_file(dst)
        else:
            raise


def _require_strict_root(root: Path) -> None:
    """Depth-zero guard for the strict walkers: the root itself must be a real
    directory, not a symlink.

    The recursive walks below only ``lstat`` a root's CHILDREN, so a symlinked
    root would be followed and its target walked — silently escaping the tree
    the caller named, exactly the traversal the strict posture exists to
    prevent. Every public strict walker calls this first.
    """
    mode = os.lstat(root).st_mode
    if stat.S_ISLNK(mode):
        raise StrictTreeError(root, "refusing to walk a symlinked root")
    if not stat.S_ISDIR(mode):
        raise StrictTreeError(root, "strict walk root is not a directory")


def validate_tree_strict(root: Path) -> None:
    """Read-only preflight: raise :class:`StrictTreeError` if *root* — or any
    entry beneath it — is a symlink or a non-regular special file.

    Directories and regular files pass; a symlink (even to a directory), FIFO,
    socket or device node is refused, naming the first offender. Run BEFORE an
    exclusive carry that has already mutated the store (e.g. taken a version
    snapshot), so an offending nested entry is discovered before — not during —
    the copy. The strict copiers below re-check as they walk; this pass exists
    solely so the first discovery is read-only. Propagates ``OSError`` (fail
    closed on an unreadable subtree).
    """
    _require_strict_root(root)
    _validate_tree_strict(root)


def _validate_tree_strict(root: Path) -> None:
    for entry in sorted(root.iterdir()):
        mode = os.lstat(entry).st_mode
        if stat.S_ISLNK(mode):
            raise StrictTreeError(entry, "refusing to carry a symlink")
        if stat.S_ISDIR(mode):
            _validate_tree_strict(entry)
        elif not stat.S_ISREG(mode):
            raise StrictTreeError(entry, "refusing to carry a non-regular file")


def copy_tree_strict(src: Path, dst: Path, *, mode: int = 0o644, durable: bool = False) -> None:
    """Deep-copy *src* → *dst* into NEW inodes, REFUSING any symlink or special file.

    Unlike :func:`copy_tree_atomic`, which SKIPS symlinks with a warning — the
    right posture for best-effort fan-out mirroring where the source is
    retained — this REFUSES them (:class:`StrictTreeError`). For a
    carry-then-delete transaction a silently skipped ``overrides/`` entry would
    be a silent DELETION of the user's edit once the source is removed. New
    inodes (not hardlinks) because the copy is a live, editable tree.

    ``durable`` upgrades each file write to ``full_fsync`` and fsyncs every
    directory this call created, deepest first — so the tree is on stable
    storage before a caller renames it into place. Raises
    :class:`StrictTreeError` (offending entry, or a symlinked root) or ``OSError``.
    """
    _require_strict_root(src)
    dst.mkdir(parents=True, exist_ok=True)
    created: list[Path] = [dst]
    _copy_tree_strict(src, dst, mode=mode, durable=durable, created=created)
    if durable:
        for directory in sorted(created, key=lambda p: len(p.parts), reverse=True):
            fsync_dir(directory)


def _copy_tree_strict(
    src: Path, dst: Path, *, mode: int, durable: bool, created: list[Path]
) -> None:
    for entry in sorted(src.iterdir()):
        st = os.lstat(entry)
        target = dst / entry.name
        if stat.S_ISLNK(st.st_mode):
            raise StrictTreeError(entry, "refusing to carry a symlink")
        if stat.S_ISDIR(st.st_mode):
            target.mkdir(exist_ok=True)
            created.append(target)
            _copy_tree_strict(entry, target, mode=mode, durable=durable, created=created)
        elif stat.S_ISREG(st.st_mode):
            atomic_write_bytes(target, entry.read_bytes(), mode=mode, full_fsync=durable)
        else:
            raise StrictTreeError(entry, "refusing to carry a non-regular file")


def hardlink_tree_strict(src: Path, dst: Path, *, durable: bool = False) -> None:
    """Recreate *src*'s directory structure under *dst*, HARDLINKING each file.

    History is immutable, so linking avoids copying a version store that grows
    without bound. Directories cannot be hardlinked (``EPERM``), so they are
    recreated and their files linked via :func:`link_or_copy_file` (which falls
    back to a copy on a cross-device / link-unsupported errno). Refuses symlinks
    and special files (:class:`StrictTreeError`), like :func:`copy_tree_strict`.

    ``durable`` fsyncs every directory this call created, deepest first, and —
    for any file that took the :func:`link_or_copy_file` COPY fallback — the
    copied inode itself. A true hardlink needs no per-file fsync (it shares an
    already durable source inode); only the new directory ENTRIES must be
    flushed.
    """
    _require_strict_root(src)
    dst.mkdir(parents=True, exist_ok=True)
    created: list[Path] = [dst]
    _hardlink_tree_strict(src, dst, created=created, durable=durable)
    if durable:
        for directory in sorted(created, key=lambda p: len(p.parts), reverse=True):
            fsync_dir(directory)


def _hardlink_tree_strict(src: Path, dst: Path, *, created: list[Path], durable: bool) -> None:
    for entry in sorted(src.iterdir()):
        st = os.lstat(entry)
        target = dst / entry.name
        if stat.S_ISLNK(st.st_mode):
            raise StrictTreeError(entry, "refusing to carry a symlink")
        if stat.S_ISDIR(st.st_mode):
            target.mkdir(exist_ok=True)
            created.append(target)
            _hardlink_tree_strict(entry, target, created=created, durable=durable)
        elif stat.S_ISREG(st.st_mode):
            link_or_copy_file(entry, target, durable=durable)
        else:
            raise StrictTreeError(entry, "refusing to carry a non-regular file")


def rename_no_replace(staging: Path, dst: Path, *, allow_cross_parent: bool = False) -> None:
    """Atomically rename ``staging`` to an absent ``dst`` or fail closed.

    Directory promotion needs an OS no-replace primitive: plain POSIX
    :func:`os.rename` may replace an empty destination directory, leaving a
    shell/editor writer's ``mkdir`` → ``SKILL.md`` sequence vulnerable. Linux
    and macOS expose the required flag only through native APIs, so call those
    lazily via :mod:`ctypes`; Windows :func:`os.rename` is already exclusive.

    A missing native symbol or unsupported platform/filesystem is loud
    ``ENOTSUP``. Never degrade to ``exists()`` + :func:`os.replace`, which
    would recreate the race this helper closes (#1839).

    Lives here rather than in ``skills.py`` because the version store's
    write-once snapshot promote needs the identical primitive; a second copy is
    exactly how one call site would silently lose exclusivity.

    **The shared-parent guard is a promote-shape invariant, not a kernel
    limit.** A promote moves staging onto the canonical name beside it, so a
    cross-parent call there is a caller bug worth catching early — the default
    keeps refusing one. The syscalls themselves are exclusive across
    directories on one filesystem, and a genuinely cross-filesystem call
    returns the kernel's own ``EXDEV``. ``allow_cross_parent=True`` opts into
    that second shape, and two callers legitimately need it — both of them
    moving an artifact BETWEEN stores rather than promoting inside one:

    - ``migrate._stage_move`` renames an artifact INTO a store's staging name
      from somewhere else on the same filesystem, where the caller wants
      exclusivity AND wants a real ``EXDEV`` to select its copy fallback;
    - ``transfer.transfer_artifact``'s rollback renames staging back OUT to
      the source path in another store (#2312). Same-filesystem by
      construction: that rollback is only reached because the forward
      staging rename already succeeded.

    A promote keeps the default so the early refusal survives.
    """
    if staging.parent != dst.parent and not allow_cross_parent:
        raise OSError(
            errno.EXDEV,
            "atomic no-replace promote requires a shared parent directory",
            str(dst),
        )

    if sys.platform == "win32":
        # Python's Windows contract refuses every existing destination.
        os.rename(staging, dst)
        return

    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    staging_bytes = os.fsencode(staging)
    dst_bytes = os.fsencode(dst)
    unsupported_errno = getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)

    if sys.platform.startswith("linux"):
        try:
            rename = getattr(libc, "renameat2")
        except AttributeError:
            raise OSError(
                unsupported_errno,
                "atomic no-replace directory rename is unavailable",
                str(dst),
            ) from None
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename.restype = ctypes.c_int
        # Linux <fcntl.h>: AT_FDCWD=-100; <stdio.h>: RENAME_NOREPLACE=1.
        args: tuple[object, ...] = (-100, staging_bytes, -100, dst_bytes, 1)
    elif sys.platform == "darwin":
        try:
            rename = getattr(libc, "renamex_np")
        except AttributeError:
            raise OSError(
                unsupported_errno,
                "atomic no-replace directory rename is unavailable",
                str(dst),
            ) from None
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        # Darwin <sys/stdio.h>: RENAME_EXCL=0x00000004.
        args = (staging_bytes, dst_bytes, 0x00000004)
    else:
        raise OSError(
            unsupported_errno,
            "atomic no-replace directory rename is unavailable",
            str(dst),
        )

    ctypes.set_errno(0)
    if rename(*args) != 0:
        native_errno = ctypes.get_errno() or errno.EIO
        raise OSError(native_errno, os.strerror(native_errno), str(dst))


#: Rename refusals that can ONLY mean "the destination name is occupied".
#:
#: A no-replace rename reports an occupied target as ``EEXIST`` whatever shape
#: it is — measured on macOS, where a directory renamed onto an existing FILE
#: answers ``EEXIST`` rather than the ``ENOTDIR`` a plain ``rename`` gives.
#: ``ENOTEMPTY`` and ``EISDIR`` are the other spellings POSIX kernels may
#: choose. Windows needs none of the latter two (its :func:`os.rename` refuses
#: every existing destination with ``FileExistsError``) but they cost nothing.
RENAME_COLLISION_ERRNOS = (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR)

#: Refusals that mean "occupied" OR something else entirely (#2312, #2319).
#:
#: ``ENOTDIR`` is reported both for an occupied destination and for a **broken
#: path component** on either side, and only a look can tell them apart.
RENAME_AMBIGUOUS_ERRNOS = (errno.ENOTDIR,)


def rename_refused_by_occupant(exc: OSError, dst: Path | str) -> bool:
    """Whether *exc* from a no-replace rename means "*dst* is taken".

    One predicate for a question five call sites were answering in four
    different spellings (#2319): the transfer promote, both bundle promotes
    (export's ``--out`` publish and receipt's landing), the swap recovery
    rename-in, and the skills promote race. Divergence was not cosmetic —
    the narrow copies missed ``EISDIR`` entirely, and the wide ones took
    ``ENOTDIR`` as proof of occupancy when it is not.

    **Pure boolean; it never raises and never removes anything.** Each caller
    keeps its own domain error, because the same fact means different things
    to them: export refuses the operator's ``--out`` path, receipt and the
    transfer engine raise the typed collision, recovery reports a foreign
    destination it will not clobber.

    ``ENOTDIR`` is settled by **looking**, as a CONJUNCTION. That direction is
    what keeps the probe safe: it can only ever turn a wrong "occupied" back
    into the error that actually happened. The inverse rule — "occupied, OR
    something is at dst" — was rejected at #2312's design gate because it
    would report an ``ENOENT`` (staging gone, and for a move staging is the
    only copy), a deliberate cross-parent ``EXDEV``, or an ``EIO`` as an
    ordinary collision whenever the name happened to be taken.

    ``lexists``, not ``exists``: a dangling symlink occupies a name just as
    firmly as anything else, and answers False to the latter.
    """
    if exc.errno in RENAME_COLLISION_ERRNOS:
        return True
    if exc.errno in RENAME_AMBIGUOUS_ERRNOS:
        return os.path.lexists(dst)
    return False


def is_copy_skipped_rel(rel: str | PurePosixPath) -> bool:
    """True when :func:`copy_tree_atomic` (with ``DIRTY_SKIP_SUFFIXES``) would not mirror *rel*.

    Rel-path form of the walker skip rules, for callers that enumerate
    relative paths instead of dirents (the pinned-install scan and
    extraction over ``git ls-tree`` output, #1247). A rel is skipped when
    ANY path segment is named in :data:`COPY_SKIP_NAMES` or carries a
    suffix in :data:`DIRTY_SKIP_SUFFIXES` — matching the copier, which
    applies both checks to files and directories at every depth. Keep the
    three rule carriers in lockstep: this predicate,
    :func:`copy_tree_atomic`, and :func:`iter_installed_files` (symlink
    skipping is dirent-only and cannot be expressed on a rel string).
    """
    parts = PurePosixPath(rel).parts
    return any(
        part in COPY_SKIP_NAMES or PurePosixPath(part).suffix in DIRTY_SKIP_SUFFIXES
        for part in parts
    )


def iter_installed_files(root: Path) -> Iterator[Path]:
    """Yield non-skipped, non-symlink files under *root* recursively.

    Mirrors :func:`copy_tree_atomic` traversal rules: skip entries named
    in :data:`COPY_SKIP_NAMES`, skip suffixes in
    :data:`DIRTY_SKIP_SUFFIXES`, skip symlinks with a warning. Shared by
    :func:`memtomem.context.dirty.is_asset_dirty` (the dirty walker) and
    :func:`installed_at_from_dest` (the install-timestamp capture
    helper), so both consume the exact same set of files —
    ``installed_at`` cannot reference a file the dirty-checker will
    later ignore, and vice versa.

    Enumeration is FAIL-CLOSED by design: an unreadable directory or entry
    raises ``OSError`` rather than silently shrinking the result. The
    ``--force`` update/restore paths walk this to enumerate the dest files
    to preserve as ``.bak`` before overwriting, so a silently-dropped file
    would be clobbered with NO ``.bak`` — the same fail-open hole the
    skills-import scanner avoids with
    its own fail-closed walker. Callers that must instead survive an
    unreadable subtree (the read-only ``is_asset_dirty`` status walk) wrap the
    iteration in their own ``try``/``except OSError`` and degrade to "dirty"
    (cannot prove clean) — they do NOT push that policy down here, because
    doing so would relax the gate's fail-closed contract too.
    """
    for entry in root.iterdir():
        if entry.name in COPY_SKIP_NAMES:
            continue
        if entry.suffix in DIRTY_SKIP_SUFFIXES:
            continue
        if entry.is_symlink():
            logger.warning("iter_installed_files: skipping symlink %s", entry)
            continue
        if entry.is_file():
            yield entry
        elif entry.is_dir():
            yield from iter_installed_files(entry)


def installed_at_from_dest(dst: Path) -> str:
    """Return ISO-8601Z timestamp >= max(st_mtime) of files under *dst*.

    Two-layer fix for the Windows dirty-cluster (#634):

    1. **Source** — read ``st_mtime_ns`` (int, lossless) from the
       filesystem rather than Python's wall clock. NTFS records mtimes
       from ``FILETIME``, a different timer from ``time.time()``;
       just-written files can carry mtimes strictly later than a
       wall-clock-captured timestamp, breaking the strict
       ``mtime > installed_at_epoch`` invariant in
       :func:`memtomem.context.dirty.is_asset_dirty`.
    2. **Precision** — ceiling-divide ``st_mtime_ns`` to microseconds
       before formatting. ISO-8601Z's ``%f`` directive is microsecond
       only, so truncating NTFS's 100-ns residual would leave the
       formatted ``installed_at`` up to 1µs **less than** some files'
       round-tripped mtimes, defeating the same invariant.

    Combined: the formatted timestamp round-trips through
    ``datetime.fromisoformat().timestamp()`` to a value ``>=`` every
    walked file's ``st_mtime`` — byte-identical to today on POSIX
    (where ``st_mtime_ns % 1000 == 0`` for ordinary writes; ceil is a
    no-op) and with a ``<= 1µs`` safety margin on NTFS.

    The walker is :func:`iter_installed_files`, so capture and
    dirty-check observe the same file set: a file the dirty-checker
    will later ignore (``.git``, ``.DS_Store``, ``__pycache__``,
    ``.bak``, symlinks) cannot bump the captured timestamp, and a
    file we walk here is one the dirty-checker will walk later.

    Empty install (0 files) — fall back to wall clock. With no
    filesystem source there is nothing to skew off, so the format
    still matches :func:`memtomem.context.lockfile.utcnow_iso8601_z`
    byte-for-byte. The strftime call is duplicated here rather than
    importing the helper to avoid a circular import (``lockfile``
    already imports from ``_atomic``).
    """
    files = list(iter_installed_files(dst))
    if not files:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    max_ns = max(p.stat().st_mtime_ns for p in files)
    max_us = -(-max_ns // 1000)  # math.ceil(max_ns / 1000) without the import
    return datetime.fromtimestamp(max_us / 1_000_000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
