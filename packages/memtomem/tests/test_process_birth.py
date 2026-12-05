"""The per-OS process start token and the pinned signal target (#3490).

The real reader runs on every CI OS against this process and its children; the Linux
parser and the Windows handle lifetime are also tested through seams, so both arms are
checked on every shard.
"""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from memtomem import _process_birth
from memtomem._process_birth import pinned_process, process_birth


def _reaped_child_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=30)
    return child.pid


# ── the real reader on this OS ──────────────────────────────────────────


def test_this_process_has_a_stable_token() -> None:
    first = process_birth(os.getpid())
    assert first, f"no reader for {sys.platform}"
    assert process_birth(os.getpid()) == first


def test_a_live_child_has_its_own_token() -> None:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        token = process_birth(child.pid)
        assert token
        # A token is compared together with its pid; two pids may share a start tick.
        assert process_birth(child.pid) == token
        assert _process_birth.is_recorded_process(child.pid, token)
    finally:
        child.kill()
        child.wait(timeout=30)


def test_a_reaped_child_has_no_token() -> None:
    assert process_birth(_reaped_child_pid()) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows has no zombie state to read")
def test_a_zombie_has_no_token() -> None:
    """Exited but not yet reaped: the pid still exists, the process does not run."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and process_birth(child.pid) is not None:
            time.sleep(0.05)
        assert process_birth(child.pid) is None
    finally:
        child.wait(timeout=30)


@pytest.mark.parametrize("pid", [0, -1, True, 2**32, 2**40, "123", None])
def test_an_invalid_pid_has_no_token(pid: object) -> None:
    assert process_birth(pid) is None  # type: ignore[arg-type]


def test_the_gate_needs_a_recorded_token() -> None:
    me = os.getpid()
    assert _process_birth.is_recorded_process(me, process_birth(me))
    assert not _process_birth.is_recorded_process(me, None)
    assert not _process_birth.is_recorded_process(me, "")
    assert not _process_birth.is_recorded_process(me, "other-generation:0")
    assert not _process_birth.is_recorded_process(None, process_birth(me))


def test_pinned_process_yields_only_for_the_recorded_generation() -> None:
    me = os.getpid()
    with pinned_process(me, process_birth(me)) as target:
        assert target is not None
        assert target.still_recorded()
    for birth in (None, "", "other-generation:0"):
        with pinned_process(me, birth) as target:
            assert target is None
    with pinned_process(_reaped_child_pid(), "other-generation:0") as target:
        assert target is None


# ── the Linux reader, through a fake procfs ─────────────────────────────


def _fake_proc(
    root: Path,
    *,
    pid: int,
    comm: str = "python3",
    state: str = "S",
    ticks: int = 4242,
    namespace: str = "pid:[4026531836]",
    reading: str | None = None,
    nspid: str | None = None,
) -> Path:
    proc = root / "proc"
    (proc / "self").mkdir(parents=True, exist_ok=True)
    nspid_line = f"NSpid:\t{nspid if nspid is not None else os.getpid()}\n" if nspid != "" else ""
    (proc / "self" / "status").write_text(f"Name:\tpytest\n{nspid_line}Uid:\t0\n")
    (proc / "self" / "ns").mkdir(exist_ok=True)
    own = proc / "self" / "ns" / "pid"
    if own.is_symlink():
        own.unlink()
    own.symlink_to(reading if reading is not None else namespace)
    entry = proc / str(pid)
    (entry / "ns").mkdir(parents=True, exist_ok=True)
    # Fields 4..21 are filler; starttime is field 22.
    filler = " ".join(["0"] * 18)
    (entry / "stat").write_bytes(f"{pid} ({comm}) {state} {filler} {ticks} 0 0\n".encode())
    link = entry / "ns" / "pid"
    if link.is_symlink():
        link.unlink()
    link.symlink_to(namespace)
    boot = proc / "sys" / "kernel" / "random"
    boot.mkdir(parents=True, exist_ok=True)
    (boot / "boot_id").write_text("0b5e0000-0000-4000-8000-000000000001\n")
    return proc


requires_symlinks = pytest.mark.requires_symlinks


@requires_symlinks
def test_linux_token_counts_fields_from_the_last_parenthesis(tmp_path: Path) -> None:
    proc = _fake_proc(tmp_path, pid=31337, comm="a) b (c", ticks=987654)
    assert _process_birth._linux_birth(31337, proc) == (
        "linux:pid:[4026531836]:pid:[4026531836]:0b5e0000-0000-4000-8000-000000000001:987654"
    )


@requires_symlinks
def test_linux_status_with_a_non_text_name_still_shows_its_namespace(tmp_path: Path) -> None:
    """The ``Name:`` line is the process name, which need not decode as any text."""
    proc = _fake_proc(tmp_path, pid=31337)
    status = proc / "self" / "status"
    status.write_bytes(b"Name:\tpy\xff\xfe\n" + status.read_bytes().split(b"\n", 1)[1])
    assert _process_birth._linux_birth(31337, proc) is not None


@requires_symlinks
def test_linux_status_name_cannot_forge_an_nspid_line(tmp_path: Path) -> None:
    """The kernel escapes ``\\n`` in ``Name:`` but not ``\\r``; measured on Linux 6.12, a
    task renamed ``py\\rNSpid:\\t1`` shows that text verbatim. Only the real ``NSpid:``
    line, here an ancestor mount's two entries, may decide."""
    proc = _fake_proc(tmp_path, pid=31337, nspid=f"{os.getpid()}\t17")
    status = proc / "self" / "status"
    forged = f"Name:\tpy\rNSpid:\t{os.getpid()}\n".encode()
    status.write_bytes(forged + status.read_bytes().split(b"\n", 1)[1])
    assert b"\rNSpid:" in status.read_bytes()
    assert _process_birth._linux_birth(31337, proc) is None


@requires_symlinks
def test_linux_token_names_the_pid_namespace(tmp_path: Path) -> None:
    """Same pid, boot and start tick in two containers that share a runtime dir."""
    here = _process_birth._linux_birth(31337, _fake_proc(tmp_path / "a", pid=31337))
    there = _process_birth._linux_birth(
        31337, _fake_proc(tmp_path / "b", pid=31337, namespace="pid:[4026532000]")
    )
    assert here and there and here != there


@requires_symlinks
def test_linux_token_names_the_namespace_the_pid_was_read_in(tmp_path: Path) -> None:
    """A container writer records its pid N; on a host sharing the runtime dir, pid N is
    another process of that container, which can share its namespace and start tick."""
    container = "pid:[4026532000]"
    writer = _process_birth._linux_birth(
        31337, _fake_proc(tmp_path / "in", pid=31337, namespace=container)
    )
    host = _process_birth._linux_birth(
        31337,
        _fake_proc(tmp_path / "host", pid=31337, namespace=container, reading="pid:[4026531836]"),
    )
    assert writer and host and writer != host


@requires_symlinks
@pytest.mark.parametrize("state", ["Z", "X"])
def test_linux_zombie_or_dead_state_has_no_token(tmp_path: Path, state: str) -> None:
    assert _process_birth._linux_birth(31337, _fake_proc(tmp_path, pid=31337, state=state)) is None


@requires_symlinks
@pytest.mark.parametrize(
    "nspid",
    [f"{os.getpid()}\t17", str(os.getpid() + 1), ""],
    ids=["ancestor-mount", "other-number", "no-nspid-line"],
)
def test_linux_procfs_of_another_namespace_has_no_token(tmp_path: Path, nspid: str) -> None:
    """A procfs mounted from an ancestor pid namespace lists two NSpid entries; its
    ``/<pid>`` describes a different process from the one ``os.kill`` reaches."""
    proc = _fake_proc(tmp_path, pid=31337, nspid=nspid)
    assert _process_birth._linux_birth(31337, proc) is None


@requires_symlinks
def test_linux_token_is_dropped_when_the_pid_changes_hands_mid_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = _fake_proc(tmp_path, pid=31337, ticks=100)
    reads = iter([100, 200])
    monkeypatch.setattr(_process_birth, "_linux_start_ticks", lambda _proc, _pid: next(reads))
    assert _process_birth._linux_birth(31337, proc) is None


# ── the Windows handle, through a fake kernel32 ─────────────────────────


class _FakeKernel32:
    """Records handle opens and closes; the process runs until ``exited`` is set."""

    WAIT_TIMEOUT = 0x102
    WAIT_OBJECT_0 = 0

    def __init__(self, created: int) -> None:
        self.created = created
        self.exited = False
        self.events: list[str] = []

    def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:  # noqa: N802
        self.events.append(f"open {pid}")
        return 7

    def WaitForSingleObject(self, handle: int, timeout: int) -> int:  # noqa: N802
        return self.WAIT_OBJECT_0 if self.exited else self.WAIT_TIMEOUT

    def GetProcessTimes(self, handle, created, exited, kernel, user) -> bool:  # noqa: N802
        created._obj.dwHighDateTime = self.created >> 32
        created._obj.dwLowDateTime = self.created & 0xFFFFFFFF
        return True

    def CloseHandle(self, handle: int) -> bool:  # noqa: N802
        self.events.append(f"close {handle}")
        return True


@pytest.fixture
def fake_windows(monkeypatch: pytest.MonkeyPatch) -> _FakeKernel32:
    from ctypes import Structure, c_uint32

    class FILETIME(Structure):
        _fields_ = [("dwLowDateTime", c_uint32), ("dwHighDateTime", c_uint32)]

    import ctypes

    wintypes = type(sys)("wintypes")
    wintypes.FILETIME = FILETIME  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ctypes.wintypes", wintypes)
    monkeypatch.setattr(ctypes, "wintypes", wintypes, raising=False)
    kernel32 = _FakeKernel32(created=0x01DB_0000_1234_5678)
    monkeypatch.setattr(_process_birth, "_kernel32", lambda: kernel32)
    monkeypatch.setattr(_process_birth, "_IS_WINDOWS", True)
    return kernel32


def test_windows_pin_holds_one_handle_for_the_whole_block(fake_windows: _FakeKernel32) -> None:
    birth = f"nt:{fake_windows.created}"
    with pinned_process(4242, birth) as target:
        assert target is not None
        assert fake_windows.events == ["open 4242"]
        assert target.still_recorded()
        assert target.still_recorded()
        assert fake_windows.events == ["open 4242"], "every check asks the same handle"
    assert fake_windows.events == ["open 4242", "close 7"]


def test_windows_pin_sees_the_process_exit_on_its_handle(fake_windows: _FakeKernel32) -> None:
    with pinned_process(4242, f"nt:{fake_windows.created}") as target:
        assert target is not None
        fake_windows.exited = True
        assert not target.still_recorded()
    assert fake_windows.events == ["open 4242", "close 7"]


def test_an_expired_windows_target_sends_nothing(
    fake_windows: _FakeKernel32, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the block its handle is closed, so the pid may be reused."""
    sent: list[tuple[int, int]] = []
    with pinned_process(4242, f"nt:{fake_windows.created}") as target:
        assert target is not None
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    with pytest.raises(RuntimeError):
        target.send_signal(signal.SIGTERM)
    assert sent == []


def test_windows_pin_refuses_another_generation(fake_windows: _FakeKernel32) -> None:
    with pinned_process(4242, "nt:1") as target:
        assert target is None
    assert fake_windows.events == ["open 4242", "close 7"]


# ── POSIX: the signal goes through a pidfd opened before the check (#3926) ──


def _pidfd_unavailable() -> str | None:
    """Why this run cannot open a pidfd, or ``None`` when it can (the syscall, not the
    symbols: a seccomp filter may answer ``ENOSYS`` or ``EPERM``)."""
    if sys.platform != "linux":
        return "pidfd is Linux-only"
    if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
        return "this Python has no pidfd functions"
    try:
        os.close(os.pidfd_open(os.getpid()))
    except OSError as exc:
        # Only what ``pinned_process`` itself reads as "no pidfd here" skips; any other
        # error fails collection rather than quietly skipping the Linux coverage.
        if exc.errno not in (errno.ENOSYS, errno.EPERM):
            raise
        return f"pidfd_open is refused here: {exc}"
    return None


_PIDFD_SKIP = _pidfd_unavailable()
linux_pidfd = pytest.mark.skipif(_PIDFD_SKIP is not None, reason=str(_PIDFD_SKIP))
posix_only = pytest.mark.skipif(os.name == "nt", reason="the POSIX pin")


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    # Saved now: a test may patch ``os.kill``, and ``Popen.kill`` goes through it.
    real_kill = os.kill
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield child
    finally:
        if child.poll() is None:
            real_kill(child.pid, signal.SIGKILL)
        child.wait(timeout=30)


@linux_pidfd
def test_the_linux_pin_holds_a_pidfd_for_the_block(sleeper: subprocess.Popen[bytes]) -> None:
    with pinned_process(sleeper.pid, process_birth(sleeper.pid)) as target:
        assert target is not None
        fd = target._pidfd
        assert fd is not None
        os.fstat(fd)
    with pytest.raises(OSError) as closed:
        os.fstat(fd)
    assert closed.value.errno == errno.EBADF


@linux_pidfd
def test_the_linux_pin_signals_through_its_pidfd(sleeper: subprocess.Popen[bytes]) -> None:
    with pinned_process(sleeper.pid, process_birth(sleeper.pid)) as target:
        assert target is not None
        target.send_signal(signal.SIGTERM)
    assert sleeper.wait(timeout=30) == -signal.SIGTERM


@linux_pidfd
def test_the_kernel_refuses_a_pidfd_signal_once_its_process_is_reaped(
    sleeper: subprocess.Popen[bytes],
) -> None:
    """The kernel's side, on a descriptor this test owns: held across the reap, it fails
    with ``ESRCH`` instead of reaching whoever takes the pid. (The command tests in
    ``test_signal_generation_gate.py`` stub this answer.)"""
    fd = os.pidfd_open(sleeper.pid)  # type: ignore[attr-defined]
    try:
        sleeper.kill()
        sleeper.wait(timeout=30)
        with pytest.raises(ProcessLookupError):
            signal.pidfd_send_signal(fd, signal.SIGTERM)  # type: ignore[attr-defined]
    finally:
        os.close(fd)


@linux_pidfd
def test_the_linux_pin_sends_every_signal_on_the_descriptor_it_opened(
    sleeper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routing, with both signal calls recorded and neither delivered."""
    numeric: list[tuple[int, int]] = []
    sends: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: numeric.append((pid, sig)))
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda fd, sig: sends.append((fd, sig)))
    birth = process_birth(sleeper.pid)
    with pinned_process(sleeper.pid, birth) as target:
        assert target is not None
        target.send_signal(signal.SIGTERM)
        target.send_signal(signal.SIGKILL)
        fd = target._pidfd
    assert numeric == []
    assert sends == [(fd, signal.SIGTERM), (fd, signal.SIGKILL)]


@posix_only
def test_a_target_kept_past_its_block_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its descriptor is closed, and the number may name another process by then."""
    sent: list[tuple[int, int]] = []
    me = os.getpid()
    with pinned_process(me, process_birth(me)) as target:
        assert target is not None
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *a: sent.append(a), raising=False)
    with pytest.raises(RuntimeError):
        target.send_signal(signal.SIGTERM)
    assert sent == []


def _pidfd_open_raising(exc: BaseException):  # noqa: ANN202
    def opener(_pid: int) -> int:
        raise exc

    return opener


@posix_only
@pytest.mark.parametrize("code", [errno.ENOSYS, errno.EPERM], ids=["ENOSYS", "EPERM"])
def test_without_pidfd_the_pin_signals_by_number(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """A kernel before 5.3 (``ENOSYS``) or a syscall filter that blocks ``pidfd_open``
    (``EPERM``, ``ENOSYS``): the platform offers no pidfd, and the stop works as on macOS."""
    monkeypatch.setattr(_process_birth, "_pidfd_open", _pidfd_open_raising(OSError(code, "x")))
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    me = os.getpid()
    with pinned_process(me, process_birth(me)) as target:
        assert target is not None
        assert target._pidfd is None
        target.send_signal(signal.SIGTERM)
    assert sent == [(me, signal.SIGTERM)]


@posix_only
@pytest.mark.parametrize(
    "exc",
    [
        ProcessLookupError(errno.ESRCH, "x"),
        OSError(errno.EMFILE, "x"),
        OSError(errno.ENFILE, "x"),
        OSError(errno.ENOMEM, "x"),
        OSError(errno.EINVAL, "x"),
        OverflowError("signed integer is greater than maximum"),
    ],
    ids=["ESRCH", "EMFILE", "ENFILE", "ENOMEM", "EINVAL", "overflow"],
)
def test_a_pidfd_that_could_not_be_opened_pins_nothing(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    """Where pidfd exists, a failure to open one is no licence to signal by number."""
    monkeypatch.setattr(_process_birth, "_pidfd_open", _pidfd_open_raising(exc))
    me = os.getpid()
    with pinned_process(me, process_birth(me)) as target:
        assert target is None


@posix_only
def test_a_pid_past_the_signed_range_pins_nothing() -> None:
    """``_valid_pid`` admits a Windows DWORD; Linux's ``pid_t`` is signed."""
    with pinned_process(2**31, "linux:x:y:z:1") as target:
        assert target is None
