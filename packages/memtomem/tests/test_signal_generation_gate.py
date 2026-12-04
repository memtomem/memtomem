"""A pid is signalled only when the OS confirms it is the process that recorded it (#3490).

A held pid-file lock says that *something* holds the file, not that the pid in it is the
holder's: a new owner that has locked but not yet rewritten the file leaves its dead
predecessor's bytes, and a probe or stale-file cleanup holding a stale file's lock for a
moment looks the same. Each test here records a live helper process's pid beside a start
token that is not that process's, and checks that no stop path signals it. The helper is
a real, running process, so a stop path that trusted the pid alone would hit it.

The tests drive the existing stop entry points with real payload files and record calls
at the signal boundary (``os.kill``, ``subprocess.run``), so on a tree without the gate
they fail by recording a signal, not during setup.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from click.testing import CliRunner

import memtomem.cli.daemon_cmd as daemon_cmd
import memtomem.cli.upgrade_cmd as upgrade_cmd
import memtomem.cli.web as web_cmd
from memtomem.cli import _liveness
from memtomem.cli.web import web

# Not any process's start token on any platform: what a payload written by an earlier
# process generation that used this pid carries.
_OTHER_GENERATION = "other-generation:0"
_STARTED = "2026-05-13T10:15:32+00:00"
_PROCID = "0123abcd"

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX reads the pid from the locked file itself"
)


@pytest.fixture
def live_helper() -> Iterator[subprocess.Popen[bytes]]:
    """A running process whose pid a stale payload names. Killed with the real ``os.kill``."""
    real_kill = os.kill
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        yield helper
    finally:
        with contextlib.suppress(OSError):
            real_kill(helper.pid, signal.SIGTERM)
        helper.wait(timeout=30)


def _isolate_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    runtime_base = tmp_path / "runtime"
    runtime_base.mkdir(mode=0o700)
    runtime_base.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_base))
    target = runtime_base / "memtomem"
    monkeypatch.setattr("memtomem._runtime_paths.runtime_dir", lambda: target)
    monkeypatch.setattr("memtomem.cli._liveness.runtime_dir", lambda: target)
    monkeypatch.setattr("memtomem.cli._liveness.candidate_runtime_dirs", lambda: [target])
    target.mkdir(mode=0o700)
    target.chmod(0o700)
    return target


def _registry_confirms(monkeypatch: pytest.MonkeyPatch, pid: int) -> None:
    from types import SimpleNamespace

    snapshot = SimpleNamespace(
        instances=(SimpleNamespace(pid=pid, procid=_PROCID),), presence=(), complete=True
    )
    monkeypatch.setattr("memtomem._instance_registry.snapshot_all_instances", lambda: snapshot)


def _stale_payload(pid: int) -> str:
    return f"{pid}\n18080\n{_STARTED}\n{_OTHER_GENERATION}\n"


@contextlib.contextmanager
def _held(path: Path) -> Iterator[None]:
    """Hold *path*'s lock from a second handle, as a new owner or a probe does."""
    import portalocker

    holder = open(path, "rb+")  # noqa: SIM115
    portalocker.lock(holder, portalocker.LOCK_EX | portalocker.LOCK_NB)
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            portalocker.unlock(holder)
        holder.close()


def _record_signals(monkeypatch: pytest.MonkeyPatch) -> tuple[list[tuple[int, int]], list[list]]:
    """Record every signal and ``taskkill``; ``kill(pid, 0)`` (a liveness probe) still runs."""
    real_kill = os.kill
    sent: list[tuple[int, int]] = []
    runs: list[list] = []

    def fake_kill(pid: int, sig: int) -> None:
        if sig == 0:
            real_kill(pid, sig)
            return
        sent.append((pid, sig))

    monkeypatch.setattr(os, "kill", fake_kill)
    monkeypatch.setattr(web_cmd.subprocess, "run", lambda argv, **_kw: runs.append(list(argv)))
    monkeypatch.setattr(web_cmd, "_wait_for_pid_file_release", lambda _timeout: False)
    return sent, runs


@posix_only
def test_web_stop_does_not_signal_a_pid_another_generation_recorded(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Case 1 of #3490: ``web.pid`` is locked by a Web UI that has not rewritten it yet,
    so it still holds a predecessor's pid, now a different, live process."""
    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    pid_file.write_text(_stale_payload(live_helper.pid), encoding="utf-8")
    sent, runs = _record_signals(monkeypatch)

    with _held(pid_file):
        result = CliRunner().invoke(web, ["stop"])

    assert sent == []
    assert runs == []
    assert result.exit_code == 1, result.output
    assert "No signal was sent" in result.output


def test_web_stop_does_not_signal_a_sidecar_pid_another_generation_recorded(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The Windows path: the pid comes from ``web.json`` and a registry scan confirms its
    ``(pid, procid)``. A concurrent scan can make a dead sentinel read as live, so the
    registry alone does not vouch for the pid."""
    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    pid_file.write_text("", encoding="utf-8")
    (runtime / "web.json").write_text(
        f'{{"pid": {live_helper.pid}, "port": 18080, "started": "{_STARTED}", '
        f'"procid": "{_PROCID}", "birth": "{_OTHER_GENERATION}"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(web_cmd, "_stop_reads_pid_from_sidecar", lambda: True)
    _registry_confirms(monkeypatch, live_helper.pid)
    sent, runs = _record_signals(monkeypatch)

    with _held(pid_file):
        result = CliRunner().invoke(web, ["stop"])

    assert sent == []
    assert runs == []
    assert result.exit_code == 1, result.output
    assert "No signal was sent" in result.output


def test_web_stop_gates_the_one_sidecar_record_it_read(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``web.json`` read once: the registry-confirmed identity and the start token come
    from the same record, even when a replacement rewrites the sidecar meanwhile."""
    from memtomem import _process_birth

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    pid_file.write_text("", encoding="utf-8")
    first = web_cmd._WebMetadata(
        pid=live_helper.pid, port=18080, procid=_PROCID, birth="first-record:1"
    )
    second = web_cmd._WebMetadata(
        pid=live_helper.pid, port=18080, procid=_PROCID, birth="second-record:2"
    )
    records = iter([first, second, second])
    reads: list[Path | None] = []

    def read_sidecar(path: Path | None = None) -> web_cmd._WebMetadata:
        reads.append(path)
        return next(records)

    gated: list[tuple[int | None, str | None]] = []

    @contextlib.contextmanager
    def record_gate(pid: int | None, birth: str | None) -> Iterator[None]:
        gated.append((pid, birth))
        yield None

    monkeypatch.setattr(web_cmd, "_read_web_metadata", read_sidecar)
    monkeypatch.setattr(web_cmd, "_stop_reads_pid_from_sidecar", lambda: True)
    monkeypatch.setattr(_process_birth, "pinned_process", record_gate)
    _registry_confirms(monkeypatch, live_helper.pid)
    sent, _runs = _record_signals(monkeypatch)

    with _held(pid_file):
        result = CliRunner().invoke(web, ["stop"])

    assert len(reads) == 1
    assert gated == [(live_helper.pid, "first-record:1")]
    assert sent == []
    assert "No signal was sent" in result.output


def test_web_stop_does_not_signal_a_probe_pid_without_a_start_token(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On the Windows path the probe can still supply the pid, when it read a stale
    payload while another prober held the lock for a moment. That pid is gated too,
    not only one taken from ``web.json``."""
    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    pid_file.write_text(f"{live_helper.pid}\n18080\n{_STARTED}\n", encoding="utf-8")
    (runtime / "web.json").write_text(
        f'{{"pid": {live_helper.pid}, "port": 18080, "procid": "{_PROCID}"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(web_cmd, "_stop_reads_pid_from_sidecar", lambda: True)
    _registry_confirms(monkeypatch, live_helper.pid)
    probed = _liveness.ServerState(
        alive=True, pid=live_helper.pid, pid_file=pid_file, port=18080, started=_STARTED
    )
    monkeypatch.setattr(_liveness, "check_web_liveness", lambda: probed)
    sent, runs = _record_signals(monkeypatch)

    result = CliRunner().invoke(web, ["stop"])

    assert sent == []
    assert runs == []
    assert result.exit_code == 1, result.output
    assert "No signal was sent" in result.output


@posix_only
def test_upgrade_stop_does_not_signal_a_pid_another_generation_recorded(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "server-0123456789abcdef.pid"
    pid_file.write_text(_stale_payload(live_helper.pid), encoding="utf-8")
    sent, _runs = _record_signals(monkeypatch)

    with _held(pid_file):
        state = _liveness.probe_pid_file(pid_file)
        assert state.alive and state.pid == live_helper.pid
        killed, _removed, problems, _servers, _web = upgrade_cmd._stop_process_snapshot(
            [state], _liveness.ServerState(alive=False, pid=None, pid_file=None), grace=0
        )

    assert sent == []
    assert killed == []
    assert len(problems) == 1, problems
    assert "no signal was sent" in problems[0].lower()


@posix_only
def test_daemon_stop_does_not_signal_a_pid_another_generation_recorded(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime = _isolate_runtime(monkeypatch, tmp_path)
    lifetime = runtime / "daemon-team.lock"
    lifetime.write_text(_stale_payload(live_helper.pid), encoding="utf-8")
    monkeypatch.setattr(daemon_cmd, "_store_pid_states", lambda _pid: [])
    sent, _runs = _record_signals(monkeypatch)

    with _held(lifetime):
        state = _liveness.probe_pid_file(lifetime)
        assert state.alive and state.pid == live_helper.pid
        error = daemon_cmd._stop_one(
            _liveness.DaemonState(name="team", state=state, socket_path=runtime / "team.sock"),
            grace=0,
        )

    assert sent == []
    assert error is not None
    assert "no signal was sent" in error.lower()


# ── escalation: the pid is checked again before the forced signal ───────


def _payload_for(pid: int, birth: str) -> str:
    return f"{pid}\n18080\n{_STARTED}\n{birth}\n"


def _reused_after(
    monkeypatch: pytest.MonkeyPatch, first_signal: int, sent: list[tuple[int, int]]
) -> None:
    """Record signals; after *first_signal* the pid reads as another generation."""
    from memtomem import _process_birth

    real_kill = os.kill

    def fake_kill(pid: int, sig: int) -> None:
        if sig == 0:
            real_kill(pid, sig)
            return
        sent.append((pid, sig))
        if sig == first_signal:
            monkeypatch.setattr(_process_birth, "process_birth", lambda _pid: "reused:1")

    monkeypatch.setattr(os, "kill", fake_kill)


@posix_only
@pytest.mark.parametrize("reused", [False, True], ids=["same-generation", "reused-while-waiting"])
def test_web_stop_escalates_only_while_the_generation_holds(
    live_helper: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reused: bool,
) -> None:
    from memtomem._process_birth import process_birth

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    birth = process_birth(live_helper.pid)
    assert birth
    pid_file.write_text(_payload_for(live_helper.pid, birth), encoding="utf-8")
    sent, _runs = _record_signals(monkeypatch)
    if reused:
        _reused_after(monkeypatch, signal.SIGTERM, sent)

    with _held(pid_file):
        result = CliRunner().invoke(web, ["stop"])

    expected = [(live_helper.pid, signal.SIGTERM)]
    if not reused:
        expected.append((live_helper.pid, signal.SIGKILL))
    assert sent == expected
    # The test holds the lock throughout, so the stop reports that it failed.
    assert result.exit_code == 1, result.output
    assert f"failed to stop pid {live_helper.pid}" in result.output


@pytest.mark.skipif(sys.platform != "win32", reason="the CTRL_BREAK / taskkill path")
@pytest.mark.parametrize("exits", [False, True], ids=["still-running", "exits-while-waiting"])
def test_windows_web_stop_runs_taskkill_only_on_the_pinned_running_process(
    live_helper: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exits: bool,
) -> None:
    """``taskkill /F`` follows ``CTRL_BREAK_EVENT`` only while the handle opened for the
    first check still shows the process running."""
    from memtomem._process_birth import process_birth

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    pid_file.write_text("", encoding="utf-8")
    birth = process_birth(live_helper.pid)
    assert birth
    (runtime / "web.json").write_text(
        f'{{"pid": {live_helper.pid}, "port": 18080, "procid": "{_PROCID}", "birth": "{birth}"}}\n',
        encoding="utf-8",
    )
    _registry_confirms(monkeypatch, live_helper.pid)
    sent, runs = _record_signals(monkeypatch)

    def break_event(pid: int, sig: int) -> None:
        sent.append((pid, sig))
        if exits:
            live_helper.kill()  # TerminateProcess through Popen, not os.kill
            live_helper.wait(timeout=30)

    monkeypatch.setattr(os, "kill", break_event)

    with _held(pid_file):
        CliRunner().invoke(web, ["stop"])

    assert sent == [(live_helper.pid, signal.CTRL_BREAK_EVENT)]  # type: ignore[attr-defined]
    if exits:
        assert runs == []
    else:
        assert runs == [["taskkill", "/F", "/PID", str(live_helper.pid), "/T"]]


@posix_only
@pytest.mark.parametrize("reused", [False, True], ids=["same-generation", "reused-while-waiting"])
def test_terminate_escalates_only_while_the_generation_holds(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, reused: bool
) -> None:
    from memtomem._process_birth import process_birth

    birth = process_birth(live_helper.pid)
    sent, _runs = _record_signals(monkeypatch)
    if reused:
        _reused_after(monkeypatch, signal.SIGTERM, sent)

    killed, error = upgrade_cmd._terminate_pid(live_helper.pid, birth, 0, recorded_in="test")

    assert error is None
    assert killed == [live_helper.pid]
    expected = [(live_helper.pid, signal.SIGTERM)]
    if not reused:
        expected.append((live_helper.pid, signal.SIGKILL))
    assert sent == expected


def test_terminate_names_the_files_when_it_refuses(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, _runs = _record_signals(monkeypatch)
    killed, error = upgrade_cmd._terminate_pid(
        live_helper.pid, None, 0, recorded_in="/run/memtomem/server-x.pid"
    )
    assert sent == [] and killed == []
    assert error is not None
    assert f"pid {live_helper.pid} could not be verified" in error
    assert "recorded in /run/memtomem/server-x.pid" in error
    assert error.endswith("No signal was sent; retry, or stop the process manually.")


# ── the writers record the token ────────────────────────────────────────


def test_web_metadata_records_the_start_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    from memtomem._process_birth import process_birth

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_path = runtime / "web.pid"
    with open(pid_path, "a+") as handle:
        web_cmd._write_web_metadata(pid_path, handle, pid=os.getpid(), port=18080, started=_STARTED)
    birth = process_birth(os.getpid())
    assert birth
    lines = pid_path.read_text(encoding="utf-8").splitlines()
    assert lines == [str(os.getpid()), "18080", _STARTED, birth]
    info = json.loads((runtime / "web.json").read_text(encoding="utf-8"))
    assert info["birth"] == birth
    state = _liveness.probe_pid_file(pid_path)
    assert (state.pid, state.birth) == (os.getpid(), birth)


def test_a_payload_from_an_older_writer_has_no_token(tmp_path: Path) -> None:
    """Three lines, as every writer before #3490 wrote: readable, but nothing to verify."""
    assert _liveness._parse_pid_birth(f"24680\n18080\n{_STARTED}\n") is None
    assert _liveness._parse_pid_birth(f"24680\n18080\n{_STARTED}\n\n") is None
    assert _liveness._parse_pid_payload(f"24680\n\n{_STARTED}\nlinux:x:y:1\n") == (
        24680,
        None,
        _STARTED,
    )


# ── mm upgrade's inventory refuses before it stops anything ─────────────


def _runtime_state(pid: int, birth: str | None, path: Path) -> _liveness.ServerState:
    return _liveness.ServerState(alive=True, pid=pid, pid_file=path, started=_STARTED, birth=birth)


_NOT_RUNNING = _liveness.ServerState(alive=False, pid=None, pid_file=None)


def test_upgrade_inventory_accepts_a_holder_and_its_shared_legacy_alias(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The shared legacy alias carries no signalable pid by design and is not checked."""
    from memtomem._process_birth import process_birth
    from memtomem._runtime_paths import legacy_server_pid_path

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    holder = _runtime_state(
        live_helper.pid, process_birth(live_helper.pid), runtime / "server-0123456789abcdef.pid"
    )
    alias = _liveness.ServerState(
        alive=True, pid=None, pid_file=legacy_server_pid_path(), legacy_lock_mode="shared"
    )
    assert upgrade_cmd._unverified_generations([holder, alias], _NOT_RUNNING) == []
    assert not upgrade_cmd._has_startup_gap([holder, alias], _NOT_RUNNING)


def test_upgrade_inventory_reports_a_pid_another_generation_recorded(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime = _isolate_runtime(monkeypatch, tmp_path)
    path = runtime / "server-0123456789abcdef.pid"
    stale = _runtime_state(live_helper.pid, _OTHER_GENERATION, path)
    monkeypatch.setattr(upgrade_cmd, "_registry_inventory_problems", lambda *_a: [])
    assert upgrade_cmd._has_startup_gap([stale], _NOT_RUNNING)
    problems = upgrade_cmd._complete_inventory_problems(
        [stale], _NOT_RUNNING, None, is_windows=False
    )
    assert problems == [
        f"memtomem-server: pid {live_helper.pid} could not be verified as the process "
        f"generation recorded in {upgrade_cmd._format_path(path)} (it may have exited, its "
        "pid may have been reused, a new holder may not have written its pid yet, the OS "
        "may have refused the query, or an older memtomem wrote the file); it would not "
        "be signalled"
    ]


def test_upgrade_inventory_retries_until_the_new_holder_writes(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Case 1 of #3490 is a startup window: the new holder rewrites the file shortly."""
    from memtomem._process_birth import process_birth

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    path = runtime / "server-0123456789abcdef.pid"
    stale = _runtime_state(live_helper.pid, _OTHER_GENERATION, path)
    written = _runtime_state(live_helper.pid, process_birth(live_helper.pid), path)
    monkeypatch.setattr(upgrade_cmd, "_INVENTORY_RETRY_DELAYS", (0,))
    monkeypatch.setattr(
        upgrade_cmd, "enumerate_server_liveness_inventory", lambda: ([written], None)
    )
    monkeypatch.setattr(upgrade_cmd, "check_web_liveness", lambda: _NOT_RUNNING)

    servers, web_state, _warning = upgrade_cmd._stabilize_process_inventory([stale], _NOT_RUNNING)

    assert servers == [written]
    assert upgrade_cmd._unverified_generations(servers, web_state) == []


# ── wording where the pid is withheld or unreadable ─────────────────────


def test_daemon_stop_names_a_lock_that_changed_while_checked(tmp_path: Path) -> None:
    changed = _liveness.ServerState(
        alive=True, pid=None, pid_file=tmp_path / "daemon-team.lock", payload_changed=True
    )
    error = daemon_cmd._stop_one(
        _liveness.DaemonState(name="team", state=changed, socket_path=tmp_path / "team.sock"),
        grace=0,
    )
    assert error == (
        "daemon 'team': the pid in its lifetime lock file could not be confirmed across "
        "two reads. No signal was sent; retry in a moment."
    )


@pytest.mark.parametrize(
    ("recheck", "expected"),
    [
        (
            _liveness.ServerState(alive=True, pid=4242, pid_file=None),
            "is still locked after the stop, and records pid 4242",
        ),
        (
            _liveness.ServerState(alive=True, pid=None, pid_file=None, payload_changed=True),
            "payload differed between two reads",
        ),
        (_liveness.ServerState(alive=True, pid=None, pid_file=None), "pid could not be read"),
    ],
    ids=["pid", "changed", "unreadable"],
)
def test_daemon_stop_never_prints_pid_none(recheck: _liveness.ServerState, expected: str) -> None:
    held = daemon_cmd._held_by(recheck)
    assert expected in held
    assert "None" not in held


@posix_only
def test_web_stop_says_the_locked_file_gave_no_pid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A readable ``web.json`` beside a locked, empty ``web.pid``."""
    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    pid_file.write_text("", encoding="utf-8")
    (runtime / "web.json").write_text('{"pid": 24680, "port": 18080}\n', encoding="utf-8")
    sent, _runs = _record_signals(monkeypatch)

    with _held(pid_file):
        result = CliRunner().invoke(web, ["stop"])

    assert sent == []
    assert result.exit_code == 1
    assert "that file did not yield a readable pid. No signal was sent" in result.output


@pytest.mark.parametrize(
    "state",
    [
        _liveness.ServerState(alive=False, pid=None, pid_file=Path("web.pid")),
        _liveness.ServerState(alive=True, pid=None, pid_file=Path("web.pid"), probe_error="x"),
        _liveness.ServerState(alive=True, pid=None, pid_file=None),
        _liveness.ServerState(alive=True, pid=None, pid_file=Path("web.pid"), payload_changed=True),
    ],
    ids=["stale", "probe-error", "no-file", "payload-changed"],
)
def test_web_identity_reads_no_sidecar_for_a_state_that_cannot_use_it(
    monkeypatch: pytest.MonkeyPatch, state: _liveness.ServerState
) -> None:
    """``mm upgrade``'s inventory and ``mem_status`` ask for every state; a stale
    ``web.json`` must not be parsed (a nested one raises ``RecursionError``)."""

    def must_not_read(_path: Path | None = None) -> web_cmd._WebMetadata:
        raise AssertionError("web.json read for an ineligible state")

    monkeypatch.setattr(web_cmd, "_read_web_metadata", must_not_read)
    assert web_cmd.verified_web_identity(state) is None


# ── a Web UI's exit leaves no pid for a probe to find ───────────────────


def test_web_exit_empties_its_pid_file_before_it_lets_go(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On Windows the exit closes ``web.pid`` before it can delete it, and a replacement
    can lock it in between; a probe that reads the exiting Web UI's bytes would find a
    live pid whose start token still matches. The exit empties the file first."""
    from memtomem._pid_lock import lock_pid_file

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    lock_fp = lock_pid_file(pid_file, label="test", timeout_s=0)
    assert lock_fp is not None
    web_cmd._write_web_metadata(pid_file, lock_fp, pid=os.getpid(), port=18080, started=_STARTED)
    # A handle opened while the Web UI ran, as a probe or a replacement holds one.
    with open(pid_file, "rb") as reader:
        web_cmd._cleanup_web_files(pid_file, lock_fp)
        reader.seek(0)
        assert reader.read() == b""


def _sidecar_must_not_be_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def must_not_read(_path: Path | None = None) -> web_cmd._WebMetadata:
        raise AssertionError("web.json read when the stop did not need it")

    monkeypatch.setattr(web_cmd, "_read_web_metadata", must_not_read)


@posix_only
def test_web_stop_with_a_pid_in_the_locked_file_reads_no_sidecar(
    live_helper: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stale ``web.json`` (a nested one raises ``RecursionError``) must not stop a
    stop that has its pid and start token from ``web.pid``."""
    from memtomem._process_birth import process_birth

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    pid_file = runtime / "web.pid"
    birth = process_birth(live_helper.pid)
    assert birth
    pid_file.write_text(_payload_for(live_helper.pid, birth), encoding="utf-8")
    _sidecar_must_not_be_read(monkeypatch)
    sent, _runs = _record_signals(monkeypatch)

    with _held(pid_file):
        result = CliRunner().invoke(web, ["stop"])

    assert (live_helper.pid, signal.SIGTERM) in sent, result.output


def test_web_stop_when_not_running_reads_no_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime = _isolate_runtime(monkeypatch, tmp_path)
    (runtime / "web.json").write_text("[" * 3000 + "]" * 3000, encoding="utf-8")
    _sidecar_must_not_be_read(monkeypatch)

    result = CliRunner().invoke(web, ["stop"])

    assert result.exit_code == 0, result.output
    assert result.output == "not running\n"


# ── a holder that exits on its own before the gate is already stopped ───


def _exited_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _liveness.ServerState:
    """A holder seen live by the inventory that has since exited: its lock is released and
    its pid is gone, so the gate cannot verify it, and nothing is left to stop."""
    from memtomem._process_birth import process_birth

    runtime = _isolate_runtime(monkeypatch, tmp_path)
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    birth_while_running = process_birth(child.pid) or "exited-holder:1"
    child.wait(timeout=30)
    path = runtime / "server-0123456789abcdef.pid"
    path.write_text(_payload_for(child.pid, birth_while_running), encoding="utf-8")
    return _runtime_state(child.pid, birth_while_running, path)


def test_upgrade_stop_treats_a_holder_that_exited_on_its_own_as_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gone = _exited_holder(tmp_path, monkeypatch)
    sent, _runs = _record_signals(monkeypatch)

    killed, removed, problems, _servers, _web = upgrade_cmd._stop_process_snapshot(
        [gone], _NOT_RUNNING, grace=0
    )

    assert sent == [] and killed == []
    assert problems == []
    assert removed == [gone.pid_file]


@posix_only
def test_daemon_stop_treats_a_daemon_that_exited_on_its_own_as_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gone = _exited_holder(tmp_path, monkeypatch)
    monkeypatch.setattr(daemon_cmd, "_store_pid_states", lambda _pid: [])
    sent, _runs = _record_signals(monkeypatch)

    error = daemon_cmd._stop_one(
        _liveness.DaemonState(name="team", state=gone, socket_path=tmp_path / "team.sock"),
        grace=0,
    )

    assert sent == []
    assert error is None
