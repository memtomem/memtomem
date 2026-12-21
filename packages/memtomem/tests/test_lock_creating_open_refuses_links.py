"""The open that creates a lock file refuses a link at its name (#4037).

``_file_lock`` and ``_sidecar_lock`` (behind ``async_file_lock`` and the memory-file
locks) create ``.<name>.lock`` when it is missing. A link planted at that name used
to be followed: its target was created and locked, wherever it pointed. Both now
open through ``_open_creating_sidecar``, which refuses a link with ``ELOOP``. Something
else that is not a regular file fails the open with the open's own error (a directory,
on POSIX) or is refused with ``EINVAL``.

Where the platform has ``O_NOFOLLOW`` the open refuses the link itself. Where it
does not (Windows) the name is looked at before the open, and a link swapped in after
that look is still followed; the tests patch ``_SIDECAR_O_NOFOLLOW`` to 0 to run that
branch on any host.
"""

from __future__ import annotations

import asyncio
import errno
import os
import shutil
import sys
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from memtomem.context import _atomic
from memtomem.context._atomic import (
    _file_lock,
    async_file_lock,
    async_memory_file_lock,
    memory_lock_path,
)

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX file semantics")


def _take_sync(lock_path: Path) -> None:
    with _file_lock(lock_path, timeout=1):
        pytest.fail("the body must not run")  # pragma: no cover


def _take_async(lock_path: Path) -> None:
    async def take() -> None:
        async with async_file_lock(lock_path, timeout=1):
            pytest.fail("the body must not run")  # pragma: no cover

    asyncio.run(take())


ACQUIRERS = [pytest.param(_take_sync, id="file_lock"), pytest.param(_take_async, id="async")]


def _note(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "notes" / "note.md"
    source.parent.mkdir()
    source.write_text("body\n", encoding="utf-8")
    return source, memory_lock_path(source)


def _spy_open(
    monkeypatch: pytest.MonkeyPatch,
    lock_path: Path,
    redirect: Callable[[], int] | None = None,
) -> tuple[list[int], list[int]]:
    """Record the flags and descriptors of every open of *lock_path*.

    With *redirect*, the open of *lock_path* returns the descriptor it gives
    instead, as an open that followed something swapped in would.
    """
    real_open = os.open
    flags_seen: list[int] = []
    fds: list[int] = []

    def spying_open(path, flags, *args, **kwargs):  # type: ignore[no-untyped-def]
        if Path(path) == lock_path:
            flags_seen.append(flags)
            fd = redirect() if redirect is not None else real_open(path, flags, *args, **kwargs)
            fds.append(fd)
            return fd
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(_atomic.os, "open", spying_open)
    return flags_seen, fds


def _is_closed(fd: int, real_fstat: Callable[[int], os.stat_result] = os.fstat) -> bool:
    """Whether *fd* is closed: ``EBADF`` from an unpatched ``fstat``, nothing else."""
    try:
        real_fstat(fd)
    except OSError as exc:
        return exc.errno == errno.EBADF
    return False


# --- a link at the name ---------------------------------------------------------


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("take", ACQUIRERS)
def test_a_dangling_link_is_refused_and_its_target_is_not_created(tmp_path, take):
    _, sidecar = _note(tmp_path)
    protected = tmp_path / "protected"
    protected.mkdir()
    sidecar.symlink_to(protected / "planted")

    with pytest.raises(OSError) as refused:
        take(sidecar)

    assert refused.value.errno == errno.ELOOP
    assert refused.value.filename == str(sidecar)
    assert list(protected.iterdir()) == []


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("take", ACQUIRERS)
def test_a_link_to_an_existing_file_is_refused_and_the_file_is_untouched(tmp_path, take):
    _, sidecar = _note(tmp_path)
    target = tmp_path / "elsewhere.txt"
    target.write_bytes(b"keep me")
    sidecar.symlink_to(target)

    with pytest.raises(OSError) as refused:
        take(sidecar)

    assert refused.value.errno == errno.ELOOP
    assert target.read_bytes() == b"keep me"


@pytest.mark.parametrize("take", ACQUIRERS)
def test_the_creating_open_asks_the_platform_to_refuse_links(tmp_path, monkeypatch, take):
    _, sidecar = _note(tmp_path)
    flags_seen, _ = _spy_open(monkeypatch, sidecar)

    if take is _take_sync:
        with _file_lock(sidecar, timeout=1):
            pass
    else:

        async def hold() -> None:
            async with async_file_lock(sidecar, timeout=1):
                pass

        asyncio.run(hold())

    (flags,) = flags_seen
    for wanted in ("O_CREAT", "O_RDWR", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC"):
        bit = getattr(os, wanted, 0)
        assert flags & bit == bit, wanted


def test_emlink_from_the_open_is_the_link_refusal(tmp_path, monkeypatch):
    """FreeBSD answers ``O_NOFOLLOW`` on a link with ``EMLINK``; it reads as ``ELOOP``."""
    _, sidecar = _note(tmp_path)

    def emlink() -> int:
        raise OSError(errno.EMLINK, "Too many links", str(sidecar))

    _spy_open(monkeypatch, sidecar, redirect=emlink)

    with pytest.raises(OSError) as refused:
        _take_sync(sidecar)

    assert refused.value.errno == errno.ELOOP
    assert "symbolic link" in str(refused.value)
    assert isinstance(refused.value.__cause__, OSError)
    assert refused.value.__cause__.errno == errno.EMLINK


# --- something that is not a regular file -----------------------------------------


@posix_only
@pytest.mark.parametrize("take", ACQUIRERS)
def test_a_fifo_at_the_name_is_refused_without_waiting(tmp_path, take):
    _, sidecar = _note(tmp_path)
    os.mkfifo(sidecar)
    outcome: list[BaseException | None] = []

    def run() -> None:
        try:
            take(sidecar)
        except BaseException as exc:  # noqa: BLE001 - handed to the test thread
            outcome.append(exc)
        else:
            outcome.append(None)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(5)
    if worker.is_alive():
        os.close(os.open(sidecar, os.O_WRONLY | os.O_NONBLOCK))  # pragma: no cover
        pytest.fail("the open waited on the FIFO")  # pragma: no cover

    (exc,) = outcome
    assert isinstance(exc, OSError) and exc.errno == errno.EINVAL, exc


@posix_only
@pytest.mark.parametrize("take", ACQUIRERS)
def test_a_directory_at_the_name_keeps_the_open_s_own_error(tmp_path, take):
    _, sidecar = _note(tmp_path)
    sidecar.mkdir()

    with pytest.raises(IsADirectoryError):
        take(sidecar)


@posix_only
async def test_a_failed_descriptor_check_does_not_read_as_a_missing_parent(tmp_path, monkeypatch):
    """Once the sidecar is open, a failure to check it is a refusal, never absence.

    Here the parent is removed while the descriptor is open and the check
    answers ``ENOENT``. Read as absence, ``async_memory_file_lock`` would find
    the parent gone and yield ``False``: its body would run without the flock.
    """
    source, sidecar = _note(tmp_path)
    _, fds = _spy_open(monkeypatch, sidecar)
    real_fstat = os.fstat

    def fstat_after_the_parent_went(fd: int):  # type: ignore[no-untyped-def]
        if fd in fds:
            shutil.rmtree(source.parent)
            raise FileNotFoundError(errno.ENOENT, "gone", str(sidecar))
        return real_fstat(fd)

    monkeypatch.setattr(_atomic.os, "fstat", fstat_after_the_parent_went)
    entered = False

    with pytest.raises(OSError) as refused:
        async with async_memory_file_lock(source, timeout=1):
            entered = True  # pragma: no cover

    assert refused.value.errno == errno.EINVAL
    assert entered is False
    assert not source.parent.exists()
    (fd,) = fds
    assert _is_closed(fd, real_fstat)


@posix_only
async def test_a_failed_close_does_not_replace_the_refusal(tmp_path, monkeypatch, caplog):
    """A close that fails on the way out is logged; the refusal is what reaches the caller.

    The close here answers ``ENOENT`` with the parent gone. Had it replaced the
    refusal, ``async_memory_file_lock`` would read it as a missing parent and
    run its body without the flock.
    """
    source, sidecar = _note(tmp_path)
    _, fds = _spy_open(monkeypatch, sidecar)
    real_fstat = os.fstat
    real_close = os.close

    def fstat_after_the_parent_went(fd: int):  # type: ignore[no-untyped-def]
        if fd in fds:
            shutil.rmtree(source.parent)
            raise FileNotFoundError(errno.ENOENT, "gone", str(sidecar))
        return real_fstat(fd)

    def close_that_fails(fd: int) -> None:
        # One shot: the number is free for reuse once closed.
        injected = fd in fds
        if injected:
            fds.remove(fd)
        real_close(fd)
        if injected:
            raise FileNotFoundError(errno.ENOENT, "close failed", str(sidecar))

    monkeypatch.setattr(_atomic.os, "fstat", fstat_after_the_parent_went)
    monkeypatch.setattr(_atomic.os, "close", close_that_fails)
    entered = False

    with pytest.raises(OSError) as refused:
        async with async_memory_file_lock(source, timeout=1):
            entered = True  # pragma: no cover

    assert refused.value.errno == errno.EINVAL
    assert entered is False
    assert "closing the refused lock file" in caplog.text


# --- the branch for a platform without O_NOFOLLOW ------------------------------


@pytest.fixture
def no_nofollow(monkeypatch):
    monkeypatch.setattr(_atomic, "_SIDECAR_O_NOFOLLOW", 0)


@pytest.mark.requires_symlinks
@pytest.mark.usefixtures("no_nofollow")
def test_without_nofollow_a_link_is_refused_before_the_open(tmp_path, monkeypatch):
    _, sidecar = _note(tmp_path)
    protected = tmp_path / "protected"
    protected.mkdir()
    sidecar.symlink_to(protected / "planted")
    flags_seen, _ = _spy_open(monkeypatch, sidecar)

    with pytest.raises(OSError) as refused:
        _take_sync(sidecar)

    assert refused.value.errno == errno.ELOOP
    assert flags_seen == []
    assert list(protected.iterdir()) == []


@pytest.mark.usefixtures("no_nofollow")
def test_without_nofollow_a_junction_is_refused_before_the_open(tmp_path, monkeypatch):
    """A junction keeps a directory's mode bits, so it is asked before the type test."""
    _, sidecar = _note(tmp_path)
    sidecar.mkdir()
    real = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda self: self == sidecar or real(self))
    flags_seen, _ = _spy_open(monkeypatch, sidecar)

    with pytest.raises(OSError) as refused:
        _take_sync(sidecar)

    assert refused.value.errno == errno.ELOOP
    assert flags_seen == []


@pytest.mark.usefixtures("no_nofollow")
def test_without_nofollow_another_kind_at_the_name_is_refused_before_the_open(
    tmp_path, monkeypatch
):
    _, sidecar = _note(tmp_path)
    sidecar.mkdir()
    flags_seen, _ = _spy_open(monkeypatch, sidecar)

    with pytest.raises(OSError) as refused:
        _take_sync(sidecar)

    assert refused.value.errno == errno.EINVAL
    assert flags_seen == []


@pytest.mark.usefixtures("no_nofollow")
async def test_without_nofollow_absence_at_the_look_is_left_to_the_open(tmp_path, monkeypatch):
    """The look before the open does not answer for absence; the open still does.

    Its ``NotADirectoryError`` is passed over, the open runs, and the open's own
    ``ENOENT`` for the gone parent reaches the degrade decision as before.
    """
    source = tmp_path / "gone" / "note.md"
    sidecar = memory_lock_path(source)
    real_stat = os.stat

    def stat_not_a_directory(path, *args, **kwargs):  # type: ignore[no-untyped-def]
        if Path(path) == sidecar:
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(_atomic.os, "stat", stat_not_a_directory)
    flags_seen, _ = _spy_open(monkeypatch, sidecar)

    async with async_memory_file_lock(source, timeout=1) as held:
        assert held is False

    assert len(flags_seen) == 1
    assert not source.parent.exists()


@posix_only
@pytest.mark.usefixtures("no_nofollow")
def test_without_nofollow_the_opened_descriptor_is_checked_too(tmp_path, monkeypatch):
    """A FIFO swapped in after the look is opened, refused by its type, and closed."""
    _, sidecar = _note(tmp_path)
    sidecar.touch()
    fifo = tmp_path / "swapped-in"
    os.mkfifo(fifo)
    real_open = os.open
    _, fds = _spy_open(
        monkeypatch, sidecar, redirect=lambda: real_open(fifo, os.O_RDWR | os.O_NONBLOCK)
    )

    with pytest.raises(OSError) as refused:
        _take_sync(sidecar)

    assert refused.value.errno == errno.EINVAL
    (fd,) = fds
    assert _is_closed(fd)
