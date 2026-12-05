"""Tests for ``mm upgrade`` — kill-then-reinstall hygiene wrapper (#443)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from helpers import poison_click_prompts
from memtomem._instance_registry import InstanceInfo, RegistrySnapshot
from memtomem.cli import cli
from memtomem.cli import upgrade_cmd
from memtomem.cli._liveness import ServerState

# These tests stop invented pids; the generation gate itself is tested in
# test_signal_generation_gate.py (#3490).
pytestmark = pytest.mark.usefixtures("accept_any_recorded_process")


@pytest.fixture
def force_tty(monkeypatch):
    monkeypatch.setattr(upgrade_cmd, "_isatty", lambda: True)


@pytest.fixture(autouse=True)
def _no_extras_by_default(monkeypatch):
    """Default tests assume the auto-detect probe finds nothing.

    Individual tests opt in to a non-empty receipt by re-patching
    ``_detect_installed_extras``.
    """
    monkeypatch.setattr(upgrade_cmd, "_detect_installed_extras", lambda: [])


@pytest.fixture(autouse=True)
def _no_db_probe_by_default(monkeypatch):
    """Default tests skip the post-stop DB write-lock probe (#1606).

    ``_resolve_db_path`` loads the real user config; returning None here
    keeps every test off the real ``~/.memtomem``. Probe tests opt in by
    re-patching ``_resolve_db_path`` + ``check_db_lock``.
    """
    monkeypatch.setattr(upgrade_cmd, "_resolve_db_path", lambda: None, raising=False)


def _registry_snapshot(*, instances=(), presence=(), complete=True) -> RegistrySnapshot:
    return RegistrySnapshot(
        instances=tuple(instances),
        complete=complete,
        stale_seen=0,
        unlocked_fresh_seen=0,
        unparseable_seen=0,
        roots_consulted=1,
        canonical_error=None,
        refusal=None,
        presence=tuple(presence),
    )


@pytest.fixture(autouse=True)
def _empty_registry_by_default(monkeypatch):
    monkeypatch.setattr(upgrade_cmd, "snapshot_all_instances", _registry_snapshot)


@pytest.fixture
def fake_uv(monkeypatch):
    """Capture subprocess.run invocations and return scripted results."""

    calls: list[list[str]] = []

    class _Result:
        def __init__(self, returncode: int = 0, stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = ""
            self.stderr = stderr

    state = {"result": _Result(), "raise_exc": None}

    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        calls.append(list(cmd))
        if state["raise_exc"] is not None:
            raise state["raise_exc"]
        return state["result"]

    monkeypatch.setattr(upgrade_cmd.subprocess, "run", fake_run)

    def configure(*, returncode: int = 0, stderr: str = "", raise_exc=None):
        state["result"] = _Result(returncode=returncode, stderr=stderr)
        state["raise_exc"] = raise_exc

    return calls, configure


_DEAD = ServerState(alive=False, pid=None, pid_file=None)


def _patch_liveness(
    monkeypatch,
    state: ServerState | list[ServerState],
    web: ServerState = _DEAD,
    *,
    post: list[ServerState] | None = None,
    snapshots: list[list[ServerState]] | None = None,
    web_snapshots: list[ServerState] | None = None,
    server_warning: str | None = None,
) -> list[list[ServerState]]:
    """Patch initial, pre-install, and post-install complete inventories."""
    initial = state if isinstance(state, list) else ([state] if state.alive else [])
    server_snapshots = snapshots or [initial, [] if post is None else post, []]
    web_sequence = web_snapshots or [web, _DEAD, _DEAD]
    seen: list[list[ServerState]] = []
    seen_web: list[ServerState] = []

    def enumerate_servers() -> tuple[list[ServerState], str | None]:
        snapshot = server_snapshots[min(len(seen), len(server_snapshots) - 1)]
        seen.append(snapshot)
        state_warning = next(
            (item.probe_warning for item in snapshot if item.probe_warning is not None),
            None,
        )
        return snapshot, server_warning or state_warning

    def probe_web() -> ServerState:
        snapshot = web_sequence[min(len(seen_web), len(web_sequence) - 1)]
        seen_web.append(snapshot)
        return snapshot

    monkeypatch.setattr(
        upgrade_cmd,
        "enumerate_server_liveness_inventory",
        enumerate_servers,
    )
    monkeypatch.setattr(upgrade_cmd, "check_web_liveness", probe_web)
    return seen


def _detected_line(label: str, pid_file: Path, pid: int | None) -> str:
    """The plan line for a held lock that a refused upgrade leaves alone."""
    return (
        f"Detected {label} lock {upgrade_cmd._format_path(pid_file)} "
        f"(recorded pid {pid if pid is not None else '?'}); not stopped or removed"
    )


def _assert_no_planned_action(output: str) -> None:
    for promise in ("Stop running", "Wait up to", "Remove stale", "Recycle", "reinstall only"):
        assert promise not in output


# ---------------------------------------------------------------- tests


@pytest.mark.parametrize("json_out", [False, True])
def test_narrowed_empty_inventory_warning_is_reported(monkeypatch, fake_uv, force_tty, json_out):
    warning = "skipped: <runtime> (unsafe permissions 0o755)"
    _patch_liveness(monkeypatch, _DEAD, server_warning=warning)
    args = ["upgrade", "--dry-run"]
    if json_out:
        args.append("--json")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    if json_out:
        payload = json.loads(result.output)
        assert len(payload["warnings"]) == 1
        assert warning in payload["warnings"][0]
    else:
        assert result.output.count("narrowed runtime inventory") == 1
        assert warning in result.output


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Asserts the POSIX message; Windows takes the skipping-process-termination branch (covered by test_windows_skips_kill)",
)
def test_no_running_server_just_reinstalls(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 0, result.output
    assert "No running server or web UI detected" in result.output
    assert calls == [["uv", "tool", "install", "--refresh", "--reinstall", "memtomem"]]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fail-closed diagnostics")
def test_initial_inventory_errors_render_full_dry_run_then_refuse(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    error_a = ServerState(
        alive=True,
        pid=None,
        pid_file=None,
        probe_error="could not enumerate server-*.pid (<runtime>: denied)",
    )
    bad_path = tmp_path / "server.pid"
    error_b = ServerState(
        alive=True,
        pid=None,
        pid_file=bad_path,
        probe_error="PermissionError: denied",
    )
    web_path = tmp_path / "web.pid"
    web = ServerState(alive=True, pid=4242, pid_file=web_path, port=8080)
    seen = _patch_liveness(monkeypatch, [error_a, error_b], web=web)

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["inventory_complete"] is False
    assert "Cannot verify the complete memtomem process inventory" in payload["error"]
    assert "could not enumerate" in payload["error"]
    assert str(bad_path) in payload["error"]
    assert "Refusing to reinstall" in payload["error"]
    assert "flock is held" not in payload["error"]
    assert payload["would_kill"] == []
    assert payload["would_remove"] == []
    assert payload["would_install"][-1] == "memtomem"
    assert calls == []
    assert seen == [[error_a, error_b]]

    _patch_liveness(monkeypatch, [error_a, error_b], web=web)
    human = CliRunner().invoke(cli, ["upgrade", "--dry-run"])
    assert human.exit_code == 1, human.output
    assert "memtomem upgrade plan:" in human.output
    assert "Stop running" not in human.output
    assert _detected_line("web UI", web_path, 4242) in human.output
    # A state with a probe error is left to the diagnostics, not listed as detected.
    assert "Detected server" not in human.output
    assert "Inventory diagnostics:" in human.output
    assert "could not enumerate" in human.output
    assert str(bad_path) in human.output
    assert "Reinstall:" in human.output


@pytest.mark.parametrize("dry_run", [False, True])
def test_windows_inventory_error_fails_closed(monkeypatch, fake_uv, force_tty, dry_run):
    calls, _configure = fake_uv
    monkeypatch.setattr(upgrade_cmd.sys, "platform", "win32")
    error = ServerState(
        alive=True,
        pid=None,
        pid_file=None,
        probe_error="could not enumerate server-*.pid (<runtime>: denied)",
    )
    seen = _patch_liveness(monkeypatch, error)
    args = ["upgrade", "--json"]
    args.append("--dry-run" if dry_run else "-y")

    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "could not enumerate" in payload["error"]
    if dry_run:
        assert payload["would_kill"] == []
        assert payload["would_remove"] == []
        assert calls == []
    else:
        assert calls == []
    assert seen == [[error]]


def test_windows_inventory_error_is_a_human_refusal(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    monkeypatch.setattr(upgrade_cmd.sys, "platform", "win32")
    error = ServerState(
        alive=True,
        pid=None,
        pid_file=None,
        probe_error="could not enumerate server-*.pid (<runtime>: denied)",
    )
    _patch_liveness(monkeypatch, error)

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 1, result.output
    assert "Inventory diagnostics:" in result.output
    assert "could not enumerate" in result.output
    assert "Refusing to reinstall" in result.output
    assert calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX registry retirement gate")
def test_presence_only_server_refuses_upgrade(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, _DEAD)
    marker = InstanceInfo(
        pid=9090,
        ppid=1,
        digest="a" * 16,
        procid="b" * 8,
        path=Path("/runtime/presence/marker.lock"),
    )
    monkeypatch.setattr(
        upgrade_cmd,
        "snapshot_all_instances",
        lambda: _registry_snapshot(presence=(marker,)),
    )

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert "startup-only process" in payload["error"]
    assert payload["would_kill"] == []
    assert payload["would_remove"] == []
    assert calls == []

    _patch_liveness(monkeypatch, _DEAD)
    human = CliRunner().invoke(cli, ["upgrade", "--dry-run"])

    assert human.exit_code == 1, human.output
    assert "Refused: nothing will be stopped or removed" in human.output
    assert "startup-only process" in human.output
    assert "Detected" not in human.output
    _assert_no_planned_action(human.output)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX plan; Windows plans no stops")
@pytest.mark.parametrize("blank_lock", [False, True], ids=["registry-only", "and-a-blank-lock"])
def test_a_refused_dry_run_lists_no_holder_as_one_to_stop(
    monkeypatch, tmp_path, fake_uv, force_tty, blank_lock
):
    """A refused run stops nothing, so neither output form may promise a stop (#3928).

    The registry refusal names a process that holds none of these locks, and a
    readable holder is still not listed as one to stop. Held locks are shown as
    detected instead, a lock with no readable pid among them.
    """
    calls, _configure = fake_uv
    server_pid_file = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    blank_pid_file = tmp_path / "server-bbbbbbbbbbbbbbbb.pid"
    web_pid_file = tmp_path / "web.pid"
    states = [ServerState(alive=True, pid=111, pid_file=server_pid_file)]
    if blank_lock:
        states.append(ServerState(alive=True, pid=None, pid_file=blank_pid_file))
    web = ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080)
    marker = InstanceInfo(
        pid=9090,
        ppid=1,
        digest="a" * 16,
        procid="b" * 8,
        path=Path("/runtime/presence/marker.lock"),
    )
    monkeypatch.setattr(
        upgrade_cmd,
        "snapshot_all_instances",
        lambda: _registry_snapshot(presence=(marker,)),
    )
    monkeypatch.setattr(upgrade_cmd, "_INVENTORY_RETRY_DELAYS", (0,))
    # The lock with no pid is retried; keep every retry looking at the same inventory.
    _patch_liveness(monkeypatch, states, snapshots=[states], web_snapshots=[web])

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["would_kill"] == []
    assert payload["would_remove"] == []
    assert "startup-only process" in payload["error"]
    assert ("has no signalable PID" in payload["error"]) is blank_lock

    _patch_liveness(monkeypatch, states, snapshots=[states], web_snapshots=[web])
    human = CliRunner().invoke(cli, ["upgrade", "--dry-run"])

    assert human.exit_code == 1, human.output
    assert "Refused: nothing will be stopped or removed" in human.output
    assert "startup-only process" in human.output
    assert _detected_line("server", server_pid_file, 111) in human.output
    assert (_detected_line("server", blank_pid_file, None) in human.output) is blank_lock
    assert _detected_line("web UI", web_pid_file, 4242) in human.output
    assert human.output.count("Detected ") == len(states) + 1
    _assert_no_planned_action(human.output)
    assert calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX plan; Windows plans no stops")
def test_a_dry_run_refused_for_a_start_token_calls_the_pid_only_recorded(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    """A held lock may still carry its predecessor's pid (#3490, #3928)."""
    calls, _configure = fake_uv
    pid_file = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    states = [ServerState(alive=True, pid=999999, pid_file=pid_file, birth="test:predecessor")]
    monkeypatch.setattr(
        upgrade_cmd._process_birth,
        "is_recorded_process",
        lambda pid, birth: (pid, birth) != (999999, "test:predecessor"),
    )
    monkeypatch.setattr(upgrade_cmd, "_INVENTORY_RETRY_DELAYS", (0,))
    _patch_liveness(monkeypatch, states, snapshots=[states])

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["would_kill"] == []
    assert payload["would_remove"] == []
    assert "could not be verified as the process generation" in payload["error"]

    _patch_liveness(monkeypatch, states, snapshots=[states])
    human = CliRunner().invoke(cli, ["upgrade", "--dry-run"])

    assert human.exit_code == 1, human.output
    assert _detected_line("server", pid_file, 999999) in human.output
    assert "could not be verified as the process generation" in human.output
    _assert_no_planned_action(human.output)
    assert calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX registry retirement gate")
def test_secondary_process_identity_sharing_primary_pid_refuses(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    pid_file = tmp_path / "server.pid"
    state = ServerState(alive=True, pid=9191, pid_file=pid_file)
    _patch_liveness(monkeypatch, state)
    records = tuple(
        InstanceInfo(
            pid=9191,
            ppid=1,
            digest="a" * 16,
            procid=procid,
            path=Path(f"/runtime/instances/{procid}.lock"),
        )
        for procid in ("b" * 8, "c" * 8)
    )
    monkeypatch.setattr(
        upgrade_cmd,
        "snapshot_all_instances",
        lambda: _registry_snapshot(instances=records),
    )

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])

    assert result.exit_code == 1, result.output
    assert "2 live process identities" in json.loads(result.stdout)["error"]
    assert calls == []


def test_incomplete_server_registry_refuses_upgrade(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, _DEAD)
    monkeypatch.setattr(
        upgrade_cmd,
        "snapshot_all_instances",
        lambda: _registry_snapshot(complete=False),
    )

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])

    assert result.exit_code == 1, result.output
    assert "all-process snapshot is incomplete" in json.loads(result.stdout)["error"]
    assert calls == []


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: SIGTERM kill path; Windows skips process termination entirely (covered by test_windows_skips_kill)",
)
def test_running_server_sigterm_path(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    pid_file = tmp_path / "server.pid"
    pid_file.write_text("12345")
    _patch_liveness(monkeypatch, ServerState(alive=True, pid=12345, pid_file=pid_file))

    sent: list[tuple[int, int]] = []

    def fake_kill(pid: int, sig: int) -> None:
        sent.append((pid, sig))

    # The probe reports "dead" on the first poll → graceful exit path.
    monkeypatch.setattr(upgrade_cmd.os, "kill", fake_kill)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "1"])
    assert result.exit_code == 0, result.output
    assert sent and sent[0][1] == upgrade_cmd.signal.SIGTERM
    assert all(s != upgrade_cmd.signal.SIGKILL for _pid, s in sent)
    assert not pid_file.exists()
    assert calls  # uv was invoked


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX stop accounting")
def test_human_refusal_keeps_partial_stop_accounting(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    first_path = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    second_path = tmp_path / "server-bbbbbbbbbbbbbbbb.pid"
    web_path = tmp_path / "web.pid"
    first_path.write_text("111")
    second_path.write_text("222")
    web_path.write_text("333")
    states = [
        ServerState(alive=True, pid=111, pid_file=first_path),
        ServerState(alive=True, pid=222, pid_file=second_path),
    ]
    _patch_liveness(
        monkeypatch,
        states,
        web=ServerState(alive=True, pid=333, pid_file=web_path),
    )
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")
    probes = iter(
        [
            ServerState(
                alive=True,
                pid=111,
                pid_file=first_path,
                probe_error="PermissionError: denied",
            ),
            _DEAD,
        ]
    )
    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", lambda _path: next(probes))

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 1, result.output
    assert "cannot verify" in result.output
    assert "Stopped before failure: 111" in result.output
    assert all(pid not in {222, 333} for pid, _sig in sent)
    assert second_path.exists()
    assert web_path.exists()
    assert calls == []


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: asserts every per-store server is signaled before reinstall",
)
def test_two_store_servers_stopped_before_reinstall(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    pid_file_a = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    pid_file_b = tmp_path / "server-bbbbbbbbbbbbbbbb.pid"
    pid_file_a.write_text("111")
    pid_file_b.write_text("222")
    states = [
        ServerState(alive=True, pid=111, pid_file=pid_file_a),
        ServerState(alive=True, pid=222, pid_file=pid_file_b),
    ]
    _patch_liveness(monkeypatch, states)

    events: list[tuple[str, int | None]] = []

    def fake_kill(pid: int, sig: int) -> None:
        if sig == upgrade_cmd.signal.SIGTERM:
            events.append(("term", pid))

    monkeypatch.setattr(upgrade_cmd.os, "kill", fake_kill)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")
    fake_run = upgrade_cmd.subprocess.run

    def tracked_run(cmd, capture_output=True, text=True, timeout=None):
        assert not pid_file_a.exists()
        assert not pid_file_b.exists()
        events.append(("install", None))
        return fake_run(cmd, capture_output=capture_output, text=text, timeout=timeout)

    monkeypatch.setattr(upgrade_cmd.subprocess, "run", tracked_run)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    assert events == [("term", 111), ("term", 222), ("install", None)]
    payload = json.loads(result.stdout)
    assert payload["killed"] == [111, 222]
    assert payload["removed"] == [str(pid_file_a), str(pid_file_b)]
    assert len(calls) == 1


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: Windows intentionally reports no automatic stops",
)
def test_two_store_servers_included_in_dry_run_json(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    pid_file_a = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    pid_file_b = tmp_path / "server-bbbbbbbbbbbbbbbb.pid"
    pid_file_a.write_text("111")
    pid_file_b.write_text("222")
    states = [
        ServerState(alive=True, pid=111, pid_file=pid_file_a),
        ServerState(alive=True, pid=222, pid_file=pid_file_b),
    ]
    seen = _patch_liveness(monkeypatch, states)

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["would_kill"] == [111, 222]
    assert payload["would_remove"] == [str(pid_file_a), str(pid_file_b)]
    assert calls == []
    assert seen == [states]

    _patch_liveness(monkeypatch, states)
    human = CliRunner().invoke(cli, ["upgrade", "--dry-run"])
    assert human.exit_code == 0, human.output
    assert human.output.count("Stop running server") == 2
    assert str(pid_file_a) in human.output
    assert str(pid_file_b) in human.output


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: legacy shared lock aliasing is not used on Windows",
)
def test_legacy_alias_is_not_planned_for_direct_stop(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    runtime_pid = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    legacy_pid = tmp_path / ".server.pid"
    runtime_pid.write_text("111")
    legacy_pid.write_text("stale")
    monkeypatch.setattr(upgrade_cmd, "legacy_server_pid_path", lambda: legacy_pid)
    states = [
        ServerState(alive=True, pid=111, pid_file=runtime_pid),
        ServerState(
            alive=True,
            pid=999,
            pid_file=legacy_pid,
            legacy_lock_mode="shared",
        ),
    ]
    _patch_liveness(monkeypatch, states)

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["would_kill"] == [111]
    assert payload["would_remove"] == [str(runtime_pid)]
    assert calls == []


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: legacy exclusive holders use flock and signals",
)
def test_distinct_legacy_holder_is_stopped_with_runtime_server(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    runtime_pid = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    legacy_pid = tmp_path / ".server.pid"
    runtime_pid.write_text("111")
    legacy_pid.write_text("999")
    monkeypatch.setattr(upgrade_cmd, "legacy_server_pid_path", lambda: legacy_pid)
    states = [
        ServerState(alive=True, pid=111, pid_file=runtime_pid),
        ServerState(
            alive=True,
            pid=999,
            pid_file=legacy_pid,
            legacy_lock_mode="exclusive",
        ),
    ]
    _patch_liveness(monkeypatch, states)
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 0, result.output
    assert (111, upgrade_cmd.signal.SIGTERM) in sent
    assert (999, upgrade_cmd.signal.SIGTERM) in sent
    assert not runtime_pid.exists()
    assert not legacy_pid.exists()
    assert calls


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: legacy server direct-stop compatibility uses signals",
)
def test_legacy_only_server_keeps_direct_stop_behavior(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    legacy_pid = tmp_path / ".server.pid"
    legacy_pid.write_text("333")
    monkeypatch.setattr(upgrade_cmd, "legacy_server_pid_path", lambda: legacy_pid)
    _patch_liveness(
        monkeypatch,
        [ServerState(alive=True, pid=333, pid_file=legacy_pid)],
    )
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 0, result.output
    assert (333, upgrade_cmd.signal.SIGTERM) in sent
    assert not legacy_pid.exists()
    assert calls


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: SIGKILL escalation path; Windows skips process termination entirely (covered by test_windows_skips_kill)",
)
def test_running_server_escalates_to_sigkill(monkeypatch, tmp_path, fake_uv, force_tty):
    _calls, _configure = fake_uv
    pid_file = tmp_path / "server.pid"
    pid_file.write_text("12345")
    _patch_liveness(monkeypatch, ServerState(alive=True, pid=12345, pid_file=pid_file))

    sent: list[tuple[int, int]] = []
    # Stays alive through the grace period, then exits after SIGKILL.
    killed = {"done": False}

    def fake_kill(pid: int, sig: int) -> None:
        sent.append((pid, sig))
        if sig == upgrade_cmd.signal.SIGKILL:
            killed["done"] = True

    monkeypatch.setattr(upgrade_cmd.os, "kill", fake_kill)
    monkeypatch.setattr(
        upgrade_cmd, "probe_pid", lambda _pid: "dead" if killed["done"] else "alive"
    )
    monkeypatch.setattr(upgrade_cmd.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        upgrade_cmd.time,
        "monotonic",
        _make_monotonic([0.0, 0.0, 1.0, 2.0]),  # past deadline immediately
    )

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.5"])
    assert result.exit_code == 0, result.output
    sigs = [s for _pid, s in sent]
    assert upgrade_cmd.signal.SIGTERM in sigs
    assert upgrade_cmd.signal.SIGKILL in sigs
    assert not pid_file.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: SIGKILL escalation path")
def test_an_unknown_probe_waits_out_the_grace_and_does_not_sigkill(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    """ "Could not tell" is neither "gone" nor "still alive" (#2234).

    The tri-state probe's third answer used to be collapsed by a boolean
    helper, and whichever side it fell on was wrong at one of the two sites
    this stop has. Both collapses are pinned here because they differ:

    * the **wait loop** must not treat it as "gone" and stop waiting early —
      it keeps polling until the grace deadline, which costs time and nothing
      else;
    * the **escalation** must not treat it as "still alive" and SIGKILL a pid
      nothing vouches for — on a recycled id that signal lands on an unrelated
      process.
    """
    _calls, _configure = fake_uv
    pid_file = tmp_path / "server.pid"
    pid_file.write_text("12345")
    _patch_liveness(monkeypatch, ServerState(alive=True, pid=12345, pid_file=pid_file))

    sent: list[tuple[int, int]] = []
    probes: list[int] = []
    sleeps: list[float] = []

    def probe(pid: int) -> str:
        probes.append(pid)
        return "unknown"

    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", probe)
    monkeypatch.setattr(upgrade_cmd.time, "sleep", sleeps.append)
    # Two reads per loop turn (deadline then the `while` check); the last value
    # is sticky, so the loop runs three turns and then the deadline passes.
    monkeypatch.setattr(
        upgrade_cmd.time,
        "monotonic",
        _make_monotonic([0.0, 0.1, 0.2, 0.3, 9.0]),
    )

    CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.5"])

    sigs = [sig for _pid, sig in sent]
    assert upgrade_cmd.signal.SIGTERM in sigs, "the graceful signal is unconditional"
    assert upgrade_cmd.signal.SIGKILL not in sigs, f"an unknown probe escalated to SIGKILL: {sigs}"
    # The wait half: an early break would leave the loop having slept never and
    # probed once, which is exactly the mutation `if probe_pid(pid) != "alive"`
    # would produce.
    assert len(probes) > 1, f"the wait loop stopped on the first unknown probe: {probes}"
    assert sleeps, "the wait loop never waited"


def test_windows_live_servers_fail_closed_without_kill(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    pid_file_a = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    pid_file_b = tmp_path / "server-bbbbbbbbbbbbbbbb.pid"
    pid_file_a.write_text("12345")
    pid_file_b.write_text("23456")
    states = [
        ServerState(alive=True, pid=12345, pid_file=pid_file_a),
        ServerState(alive=True, pid=23456, pid_file=pid_file_b),
    ]
    seen = _patch_liveness(monkeypatch, states)
    monkeypatch.setattr(upgrade_cmd.sys, "platform", "win32")

    def boom(*_a, **_k):
        raise AssertionError("os.kill must not be called on Windows")

    monkeypatch.setattr(upgrade_cmd.os, "kill", boom)

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 1, result.output
    assert "Detected Windows" in result.output
    assert "live process is present on Windows" in result.output
    assert calls == []
    # We also leave the pid files alone — Windows users may need them.
    assert pid_file_a.exists()
    assert pid_file_b.exists()
    assert seen == [states]


def test_version_pin_passes_to_uv(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--version", "0.1.30"])
    assert result.exit_code == 0, result.output
    assert calls == [["uv", "tool", "install", "--refresh", "--reinstall", "memtomem==0.1.30"]]


def test_uv_failure_propagates(monkeypatch, fake_uv, force_tty):
    _calls, configure = fake_uv
    configure(returncode=1, stderr="resolver: no matching version")
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 1
    assert "uv tool install failed" in result.output
    assert "no matching version" in result.output


def test_dry_run_does_nothing(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert calls == []
    assert "Reinstall:" in result.output


def test_json_output_shape_success(monkeypatch, fake_uv, force_tty):
    _calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["reinstalled"] == "memtomem"
    assert payload["killed"] == []
    assert payload["removed"] == []


def test_non_tty_without_yes_aborts(monkeypatch, fake_uv):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))
    monkeypatch.setattr(upgrade_cmd, "_isatty", lambda: False)

    result = CliRunner().invoke(cli, ["upgrade"])
    assert result.exit_code != 0
    assert calls == []


def test_extras_auto_detected_from_receipt(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))
    monkeypatch.setattr(upgrade_cmd, "_detect_installed_extras", lambda: ["all"])

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 0, result.output
    assert calls == [["uv", "tool", "install", "--refresh", "--reinstall", "memtomem[all]"]]
    assert "auto-detected" in result.output


def test_extras_flag_overrides_detection(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))
    monkeypatch.setattr(upgrade_cmd, "_detect_installed_extras", lambda: ["all"])

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--extras", "onnx,web"])
    assert result.exit_code == 0, result.output
    assert calls == [["uv", "tool", "install", "--refresh", "--reinstall", "memtomem[onnx,web]"]]


def test_extras_none_suppresses(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))
    monkeypatch.setattr(upgrade_cmd, "_detect_installed_extras", lambda: ["all"])

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--extras", "none"])
    assert result.exit_code == 0, result.output
    assert calls == [["uv", "tool", "install", "--refresh", "--reinstall", "memtomem"]]


def test_extras_combined_with_version_pin(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))
    monkeypatch.setattr(upgrade_cmd, "_detect_installed_extras", lambda: ["all"])

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--version", "0.1.32"])
    assert result.exit_code == 0, result.output
    assert calls == [["uv", "tool", "install", "--refresh", "--reinstall", "memtomem[all]==0.1.32"]]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: exercises the SIGKILL respawn-detection path; Windows skips kill entirely (covered by test_windows_skips_kill)",
)
def test_pid_file_unlink_skipped_if_respawned(monkeypatch, tmp_path, fake_uv, force_tty):
    """An unstamped replacement cannot be accepted as the new generation."""
    calls, _configure = fake_uv
    pid_file = tmp_path / "server.pid"
    pid_file.write_text("12345")
    respawned = ServerState(alive=True, pid=99999, pid_file=pid_file)
    replacement = ServerState(alive=True, pid=100000, pid_file=pid_file)
    _patch_liveness(
        monkeypatch,
        ServerState(alive=True, pid=12345, pid_file=pid_file),
        snapshots=[
            [ServerState(alive=True, pid=12345, pid_file=pid_file)],
            [respawned],
            [respawned],
            [replacement],
        ],
    )
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")

    probes = iter([respawned, replacement])
    monkeypatch.setattr(
        upgrade_cmd,
        "probe_pid_file",
        lambda _p: next(probes),
    )

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.1", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "unverifiable generation" in payload["error"]
    assert payload["killed"] == [12345, 99999]
    assert (12345, upgrade_cmd.signal.SIGTERM) in sent
    assert (99999, upgrade_cmd.signal.SIGTERM) in sent
    assert all(pid != 100000 for pid, _sig in sent)
    assert pid_file.exists()
    assert "freshly started writer" in result.stderr
    assert calls == [["uv", "tool", "install", "--refresh", "--reinstall", "memtomem"]]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: Windows skips the post-stop clean-server boundary",
)
def test_boundary_enumeration_error_refuses_after_completed_stops(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    pid_file = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    pid_file.write_text("12345")
    error = ServerState(
        alive=True,
        pid=None,
        pid_file=None,
        probe_error="could not enumerate server-*.pid (<runtime>: denied)",
    )
    _patch_liveness(
        monkeypatch,
        ServerState(alive=True, pid=12345, pid_file=pid_file),
        post=[error],
    )
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda _pid, _sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")

    def unexpected_db_probe():
        raise AssertionError("DB probe must not run after boundary enumeration failure")

    monkeypatch.setattr(upgrade_cmd, "_resolve_db_path", unexpected_db_probe)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["killed"] == [12345]
    assert payload["removed"] == [str(pid_file)]
    assert "Cannot verify the complete memtomem process inventory" in payload["error"]
    assert calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inventory stabilization")
def test_lock_before_pid_startup_windows_are_retried(monkeypatch, tmp_path, fake_uv, force_tty):
    """Shared-legacy-only and empty runtime-payload windows must settle."""
    calls, _configure = fake_uv
    runtime_pid = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    legacy_pid = tmp_path / ".server.pid"
    runtime_pid.write_text("")
    legacy_pid.write_text("")
    monkeypatch.setattr(upgrade_cmd, "legacy_server_pid_path", lambda: legacy_pid)

    shared_alias = ServerState(
        alive=True,
        pid=None,
        pid_file=legacy_pid,
        legacy_lock_mode="shared",
    )
    empty_runtime = ServerState(alive=True, pid=None, pid_file=runtime_pid)
    ready_runtime = ServerState(alive=True, pid=321, pid_file=runtime_pid)
    seen = _patch_liveness(
        monkeypatch,
        [shared_alias],
        snapshots=[
            [shared_alias],
            [empty_runtime, shared_alias],
            [ready_runtime, shared_alias],
            [],
            [],
        ],
    )
    sleeps: list[float] = []
    monkeypatch.setattr(upgrade_cmd.time, "sleep", sleeps.append)
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda _pid, _sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")
    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", lambda _path: _DEAD)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["killed"] == [321]
    assert sleeps == [0.05, 0.1]
    assert seen == [
        [shared_alias],
        [empty_runtime, shared_alias],
        [ready_runtime, shared_alias],
        [],
        [],
    ]
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inventory stabilization")
def test_unsignalable_startup_window_fails_after_bounded_retries(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    pid_file = tmp_path / "server.pid"
    transient = ServerState(alive=True, pid=None, pid_file=pid_file)
    seen = _patch_liveness(monkeypatch, transient, snapshots=[[transient]])
    sleeps: list[float] = []
    monkeypatch.setattr(upgrade_cmd.time, "sleep", sleeps.append)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 1, result.output
    assert "no signalable PID" in json.loads(result.stdout)["error"]
    assert sleeps == [0.05, 0.1, 0.2]
    assert seen == [[transient], [transient], [transient], [transient]]
    assert calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX boundary stabilization")
def test_preinstall_boundary_retries_empty_pid_payload(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    pid_file = tmp_path / "server.pid"
    transient = ServerState(alive=True, pid=None, pid_file=pid_file)
    ready = ServerState(alive=True, pid=777, pid_file=pid_file)
    seen = _patch_liveness(
        monkeypatch,
        _DEAD,
        snapshots=[[], [transient], [ready], [ready]],
    )
    sleeps: list[float] = []
    monkeypatch.setattr(upgrade_cmd.time, "sleep", sleeps.append)
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda _pid, _sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")
    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", lambda _path: _DEAD)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["killed"] == [777]
    assert sleeps == [0.05]
    assert seen == [[], [transient], [ready], [ready]]
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX post-install stabilization")
def test_postinstall_snapshot_retries_before_accepting_new_generation(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    cutoff = upgrade_cmd.datetime.fromisoformat("2026-08-05T02:00:00+00:00")
    monkeypatch.setattr(upgrade_cmd, "_utc_now", lambda: cutoff)
    pid_file = tmp_path / "server.pid"
    transient = ServerState(alive=True, pid=None, pid_file=pid_file)
    ready = ServerState(
        alive=True,
        pid=777,
        pid_file=pid_file,
        started="2026-08-05T02:00:00.001000+00:00",
    )
    seen = _patch_liveness(
        monkeypatch,
        _DEAD,
        snapshots=[[], [], [transient], [ready]],
    )
    sleeps: list[float] = []
    monkeypatch.setattr(upgrade_cmd.time, "sleep", sleeps.append)

    def unexpected_kill(*_args):
        raise AssertionError("the stabilized new generation must stay running")

    monkeypatch.setattr(upgrade_cmd.os, "kill", unexpected_kill)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["killed"] == []
    assert sleeps == [0.05]
    assert seen == [[], [], [transient], [ready]]
    assert len(calls) == 1


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: Windows skips the post-stop clean-server boundary",
)
def test_server_starting_during_reinstall_is_recycled(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    new_pid_file = tmp_path / "server-bbbbbbbbbbbbbbbb.pid"
    new_server = ServerState(alive=True, pid=777, pid_file=new_pid_file)
    replacement = ServerState(alive=True, pid=888, pid_file=new_pid_file)
    seen = _patch_liveness(
        monkeypatch,
        _DEAD,
        snapshots=[[], [], [new_server], [replacement]],
    )
    events: list[tuple[str, int | None]] = []
    fake_run = upgrade_cmd.subprocess.run

    def tracked_run(cmd, capture_output=True, text=True, timeout=None):
        events.append(("install", None))
        return fake_run(cmd, capture_output=capture_output, text=text, timeout=timeout)

    monkeypatch.setattr(upgrade_cmd.subprocess, "run", tracked_run)
    monkeypatch.setattr(
        upgrade_cmd.os,
        "kill",
        lambda pid, sig: (
            events.append(("term", pid)) if sig == upgrade_cmd.signal.SIGTERM else None
        ),
    )
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")
    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", lambda _p: replacement)

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 1, result.output
    assert "unverifiable generation" in result.output
    assert events == [("install", None), ("term", 777)]
    assert len(calls) == 1
    # Initial, pre-install, and post-install are the only unconditional
    # complete inventories; the replacement uses the targeted path re-probe.
    assert seen == [[], [], [new_server]]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX generation timestamps")
def test_processes_started_after_install_are_not_recycled(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    cutoff = upgrade_cmd.datetime.fromisoformat("2026-08-05T02:00:00+00:00")
    monkeypatch.setattr(upgrade_cmd, "_utc_now", lambda: cutoff)
    server = ServerState(
        alive=True,
        pid=777,
        pid_file=tmp_path / "server.pid",
        started="2026-08-05T02:00:00.001000+00:00",
    )
    web = ServerState(
        alive=True,
        pid=888,
        pid_file=tmp_path / "web.pid",
        port=8080,
        started="2026-08-05T02:00:00.002000+00:00",
    )
    seen = _patch_liveness(
        monkeypatch,
        _DEAD,
        snapshots=[[], [], [server]],
        web_snapshots=[_DEAD, _DEAD, web],
    )

    def unexpected_kill(*_args):
        raise AssertionError("a verified new-generation process must remain running")

    monkeypatch.setattr(upgrade_cmd.os, "kill", unexpected_kill)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["killed"] == []
    assert seen == [[], [], [server]]
    assert len(calls) == 1


def test_generation_cutoff_equality_is_not_treated_as_new():
    cutoff = upgrade_cmd.datetime.fromisoformat("2026-08-05T02:00:00+00:00")
    state = ServerState(
        alive=True,
        pid=777,
        pid_file=None,
        started="2026-08-05T02:00:00+00:00",
    )
    assert upgrade_cmd._is_new_generation(state, cutoff) is False


def test_matching_pid_without_start_stamps_is_not_process_identity():
    current = ServerState(alive=True, pid=777, pid_file=Path("/runtime/server.pid"))
    previous = ServerState(alive=True, pid=777, pid_file=Path("/runtime/server.pid"))

    assert upgrade_cmd._same_process_generation(current, previous) is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX generation verification")
def test_retirement_pid_still_present_reports_partial_failure(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    pid_file = tmp_path / "server.pid"
    retirement = ServerState(alive=True, pid=777, pid_file=pid_file)
    _patch_liveness(
        monkeypatch,
        _DEAD,
        snapshots=[[], [], [retirement], [retirement]],
    )
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda _pid, _sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")
    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", lambda _p: retirement)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["reinstalled"] == "memtomem"
    assert payload["cleanup_complete"] is False
    assert "unverifiable generation pid 777 still holds" in payload["error"]
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX generation verification")
def test_reused_pid_with_new_start_stamp_is_not_misclassified(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    calls, _configure = fake_uv
    cutoff = upgrade_cmd.datetime.fromisoformat("2026-08-05T02:00:00+00:00")
    monkeypatch.setattr(upgrade_cmd, "_utc_now", lambda: cutoff)
    pid_file = tmp_path / "server.pid"
    old = ServerState(
        alive=True,
        pid=777,
        pid_file=pid_file,
        started="2026-08-05T01:59:00+00:00",
    )
    replacement = ServerState(
        alive=True,
        pid=777,
        pid_file=pid_file,
        started="2026-08-05T02:00:01+00:00",
    )
    _patch_liveness(monkeypatch, _DEAD, snapshots=[[], [], [old]])
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda _pid, _sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")
    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", lambda _path: replacement)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["killed"] == [777]
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX generation verification")
def test_post_install_inventory_error_reports_partial_failure(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    error = ServerState(
        alive=True,
        pid=None,
        pid_file=None,
        probe_error="could not enumerate server-*.pid (<runtime>: denied)",
    )
    _patch_liveness(monkeypatch, _DEAD, snapshots=[[], [], [error], [error]])

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["reinstalled"] == "memtomem"
    assert payload["cleanup_complete"] is False
    assert "could not enumerate" in payload["error"]
    assert len(calls) == 1


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: web-UI kill path; Windows skips process termination entirely (covered by test_windows_skips_web_kill)",
)
def test_running_web_ui_is_stopped(monkeypatch, tmp_path, fake_uv, force_tty):
    """#1569: a live ``mm web`` must be stopped, not survive the byte-swap."""
    calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    web_info_file = tmp_path / "web.json"
    web_info_file.write_text('{"pid": 4242, "port": 8080}')
    _patch_liveness(
        monkeypatch,
        _DEAD,
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )

    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "1"])
    assert result.exit_code == 0, result.output
    assert "Stop running web UI (pid 4242" in result.output
    assert (4242, upgrade_cmd.signal.SIGTERM) in sent
    assert not web_pid_file.exists()
    # Upgrade never deletes ``web.json`` (#2587): it cannot tell the retired
    # sidecar from a replacement's, and a stale one is inert.
    assert web_info_file.exists()
    assert "Stopped pid 4242." in result.output
    assert calls  # uv was invoked


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: kill paths; Windows skips process termination entirely (covered by test_windows_skips_web_kill)",
)
def test_server_and_web_both_stopped(monkeypatch, tmp_path, fake_uv, force_tty):
    _calls, _configure = fake_uv
    server_pid_file = tmp_path / "server.pid"
    server_pid_file.write_text("12345")
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    _patch_liveness(
        monkeypatch,
        ServerState(alive=True, pid=12345, pid_file=server_pid_file),
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )

    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "1"])
    assert result.exit_code == 0, result.output
    assert (12345, upgrade_cmd.signal.SIGTERM) in sent
    assert (4242, upgrade_cmd.signal.SIGTERM) in sent
    assert not server_pid_file.exists()
    assert not web_pid_file.exists()
    assert "Stopped pids 12345, 4242." in result.output


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Asserts the POSIX would_kill payload; Windows skips the kill stage so the arrays are empty (covered by test_windows_dry_run_json_reports_no_kills)",
)
def test_dry_run_json_includes_web(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    _patch_liveness(
        monkeypatch,
        _DEAD,
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["would_kill"] == [4242]
    assert payload["would_remove"] == [str(web_pid_file)]
    assert calls == []
    assert web_pid_file.exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: exercises the web stop path; Windows skips kill entirely",
)
def test_replacement_sidecar_written_after_the_stop_is_kept(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    """#2587: a Web UI that starts once the retired one's ``web.pid`` is gone
    writes its own ``web.json``; upgrade must leave that file alone.

    Every liveness re-probe reports no holder and then lets the replacement
    write its sidecar, so a probe-then-unlink sweep would delete it."""
    _calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    web_info_file = tmp_path / "web.json"
    web_info_file.write_text('{"pid": 4242, "port": 8080, "procid": "0000aaaa"}\n')
    replacement = '{"pid": 99999, "port": 8080, "procid": "1111bbbb"}\n'
    _patch_liveness(
        monkeypatch,
        _DEAD,
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")

    def probe_then_replacement_writes(path):
        web_info_file.write_text(replacement)
        return ServerState(alive=False, pid=None, pid_file=path)

    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", probe_then_replacement_writes)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.1", "--json"])
    assert result.exit_code == 0, result.output
    assert not web_pid_file.exists()
    assert web_info_file.read_text() == replacement
    payload = json.loads(result.stdout)
    assert str(web_info_file) not in payload["removed"]


def _lock_as_replacement(path: Path):
    """Open and lock *path* the way a starting ``mm web`` or MCP server does."""
    import portalocker

    holder = open(path, "rb+")
    portalocker.lock(holder, portalocker.LOCK_EX | portalocker.LOCK_NB)
    return holder


def _still_locked(path: Path) -> bool:
    import portalocker

    with open(path, "rb+") as rival:
        try:
            portalocker.lock(rival, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except (portalocker.AlreadyLocked, BlockingIOError):
            return True
        portalocker.unlock(rival)
        return False


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: exercises the stop path; Windows skips kill entirely",
)
@pytest.mark.parametrize("which", ["web", "server"])
def test_pid_file_locked_after_the_reprobe_is_kept(
    monkeypatch, tmp_path, fake_uv, force_tty, which
):
    """#2595: a replacement that locks the pid file after the re-probe
    released it keeps its file. Deleting it would leave the replacement
    holding a lock on a file no probe can find."""
    _calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    server_pid_file = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    server_pid_file.write_text("12345")
    target = web_pid_file if which == "web" else server_pid_file
    _patch_liveness(
        monkeypatch,
        ServerState(alive=True, pid=12345, pid_file=server_pid_file),
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")

    holders: list[object] = []

    def probe_then_replacement_locks(path):
        # The re-probe sees no holder; the replacement locks right after.
        if path == target and not holders:
            holders.append(_lock_as_replacement(path))
        return ServerState(alive=False, pid=None, pid_file=path)

    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", probe_then_replacement_locks)
    try:
        result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.1", "--json"])
        assert holders, "the replacement never locked the pid file"
        assert result.exit_code == 0, result.output
        assert target.exists()
        assert _still_locked(target)
        payload = json.loads(result.stdout)
        assert str(target) not in payload["removed"]
        other = server_pid_file if which == "web" else web_pid_file
        assert str(other) in payload["removed"]
        assert not other.exists()
        assert f"Skipping pid-file unlink — {target} was locked after the re-probe" in (
            result.stderr
        )
    finally:
        for holder in holders:
            holder.close()  # type: ignore[attr-defined]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: exercises the stop path; Windows skips kill entirely",
)
def test_pid_file_replaced_after_the_lock_is_kept(monkeypatch, tmp_path, fake_uv, force_tty):
    """#2595: when the path names a new file by the time upgrade has locked
    the old one, upgrade leaves the new file alone."""
    import portalocker

    from memtomem.cli import _liveness

    _calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    _patch_liveness(
        monkeypatch,
        _DEAD,
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")
    monkeypatch.setattr(
        upgrade_cmd,
        "probe_pid_file",
        lambda path: ServerState(alive=False, pid=None, pid_file=path),
    )
    real_lock = portalocker.lock
    replacement = "99999\n8080\n2026-07-03T00:00:01+00:00\n"

    def lock_then_replace(fp, flags):
        real_lock(fp, flags)
        if str(getattr(fp, "name", "")).endswith("lifecycle.lock"):
            return  # the shared lifecycle barrier, taken first
        web_pid_file.unlink()
        web_pid_file.write_text(replacement)

    monkeypatch.setattr(_liveness.portalocker, "lock", lock_then_replace)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.1", "--json"])
    assert result.exit_code == 0, result.output
    assert web_pid_file.read_text() == replacement
    payload = json.loads(result.stdout)
    assert str(web_pid_file) not in payload["removed"]
    assert f"Skipping pid-file unlink — {web_pid_file} was replaced after the re-probe" in (
        result.stderr
    )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: exercises the stop path; Windows skips kill entirely",
)
def test_pid_file_gone_before_the_delete_is_still_reported_removed(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    """A clean SIGTERM teardown deletes its own pid file; upgrade keeps
    listing it under ``removed`` as before #2595."""
    _calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    _patch_liveness(
        monkeypatch,
        _DEAD,
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")
    monkeypatch.setattr(
        upgrade_cmd,
        "probe_pid_file",
        lambda path: ServerState(alive=False, pid=None, pid_file=path),
    )

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.1", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert str(web_pid_file) in payload["removed"]


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: exercises the stop path; Windows skips kill entirely",
)
def test_pid_file_delete_failure_is_reported(monkeypatch, tmp_path, fake_uv, force_tty):
    _calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    _patch_liveness(
        monkeypatch,
        _DEAD,
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")
    monkeypatch.setattr(
        upgrade_cmd,
        "probe_pid_file",
        lambda path: ServerState(alive=False, pid=None, pid_file=path),
    )

    def refuse(path):
        raise upgrade_cmd.UnsafeProbePathError(f"pid parent {path.parent} changed identity")

    monkeypatch.setattr(upgrade_cmd, "unlink_stale_pid_file", refuse)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.1", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert f"failed to remove stale pid file {web_pid_file}" in payload["error"]
    assert web_pid_file.exists()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX-only: exercises the stop path; Windows skips kill entirely",
)
def test_pid_file_is_not_removed_during_an_uninstall(monkeypatch, tmp_path, fake_uv, force_tty):
    """#2595 review: ``mm uninstall`` moves server pid files without their
    locks while it holds the lifecycle barrier exclusive. Upgrade must not
    delete a pid file then; it reports the failure instead."""
    from memtomem import _instance_registry

    _calls, _configure = fake_uv
    server_pid_file = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    server_pid_file.write_text("12345")
    _patch_liveness(monkeypatch, ServerState(alive=True, pid=12345, pid_file=server_pid_file))
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda pid: "dead")
    monkeypatch.setattr(
        upgrade_cmd,
        "probe_pid_file",
        lambda path: ServerState(alive=False, pid=None, pid_file=path),
    )
    monkeypatch.setattr(_instance_registry, "_BARRIER_TIMEOUT_S", 0.2)

    uninstall = _instance_registry.acquire_uninstall_lifecycle_barrier()
    try:
        result = CliRunner().invoke(cli, ["upgrade", "-y", "--grace", "0.1", "--json"])
    finally:
        uninstall.release()
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert f"failed to remove stale pid file {server_pid_file}" in payload["error"]
    assert "lifecycle barrier busy" in payload["error"]
    assert server_pid_file.read_text() == "12345"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Web UI generation recycle")
def test_web_auto_respawn_is_recycled_after_install(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    web_info_file = tmp_path / "web.json"
    web_info_file.write_text('{"pid": 6000, "port": 8080}')
    initial = ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080)
    respawned = ServerState(alive=True, pid=5000, pid_file=web_pid_file, port=8080)
    replacement = ServerState(alive=True, pid=6000, pid_file=web_pid_file, port=8080)
    _patch_liveness(
        monkeypatch,
        _DEAD,
        web=initial,
        web_snapshots=[initial, respawned, respawned, replacement],
    )
    probes = iter([respawned, replacement])
    monkeypatch.setattr(upgrade_cmd, "probe_pid_file", lambda _p: next(probes))
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "unverifiable generation" in payload["error"]
    assert payload["killed"] == [4242, 5000]
    assert (4242, upgrade_cmd.signal.SIGTERM) in sent
    assert (5000, upgrade_cmd.signal.SIGTERM) in sent
    assert all(pid != 6000 for pid, _sig in sent)
    assert web_pid_file.exists()
    assert web_info_file.exists()
    assert len(calls) == 1


def test_windows_dry_run_reports_refusal_without_kills(monkeypatch, tmp_path, fake_uv, force_tty):
    """Windows refuses live holders and never claims it would kill them."""
    calls, _configure = fake_uv
    server_pid_file = tmp_path / "server.pid"
    server_pid_file.write_text("12345")
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    _patch_liveness(
        monkeypatch,
        ServerState(alive=True, pid=12345, pid_file=server_pid_file),
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )
    monkeypatch.setattr(upgrade_cmd.sys, "platform", "win32")

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["ok"] is False
    assert payload["would_kill"] == []
    assert payload["would_remove"] == []
    assert calls == []


def test_windows_live_web_fails_closed_without_kill(monkeypatch, tmp_path, fake_uv, force_tty):
    calls, _configure = fake_uv
    web_pid_file = tmp_path / "web.pid"
    web_pid_file.write_text("4242\n8080\n2026-07-03T00:00:00+00:00\n")
    _patch_liveness(
        monkeypatch,
        _DEAD,
        web=ServerState(alive=True, pid=4242, pid_file=web_pid_file, port=8080),
    )
    monkeypatch.setattr(upgrade_cmd.sys, "platform", "win32")

    def boom(*_a, **_k):
        raise AssertionError("os.kill must not be called on Windows")

    monkeypatch.setattr(upgrade_cmd.os, "kill", boom)

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 1, result.output
    assert "Detected Windows" in result.output
    assert "mm web" in result.output
    assert calls == []
    assert web_pid_file.exists()


def test_version_specifier_rejected(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--version", ">=0.1.30"])
    assert result.exit_code != 0
    assert "not a bare PEP 440 release" in result.output
    assert calls == []


def test_version_with_a_trailing_newline_rejected(monkeypatch, fake_uv, force_tty):
    # ``match`` + ``$`` accepted "0.1.30\n" and passed "memtomem==0.1.30\n" to uv.
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--version", "0.1.30\n"])
    assert result.exit_code != 0
    assert "not a bare PEP 440 release" in result.output
    assert calls == []


def test_version_prerelease_accepted(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--version", "0.1.30rc1"])
    assert result.exit_code == 0, result.output
    assert calls == [["uv", "tool", "install", "--refresh", "--reinstall", "memtomem==0.1.30rc1"]]


def test_cancel_exits_zero_and_json_consistent(monkeypatch, fake_uv, force_tty):
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))

    # Decline confirmation by feeding "n" to the prompt.
    result = CliRunner().invoke(cli, ["upgrade", "--json"], input="n\n")
    assert result.exit_code == 0, result.output
    # #1640: stdout must be a single JSON document — the prompt rides
    # stderr under --json, so `mm upgrade --json | jq` works on cancel.
    payload = json.loads(result.stdout)
    assert payload == {"ok": True, "cancelled": True}
    assert "Proceed with upgrade?" in result.stderr
    assert calls == []


def test_cancel_json_click_prompt_machinery_unused(monkeypatch, fake_uv, force_tty):
    """#1640: click's prompt machinery must stay unreached, or the stdout leak
    it can produce (the Windows prompt fork, pre-8.5) pollutes the JSON ack —
    _prompts.confirm never enters that machinery."""
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, ServerState(alive=False, pid=None, pid_file=None))
    prompt_calls = poison_click_prompts(monkeypatch)

    result = CliRunner().invoke(cli, ["upgrade", "--json"], input="n\n")
    assert result.exit_code == 0, result.output
    assert prompt_calls == []
    assert json.loads(result.stdout) == {"ok": True, "cancelled": True}
    assert calls == []


def _make_monotonic(values: list[float]):
    """Helper: sequential monotonic stamps then sticky last value."""
    state = {"i": 0}

    def _now() -> float:
        i = state["i"]
        if i < len(values):
            state["i"] += 1
            return values[i]
        return values[-1]

    return _now


# ------------------------------------------- post-stop DB probe (#1606)


def _patch_db_probe(monkeypatch, tmp_path, *, locked: bool):
    """Route the probe at a fake DB path with a scripted lock state."""
    from memtomem.cli._db_lock import DbLockState

    db_path = tmp_path / "memory.db"
    monkeypatch.setattr(upgrade_cmd, "_resolve_db_path", lambda: db_path, raising=False)
    monkeypatch.setattr(
        upgrade_cmd,
        "check_db_lock",
        lambda _p: DbLockState(locked=locked, probe_error=None),
        raising=False,
    )
    return db_path


def test_db_lock_warns_but_proceeds(monkeypatch, tmp_path, fake_uv, force_tty):
    """An unknown writer (no pid file) must produce a warning, not a refusal."""
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, _DEAD)
    _patch_db_probe(monkeypatch, tmp_path, locked=True)

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 0, result.output
    assert "write lock" in result.output
    assert "previous version" in result.output
    assert "lsof" in result.output
    assert calls  # reinstall proceeded despite the lock


def test_db_lock_warning_in_json_output(monkeypatch, tmp_path, fake_uv, force_tty):
    _calls, _configure = fake_uv
    _patch_liveness(monkeypatch, _DEAD)
    _patch_db_probe(monkeypatch, tmp_path, locked=True)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["db_lock_warning"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX late-process confirmation")
def test_late_new_server_suppresses_spurious_db_lock_warning(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    _calls, _configure = fake_uv
    cutoff = upgrade_cmd.datetime.fromisoformat("2026-08-05T02:00:00+00:00")
    monkeypatch.setattr(upgrade_cmd, "_utc_now", lambda: cutoff)
    late = ServerState(
        alive=True,
        pid=999,
        pid_file=tmp_path / "server.pid",
        started="2026-08-05T02:00:01+00:00",
    )
    seen = _patch_liveness(monkeypatch, _DEAD, snapshots=[[], [], [], [late]])
    _patch_db_probe(monkeypatch, tmp_path, locked=True)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["db_lock_warning"] is False
    assert seen == [[], [], [], [late]]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX late-process confirmation")
def test_late_unstamped_server_keeps_db_lock_warning(monkeypatch, tmp_path, fake_uv, force_tty):
    _calls, _configure = fake_uv
    cutoff = upgrade_cmd.datetime.fromisoformat("2026-08-05T02:00:00+00:00")
    monkeypatch.setattr(upgrade_cmd, "_utc_now", lambda: cutoff)
    late = ServerState(alive=True, pid=999, pid_file=tmp_path / "server.pid")
    seen = _patch_liveness(monkeypatch, _DEAD, snapshots=[[], [], [], [late]])
    _patch_db_probe(monkeypatch, tmp_path, locked=True)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["db_lock_warning"] is True
    assert seen == [[], [], [], [late]]


def test_windows_live_server_refuses_before_db_lock_probe(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    """Windows never reinstalls underneath a known old process."""
    _calls, _configure = fake_uv
    monkeypatch.setattr(upgrade_cmd.sys, "platform", "win32")
    pid_file = tmp_path / "server.pid"
    state = ServerState(alive=True, pid=12345, pid_file=pid_file)
    seen = _patch_liveness(monkeypatch, state)
    _patch_db_probe(monkeypatch, tmp_path, locked=True)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "live process is present on Windows" in payload["error"]
    assert seen == [[state]]


def test_no_db_lock_no_warning(monkeypatch, tmp_path, fake_uv, force_tty):
    _calls, _configure = fake_uv
    _patch_liveness(monkeypatch, _DEAD)
    _patch_db_probe(monkeypatch, tmp_path, locked=False)

    result = CliRunner().invoke(cli, ["upgrade", "-y", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["db_lock_warning"] is False

    human = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert human.exit_code == 0, human.output
    assert "write lock" not in human.output


def test_config_failure_skips_probe(monkeypatch, fake_uv, force_tty):
    """A broken config must not block the upgrade — the probe is skipped."""
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, _DEAD)
    monkeypatch.setattr(upgrade_cmd, "_resolve_db_path", lambda: None, raising=False)

    def boom(_p):
        raise AssertionError("check_db_lock must not run without a resolved db path")

    monkeypatch.setattr(upgrade_cmd, "check_db_lock", boom, raising=False)

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 0, result.output
    assert "write lock" not in result.output
    assert calls


def test_dry_run_skips_db_probe(monkeypatch, tmp_path, fake_uv, force_tty):
    """Dry-run never stops processes, so the post-stop probe must not run."""
    calls, _configure = fake_uv
    _patch_liveness(monkeypatch, _DEAD)

    def boom():
        raise AssertionError("_resolve_db_path must not run on --dry-run")

    monkeypatch.setattr(upgrade_cmd, "_resolve_db_path", boom, raising=False)

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert calls == []


# ── one termination per process (#3381) ──────────────────────────────────────

_STAMP = "2026-11-16T00:00:00+00:00"
# One process's start token: every lock file of that process records the same one.
_BIRTH = "test:444-generation"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: stops by signal")
def test_a_daemon_holding_two_lock_files_is_signalled_once(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    """A shared daemon holds its name's lock and its store's; one SIGTERM, both cleaned."""
    calls, _configure = fake_uv
    lifetime = tmp_path / "server-daemon-t.pid"
    store_pid = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    for path in (lifetime, store_pid):
        path.write_text(f"444\n\n{_STAMP}\n{_BIRTH}\n")
    states = [
        ServerState(alive=True, pid=444, pid_file=store_pid, started=_STAMP, birth=_BIRTH),
        ServerState(alive=True, pid=444, pid_file=lifetime, started=_STAMP, birth=_BIRTH),
    ]
    _patch_liveness(monkeypatch, states)
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 0, result.output
    assert sent == [(444, upgrade_cmd.signal.SIGTERM)]
    assert not lifetime.exists()
    assert not store_pid.exists()
    assert calls


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: stops by signal")
@pytest.mark.parametrize(
    "second_stamp",
    ["2026-11-16T00:00:01+00:00", None],
    ids=["different-stamp", "no-stamp"],
)
def test_one_pid_under_lock_files_that_disagree_is_not_signalled(
    monkeypatch, tmp_path, fake_uv, force_tty, second_stamp
):
    """Two files that record one pid but not one start time may be a recycled pid."""
    calls, _configure = fake_uv
    first = tmp_path / "server-daemon-t.pid"
    second = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    first.write_text(f"444\n\n{_STAMP}\n")
    second.write_text("444\n")
    states = [
        ServerState(alive=True, pid=444, pid_file=first, started=_STAMP),
        ServerState(alive=True, pid=444, pid_file=second, started=second_stamp),
    ]
    _patch_liveness(monkeypatch, states)
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(upgrade_cmd.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(upgrade_cmd, "probe_pid", lambda _pid: "dead")

    result = CliRunner().invoke(cli, ["upgrade", "-y"])
    assert result.exit_code == 1, result.output
    assert "do not record the same start time" in result.output
    # The real run prints the same plan as the dry run before it refuses.
    assert "Stop running" not in result.output
    assert _detected_line("server", first, 444) in result.output
    assert _detected_line("server", second, 444) in result.output
    assert sent == []
    assert first.exists() and second.exists()
    assert calls == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: Windows plans no signals")
def test_the_dry_run_plans_one_stop_for_a_daemon_holding_two_lock_files(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    lifetime = tmp_path / "server-daemon-t.pid"
    store_pid = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    states = [
        ServerState(alive=True, pid=444, pid_file=store_pid, started=_STAMP, birth=_BIRTH),
        ServerState(alive=True, pid=444, pid_file=lifetime, started=_STAMP, birth=_BIRTH),
    ]
    _patch_liveness(monkeypatch, states)

    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["would_kill"] == [444]
    assert payload["would_remove"] == [str(store_pid), str(lifetime)]

    _patch_liveness(monkeypatch, states)  # each invocation consumes its own probes
    result = CliRunner().invoke(cli, ["upgrade", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert result.output.count("Stop running server (pid 444") == 1
    assert result.output.count("Remove stale") == 2


@pytest.mark.parametrize("second_birth", ["test:another-generation", None], ids=["other", "none"])
def test_the_dry_run_reports_lock_files_that_disagree_on_the_start_token(
    monkeypatch, tmp_path, fake_uv, force_tty, second_birth
):
    """Same pid, same start stamp, different start token (#3490): not one process."""
    first = tmp_path / "server-daemon-t.pid"
    second = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    states = [
        ServerState(alive=True, pid=444, pid_file=first, started=_STAMP, birth=_BIRTH),
        ServerState(alive=True, pid=444, pid_file=second, started=_STAMP, birth=second_birth),
    ]
    _patch_liveness(monkeypatch, states)
    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert "do not record the same process start token" in payload["error"]


def test_the_dry_run_reports_lock_files_that_disagree_on_one_pid(
    monkeypatch, tmp_path, fake_uv, force_tty
):
    """The plan refuses what the stop loop would refuse, instead of planning to stop it."""
    first = tmp_path / "server-daemon-t.pid"
    second = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    states = [
        ServerState(alive=True, pid=444, pid_file=first, started=_STAMP),
        ServerState(alive=True, pid=444, pid_file=second, started="2026-11-16T00:00:01+00:00"),
    ]
    _patch_liveness(monkeypatch, states)
    result = CliRunner().invoke(cli, ["upgrade", "--dry-run", "--json"])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert "do not record the same start time" in payload["error"]


@pytest.mark.parametrize("continue_on_error", [False, True])
def test_a_failed_lock_file_cleanup_stops_or_continues_by_the_flag(
    monkeypatch, tmp_path, continue_on_error
):
    """One process, two files: the first file's cleanup fails; the flag decides the second."""
    lifetime = tmp_path / "server-daemon-t.pid"
    store_pid = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
    states = [
        ServerState(alive=True, pid=444, pid_file=store_pid, started=_STAMP, birth=_BIRTH),
        ServerState(alive=True, pid=444, pid_file=lifetime, started=_STAMP, birth=_BIRTH),
    ]
    monkeypatch.setattr(
        upgrade_cmd, "_terminate_pid", lambda pid, _birth, _grace, **_kw: ([pid], None)
    )
    retired: list[Path] = []

    def retire(state, pid, *, warnings_to_stderr=False):
        retired.append(state.pid_file)
        if state.pid_file == store_pid:
            return [], ServerState(alive=False, pid=None, pid_file=None), "cleanup failed"
        return [state.pid_file], ServerState(alive=False, pid=None, pid_file=None), None

    monkeypatch.setattr(upgrade_cmd, "_retire_pid_file", retire)
    killed, removed, problems, _remaining, _web = upgrade_cmd._stop_process_snapshot(
        states,
        ServerState(alive=False, pid=None, pid_file=None),
        grace=0,
        continue_on_error=continue_on_error,
    )
    assert killed == [444]
    assert problems == ["cleanup failed"]
    assert retired == ([store_pid, lifetime] if continue_on_error else [store_pid])
    assert removed == ([lifetime] if continue_on_error else [])
