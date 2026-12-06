"""A per-OS start token that tells one process generation from the next (#3490).

A pid names a process only until it exits: the number is then free for an unrelated
process. A pid file records the pid of the process that wrote it, and a held lock on that
file says only that *something* holds it — a new owner that has locked but not yet
rewritten the file (its dead predecessor's bytes are still there), or a probe or
stale-file cleanup holding a stale file's lock for a moment. So the writers also record
:func:`process_birth` of their own pid, and every stop path compares it with the token the
operating system reports for that pid right before it sends a signal. A pid whose token
differs, or cannot be read, is not signalled.

**What a match proves.** In practice, that the pid is still the process that wrote the
payload — not that it still holds the lock. It is a practical identity, not a proof:

- Linux: ``starttime`` in ``/proc/<pid>/stat`` counts clock ticks since boot, qualified by
  ``boot_id``, the target's pid namespace, and the namespace in which the pid number was
  read (the caller's own). A writer reads its own pid, so both namespaces are its own; a
  host that reads a container writer's pid number names a different process and a
  different reading namespace, so it never matches. Two processes collide only with the
  same pid, read in the same namespace, started in the same clock tick, a residual
  limitation.
- macOS: ``p_uniqueid`` is a 64-bit counter the kernel never reuses within a boot,
  qualified by the boot session's UUID (``kern.bootsessionuuid``, an identifier, not
  ``kern.boottime``, which is a clock reading).
- Windows: the creation time is wall-clock with a system-tick granularity, so a pid
  reused after a backward clock step can carry an equal time. :func:`pinned_process`
  closes the window between the check and the signal there, since Windows does not
  reuse a pid while any handle to the old process is open.

**Between the check and the signal** (#3926). On Linux 5.3+, when Python exposes both
``os.pidfd_open`` and ``signal.pidfd_send_signal``, :func:`pinned_process` opens a pidfd
before it reads the token and signals through it. The descriptor stays bound to the
process it was opened for even when the number passes to another process, so no signal
sent through it reaches whoever holds the number now: a pid reused after the open
usually reads a different token and is refused, and when it does not (the same-tick
collision above) the signal still goes to the descriptor's process, which has exited
(once it is reaped, the send fails with ``ESRCH``). On Windows the handle does the same.
Where no pidfd is offered — macOS, a kernel before 5.3 (``ENOSYS``), a syscall filter
that blocks ``pidfd_open`` (``ENOSYS`` or ``EPERM``), a Python without those functions —
the stop signals the number, and a pid reused between the check and the signal remains
a residual window.

Other platforms have no reader: :func:`process_birth` returns ``None`` and nothing is
signalled.

Leaf module: standard library and ``ctypes`` only, no POSIX-only top-level import, so the
server's startup path can import it on every OS.
"""

from __future__ import annotations

import contextlib
import errno
import os
import signal
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

__all__ = ["PinnedProcess", "is_recorded_process", "pinned_process", "process_birth"]

# Windows passes a pid as a DWORD and ctypes narrows rather than raising, so 2**32 + N
# would query process N (see ``_process_probe.probe_pid``).
_MAX_PID = 0xFFFFFFFF

# Test seams: the procfs root the Linux reader reads, and whether signal targets are
# pinned by a Windows process handle (patching ``os.name`` itself would break pathlib).
_PROC = Path("/proc")
_IS_WINDOWS = os.name == "nt"

# Errors a platform query can raise: an absent or unreadable entry, an unexpected layout,
# a missing library or symbol.
_QUERY_ERRORS = (OSError, ValueError, OverflowError, IndexError, AttributeError, TypeError)


def _valid_pid(pid: object) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and 0 < pid <= _MAX_PID


def process_birth(pid: int) -> str | None:
    """Return an opaque start token for the live process *pid*, or ``None``.

    ``None`` means the process is gone, is a zombie, has exited (Windows), or its token
    could not be read: an invalid pid, a denied query, an unexpected structure size, a
    procfs that shows another pid namespace, or a platform with no reader. Callers treat
    every ``None`` the same way: nothing vouches for the pid. Never raises.
    """
    if not _valid_pid(pid):
        return None
    try:
        if sys.platform.startswith("linux"):
            return _linux_birth(pid, _PROC)
        if sys.platform == "darwin":
            return _darwin_birth(pid)
        if _IS_WINDOWS:
            return _windows_birth(pid)
    except _QUERY_ERRORS:
        return None
    return None


def is_recorded_process(pid: int | None, birth: str | None) -> bool:
    """Whether *pid* is, in practice, the process that recorded *birth* (see the module)."""
    return pid is not None and bool(birth) and process_birth(pid) == birth


# ── Linux ───────────────────────────────────────────────────────────────


def _procfs_is_own_namespace(proc: Path) -> bool:
    """Whether *proc* numbers pids in this process's own pid namespace.

    ``NSpid`` lists this process's pid in each pid namespace it belongs to, starting
    with the namespace of the procfs mount (proc(5)). A procfs mounted from an ancestor
    namespace therefore shows two or more entries, and its ``/proc/<pid>`` would describe
    a different process from the one ``os.kill(pid, …)`` reaches. A missing line (a
    kernel before 4.1) cannot show either, and counts as foreign. Read as bytes and split
    on ``\n`` only: the ``Name:`` line is the process name, which need not be text, and
    the kernel escapes ``\n`` in it but not ``\r``, so ``splitlines()`` would let a
    name forge an ``NSpid:`` line.
    """
    for line in (proc / "self" / "status").read_bytes().split(b"\n"):
        if line.startswith(b"NSpid:"):
            return line.split()[1:] == [str(os.getpid()).encode("ascii")]
    return False


def _linux_start_ticks(proc: Path, pid: int) -> int | None:
    stat = (proc / str(pid) / "stat").read_bytes()
    # ``comm`` (field 2) is in parentheses and may itself contain ``)`` and spaces, so
    # fields are counted from the last ``)``: state is field 3, starttime field 22.
    fields = stat[stat.rindex(b")") + 2 :].split()
    if fields[0] in (b"Z", b"X"):
        return None
    return int(fields[19])


def _linux_birth(pid: int, proc: Path) -> str | None:
    if not _procfs_is_own_namespace(proc):
        return None
    ticks = _linux_start_ticks(proc, pid)
    if ticks is None:
        return None
    # The namespace the pid number is read in: the same number names another process
    # in another namespace, which may share the target's namespace and start tick.
    reading = os.readlink(proc / "self" / "ns" / "pid")
    namespace = os.readlink(proc / str(pid) / "ns" / "pid")
    boot_id = (proc / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="ascii")
    # Read starttime again: the namespace link must belong to the process whose
    # start time the token carries, not to one that took the pid in between.
    if _linux_start_ticks(proc, pid) != ticks:
        return None
    return f"linux:{reading}:{namespace}:{boot_id.strip()}:{ticks}"


# ── macOS ───────────────────────────────────────────────────────────────

_PROC_PIDUNIQIDENTIFIERINFO = 17
# ``struct proc_uniqidentifierinfo``: p_uuid[16], p_uniqueid, p_puniqueid, ...
_UNIQIDENTIFIERINFO_SIZE = 56
_UNIQUEID_OFFSET = 16


def _darwin_libs() -> tuple[Any, Any]:
    import ctypes
    import ctypes.util

    libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
    libproc.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    libproc.proc_pidinfo.restype = ctypes.c_int
    libc = ctypes.CDLL(ctypes.util.find_library("c"))
    return libproc, libc


def _darwin_boot_session(libc: Any) -> str | None:
    """``kern.bootsessionuuid``: a UUID string fixed for the whole boot."""
    import ctypes

    buf = ctypes.create_string_buffer(64)
    size = ctypes.c_size_t(len(buf))
    if libc.sysctlbyname(
        b"kern.bootsessionuuid", buf, ctypes.byref(size), None, ctypes.c_size_t(0)
    ):
        return None
    session = buf.value.decode("ascii")
    return session or None


def _darwin_birth(pid: int) -> str | None:
    import ctypes

    libproc, libc = _darwin_libs()
    buf = ctypes.create_string_buffer(_UNIQIDENTIFIERINFO_SIZE)
    # ``arg`` 0: a zombie is not found (ESRCH), the same as a reaped pid.
    written = libproc.proc_pidinfo(
        pid, _PROC_PIDUNIQIDENTIFIERINFO, 0, buf, _UNIQIDENTIFIERINFO_SIZE
    )
    if written != _UNIQIDENTIFIERINFO_SIZE:
        return None
    end = _UNIQUEID_OFFSET + 8
    unique_id = int.from_bytes(buf.raw[_UNIQUEID_OFFSET:end], sys.byteorder)
    boot = _darwin_boot_session(libc)
    if boot is None:
        return None
    return f"darwin:{boot}:{unique_id}"


# ── Windows ─────────────────────────────────────────────────────────────

_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WAIT_TIMEOUT = 0x102


def _kernel32() -> Any:  # pragma: no cover - Windows only; tests patch it
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _windows_open(kernel32: Any, pid: int) -> Any:
    return kernel32.OpenProcess(_SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid)


def _windows_token(kernel32: Any, handle: Any) -> str | None:
    """The creation time of a still-running process *handle*, or ``None``.

    ``WaitForSingleObject(h, 0)``, not ``GetExitCodeProcess``: a process can exit with
    code 259 (``STILL_ACTIVE``) and would read as running.
    """
    import ctypes
    from ctypes import wintypes

    if kernel32.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
        return None
    created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
    if not kernel32.GetProcessTimes(
        handle,
        ctypes.byref(created),
        ctypes.byref(exited),
        ctypes.byref(kernel),
        ctypes.byref(user),
    ):
        return None
    return f"nt:{(created.dwHighDateTime << 32) | created.dwLowDateTime}"


def _windows_birth(pid: int) -> str | None:
    kernel32 = _kernel32()
    handle = _windows_open(kernel32, pid)
    if not handle:
        return None
    try:
        return _windows_token(kernel32, handle)
    finally:
        kernel32.CloseHandle(handle)


# ── signalling ──────────────────────────────────────────────────────────

# ``pidfd_open`` errors read as "this platform offers no pidfd", and the stop signals the
# number as on macOS: ``ENOSYS`` (a kernel before 5.3, or a syscall filter) and ``EPERM``
# (``pidfd_open(2)`` lists no permission check; a seccomp filter is one source of it).
# Any other failure to open one refuses the signal instead of falling back to the number
# on a kernel that has pidfd.
_PIDFD_UNAVAILABLE = frozenset({errno.ENOSYS, errno.EPERM})


def _pidfd_open(pid: int) -> int | None:
    """A pidfd for *pid*, or ``None`` where this platform has no pidfd API. May raise."""
    if (
        sys.platform == "linux"
        and hasattr(os, "pidfd_open")
        and hasattr(signal, "pidfd_send_signal")
    ):
        return os.pidfd_open(pid)
    return None


class PinnedProcess:
    """A process verified as the one that recorded *birth*, for the length of a block.

    On Windows the handle opened for the check stays open until the block ends, so the
    pid cannot be reused while it is signalled, waited on and escalated; :meth:`still_recorded`
    asks that same handle. On Linux with pidfd, :meth:`send_signal` signals through the
    descriptor opened before the check (see the module). Elsewhere it signals the number,
    and :meth:`still_recorded` reads the token again; a pid reused between that read and
    the signal remains a residual window.
    """

    def __init__(
        self,
        pid: int,
        birth: str,
        *,
        kernel32: Any = None,
        handle: Any = None,
        pidfd: int | None = None,
    ):
        self.pid = pid
        self.birth = birth
        self._kernel32 = kernel32
        self._handle = handle
        self._pidfd = pidfd
        self._released = False

    def send_signal(self, sig: int) -> None:
        """Send *sig*: through the pidfd when one is held, else to the number.

        Raises what ``os.kill`` raises (``ProcessLookupError`` for a process that is gone,
        ``PermissionError``, other ``OSError``). A failed pidfd send is never retried by
        number, and a target used after its block sends nothing.
        """
        if self._released:
            raise RuntimeError("a pinned process is signalled only inside its block")
        if sys.platform == "linux" and self._pidfd is not None:
            signal.pidfd_send_signal(self._pidfd, sig)
            return
        os.kill(self.pid, sig)

    def still_recorded(self) -> bool:
        """Whether the process is still running and still the recorded generation."""
        if self._handle is None:
            return is_recorded_process(self.pid, self.birth)
        try:
            return _windows_token(self._kernel32, self._handle) == self.birth
        except _QUERY_ERRORS:
            return False


@contextlib.contextmanager
def pinned_process(pid: int | None, birth: str | None) -> Iterator[PinnedProcess | None]:
    """Yield a :class:`PinnedProcess` when *pid* is the process that recorded *birth*.

    Yields ``None`` when it is not, or when that cannot be established. The caller sends
    no signal on ``None``, and checks :meth:`PinnedProcess.still_recorded` again before
    escalating.
    """
    if pid is None or not birth or not _valid_pid(pid):
        yield None
        return
    if not _IS_WINDOWS:
        # The descriptor first, the token second (#3926). The token decides whether to
        # send at all; the descriptor decides where a send goes: to the process that held
        # the pid when it opened, never to one that takes the pid later. (A later process
        # that matches the token, the same-tick collision of the module docstring, is
        # therefore not reached either.)
        refused = False
        pidfd: int | None = None
        try:
            pidfd = _pidfd_open(pid)
        except OSError as exc:
            refused = exc.errno not in _PIDFD_UNAVAILABLE
        except OverflowError:
            # ``_valid_pid`` admits a Windows DWORD; Linux's ``pid_t`` is signed.
            refused = True
        if refused:
            yield None
            return
        target: PinnedProcess | None = None
        try:
            target = PinnedProcess(pid, birth, pidfd=pidfd)
            yield target if is_recorded_process(pid, birth) else None
        finally:
            if target is not None:
                target._released = True
            if pidfd is not None:
                os.close(pidfd)
        return
    try:
        kernel32 = _kernel32()
        handle = _windows_open(kernel32, pid)
    except _QUERY_ERRORS:
        yield None
        return
    if not handle:
        yield None
        return
    pinned: PinnedProcess | None = None
    try:
        try:
            verified = _windows_token(kernel32, handle) == birth
        except _QUERY_ERRORS:
            verified = False
        if verified:
            pinned = PinnedProcess(pid, birth, kernel32=kernel32, handle=handle)
        yield pinned
    finally:
        if pinned is not None:
            pinned._released = True
        kernel32.CloseHandle(handle)
