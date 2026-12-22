"""Cross-surface coordinator for namespace rename and assignment (#2016).

Namespace SQL changes chunk rows without rewriting their source files, but it
still shares those rows with source-backed CRUD and indexing. Freeze the exact
candidate rows under every relevant source-file L2 sidecar before entering the
raw storage transaction. The storage layer then verifies the snapshot again as
one compare-and-swap operation.

The rows can name any file ``index_file`` was ever given, so a source may lie
in a protected directory or outside every managed root. The caller supplies
the directory policy for creating an adjacent lock. Every source participates
in the runtime lock regardless of that policy.
"""

from __future__ import annotations

import stat
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, TypeVar

from memtomem._runtime_paths import RuntimeDirValidationError
from memtomem.context._atomic import (
    async_detached_source_lock,
    async_existing_memory_file_lock,
    async_noncreating_file_lock,
    ordered_detached_sources,
    memory_lock_path,
)
from memtomem.errors import (
    NamespaceMutationBusyError,
    NamespaceMutationLockError,
    TransactionOwnedError,
)

if TYPE_CHECKING:
    from pathlib import Path

    from memtomem.storage.base import (
        NamespaceAssignResult,
        NamespaceChunkCandidate,
        NamespaceRenameResult,
        StorageBackend,
    )

_NAMESPACE_MUTATION_BUDGET_S = 30.0
_MAX_RETARGET_ATTEMPTS = 3

_ResultT = TypeVar("_ResultT")


def _busy_error() -> NamespaceMutationBusyError:
    return NamespaceMutationBusyError(
        "Namespace mutation could not freeze a stable source snapshot within "
        f"{_NAMESPACE_MUTATION_BUDGET_S:g}s and {_MAX_RETARGET_ATTEMPTS} attempt(s); "
        "nothing was changed in this operation. Retry."
    )


def _failed_lock_path(exc: OSError, fallback: str | Path | None) -> str | None:
    """Return the path named on *exc*, or *fallback* when the error carries none."""
    target = getattr(exc, "target", None)
    if target is not None:
        return str(target)
    if exc.filename:
        return str(exc.filename)
    return str(fallback) if fallback is not None else None


def _lock_error(exc: OSError, fallback: str | Path | None = None) -> NamespaceMutationLockError:
    """Classify a non-contention lock or path ``OSError`` as permanent (#4262)."""
    path = _failed_lock_path(exc, fallback)
    if isinstance(exc, RuntimeDirValidationError):
        detail = exc.short_reason()
    else:
        detail = exc.strerror or str(exc) or type(exc).__name__
    if path is not None:
        location = "" if path in detail else f" at {path}"
        msg = (
            f"Namespace mutation failed because a required source lock or path "
            f"could not be established{location} ({detail}); nothing was changed "
            "in this operation."
        )
    else:
        msg = (
            "Namespace mutation failed because a required source lock or path "
            f"could not be established ({detail}); nothing was changed in this operation."
        )
    return NamespaceMutationLockError(msg, path=path)


def _lockable_sources(candidates: Sequence[NamespaceChunkCandidate]) -> set[Path]:
    """Resolved source paths that may be locked, skipping deleted parent trees.

    Returns the FILES, not their sidecars: the keys are built by
    :func:`_coordinated_mutation` with ``memory_lock_path`` so the builder and
    the acquire live in one function. ``test_context_c0_prelude_guard`` derives
    lock paths by intra-function taint, and a key crossing this helper boundary
    made the acquire below invisible to it (#2130).

    The paths are resolved, so two of them never share a sidecar.
    """
    lockable: set[Path] = set()
    for candidate in candidates:
        source = candidate.source_file.expanduser().resolve(strict=False)
        try:
            parent_stat = source.parent.stat()
        except (FileNotFoundError, NotADirectoryError):
            # Issue #1566: creating a sidecar must never recreate a directory
            # tree that another process deliberately removed.
            continue
        except OSError as exc:
            raise _lock_error(exc, source.parent) from exc
        if not stat.S_ISDIR(parent_stat.st_mode):
            continue
        lockable.add(source)
    return lockable


def _sidecar_order(source: Path) -> str:
    """Sort key for the adjacent pass: the sidecar's path, as every multi-acquirer sorts.

    A function of its own because the loop that uses it hands ``source`` to a
    data-path acquire, and ``test_context_c0_prelude_guard`` reads a name
    derived from ``memory_lock_path`` inside the acquiring function as a lock
    path.
    """
    return str(memory_lock_path(source))


async def _coordinated_mutation(
    *,
    load_candidates: Callable[[], Awaitable[list[NamespaceChunkCandidate]]],
    apply: Callable[[Sequence[NamespaceChunkCandidate]], Awaitable[_ResultT]],
    is_managed_source: Callable[[Path], bool],
) -> _ResultT:
    """Load, lock and apply one namespace mutation; busy if it cannot settle.

    The locks are taken in two passes under the one deadline. First the
    detached lock of every source, once per key because the lock is not reentrant.
    Then take adjacent sidecars in path order. The directory policy determines
    whether each open may create a sidecar.

    Both candidate loads wait for another task's write transaction inside
    storage (#3182). The reload under the file locks is followed by ``apply``
    with no ``await`` before its write, so that wait covers the write too. A
    wait that runs out is reported as ``NamespaceMutationBusyError``, like a
    lock that stays busy: it comes before anything is written.

    The deadline bounds waiting for a file lock and starting a retarget, not
    taking a lock that is free. The first attempt starts even once it is spent,
    and each lock gets what is left of it, or no wait at all (#3883), as the
    ``context._atomic`` lock helpers take a free lock on a spent budget (#3849).
    When a lock stays held, its timeout, naming the lock, is chained to the
    busy error; a retarget refused by the deadline has no cause. Storage waits
    have bounds of their own.
    """
    deadline = time.monotonic() + _NAMESPACE_MUTATION_BUDGET_S
    try:
        candidates = await load_candidates()
    except TransactionOwnedError as exc:
        raise _busy_error() from exc

    for attempt in range(_MAX_RETARGET_ATTEMPTS):
        if attempt > 0 and deadline - time.monotonic() <= 0:
            break
        planned_sources = _lockable_sources(candidates)
        retarget = False
        degraded = False

        try:
            async with AsyncExitStack() as stack:
                active_source: Path | None = None
                is_sidecar = False
                try:
                    for source in ordered_detached_sources(planned_sources):
                        active_source = source
                        remaining = max(deadline - time.monotonic(), 0.0)
                        await stack.enter_async_context(
                            async_detached_source_lock(source, timeout=remaining)
                        )
                    # All sources are resolved, so one policy check covers each directory.
                    writable_dirs = {
                        parent: is_managed_source(parent)
                        for parent in {s.parent for s in planned_sources}
                    }
                    is_sidecar = True
                    for src in sorted(planned_sources, key=_sidecar_order):
                        active_source = src
                        remaining = max(deadline - time.monotonic(), 0.0)
                        if not writable_dirs[src.parent]:
                            await stack.enter_async_context(
                                async_existing_memory_file_lock(src, timeout=remaining)
                            )
                        elif not await stack.enter_async_context(
                            async_noncreating_file_lock(memory_lock_path(src), timeout=remaining)
                        ):
                            # Its directory went away after ``_lockable_sources``
                            # looked (#4037). Nothing is applied under an
                            # incomplete lock set: release it and re-plan from
                            # reloaded candidates, which may include this source
                            # again if its directory is back.
                            degraded = True
                            break
                except TimeoutError as exc:
                    raise _busy_error() from exc
                except OSError as exc:
                    fallback = (
                        _sidecar_order(active_source)
                        if is_sidecar and active_source is not None
                        else active_source
                    )
                    raise _lock_error(exc, fallback) from exc

                if not degraded:
                    # This is the authoritative snapshot. Candidate changes on
                    # already-held sources are safe; a newly seen source requires
                    # releasing and acquiring the expanded sorted lock set.
                    current = await load_candidates()
                    candidates = current
                    if not _lockable_sources(current).issubset(planned_sources):
                        retarget = True
                    else:
                        try:
                            return await apply(current)
                        except NamespaceMutationBusyError:
                            # An uncoordinated/raw SQL writer may have changed the
                            # rows between the service snapshot and storage CAS.
                            # The raw transaction rolled back, so re-snapshot.
                            retarget = True
        except (TimeoutError, TransactionOwnedError) as exc:
            raise _busy_error() from exc

        if degraded:
            # The stack is left, so no lock is held. Re-plan only when another
            # attempt may start: the reload waits on storage, and a busy answer
            # already settled should not wait for it.
            if attempt + 1 >= _MAX_RETARGET_ATTEMPTS or deadline - time.monotonic() <= 0:
                break
            try:
                candidates = await load_candidates()
            except TransactionOwnedError as exc:
                raise _busy_error() from exc
            continue

        if retarget:
            continue

    raise _busy_error()


async def rename_namespace(
    storage: StorageBackend,
    old: str,
    new: str,
    *,
    is_managed_source: Callable[[Path], bool],
    merge: bool = False,
) -> NamespaceRenameResult:
    async def load() -> list[NamespaceChunkCandidate]:
        return await storage.list_namespace_chunk_candidates(namespace=old)

    async def apply(
        candidates: Sequence[NamespaceChunkCandidate],
    ) -> NamespaceRenameResult:
        return await storage.rename_namespace(
            old,
            new,
            merge=merge,
            candidates=candidates,
        )

    return await _coordinated_mutation(
        load_candidates=load,
        apply=apply,
        is_managed_source=is_managed_source,
    )


async def assign_namespace(
    storage: StorageBackend,
    namespace: str,
    *,
    is_managed_source: Callable[[Path], bool],
    source_filter: str | None = None,
    old_namespace: str | None = None,
    merge: bool = False,
) -> NamespaceAssignResult:
    async def load() -> list[NamespaceChunkCandidate]:
        return await storage.list_namespace_chunk_candidates(
            source_filter=source_filter,
            namespace=old_namespace,
            exclude_namespace=namespace,
        )

    async def apply(
        candidates: Sequence[NamespaceChunkCandidate],
    ) -> NamespaceAssignResult:
        return await storage.assign_namespace(
            namespace,
            source_filter=source_filter,
            old_namespace=old_namespace,
            merge=merge,
            candidates=candidates,
        )

    return await _coordinated_mutation(
        load_candidates=load,
        apply=apply,
        is_managed_source=is_managed_source,
    )
