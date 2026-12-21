"""Held adjacent sidecars must still be the file at their path (#4297).

``IndexEngine._locked_index`` and ``services/namespace_management._coordinated_mutation``
open the adjacent sidecar before polling for its flock. If the parent directory is
renamed away and replaced while the flock is contended, the acquired flock sits on the
old inode in the moved directory while peers lock the replacement directory's sidecar.
Both coordinators pass :func:`require_sidecar_still_named` as ``held_check`` and map
the resulting :class:`SidecarLockMovedError` to their own retry path: a retryable
``TimeoutError`` for the indexer, and a retarget for the namespace service.
"""

from __future__ import annotations

import dataclasses
import errno
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import portalocker
import pytest

from helpers import make_chunk
from memtomem.context import _atomic
from memtomem.errors import NamespaceMutationBusyError, NamespaceMutationLockError
from memtomem.services import namespace_management
from memtomem.storage.base import NamespaceChunkCandidate

not_on_windows = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows refuses to rename a directory holding an open lock"
)


def _held_sidecar(path: Path) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT, 0o600)


def _no_inode(info: os.stat_result) -> os.stat_result:
    return os.stat_result((info.st_mode, 0, info.st_dev, *tuple(info)[3:]))


def _replace_parent_on_contention(
    parent: Path,
    moved: Path,
    sidecar: Path,
    *,
    replacement: str,
    on_swap: list[bool] | None = None,
    recreate_note: Path | None = None,
    note_text: str = "# Replacement\n\nNew content.\n",
):
    """Hold ``sidecar``'s OS flock, then replace ``parent`` once the target contends."""
    fp = open(sidecar, "r+b")
    portalocker.lock(fp, portalocker.LOCK_EX | portalocker.LOCK_NB)
    swapped = False

    def release() -> None:
        nonlocal swapped
        if not fp.closed:
            try:
                portalocker.unlock(fp)
            finally:
                fp.close()

    def on_contend(contended_path: Path) -> None:
        nonlocal swapped
        if swapped or contended_path != sidecar:
            return
        swapped = True
        if on_swap is not None:
            on_swap.append(True)
        parent.rename(moved)
        parent.mkdir()
        if recreate_note is not None:
            recreate_note.write_text(note_text, encoding="utf-8")
        if replacement == "own_sidecar":
            (parent / sidecar.name).write_bytes(b"")
        release()

    return on_contend, release


# ── Unit tests for require_sidecar_still_named ────────────────────────────


def test_require_sidecar_still_named_accepts_same_file(tmp_path: Path) -> None:
    lock = tmp_path / ".note.md.lock"
    fd = _held_sidecar(lock)
    try:
        _atomic.require_sidecar_still_named(fd, lock)
    finally:
        os.close(fd)


@pytest.mark.parametrize("stand_in", ["absent", "other_file", "directory", "link", "file_parent"])
def test_require_sidecar_still_named_refuses_moved_or_replaced_path(
    tmp_path: Path, stand_in: str
) -> None:
    held = tmp_path / "held.lock"
    fd = _held_sidecar(held)
    lock = tmp_path / "sub" / ".note.md.lock"
    try:
        if stand_in == "file_parent":
            (tmp_path / "sub").write_bytes(b"")
        else:
            (tmp_path / "sub").mkdir()
            if stand_in == "other_file":
                lock.write_bytes(b"")
            elif stand_in == "directory":
                lock.mkdir()
            elif stand_in == "link":
                try:
                    lock.symlink_to(held)
                except OSError as exc:
                    pytest.skip(f"symlinks unavailable: {exc}")
        with pytest.raises(_atomic.SidecarLockMovedError):
            _atomic.require_sidecar_still_named(fd, lock)
    finally:
        os.close(fd)


def test_require_sidecar_still_named_propagates_permission_error(
    tmp_path: Path, monkeypatch
) -> None:
    lock = tmp_path / ".note.md.lock"
    fd = _held_sidecar(lock)
    real_stat = os.stat

    def deny(path, *args, **kwargs):
        if path == lock:
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_stat(path, *args, **kwargs)

    try:
        monkeypatch.setattr(os, "stat", deny)
        with pytest.raises(PermissionError):
            _atomic.require_sidecar_still_named(fd, lock)
    finally:
        os.close(fd)


@pytest.mark.parametrize("unknown_side", ["held", "named"])
def test_require_sidecar_still_named_accepts_zero_inode(
    tmp_path: Path, monkeypatch, unknown_side: str
) -> None:
    lock = tmp_path / ".note.md.lock"
    lock.write_bytes(b"")
    fd = _held_sidecar(tmp_path / "held.lock")
    real_fstat, real_stat = os.fstat, os.stat

    def fake_fstat(arg):
        info = real_fstat(arg)
        return _no_inode(info) if unknown_side == "held" and arg == fd else info

    def fake_stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        return _no_inode(info) if unknown_side == "named" and path == lock else info

    try:
        monkeypatch.setattr(os, "fstat", fake_fstat)
        monkeypatch.setattr(os, "stat", fake_stat)
        _atomic.require_sidecar_still_named(fd, lock)
    finally:
        os.close(fd)


# ── IndexEngine._locked_index (#4297) ─────────────────────────────────────


@not_on_windows
@pytest.mark.parametrize("replacement", ["empty", "own_sidecar"])
async def test_index_file_raises_retryable_timeout_when_parent_replaced_while_waiting(
    bm25_only_components, tmp_path: Path, replacement: str
) -> None:
    comp, mem_dir = bm25_only_components
    sub = (mem_dir / "sub").resolve()
    sub.mkdir()
    note = sub / "note.md"
    note.write_text("# Old\n\nOld body.\n", encoding="utf-8")
    sidecar = _atomic.memory_lock_path(note)
    sidecar.write_bytes(b"")
    moved = tmp_path.resolve() / "moved"
    swapped: list[bool] = []
    on_contend, release = _replace_parent_on_contention(
        sub,
        moved,
        sidecar,
        replacement=replacement,
        on_swap=swapped,
        recreate_note=note,
        note_text="# Replacement\n\nNew body.\n",
    )

    try:
        with _atomic.observe_lock_contention(on_contend):
            with pytest.raises(TimeoutError, match="could not be confirmed"):
                await comp.index_engine.index_file(note)
    finally:
        release()

    assert swapped == [True], "acquire never contended on the held sidecar"
    # The flock on the moved sidecar was released cleanly.
    with open(moved / sidecar.name, "r+b") as fp:
        portalocker.lock(fp, portalocker.LOCK_EX | portalocker.LOCK_NB)
        portalocker.unlock(fp)
    # Nothing was indexed from the stale attempt, and a retry indexes the replacement.
    assert await comp.storage.list_chunks_by_source(note) == []
    stats = await comp.index_engine.index_file(note)
    assert stats.indexed_chunks == 1
    chunks = await comp.storage.list_chunks_by_source(note)
    assert len(chunks) == 1
    assert "New body" in chunks[0].content


@not_on_windows
async def test_index_path_records_retryable_error_when_parent_replaced_while_waiting(
    bm25_only_components, tmp_path: Path
) -> None:
    comp, mem_dir = bm25_only_components
    sub = (mem_dir / "sub").resolve()
    sub.mkdir()
    note = sub / "note.md"
    note.write_text("# Old\n\nOld body.\n", encoding="utf-8")
    sidecar = _atomic.memory_lock_path(note)
    sidecar.write_bytes(b"")
    moved = tmp_path.resolve() / "moved"
    swapped: list[bool] = []
    on_contend, release = _replace_parent_on_contention(
        sub,
        moved,
        sidecar,
        replacement="empty",
        on_swap=swapped,
        recreate_note=note,
    )

    try:
        with _atomic.observe_lock_contention(on_contend):
            stats = await comp.index_engine.index_path(sub)
    finally:
        release()

    assert swapped == [True]
    assert len(stats.retryable_errors) == 1
    assert "note.md" in stats.retryable_errors[0]
    assert stats.indexed_chunks == 0


@not_on_windows
async def test_index_file_unmanaged_existing_sidecar_raises_timeout_on_parent_replace(
    bm25_only_components, tmp_path: Path
) -> None:
    comp, _mem_dir = bm25_only_components
    outside = (tmp_path / "outside").resolve()
    outside.mkdir()
    note = outside / "note.md"
    note.write_text("# Outside\n\nBody.\n", encoding="utf-8")
    sidecar = _atomic.memory_lock_path(note)
    sidecar.write_bytes(b"")
    moved = tmp_path.resolve() / "moved"
    swapped: list[bool] = []
    on_contend, release = _replace_parent_on_contention(
        outside,
        moved,
        sidecar,
        replacement="own_sidecar",
        on_swap=swapped,
        recreate_note=note,
    )

    try:
        with _atomic.observe_lock_contention(on_contend):
            with pytest.raises(TimeoutError, match="could not be confirmed"):
                await comp.index_engine.index_file(note)
    finally:
        release()

    assert swapped == [True]
    assert await comp.storage.list_chunks_by_source(note) == []


# ── Namespace service _coordinated_mutation (#4297) ───────────────────────


@not_on_windows
@pytest.mark.parametrize("managed", [True, False], ids=["managed", "unmanaged"])
@pytest.mark.parametrize("replacement", ["empty", "own_sidecar"])
async def test_namespace_rename_retargets_and_succeeds_when_parent_replaced_while_waiting(
    storage, tmp_path: Path, managed: bool, replacement: str
) -> None:
    sub = (tmp_path / "notes").resolve()
    sub.mkdir()
    source = sub / "note.md"
    source.write_text("body", encoding="utf-8")
    sidecar = _atomic.memory_lock_path(source)
    sidecar.write_bytes(b"")
    chunk = make_chunk(content="one", namespace="old")
    chunk = dataclasses.replace(
        chunk,
        metadata=dataclasses.replace(chunk.metadata, source_file=source),
    )
    await storage.upsert_chunks([chunk])

    moved = tmp_path.resolve() / "moved"
    swapped: list[bool] = []
    on_contend, release = _replace_parent_on_contention(
        sub,
        moved,
        sidecar,
        replacement=replacement,
        on_swap=swapped,
        recreate_note=source,
    )

    try:
        with _atomic.observe_lock_contention(on_contend):
            result = await namespace_management.rename_namespace(
                storage, "old", "new", is_managed_source=lambda _p: managed
            )
    finally:
        release()

    assert swapped == [True]
    assert result.chunks_moved == 1
    updated = await storage.get_chunk(chunk.id)
    assert updated is not None
    assert updated.metadata.namespace == "new"


@not_on_windows
async def test_namespace_rename_stops_after_retarget_cap_on_repeated_parent_replacement(
    storage, tmp_path: Path, monkeypatch
) -> None:
    sub = (tmp_path / "notes").resolve()
    sub.mkdir()
    source = sub / "note.md"
    source.write_text("body", encoding="utf-8")
    sidecar = _atomic.memory_lock_path(source)
    sidecar.write_bytes(b"")
    chunk = make_chunk(content="one", namespace="old")
    chunk = dataclasses.replace(
        chunk,
        metadata=dataclasses.replace(chunk.metadata, source_file=source),
    )
    await storage.upsert_chunks([chunk])

    real_file_lock = namespace_management.async_file_lock
    attempts = 0

    async def swap_on_every_acquire(lock_path: Path, *, timeout: float, held_check=None):
        nonlocal attempts
        async with real_file_lock(lock_path, timeout=timeout, held_check=None):
            attempts += 1
            sub.rename(tmp_path / f"moved-{attempts}")
            sub.mkdir()
            if held_check is not None:
                # Pass a descriptor to the moved sidecar so held_check sees the swap.
                fd = _held_sidecar(tmp_path / f"moved-{attempts}" / sidecar.name)
                try:
                    held_check(fd, lock_path)
                finally:
                    os.close(fd)
            yield

    monkeypatch.setattr(
        namespace_management,
        "async_file_lock",
        asynccontextmanager(swap_on_every_acquire),
    )

    with pytest.raises(NamespaceMutationBusyError, match="3 attempt"):
        await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=lambda _p: True
        )

    assert attempts == namespace_management._MAX_RETARGET_ATTEMPTS
    remaining = await storage.get_chunk(chunk.id)
    assert remaining is not None
    assert remaining.metadata.namespace == "old"


async def test_namespace_rename_permission_error_during_held_check_is_permanent(
    tmp_path: Path, monkeypatch
) -> None:
    sub = (tmp_path / "notes").resolve()
    sub.mkdir()
    source = sub / "note.md"
    source.write_text("body", encoding="utf-8")
    sidecar = _atomic.memory_lock_path(source)
    candidate = NamespaceChunkCandidate(
        chunk_id=make_chunk(content="one", namespace="old").id,
        source_file=source,
        source_file_text=str(source),
        namespace="old",
    )
    storage = AsyncMock()
    storage.list_namespace_chunk_candidates = AsyncMock(return_value=[candidate])
    storage.rename_namespace = AsyncMock()

    real_stat = os.stat

    def deny_sidecar(path, *args, **kwargs):
        if path == sidecar:
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", deny_sidecar)

    with pytest.raises(NamespaceMutationLockError) as exc_info:
        await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=lambda _p: True
        )

    assert exc_info.value.path == str(sidecar)
    storage.rename_namespace.assert_not_awaited()
