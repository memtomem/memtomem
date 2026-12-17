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
    timens: tuple[int, int] | None = None,
    for_children: str | None = None,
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
    if timens is not None:
        _fake_time_namespace(proc, timens, for_children=for_children)
    return proc


_TIME_NS = "time:[4026531834]"


def _fake_time_namespace(
    proc: Path, offset: tuple[int, int], *, for_children: str | None = None
) -> None:
    """The reader's time namespace: ``timens_offsets`` (with a ``monotonic`` decoy that
    differs from the boottime offset) and the two ``ns`` links."""
    sec, nsec = offset
    (proc / "self" / "timens_offsets").write_text(
        f"monotonic  {sec + 7:10d} {(nsec + 3) % 10**9:9d}\nboottime   {sec:10d} {nsec:9d}\n"
    )
    for name, target in (("time", _TIME_NS), ("time_for_children", for_children or _TIME_NS)):
        link = proc / "self" / "ns" / name
        if link.is_symlink():
            link.unlink()
        link.symlink_to(target)


requires_symlinks = pytest.mark.requires_symlinks


@pytest.fixture(autouse=True)
def _fake_procfs_kernel(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every fake-procfs test reads as a 5.11+ kernel at 100 Hz, whatever the host runs
    (Windows has no ``os.uname``). ``raising=False``: the #3929 regression test also ran
    against a reader that had neither seam."""
    if request.node.get_closest_marker("requires_symlinks") is None:
        return
    monkeypatch.setattr(_process_birth, "_kernel_release", lambda: "6.12.0", raising=False)
    monkeypatch.setattr(_process_birth, "_clock_ticks", lambda: 100, raising=False)


@requires_symlinks
def test_linux_token_counts_fields_from_the_last_parenthesis(tmp_path: Path) -> None:
    proc = _fake_proc(tmp_path, pid=31337, comm="a) b (c", ticks=987654)
    assert _process_birth._linux_birth(31337, proc) == (
        "linux2:pid:[4026531836]:pid:[4026531836]:0b5e0000-0000-4000-8000-000000000001:987654"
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


# ── the Linux reader in a time namespace (#3929) ────────────────────────
#
# From Linux 5.11, field 22 is shifted by the *reader's* boottime offset
# (``timens_add_boottime_ns`` adds ``current``'s offset); measured on 6.12 at 100 Hz, a reader
# at +1000 s sees the same process 100000 ticks later.


_HOST = "linux2:pid:[4026531836]:pid:[4026531836]:0b5e0000-0000-4000-8000-000000000001:987654"
_LEGACY = _HOST.replace("linux2:", "linux:", 1)


@requires_symlinks
@pytest.mark.parametrize(
    ("offset", "shift"),
    [((1000, 0), 100000), ((-5, 0), -500), ((1000, 10_000_000), 100001)],
    ids=["plus-1000s", "minus-5s", "aligned-nsec"],
)
def test_linux_token_does_not_depend_on_the_readers_time_namespace(
    tmp_path: Path, offset: tuple[int, int], shift: int
) -> None:
    """One process, read from the init time namespace and from one with a boottime offset."""
    host = _process_birth._linux_birth(31337, _fake_proc(tmp_path / "a", pid=31337, ticks=987654))
    shifted = _process_birth._linux_birth(
        31337, _fake_proc(tmp_path / "b", pid=31337, ticks=987654 + shift, timens=offset)
    )
    assert host is not None and host == shifted
    assert shifted == _HOST


@requires_symlinks
@pytest.mark.parametrize("nsec", [5_000_000, 1])
def test_linux_sub_tick_offset_has_no_token(tmp_path: Path, nsec: int) -> None:
    """The kernel floors ``start + offset``: a sub-tick part shifts by 0 or 1 tick."""
    proc = _fake_proc(tmp_path, pid=31337, ticks=1087654, timens=(1000, nsec))
    assert _process_birth._linux_birth(31337, proc) is None


@requires_symlinks
def test_linux_clock_rate_that_does_not_divide_a_second(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_process_birth, "_clock_ticks", lambda: 1024)
    # 976562 ns is one truncated 1024 Hz tick, so only the inexact rate refuses it.
    shifted = _fake_proc(tmp_path / "a", pid=31337, ticks=987655, timens=(0, 976562))
    assert _process_birth._linux_birth(31337, shifted) is None
    # At offset 0 nothing is subtracted, so any rate works.
    plain = _fake_proc(tmp_path / "b", pid=31337, ticks=987654, timens=(0, 0))
    assert _process_birth._linux_birth(31337, plain) == _HOST


@requires_symlinks
@pytest.mark.parametrize("rate", [0, -1])
def test_linux_invalid_clock_rate_has_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rate: int
) -> None:
    monkeypatch.setattr(_process_birth, "_clock_ticks", lambda: rate)
    _as_linux(monkeypatch, _fake_proc(tmp_path, pid=31337, ticks=1087654, timens=(1000, 0)))
    assert process_birth(31337) is None
    assert not _process_birth.is_recorded_process(31337, _HOST)


def _as_linux(monkeypatch: pytest.MonkeyPatch, proc: Path) -> None:
    """The Linux reader on *proc*, and a pin that opens no pidfd (the fake pid has no
    process), so :func:`pinned_process` decides by the token alone."""
    monkeypatch.setattr(_process_birth, "_PROC", proc)
    monkeypatch.setattr(_process_birth.sys, "platform", "linux")
    monkeypatch.setattr(_process_birth, "_IS_WINDOWS", False)
    monkeypatch.setattr(_process_birth, "_pidfd_open", lambda _pid: None)


@requires_symlinks
def test_linux_offsets_of_another_namespace_for_children_have_no_token(tmp_path: Path) -> None:
    """``timens_offsets`` shows the namespace for children, which differs from the active
    one in a process that called ``unshare(CLONE_NEWTIME)`` itself."""
    proc = _fake_proc(
        tmp_path, pid=31337, ticks=987654, timens=(0, 0), for_children="time:[4026532999]"
    )
    assert _process_birth._linux_birth(31337, proc) is None


@requires_symlinks
@pytest.mark.parametrize("changed_at", [1, 3], ids=["before-offsets", "after-every-read"])
def test_linux_time_namespace_changed_between_reads_has_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_at: int
) -> None:
    proc = _fake_proc(tmp_path, pid=31337, ticks=1087654, timens=(1000, 0))
    real_readlink = os.readlink
    time_reads = 0

    def readlink(path: os.PathLike[str] | str) -> str:
        nonlocal time_reads
        if Path(path).name.startswith("time"):
            time_reads += 1
            if time_reads > changed_at:
                return "time:[4026532999]"
        return real_readlink(path)

    monkeypatch.setattr(_process_birth.os, "readlink", readlink)
    assert _process_birth._linux_birth(31337, proc) is None
    assert time_reads > changed_at


@requires_symlinks
@pytest.mark.parametrize(
    "remove",
    [
        ("timens_offsets",),
        ("ns/time",),
        ("ns/time_for_children",),
        ("timens_offsets", "ns/time"),
        ("ns/time", "ns/time_for_children"),
        ("timens_offsets", "ns/time_for_children"),
    ],
)
def test_linux_partly_visible_time_namespace_has_no_token(
    tmp_path: Path, remove: tuple[str, ...]
) -> None:
    """Support is visible but the offset is not: refuse rather than assume 0."""
    proc = _fake_proc(tmp_path, pid=31337, ticks=987654, timens=(0, 0))
    for entry in remove:
        (proc / "self" / entry).unlink()
    assert _process_birth._linux_birth(31337, proc) is None


@requires_symlinks
def test_linux_unreadable_time_namespace_entry_is_not_offset_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = _fake_proc(tmp_path, pid=31337, ticks=987654)
    real_lstat = os.lstat

    def lstat(path: os.PathLike[str] | str) -> os.stat_result:
        if Path(path).name == "timens_offsets":
            raise PermissionError(errno.EACCES, "denied")
        return real_lstat(path)

    monkeypatch.setattr(_process_birth.os, "lstat", lstat)
    with pytest.raises(PermissionError):
        _process_birth._linux_birth(31337, proc)
    monkeypatch.setattr(_process_birth, "_PROC", proc)
    monkeypatch.setattr(_process_birth.sys, "platform", "linux")
    assert process_birth(31337) is None


@requires_symlinks
@pytest.mark.parametrize(
    "offsets",
    [b"", b"monotonic 0 0\n", b"boottime 1000\n", b"boottime x 0\n", b"boottime 0 1000000000\n"],
    ids=["empty", "no-boottime-line", "short", "not-a-number", "nsec-out-of-range"],
)
def test_linux_unusable_offsets_have_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offsets: bytes
) -> None:
    proc = _fake_proc(tmp_path, pid=31337, ticks=987654, timens=(0, 0))
    (proc / "self" / "timens_offsets").write_bytes(offsets)
    _as_linux(monkeypatch, proc)
    assert process_birth(31337) is None
    assert not _process_birth.is_recorded_process(31337, _HOST)
    assert not _process_birth.is_recorded_process(31337, _LEGACY)


@requires_symlinks
@pytest.mark.parametrize(
    ("ticks", "offset"),
    [(2**64 // 10**7 - 100, (-5, 0)), (400, (5, 0))],
    ids=["wrapped", "negative-host-tick"],
)
def test_linux_impossible_host_tick_has_no_token(
    tmp_path: Path, ticks: int, offset: tuple[int, int]
) -> None:
    proc = _fake_proc(tmp_path, pid=31337, ticks=ticks, timens=offset)
    assert _process_birth._linux_birth(31337, proc) is None


@requires_symlinks
@pytest.mark.parametrize(
    ("release", "token"),
    [("5.10.0-28-amd64", "raw"), ("5.11.0", "host"), ("4.18.0-305.el8", "raw"), ("6.1", "host")],
)
def test_linux_offset_applies_from_5_11(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: str, token: str
) -> None:
    """Before 5.11 ``starttime`` is host time with time namespaces present; nothing is
    subtracted and the time-namespace files are not read."""
    monkeypatch.setattr(_process_birth, "_kernel_release", lambda: release)
    proc = _fake_proc(tmp_path, pid=31337, ticks=1087654, timens=(1000, 0))
    if token == "raw":
        (proc / "self" / "timens_offsets").write_bytes(b"")  # would refuse if read
        assert _process_birth._linux_tokens(31337, proc) == (
            _HOST.replace(":987654", ":1087654"),
            _LEGACY.replace(":987654", ":1087654"),
        )
    else:
        assert _process_birth._linux_tokens(31337, proc) == (_HOST, None)


@requires_symlinks
@pytest.mark.parametrize("release", ["unknown", "2.6.72", "4.0.9"])
def test_linux_impossible_kernel_release_has_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: str
) -> None:
    """Unparseable, or below the 4.1 that ``NSpid`` needs: under ``UNAME26``
    (``setarch --uname-2.6``) a 6.12 kernel reports ``2.6.72``, which read as pre-5.11
    would skip the offset and accept a legacy token."""
    monkeypatch.setattr(_process_birth, "_kernel_release", lambda: release)
    proc = _fake_proc(tmp_path, pid=31337, ticks=1087654, timens=(1000, 0))
    assert _process_birth._linux_tokens(31337, proc) == (None, None)
    _as_linux(monkeypatch, proc)
    assert not _process_birth.is_recorded_process(31337, _LEGACY.replace(":987654", ":1087654"))


@requires_symlinks
@pytest.mark.parametrize("timens", [None, (0, 0)], ids=["no-time-namespaces", "offset-0"])
def test_a_legacy_token_matches_where_nothing_is_subtracted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timens: tuple[int, int] | None
) -> None:
    """A process started by 0.7.18 keeps its stop after the upgrade, compared as before."""
    _as_linux(monkeypatch, _fake_proc(tmp_path, pid=31337, ticks=987654, timens=timens))
    assert _process_birth.is_recorded_process(31337, _LEGACY)
    assert _process_birth.is_recorded_process(31337, _HOST)
    assert not _process_birth.is_recorded_process(31337, _LEGACY.replace(":987654", ":987655"))
    with pinned_process(31337, _LEGACY) as target:
        assert target is not None and target.still_recorded()


@requires_symlinks
@pytest.mark.parametrize("legacy_ticks", [987654, 1087654], ids=["host-ticks", "raw-ticks"])
def test_a_legacy_token_is_refused_by_a_reader_with_an_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_ticks: int
) -> None:
    """The writer's offset is unknown, so neither reading of its ticks can vouch for it."""
    _as_linux(monkeypatch, _fake_proc(tmp_path, pid=31337, ticks=1087654, timens=(1000, 0)))
    assert _process_birth.is_recorded_process(31337, _HOST)
    legacy = _LEGACY.replace(":987654", f":{legacy_ticks}")
    assert not _process_birth.is_recorded_process(31337, legacy)
    with pinned_process(31337, legacy) as target:
        assert target is None


@requires_symlinks
@pytest.mark.parametrize("birth", [_LEGACY, _HOST], ids=["legacy", "current"])
def test_a_token_is_checked_with_one_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, birth: str
) -> None:
    """A reading refused mid-way (the pid changed hands) is not retried: a second one could
    see the next holder of the pid."""
    _as_linux(monkeypatch, _fake_proc(tmp_path, pid=31337, ticks=987654))
    reads = iter([987654, 987655, 987654, 987654])
    monkeypatch.setattr(_process_birth, "_linux_start_ticks", lambda _proc, _pid: next(reads))
    assert not _process_birth.is_recorded_process(31337, birth)


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not hasattr(os, "CLONE_NEWTIME"),
    reason="time namespaces are Linux-only",
)
def test_real_kernel_readers_in_two_time_namespaces_agree() -> None:
    """A reader in a time namespace with a +1000 s boottime offset reads the same token as
    this process. A fresh interpreter makes the namespace (``unshare`` moves only its
    children) and starts the reader, so nothing forks this pytest process."""
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        here = process_birth(sleeper.pid)
        setup = subprocess.run(
            [sys.executable, "-c", _REAL_KERNEL_SETUP, str(sleeper.pid), _REAL_KERNEL_READER],
            capture_output=True,
            text=True,
            timeout=60,
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        )
        if setup.returncode == _SKIP_EXIT:
            pytest.skip(setup.stdout.strip())
        assert setup.returncode == 0, setup.stdout + setup.stderr
        assert here and here.startswith("linux2:")
        assert setup.stdout.strip() == here
    finally:
        sleeper.kill()
        sleeper.wait(timeout=30)


_SKIP_EXIT = 77

_REAL_KERNEL_SETUP = """
import errno, os, subprocess, sys
try:
    os.unshare(os.CLONE_NEWTIME)
    with open("/proc/self/timens_offsets", "w") as offsets:
        offsets.write("boottime 1000 0\\n")
except OSError as exc:
    if exc.errno in (errno.EPERM, errno.EINVAL, errno.ENOSYS):
        print(f"no time namespace here: {exc!r}")
        sys.exit(77)
    raise
reader = subprocess.run(
    [sys.executable, "-c", sys.argv[2], sys.argv[1]], capture_output=True, text=True, timeout=30
)
sys.stdout.write(reader.stdout)
sys.stderr.write(reader.stderr)
sys.exit(reader.returncode)
"""

_REAL_KERNEL_READER = """
import sys
from memtomem._process_birth import process_birth
offsets = open("/proc/self/timens_offsets").read().split()
assert offsets[offsets.index("boottime") + 1] == "1000", offsets
print(process_birth(int(sys.argv[1])))
"""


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
