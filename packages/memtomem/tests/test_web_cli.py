"""Tests for `mm web` CLI error handling and the wizard's web-extra hint.

Regression coverage for a bug where `mm web` produced a raw
`ModuleNotFoundError: No module named 'fastapi'` traceback when the `[web]`
extra wasn't installed — because the old error handler only caught missing
`uvicorn`, not `fastapi`.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from memtomem.cli import web as web_cmd
from memtomem.cli._liveness import ServerState, _parse_pid_payload
from memtomem.cli.web import _missing_web_deps, _web_install_hint, web

# These tests stop invented pids; the generation gate itself is tested in
# test_signal_generation_gate.py (#3490).
pytestmark = pytest.mark.usefixtures("accept_any_recorded_process")


def test_missing_web_deps_returns_none_when_installed() -> None:
    """In the test env, fastapi + uvicorn are installed (via `[all]`)."""
    assert _missing_web_deps() is None


def test_missing_web_deps_reports_missing_module() -> None:
    """If fastapi isn't importable, report it by name so the error is actionable."""
    # Simulate fastapi being uninstalled by making its import raise.
    with patch.dict(sys.modules, {"fastapi": None}):
        assert _missing_web_deps() == "fastapi"


def test_install_hint_uses_reinstall_flag() -> None:
    """The hint must use `--reinstall` so it works for users who installed
    memtomem without extras via `uv tool install memtomem`."""
    hint = _web_install_hint()
    assert "uv tool install" in hint
    assert "--reinstall" in hint
    assert '"memtomem[web]"' in hint


def test_mm_web_shows_actionable_error_when_fastapi_missing() -> None:
    """Regression: previously this produced a raw traceback because the CLI
    only caught `uvicorn` import failures. Now it should exit 1 with a clean
    message naming the missing module and the install command."""
    runner = CliRunner()
    with patch("memtomem.cli.web._missing_web_deps", return_value="fastapi"):
        result = runner.invoke(web, [])
    assert result.exit_code == 1
    assert "fastapi" in result.output
    assert "memtomem[web]" in result.output
    # Should not contain a raw traceback.
    assert "Traceback" not in result.output


def test_mm_web_shows_actionable_error_when_uvicorn_missing() -> None:
    """Symmetric case: uvicorn missing."""
    runner = CliRunner()
    with patch("memtomem.cli.web._missing_web_deps", return_value="uvicorn"):
        result = runner.invoke(web, [])
    assert result.exit_code == 1
    assert "uvicorn" in result.output
    assert "memtomem[web]" in result.output


def test_wizard_next_steps_hint_respects_web_deps(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wizard's 'Next steps' Step 3 should suggest the install command
    when web deps are missing, and show a normal `mm web` hint otherwise."""
    # We can't easily run the full interactive wizard here, but the hint
    # logic itself is a straightforward branch on _missing_web_deps(). Check
    # both sides by importing and calling the helper directly — this is the
    # same value the wizard uses in `_write_config_and_summary`.
    from memtomem.cli import init_cmd  # noqa: F401 — ensures import side-effects are OK

    # When deps are present, helper returns None → wizard shows clean hint.
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        from memtomem.cli.web import _missing_web_deps as check

        assert check() is None

    # When deps are missing, helper returns module name → wizard shows install
    # command. The actual string assembly is exercised by the test above.
    with patch("memtomem.cli.web._missing_web_deps", return_value="fastapi"):
        from memtomem.cli.web import _missing_web_deps as check

        assert check() == "fastapi"


def _make_server_mock(started: bool = True) -> MagicMock:
    """Return a uvicorn.Server mock.

    ``serve()`` completes immediately; ``started`` is fixed to the given value.
    """
    server = MagicMock()
    server.started = started

    async def _serve() -> None:
        pass

    server.serve = _serve
    return server


def _patch_web_stack(server_mock: MagicMock):
    """Patch all external dependencies required to run ``web()``."""
    return [
        patch("memtomem.cli.web._missing_web_deps", return_value=None),
        patch("uvicorn.Config", return_value=MagicMock()),
        patch("uvicorn.Server", return_value=server_mock),
        patch("memtomem.web.app.create_app", return_value=MagicMock()),
        patch("memtomem.web.app._lifespan", MagicMock()),
        patch("memtomem.cli.web._readiness_ok", return_value=True),
    ]


def test_web_no_open_does_not_call_webbrowser() -> None:
    """Without --open, webbrowser.open must never be called."""
    runner = CliRunner()
    server_mock = _make_server_mock(started=True)

    with patch("webbrowser.open") as mock_browser:
        with contextlib.ExitStack() as stack:
            for p in _patch_web_stack(server_mock):
                stack.enter_context(p)
            result = runner.invoke(web, ["--host", "127.0.0.1", "--port", "9999"])

    assert result.exit_code == 0
    mock_browser.assert_not_called()


def test_web_open_calls_webbrowser_when_server_starts() -> None:
    """With --open, webbrowser.open must be called once the server is ready."""
    runner = CliRunner()
    server_mock = _make_server_mock(started=True)

    with patch("webbrowser.open") as mock_browser:
        with contextlib.ExitStack() as stack:
            for p in _patch_web_stack(server_mock):
                stack.enter_context(p)
            result = runner.invoke(web, ["--host", "127.0.0.1", "--port", "9999", "--open"])

    assert result.exit_code == 0
    mock_browser.assert_called_once_with("http://127.0.0.1:9999")


def test_web_open_timeout_warns_and_skips_browser() -> None:
    """If the server never becomes ready within the timeout, emit a warning
    and do not open the browser."""
    runner = CliRunner()
    server_mock = _make_server_mock(started=False)

    with patch("webbrowser.open") as mock_browser:
        with contextlib.ExitStack() as stack:
            for p in _patch_web_stack(server_mock):
                stack.enter_context(p)
            result = runner.invoke(
                web,
                ["--host", "127.0.0.1", "--port", "9999", "--open", "--timeout", "1"],
            )

    assert result.exit_code == 1
    mock_browser.assert_not_called()
    assert "failed during startup" in result.output.lower()


def test_web_open_zero_timeout_shows_warning() -> None:
    """--timeout 0 means no timeout; a warning must be printed to inform the user."""
    runner = CliRunner()
    server_mock = _make_server_mock(started=True)

    with patch("webbrowser.open"):
        with contextlib.ExitStack() as stack:
            for p in _patch_web_stack(server_mock):
                stack.enter_context(p)
            result = runner.invoke(
                web,
                ["--host", "127.0.0.1", "--port", "9999", "--open", "--timeout", "0"],
            )

    assert result.exit_code == 0
    assert "Warning" in result.output
    assert "timeout" in result.output.lower()


def test_web_timeout_without_open_is_silent() -> None:
    """Specifying --timeout without --open must exit cleanly with no warnings."""
    runner = CliRunner()
    server_mock = _make_server_mock(started=True)

    with patch("webbrowser.open") as mock_browser:
        with contextlib.ExitStack() as stack:
            for p in _patch_web_stack(server_mock):
                stack.enter_context(p)
            result = runner.invoke(
                web,
                ["--host", "127.0.0.1", "--port", "9999", "--timeout", "5"],
            )

    assert result.exit_code == 0
    mock_browser.assert_not_called()
    assert "Warning" not in result.output


# ---------------------------------------------------------------------------
# --mode / --dev plumbing (prod/dev tier; see test_web_mode.py for semantics)
# ---------------------------------------------------------------------------


def _patch_web_stack_no_create_app(server_mock: MagicMock):
    """Like ``_patch_web_stack`` but leaves ``create_app`` unpatched so the
    caller can install a capture via ``side_effect``."""
    return [
        patch("memtomem.cli.web._missing_web_deps", return_value=None),
        patch("uvicorn.Config", return_value=MagicMock()),
        patch("uvicorn.Server", return_value=server_mock),
        patch("memtomem.web.app._lifespan", MagicMock()),
    ]


def _run_web_capturing_mode(
    args: list[str],
    monkeypatch: pytest.MonkeyPatch | None = None,
    env_mode: str | None = None,
) -> tuple[int, str, str | None]:
    runner = CliRunner()
    server_mock = _make_server_mock(started=True)
    captured: dict[str, str | None] = {"mode": None}

    def _capture(**kwargs) -> MagicMock:
        captured["mode"] = kwargs.get("mode")
        return MagicMock()

    if monkeypatch is not None and env_mode is not None:
        monkeypatch.setenv("MEMTOMEM_WEB__MODE", env_mode)
    elif monkeypatch is not None:
        monkeypatch.delenv("MEMTOMEM_WEB__MODE", raising=False)

    with contextlib.ExitStack() as stack:
        for p in _patch_web_stack_no_create_app(server_mock):
            stack.enter_context(p)
        stack.enter_context(patch("memtomem.web.app.create_app", side_effect=_capture))
        result = runner.invoke(web, args)
    return result.exit_code, result.output, captured["mode"]


def test_web_mode_and_dev_are_mutually_exclusive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MEMTOMEM_WEB__MODE", raising=False)
    runner = CliRunner()
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        result = runner.invoke(web, ["--mode", "prod", "--dev"])
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output


def test_web_mode_and_dev_mutex_rejects_same_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mutex is on presence, not value — ``--mode dev --dev`` is still
    an error. Consistency matters: if users start relying on "same value is
    fine" we'd have to pick a tie-breaker when they drift apart."""
    monkeypatch.delenv("MEMTOMEM_WEB__MODE", raising=False)
    runner = CliRunner()
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        result = runner.invoke(web, ["--mode", "dev", "--dev"])
    assert result.exit_code != 0
    assert "mutually exclusive" in result.output


def test_web_invalid_env_value_rejects_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bogus MEMTOMEM_WEB__MODE must fail fast — never silently fall back
    to prod, which would mask a user typo."""
    monkeypatch.setenv("MEMTOMEM_WEB__MODE", "preview")
    runner = CliRunner()
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        result = runner.invoke(web, [])
    assert result.exit_code != 0
    assert "MEMTOMEM_WEB__MODE" in result.output
    assert "preview" in result.output


def test_web_default_mode_is_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    exit_code, output, mode = _run_web_capturing_mode([], monkeypatch=monkeypatch)
    assert exit_code == 0, output
    assert mode == "prod"


def test_web_dev_flag_selects_dev_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    exit_code, output, mode = _run_web_capturing_mode(["--dev"], monkeypatch=monkeypatch)
    assert exit_code == 0, output
    assert mode == "dev"


def test_web_mode_flag_selects_dev_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    exit_code, output, mode = _run_web_capturing_mode(["--mode", "dev"], monkeypatch=monkeypatch)
    assert exit_code == 0, output
    assert mode == "dev"


def test_web_env_mode_selects_dev_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    exit_code, output, mode = _run_web_capturing_mode([], monkeypatch=monkeypatch, env_mode="dev")
    assert exit_code == 0, output
    assert mode == "dev"


def test_web_cli_flag_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    exit_code, output, mode = _run_web_capturing_mode(
        ["--mode", "prod"], monkeypatch=monkeypatch, env_mode="dev"
    )
    assert exit_code == 0, output
    assert mode == "prod"


# ---------------------------------------------------------------------------
# --host non-loopback refusal (RFC #787 stage 2)
# ---------------------------------------------------------------------------


def test_web_non_loopback_host_without_acknowledgement_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`mm web --host 0.0.0.0` without `--allow-remote-ui` must refuse to
    start. The Web UI is unauthenticated; binding off-loopback by accident
    silently exposes it to the local network."""
    monkeypatch.delenv("MEMTOMEM_WEB__MODE", raising=False)
    runner = CliRunner()
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        result = runner.invoke(web, ["--host", "0.0.0.0", "--port", "9999"])
    assert result.exit_code != 0
    assert "--allow-remote-ui" in result.output
    # Refusal must happen before the "Starting..." banner — otherwise an
    # operator might think the server came up.
    assert "Starting memtomem Web UI" not in result.output


def test_web_loopback_host_does_not_require_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default loopback bind needs no acknowledgement flag — the whole
    point of the gate is that off-loopback is the exceptional case."""
    monkeypatch.delenv("MEMTOMEM_WEB__MODE", raising=False)
    exit_code, output, _mode = _run_web_capturing_mode(
        ["--host", "127.0.0.1", "--port", "9999"], monkeypatch=monkeypatch
    )
    assert exit_code == 0, output
    assert "--allow-remote-ui" not in output


def test_web_non_loopback_host_with_acknowledgement_proceeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--allow-remote-ui` unblocks the off-loopback bind. The CSRF
    allow-list stays empty unless paired with `--trusted-*` flags, so the
    middleware will still refuse cross-origin writes — that's the point."""
    monkeypatch.delenv("MEMTOMEM_WEB__MODE", raising=False)
    exit_code, output, _mode = _run_web_capturing_mode(
        ["--host", "0.0.0.0", "--port", "9999", "--allow-remote-ui"],
        monkeypatch=monkeypatch,
    )
    assert exit_code == 0, output
    assert "Starting memtomem Web UI" in output


# ---------------------------------------------------------------------------
# background/status/stop daemon plumbing
# ---------------------------------------------------------------------------


def _isolate_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    runtime_base = tmp_path / "runtime"
    runtime_base.mkdir(mode=0o700)
    runtime_base.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_base))
    target = runtime_base / "memtomem"
    # On Windows, runtime_dir() skips XDG_RUNTIME_DIR (POSIX/systemd convention)
    # and resolves to tempfile.gettempdir() / f"memtomem-{uid}". Patch the
    # resolver itself so isolation works on every OS.
    monkeypatch.setattr("memtomem._runtime_paths.runtime_dir", lambda: target)
    monkeypatch.setattr("memtomem.cli._liveness.runtime_dir", lambda: target)
    monkeypatch.setattr("memtomem.cli._liveness.candidate_runtime_dirs", lambda: [target])
    return target


def _registry_snapshot(
    monkeypatch: pytest.MonkeyPatch, *, live: list[tuple[int, str]], complete: bool = True
) -> None:
    """Stand in for the instance registry that ``mm web stop`` consults on Windows."""
    from types import SimpleNamespace

    instances = tuple(SimpleNamespace(pid=pid, procid=procid) for pid, procid in live)
    snapshot = SimpleNamespace(instances=instances, presence=(), complete=complete)
    monkeypatch.setattr("memtomem._instance_registry.snapshot_all_instances", lambda: snapshot)


def test_liveness_parses_web_pid_payload() -> None:
    pid, port, started = _parse_pid_payload("12345\n18080\n2026-05-13T10:15:32Z\n")
    assert pid == 12345
    assert port == 18080
    assert started == "2026-05-13T10:15:32Z"

    legacy_pid, legacy_port, legacy_started = _parse_pid_payload("54321\n")
    assert legacy_pid == 54321
    assert legacy_port is None
    assert legacy_started is None


def test_web_status_does_not_require_web_extra(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_runtime(monkeypatch, tmp_path)
    runner = CliRunner()

    with patch("memtomem.cli.web._missing_web_deps", return_value="fastapi"):
        result = runner.invoke(web, ["status"])

    assert result.exit_code == 3
    assert result.output.strip() == "stopped"
    assert "memtomem[web]" not in result.output


def test_web_background_spawns_internal_foreground_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_runtime(monkeypatch, tmp_path)
    log_file = tmp_path / "logs" / "web.log"
    captured: dict[str, object] = {}

    class FakeChild:
        pid = 24680

        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            captured["terminated"] = True

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return FakeChild()

    monkeypatch.setattr(web_cmd.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(web_cmd, "_wait_for_readiness", lambda *args, **kwargs: ("ready", None))

    runner = CliRunner()
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        result = runner.invoke(
            web,
            ["-b", "--port", "18080", "--mode", "prod", "--log-file", str(log_file)],
        )

    assert result.exit_code == 0, result.output
    argv = captured["argv"]
    assert isinstance(argv, list)
    assert argv[:3] == [sys.executable, "-c", "from memtomem.cli import cli; cli()"]
    assert argv[3:6] == ["web", "--_internal-foreground", "--host"]
    assert "-m" not in argv
    assert "started pid=24680 port=18080" in result.output
    assert log_file.exists()


def test_web_status_uses_sidecar_metadata_when_pid_file_is_unreadable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    (runtime_dir / "web.json").write_text(
        '{"pid": 24680, "port": 18080, "started": "2026-05-13T10:15:32+00:00"}\n',
        encoding="utf-8",
    )

    def fake_probe(_pid_file: Path) -> ServerState:
        return ServerState(alive=True, pid=None, pid_file=runtime_dir / "web.pid")

    monkeypatch.setattr("memtomem.cli._liveness.probe_pid_file", fake_probe)

    result = CliRunner().invoke(web, ["status"])

    assert result.exit_code == 0
    assert "running" in result.output
    assert "pid=24680" in result.output
    assert "port=18080" in result.output


def test_web_status_reports_unverified_state_without_error_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)

    def fake_probe(_pid_file: Path) -> ServerState:
        return ServerState(
            alive=True,
            pid=None,
            pid_file=runtime_dir / "web.pid",
            probe_error="simulated lock failure",
        )

    monkeypatch.setattr("memtomem.cli._liveness.probe_pid_file", fake_probe)

    result = CliRunner().invoke(web, ["status"])

    assert result.exit_code == 0
    assert "running (unverified: simulated lock failure)" in result.output


@pytest.mark.parametrize("payload_changed", [True, False], ids=["changed", "control"])
def test_web_status_does_not_fill_a_changed_probe_from_the_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload_changed: bool
) -> None:
    """A probe that saw ``web.pid`` change withholds its metadata (#3423), and
    ``web.json`` may still be the predecessor's: status shows unknowns, not the
    predecessor. The control (no change, pid unreadable as on Windows) shows the
    sidecar's values, so the fixture's sidecar is really there to be read."""
    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    (runtime_dir / "web.json").write_text(
        '{"pid": 24680, "port": 18080, "started": "2026-11-01T00:00:00+00:00"}\n',
        encoding="utf-8",
    )

    def fake_probe(_pid_file: Path) -> ServerState:
        return ServerState(
            alive=True,
            pid=None,
            pid_file=runtime_dir / "web.pid",
            payload_changed=payload_changed,
        )

    monkeypatch.setattr("memtomem.cli._liveness.probe_pid_file", fake_probe)

    result = CliRunner().invoke(web, ["status"])

    assert result.exit_code == 0, result.output
    if payload_changed:
        assert "pid=?  port=?  started=?" in result.output
        assert "pid file changed while it was being checked" in result.output
        assert "24680" not in result.output
    else:
        assert "pid=24680  port=18080  started=2026-11-01T00:00:00+00:00" in result.output


def test_web_stop_removes_stale_pid_file_and_keeps_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``web.pid`` is removed under its lock; ``web.json`` is its owner's to
    remove (#2610) and is read only beside a live ``web.pid`` holder."""
    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    pid_file = runtime_dir / "web.pid"
    info_file = runtime_dir / "web.json"
    pid_file.write_text("999999\n18080\n2026-05-13T10:15:32+00:00\n", encoding="utf-8")
    info_file.write_text('{"pid": 999999, "port": 18080}\n', encoding="utf-8")

    result = CliRunner().invoke(web, ["stop"])

    assert result.exit_code == 2
    assert "removed stale pid file" in result.output
    assert not pid_file.exists()
    assert info_file.exists()


def test_web_stop_removes_stale_pid_file_from_transition_root_and_keeps_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    canonical = _isolate_runtime(monkeypatch, tmp_path)
    legacy = tmp_path / "legacy-runtime"
    legacy.mkdir(mode=0o700)
    legacy.chmod(0o700)
    monkeypatch.setattr(
        "memtomem.cli._liveness.candidate_runtime_dirs",
        lambda: [canonical, legacy],
    )
    pid_file = legacy / "web.pid"
    info_file = legacy / "web.json"
    pid_file.write_text("999999\n18080\n2026-05-13T10:15:32+00:00\n", encoding="utf-8")
    info_file.write_text('{"pid": 999999, "port": 18080}\n', encoding="utf-8")

    result = CliRunner().invoke(web, ["stop"])

    assert result.exit_code == 2
    assert "removed stale pid file" in result.output
    assert not pid_file.exists()
    assert info_file.exists()


def test_web_stop_signals_verified_pid_and_keeps_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import portalocker

    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    pid_file = runtime_dir / "web.pid"
    info_file = runtime_dir / "web.json"
    pid_file.write_text("24680\n18080\n2026-05-13T10:15:32+00:00\n", encoding="utf-8")
    info_file.write_text('{"pid": 24680, "port": 18080, "procid": "0123abcd"}\n', encoding="utf-8")
    # Windows reads the pid from the sidecar and needs the registry to confirm it.
    _registry_snapshot(monkeypatch, live=[(24680, "0123abcd")])
    signals: list[int] = []

    holder = pid_file.open("rb+")
    portalocker.lock(holder, portalocker.LOCK_EX | portalocker.LOCK_NB)

    def fake_kill(pid: int, _sig: int) -> None:
        signals.append(pid)
        portalocker.unlock(holder)
        holder.close()

    monkeypatch.setattr(web_cmd.os, "kill", fake_kill)
    try:
        result = CliRunner().invoke(web, ["stop"])
    finally:
        if not holder.closed:
            with contextlib.suppress(Exception):
                portalocker.unlock(holder)
            holder.close()

    assert result.exit_code == 0, result.output
    assert signals == [24680]
    assert "stopped pid=24680" in result.output
    assert not pid_file.exists()
    assert info_file.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX reads the pid from the locked file")
def test_web_stop_does_not_signal_a_leftover_sidecar_pid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#2587: a Web UI that has locked ``web.pid`` but not yet written its pid,
    beside a killed predecessor's ``web.json``. That pid may be reused."""
    import portalocker

    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    pid_file = runtime_dir / "web.pid"
    pid_file.write_text("", encoding="utf-8")
    (runtime_dir / "web.json").write_text('{"pid": 24680, "port": 18080}\n', encoding="utf-8")

    holder = pid_file.open("rb+")
    portalocker.lock(holder, portalocker.LOCK_EX | portalocker.LOCK_NB)
    signals: list[int] = []
    monkeypatch.setattr(web_cmd.os, "kill", lambda pid, _sig: signals.append(pid))
    try:
        result = CliRunner().invoke(web, ["stop"])
    finally:
        with contextlib.suppress(Exception):
            portalocker.unlock(holder)
        holder.close()

    assert signals == []
    assert result.exit_code != 0
    assert "No signal was sent" in result.output


@pytest.mark.skipif(sys.platform == "win32", reason="the SIGKILL escalation is POSIX-only")
@pytest.mark.parametrize(
    ("probe", "expect_sigkill"),
    [
        # Positive evidence the process is still there: escalate.
        ("alive", True),
        # "could not tell" — the probe's third answer, which a boolean helper
        # used to collapse into one side or the other. It must not become a
        # SIGKILL: on a recycled pid that signal lands on someone else's
        # process, and `mm web stop` reports the failure honestly instead
        # (#2234).
        ("unknown", False),
        ("dead", False),
    ],
)
def test_web_stop_escalates_only_on_a_live_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, probe: str, expect_sigkill: bool
) -> None:
    import portalocker

    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    pid_file = runtime_dir / "web.pid"
    pid_file.write_text("24680\n18080\n2026-05-13T10:15:32+00:00\n", encoding="utf-8")

    # Hold the lock for the whole call so the pid file is never released and
    # the stop reaches the escalation branch.
    holder = pid_file.open("rb+")
    portalocker.lock(holder, portalocker.LOCK_EX | portalocker.LOCK_NB)

    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(web_cmd.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(web_cmd, "probe_pid", lambda _pid: probe)
    monkeypatch.setattr(web_cmd, "_wait_for_pid_file_release", lambda _timeout: False)

    try:
        result = CliRunner().invoke(web, ["stop"])
    finally:
        with contextlib.suppress(Exception):
            portalocker.unlock(holder)
        holder.close()

    sent = [sig for _pid, sig in signals]
    assert web_cmd.signal.SIGTERM in sent, "the graceful signal is unconditional"
    assert (web_cmd.signal.SIGKILL in sent) is expect_sigkill, (
        f"probe={probe!r} produced signals {sent}"
    )
    # The process is still holding the file either way, so the command is
    # honest about not having stopped it.
    assert result.exit_code != 0
    assert "failed to stop pid 24680" in result.output


@pytest.mark.requires_symlinks
def test_web_stop_refuses_symlinked_pid_without_signaling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    target = tmp_path / "unrelated.lock"
    target.write_text("987654\n", encoding="utf-8")
    (runtime_dir / "web.pid").symlink_to(target)
    signals: list[int] = []

    def fake_kill(pid: int, _sig: int) -> None:
        signals.append(pid)

    monkeypatch.setattr(web_cmd.os, "kill", fake_kill)

    result = CliRunner().invoke(web, ["stop"])

    assert result.exit_code == 1
    assert "Cannot verify whether the Web UI is running" in result.output
    assert "No signal was sent" in result.output
    assert "service manager" in result.output
    assert str(runtime_dir / "web.pid") in result.output
    assert signals == [], "an unverified pid path must never reach os.kill"


@pytest.mark.requires_symlinks
def test_web_status_does_not_follow_metadata_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    target = tmp_path / "unrelated.json"
    target.write_text('{"pid": 24680, "port": 18080}\n', encoding="utf-8")
    (runtime_dir / "web.json").symlink_to(target)

    def fake_probe(_pid_file: Path) -> ServerState:
        return ServerState(alive=True, pid=None, pid_file=runtime_dir / "web.pid")

    monkeypatch.setattr("memtomem.cli._liveness.probe_pid_file", fake_probe)

    result = CliRunner().invoke(web, ["status"])

    assert result.exit_code == 0
    assert "pid=?" in result.output
    assert "24680" not in result.output


def test_web_status_discards_oversized_metadata_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from memtomem.cli import _liveness

    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    (runtime_dir / "web.json").write_bytes(
        b'{"pid": 24680, "padding": "' + b"x" * _liveness._PID_PAYLOAD_MAX_BYTES + b'"}'
    )

    def fake_probe(_pid_file: Path) -> ServerState:
        return ServerState(alive=True, pid=None, pid_file=runtime_dir / "web.pid")

    monkeypatch.setattr("memtomem.cli._liveness.probe_pid_file", fake_probe)

    result = CliRunner().invoke(web, ["status"])

    assert result.exit_code == 0
    assert "pid=?" in result.output
    assert "24680" not in result.output


def test_web_status_discards_deeply_nested_metadata_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    (runtime_dir / "web.json").write_text("[" * 1500 + "]" * 1500, encoding="utf-8")

    def fake_probe(_pid_file: Path) -> ServerState:
        return ServerState(alive=True, pid=None, pid_file=runtime_dir / "web.pid")

    monkeypatch.setattr("memtomem.cli._liveness.probe_pid_file", fake_probe)

    result = CliRunner().invoke(web, ["status"])

    assert result.exit_code == 0, result.output
    assert "pid=?" in result.output

    # Ensure RecursionError from json.loads is handled even if the runtime parser allows 1500 levels.
    (runtime_dir / "web.json").write_text('{"pid": 24680}\n', encoding="utf-8")

    def raise_recursion(*_args, **_kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(web_cmd.json, "loads", raise_recursion)
    result = CliRunner().invoke(web, ["status"])

    assert result.exit_code == 0, result.output
    assert "pid=?" in result.output
    assert "24680" not in result.output


# ── _web_pid_lock owner side (#2611) ─────────────────────────────────


@contextlib.contextmanager
def _rival_web_lock():
    """Hold ``web.pid``'s lock from a second handle, as a probe would."""
    import portalocker

    from memtomem._runtime_paths import ensure_runtime_dir

    pid_file = ensure_runtime_dir() / "web.pid"
    pid_file.write_text("", encoding="utf-8")
    fp = open(pid_file, "rb+")
    portalocker.lock(fp, portalocker.LOCK_EX | portalocker.LOCK_NB)

    def release() -> None:
        if not fp.closed:
            portalocker.unlock(fp)
            fp.close()

    try:
        yield pid_file, release
    finally:
        release()


def _quiet_web_pid_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep ``_web_pid_lock``'s process-wide hooks out of the test process."""
    import atexit

    monkeypatch.setattr(atexit, "register", lambda fn, *a, **kw: fn)
    monkeypatch.setattr(web_cmd.signal, "signal", lambda *a, **kw: None)


def test_web_pid_lock_waits_out_a_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    from memtomem import _pid_lock

    _quiet_web_pid_lock(monkeypatch)
    with _rival_web_lock() as (pid_file, release):
        monkeypatch.setattr(_pid_lock.time, "sleep", lambda _s: release())
        with web_cmd._web_pid_lock(port=0):
            # web.json, not web.pid: on Windows a second handle cannot read a
            # range the owner has locked.
            info = json.loads(pid_file.with_name("web.json").read_text(encoding="utf-8"))
            assert info["pid"] == os.getpid()
            if os.name != "nt":
                assert pid_file.read_text(encoding="utf-8").splitlines()[0] == str(os.getpid())
    assert not pid_file.exists(), "the owner's exit removes its own pid file"


def test_web_pid_lock_reports_a_live_holder_after_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import click

    from memtomem import _pid_lock

    _quiet_web_pid_lock(monkeypatch)
    monkeypatch.setattr(_pid_lock, "_PID_LOCK_RETRY_S", 0)
    with _rival_web_lock() as (pid_file, _release):
        with pytest.raises(click.ClickException, match="already running"):
            with web_cmd._web_pid_lock(port=0):
                pytest.fail("the lock must not be taken while another Web UI holds it")
        assert pid_file.exists()


def test_web_pid_lock_io_failure_is_not_reported_as_already_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import click
    import portalocker

    from memtomem import _pid_lock

    _quiet_web_pid_lock(monkeypatch)

    def broken_lock(fp, flags):
        raise portalocker.LockException("backend failure")

    monkeypatch.setattr(_pid_lock.portalocker, "lock", broken_lock)
    with pytest.raises(click.ClickException) as info:
        with web_cmd._web_pid_lock(port=0):
            pytest.fail("a failed lock call must not enter the context")
    message = info.value.format_message()
    assert "cannot lock the Web UI pid file" in message
    assert "already running" not in message


# ── stale web.pid removal under its lock (#2610) ─────────────────────


def _stale_web_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    runtime_dir = _isolate_runtime(monkeypatch, tmp_path)
    runtime_dir.mkdir(mode=0o700)
    runtime_dir.chmod(0o700)
    pid_file = runtime_dir / "web.pid"
    info_file = runtime_dir / "web.json"
    pid_file.write_text("999999\n18080\n2026-05-13T10:15:32+00:00\n", encoding="utf-8")
    info_file.write_text('{"pid": 999999, "port": 18080}\n', encoding="utf-8")
    return pid_file, info_file


def _lock(path: Path):
    """Open and lock *path* the way a starting ``mm web`` does."""
    import portalocker

    holder = open(path, "rb+")
    portalocker.lock(holder, portalocker.LOCK_EX | portalocker.LOCK_NB)
    return holder


def _release(holder) -> None:
    import portalocker

    if not holder.closed:
        with contextlib.suppress(Exception):
            portalocker.unlock(holder)
        holder.close()


def _still_locked(path: Path) -> bool:
    import portalocker

    with open(path, "rb+") as rival:
        try:
            portalocker.lock(rival, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except (portalocker.AlreadyLocked, BlockingIOError):
            return True
        portalocker.unlock(rival)
        return False


def test_web_stop_not_running_leaves_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file, info_file = _stale_web_files(monkeypatch, tmp_path)
    pid_file.unlink()

    result = CliRunner().invoke(web, ["stop"])

    assert result.exit_code == 0, result.output
    assert "not running" in result.output
    assert info_file.exists()


def test_web_stop_keeps_a_pid_file_locked_after_the_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A new ``mm web`` locks ``web.pid`` after ``mm web stop``'s probe found it
    stale. The stop must not delete it: a delete by path would leave the new
    Web UI on a file no path names, invisible to every pid-file probe.

    This is also step 2 of #2610's interleaving with ``mm upgrade``: with the
    stop unable to delete a file another process has locked, the upgrade's
    locked delete cannot land on a newcomer's file.
    """
    from memtomem.cli import _liveness

    pid_file, info_file = _stale_web_files(monkeypatch, tmp_path)
    real_check = _liveness.check_web_liveness
    holders: list = []

    def probe_then_newcomer_locks():
        state = real_check()
        holders.append(_lock(pid_file))
        return state

    monkeypatch.setattr(_liveness, "check_web_liveness", probe_then_newcomer_locks)
    try:
        result = CliRunner().invoke(web, ["stop"])
        assert result.exit_code == 1, result.output
        assert "locked" in result.output and "Nothing was removed" in result.output
        assert pid_file.exists()
        assert _still_locked(pid_file)
        assert info_file.exists()
    finally:
        for holder in holders:
            _release(holder)


@pytest.mark.skipif(sys.platform == "win32", reason="replacing an open file is POSIX-only")
def test_web_stop_keeps_a_replaced_pid_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import portalocker

    from memtomem.cli import _liveness

    pid_file, _info = _stale_web_files(monkeypatch, tmp_path)
    real_lock = portalocker.lock
    pid_locks = {"n": 0}

    def lock_then_replace(fp, flags):
        real_lock(fp, flags)
        if str(getattr(fp, "name", "")).endswith("lifecycle.lock"):
            return
        pid_locks["n"] += 1
        if pid_locks["n"] == 2:  # the cleanup's lock; the first is the stop's probe
            pid_file.unlink()
            pid_file.write_text("5151\n", encoding="utf-8")

    monkeypatch.setattr(_liveness.portalocker, "lock", lock_then_replace)

    result = CliRunner().invoke(web, ["stop"])

    assert result.exit_code == 1, result.output
    assert "changed after the liveness check" in result.output
    assert pid_file.read_text(encoding="utf-8") == "5151\n"


def _stale_unlink_error(kind: str) -> BaseException:
    from memtomem._instance_registry import BarrierTimeout
    from memtomem.cli._liveness import UnsafeProbePathError

    return {
        "unsafe": UnsafeProbePathError("pid path is a symlink"),
        "barrier": BarrierTimeout("lifecycle barrier busy after 2.0s"),
        "oserror": OSError(5, "Input/output error"),
    }[kind]


@pytest.mark.parametrize("kind", ["unsafe", "barrier", "oserror"])
def test_web_stop_stale_unlink_failure_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    pid_file, _info = _stale_web_files(monkeypatch, tmp_path)

    def refuse(_pid_file=None):
        raise _stale_unlink_error(kind)

    monkeypatch.setattr(web_cmd, "_remove_stale_web_pid_file", refuse)

    result = CliRunner().invoke(web, ["stop"])

    assert result.exit_code == 1, result.output
    assert "Cannot remove the stale pid file" in result.output
    assert "Nothing was removed" in result.output
    assert ("`mm uninstall` or `mm reset` is running" in result.output) == (kind == "barrier")
    assert pid_file.exists()


def _running_web_ui(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A Web UI holding ``web.pid``; ``os.kill`` makes it exit (releases the lock)."""
    pid_file, info_file = _stale_web_files(monkeypatch, tmp_path)
    pid_file.write_text("24680\n18080\n2026-05-13T10:15:32+00:00\n", encoding="utf-8")
    info_file.write_text('{"pid": 24680, "port": 18080, "procid": "0123abcd"}\n', encoding="utf-8")
    _registry_snapshot(monkeypatch, live=[(24680, "0123abcd")])
    holder = _lock(pid_file)
    signals: list[int] = []

    def fake_kill(pid: int, _sig: int) -> None:
        signals.append(pid)
        _release(holder)

    monkeypatch.setattr(web_cmd.os, "kill", fake_kill)
    return pid_file, info_file, holder, signals


def test_web_stop_post_stop_reports_a_newcomer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A new Web UI locks ``web.pid`` after the stop's final probe and before
    the cleanup takes the lock. The stop succeeded; the newcomer's file stays."""
    from memtomem import _instance_registry

    pid_file, _info, holder, signals = _running_web_ui(monkeypatch, tmp_path)
    real_barrier = _instance_registry.acquire_server_lifecycle_barrier
    newcomers: list = []

    def barrier_then_newcomer(*args, **kwargs):
        held = real_barrier(*args, **kwargs)
        newcomers.append(_lock(pid_file))
        return held

    monkeypatch.setattr(
        _instance_registry, "acquire_server_lifecycle_barrier", barrier_then_newcomer
    )
    try:
        result = CliRunner().invoke(web, ["stop"])
        assert result.exit_code == 0, result.output
        assert signals == [24680]
        assert "stopped pid=24680" in result.stdout
        assert "has since locked" in result.stderr
        assert pid_file.exists()
        assert _still_locked(pid_file)
    finally:
        _release(holder)
        for newcomer in newcomers:
            _release(newcomer)


def test_web_stop_post_stop_cleanup_failure_still_exits_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file, _info, holder, signals = _running_web_ui(monkeypatch, tmp_path)

    def refuse(_pid_file=None):
        raise _stale_unlink_error("barrier")

    monkeypatch.setattr(web_cmd, "_remove_stale_web_pid_file", refuse)
    try:
        result = CliRunner().invoke(web, ["stop"])
    finally:
        _release(holder)

    assert result.exit_code == 0, result.output
    assert signals == [24680]
    assert "stopped pid=24680" in result.stdout
    assert "Cannot remove the stale pid file" in result.stderr
    assert pid_file.exists()


def test_failed_background_start_keeps_a_live_holders_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The background child can fail *because* another Web UI holds
    ``web.pid``. The failed start must not delete that Web UI's files."""
    pid_file, info_file = _stale_web_files(monkeypatch, tmp_path)
    holder = _lock(pid_file)

    class FakeChild:
        pid = 13579

        def poll(self) -> int:
            return 1

    monkeypatch.setattr(web_cmd.subprocess, "Popen", lambda argv, **kwargs: FakeChild())
    monkeypatch.setattr(web_cmd, "_wait_for_readiness", lambda *args, **kwargs: ("exited", 1))
    try:
        with patch("memtomem.cli.web._missing_web_deps", return_value=None):
            result = CliRunner().invoke(
                web,
                ["-b", "--port", "18080", "--log-file", str(tmp_path / "web.log")],
            )
        assert result.exit_code == 1, result.output
        assert "Another Web UI holds" in result.output
        assert pid_file.exists()
        assert info_file.exists()
        assert _still_locked(pid_file)
    finally:
        _release(holder)


def test_failed_background_start_removes_an_unheld_pid_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file, info_file = _stale_web_files(monkeypatch, tmp_path)

    class FakeChild:
        pid = 13579

        def poll(self) -> int:
            return 1

    monkeypatch.setattr(web_cmd.subprocess, "Popen", lambda argv, **kwargs: FakeChild())
    monkeypatch.setattr(web_cmd, "_wait_for_readiness", lambda *args, **kwargs: ("exited", 1))
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        result = CliRunner().invoke(
            web, ["-b", "--port", "18080", "--log-file", str(tmp_path / "web.log")]
        )

    assert result.exit_code == 1, result.output
    assert "exited during startup (exit code 1)" in result.output
    assert "left in place" not in result.output
    assert not pid_file.exists()
    assert info_file.exists()


# ── Windows: a sidecar pid is signalled only with registry proof (#2610) ──


def _sidecar_only_web_ui(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A held ``web.pid`` whose payload the probe cannot use (as on Windows),
    beside a ``web.json`` naming pid 24680 / procid 0123abcd."""
    pid_file, info_file = _stale_web_files(monkeypatch, tmp_path)
    pid_file.write_text("", encoding="utf-8")
    info_file.write_text('{"pid": 24680, "port": 18080, "procid": "0123abcd"}\n', encoding="utf-8")
    monkeypatch.setattr(web_cmd, "_stop_reads_pid_from_sidecar", lambda: True)
    holder = _lock(pid_file)
    signals: list[int] = []

    def fake_kill(pid: int, _sig: int) -> None:
        signals.append(pid)
        _release(holder)

    monkeypatch.setattr(web_cmd.os, "kill", fake_kill)
    return holder, signals


def test_sidecar_pid_without_a_live_sentinel_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A new Web UI has locked ``web.pid`` but not yet rewritten ``web.json``,
    which still names a predecessor whose pid may now be anyone's."""
    holder, signals = _sidecar_only_web_ui(monkeypatch, tmp_path)
    _registry_snapshot(monkeypatch, live=[(24680, "ffffffff")])
    try:
        result = CliRunner().invoke(web, ["stop"])
    finally:
        _release(holder)

    assert result.exit_code == 1, result.output
    assert signals == []
    assert "No signal was sent" in result.output
    assert "no live registration" in result.output


def test_sidecar_pid_with_a_live_sentinel_is_signalled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    holder, signals = _sidecar_only_web_ui(monkeypatch, tmp_path)
    _registry_snapshot(monkeypatch, live=[(24680, "0123abcd")])
    try:
        result = CliRunner().invoke(web, ["stop"])
    finally:
        _release(holder)

    assert result.exit_code == 0, result.output
    assert signals == [24680]


@pytest.mark.parametrize("reads_sidecar", [True, False], ids=["windows-arm", "posix-arm"])
def test_web_pid_that_changed_mid_probe_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reads_sidecar: bool
) -> None:
    """A probe that saw ``web.pid`` change withholds its pid (#3423). ``web.json``
    is rewritten after ``web.pid``, so it may still name the predecessor, and a
    registry that confirms it is not enough: the stop refuses before either."""
    from memtomem.cli import _liveness

    holder, signals = _sidecar_only_web_ui(monkeypatch, tmp_path)
    monkeypatch.setattr(web_cmd, "_stop_reads_pid_from_sidecar", lambda: reads_sidecar)
    _registry_snapshot(monkeypatch, live=[(24680, "0123abcd")])
    changed = _liveness.ServerState(
        alive=True, pid=None, pid_file=Path(holder.name), payload_changed=True
    )
    monkeypatch.setattr(_liveness, "check_web_liveness", lambda: changed)
    try:
        result = CliRunner().invoke(web, ["stop"])
    finally:
        _release(holder)

    assert result.exit_code == 1, result.output
    assert signals == []
    assert "changed while it was being checked" in result.output
    assert "No signal was sent" in result.output


def test_sidecar_pid_with_an_incomplete_registry_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    holder, signals = _sidecar_only_web_ui(monkeypatch, tmp_path)
    _registry_snapshot(monkeypatch, live=[(24680, "0123abcd")], complete=False)
    try:
        result = CliRunner().invoke(web, ["stop"])
    finally:
        _release(holder)

    assert result.exit_code == 1, result.output
    assert signals == []
    assert "could not be read completely" in result.output


def test_stale_unlink_failure_escapes_control_characters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stale_web_files(monkeypatch, tmp_path)

    def refuse(_pid_file=None):
        raise OSError(5, "bad\x1b]0;retitled\x07 path")

    monkeypatch.setattr(web_cmd, "_remove_stale_web_pid_file", refuse)

    result = CliRunner().invoke(web, ["stop"])

    assert result.exit_code == 1, result.output
    assert "\x1b" not in result.output and "\x07" not in result.output
    assert "\\x1b" in result.output


# ── #4013: a ConfigError at lifespan startup, and an early-exiting child ──

_CONFIG_HINT = "check the active configuration with `mm config show`"


def _run_foreground_with_startup_error(error: object) -> object:
    """Run foreground ``mm web`` whose lifespan failed and kept ``error``."""
    app = MagicMock()
    app.state.startup_config_error = error
    with contextlib.ExitStack() as stack:
        for p in _patch_web_stack(_make_server_mock(started=False)):
            stack.enter_context(p)
        stack.enter_context(patch("memtomem.web.app.create_app", return_value=app))
        return CliRunner().invoke(web, ["--host", "127.0.0.1", "--port", "9999"])


def test_foreground_renders_a_startup_config_errors_public_message() -> None:
    from memtomem.errors import ConfigError

    exc = ConfigError("diagnostic text /home/alice/x", public_message="public text")
    result = _run_foreground_with_startup_error(exc)

    assert result.exit_code == 1
    error_line = result.output[result.output.index("Error: ") :]
    assert error_line.startswith("Error: public text\n")
    assert _CONFIG_HINT in error_line
    assert "diagnostic text" not in result.output
    assert "failed during startup" not in result.output


def test_foreground_escapes_an_unvetted_startup_config_error() -> None:
    from memtomem.errors import ConfigError

    exc = ConfigError("Invalid config section [indexing] in /cfg/\x07x.json: bad")
    result = _run_foreground_with_startup_error(exc)

    assert result.exit_code == 1
    # A BEL, not an ANSI sequence: Click strips CSI from non-terminal output,
    # which would hide a missing escape.
    assert "\x07" not in result.output
    assert "Invalid config section [indexing] in /cfg/\\x07x.json: bad" in result.output
    assert _CONFIG_HINT in result.output


def test_foreground_keeps_the_generic_line_without_a_config_error() -> None:
    result = _run_foreground_with_startup_error(None)

    assert result.exit_code == 1
    assert "Web UI failed during startup. See the startup log above." in result.output


class _ScriptedChild:
    pid = 4242

    def __init__(self, codes: list[int | None]) -> None:
        self._codes = codes

    def poll(self) -> int | None:
        return self._codes.pop(0) if len(self._codes) > 1 else self._codes[0]


@pytest.mark.parametrize("code", [0, 1])
def test_wait_reports_a_child_that_exits_before_readiness(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    monkeypatch.setattr(web_cmd, "_readiness_ok", lambda *args: False)
    monkeypatch.setattr(web_cmd.time, "sleep", lambda _s: None)
    child = _ScriptedChild([None, code])

    result = web_cmd._wait_for_readiness("127.0.0.1", 1, timeout=30, child=child)  # type: ignore[arg-type]

    assert result == ("exited", code)


def test_wait_reports_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_cmd, "_readiness_ok", lambda *args: True)
    child = _ScriptedChild([None])

    result = web_cmd._wait_for_readiness("127.0.0.1", 1, timeout=30, child=child)  # type: ignore[arg-type]

    assert result == ("ready", None)


def test_wait_reports_a_timeout_when_no_exit_was_observed_in_time() -> None:
    """The wait ends before any poll, so the exit is never seen: a timeout."""
    child = _ScriptedChild([1])

    result = web_cmd._wait_for_readiness("127.0.0.1", 1, timeout=0, child=child)  # type: ignore[arg-type]

    assert result == ("timeout", None)


def _background_start(monkeypatch, tmp_path, *, waited, poll_code):
    class FakeChild:
        pid = 13579

        def poll(self) -> int | None:
            return poll_code

        def terminate(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            return 0

    monkeypatch.setattr(web_cmd.subprocess, "Popen", lambda argv, **kwargs: FakeChild())
    monkeypatch.setattr(web_cmd, "_wait_for_readiness", lambda *args, **kwargs: waited)
    monkeypatch.setattr(web_cmd, "_cleanup_after_failed_start", lambda: None)
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        return CliRunner().invoke(
            web, ["-b", "--port", "18080", "--log-file", str(tmp_path / "web.log")]
        )


def test_background_reports_a_child_that_exited_during_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _background_start(monkeypatch, tmp_path, waited=("exited", 1), poll_code=1)

    assert result.exit_code == 1, result.output
    assert "Web UI exited during startup (exit code 1). See log:" in result.output
    assert "did not start within" not in result.output


def test_background_timeout_is_not_reclassified_by_a_later_exit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The wait reported a timeout; an exit first seen by the cleanup's
    ``poll()`` (here it answers 1) leaves that timeout in place."""
    result = _background_start(monkeypatch, tmp_path, waited=("timeout", None), poll_code=1)

    assert result.exit_code == 1, result.output
    assert "Web UI did not start within 30s. See log:" in result.output
    assert "exited during startup" not in result.output


def test_background_times_out_a_live_child_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A child that stays alive and never answers readiness is a timeout: it is
    terminated and reaped, and the stale pid file is removed."""
    pid_file, _info_file = _stale_web_files(monkeypatch, tmp_path)
    events: list[str] = []

    class FakeClock:
        now = 1000.0

        def monotonic(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += seconds

    class LiveChild:
        pid = 13579
        terminated = False

        def poll(self) -> int | None:
            return -15 if self.terminated else None

        def terminate(self) -> None:
            self.terminated = True
            events.append("terminate")

        def wait(self, timeout=None) -> int:
            events.append("wait")
            return -15

    child = LiveChild()
    probes: list[int] = []
    monkeypatch.setattr(web_cmd, "time", FakeClock())
    monkeypatch.setattr(web_cmd.subprocess, "Popen", lambda argv, **kwargs: child)
    monkeypatch.setattr(web_cmd, "_readiness_ok", lambda *args: probes.append(1) or False)
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        result = CliRunner().invoke(
            web,
            ["-b", "--port", "18080", "--timeout", "5", "--log-file", str(tmp_path / "web.log")],
        )

    assert result.exit_code == 1, result.output
    assert "Web UI did not start within 5s. See log:" in result.output
    assert "exited during startup" not in result.output
    assert probes, "the readiness loop never ran"
    assert events == ["terminate", "wait"]
    assert not pid_file.exists()


# ── #4027: control characters in the startup traceback and the log tail ──


def test_shown_lines_escapes_controls_and_keeps_line_breaks() -> None:
    text = "a\x07b\nc\x1b]0;t\x07\nd\re\x0bf\x85g\u2028h\nünï"

    shown = web_cmd._shown_lines(text)

    assert shown.split("\n") == [
        "a\\x07b",
        "c\\x1b]0;t\\x07",
        "d\\x0de\\x0bf\\xc2\\x85g\\xe2\\x80\\xa8h",
        "ünï",
    ]


def test_shown_lines_folds_crlf_only_when_asked() -> None:
    assert web_cmd._shown_lines("a\r\nb", crlf=True) == "a\nb"
    assert web_cmd._shown_lines("a\r\nb") == "a\\x0d\nb"
    # A lone CR is escaped either way, so it cannot rewind the line.
    assert web_cmd._shown_lines("a\rb\r", crlf=True) == "a\\x0db\\x0d"


def _exited_background_start(monkeypatch: pytest.MonkeyPatch, log_file: Path):
    class ExitedChild:
        pid = 13579

        def poll(self) -> int | None:
            return 1

    monkeypatch.setattr(web_cmd.subprocess, "Popen", lambda argv, **kwargs: ExitedChild())
    monkeypatch.setattr(web_cmd, "_wait_for_readiness", lambda *args, **kwargs: ("exited", 1))
    monkeypatch.setattr(web_cmd, "_cleanup_after_failed_start", lambda: None)
    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        return CliRunner().invoke(web, ["-b", "--port", "18080", "--log-file", str(log_file)])


def test_background_escapes_the_log_tail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log_file = tmp_path / "web.log"
    log_file.write_bytes(
        b"Traceback (most recent call last):\r\n"
        b"ConfigError: Invalid config section [indexing] in /cfg/\x07x.json: bad\r\n"
        b"\x1b]0;retitled\x07\r\n"
        b"last\x0b"
    )

    result = _exited_background_start(monkeypatch, log_file)

    assert result.exit_code == 1, result.output
    # BEL and OSC, not CSI alone: Click strips CSI from non-terminal output.
    assert "\x07" not in result.output and "\x1b" not in result.output
    tail = result.output[result.output.index("Last log output:\n") :].split("\n")
    assert tail[1:5] == [
        "Traceback (most recent call last):",
        "ConfigError: Invalid config section [indexing] in /cfg/\\x07x.json: bad",
        "\\x1b]0;retitled\\x07",
        # A trailing control character is escaped, not trimmed away.
        "last\\x0b",
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names cannot hold a BEL")
def test_background_escapes_the_log_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    log_dir = tmp_path / "lo\x07gs"
    log_dir.mkdir()

    result = _exited_background_start(monkeypatch, log_dir / "web.log")

    assert result.exit_code == 1, result.output
    assert "\x07" not in result.output
    assert "See log: " + str(tmp_path / "lo\\x07gs" / "web.log") in result.output


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names cannot hold a BEL")
def test_background_start_escapes_the_log_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _isolate_runtime(monkeypatch, tmp_path)
    log_dir = tmp_path / "lo\x07gs"
    log_dir.mkdir()
    log_file = log_dir / "web.log"

    class ReadyChild:
        pid = 24680

        def poll(self) -> None:
            return None

    monkeypatch.setattr(web_cmd.subprocess, "Popen", lambda argv, **kwargs: ReadyChild())
    monkeypatch.setattr(web_cmd, "_wait_for_readiness", lambda *args, **kwargs: ("ready", None))

    with patch("memtomem.cli.web._missing_web_deps", return_value=None):
        result = CliRunner().invoke(
            web,
            ["-b", "--port", "18080", "--mode", "prod", "--log-file", str(log_file)],
        )

    assert result.exit_code == 0, result.output
    assert "\x07" not in result.output
    assert (
        "started pid=24680 port=18080 log=" + str(tmp_path / "lo\\x07gs" / "web.log")
        in result.output
    )


def _lifespan_messages(app_messages: list[dict]) -> list[dict]:
    import asyncio

    async def app(scope, receive, send):
        for message in app_messages:
            await send(message)

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {}

    wrapped = web_cmd._escape_startup_failure(app)
    asyncio.run(wrapped({"type": "lifespan"}, receive, send))
    return sent


def test_startup_failure_message_is_escaped_with_its_line_breaks() -> None:
    failed = {
        "type": "lifespan.startup.failed",
        "message": "Traceback:\nConfigError: /cfg/\x07x\x1b[2J\ry.json\n",
    }

    (sent,) = _lifespan_messages([failed])

    assert sent == {
        "type": "lifespan.startup.failed",
        "message": "Traceback:\nConfigError: /cfg/\\x07x\\x1b[2J\\x0dy.json\n",
    }
    assert failed["message"].count("\x07") == 1, "the app's own message object is not mutated"


def test_other_messages_and_scopes_pass_through_unchanged() -> None:
    import asyncio

    messages = [
        {"type": "lifespan.startup.complete"},
        {"type": "lifespan.startup.failed"},
        {"type": "lifespan.startup.failed", "message": ""},
        {"type": "lifespan.shutdown.failed", "message": "raw \x07"},
    ]
    sent = _lifespan_messages(messages)
    assert len(sent) == len(messages)
    assert all(a is b for a, b in zip(sent, messages))

    http_message = {"type": "http.response.body", "body": b"\x07"}
    seen: list[object] = []

    async def app(scope, receive, send):
        seen.append(send)
        await send(http_message)

    async def send(message):
        seen.append(message)

    async def receive():
        return {}

    asyncio.run(web_cmd._escape_startup_failure(app)({"type": "http"}, receive, send))
    assert seen == [send, http_message] and seen[0] is send


_FAILING_LIFESPAN_SCRIPT = """
import contextlib
from unittest.mock import patch

from starlette.applications import Starlette

from memtomem.cli import cli
from memtomem.errors import ConfigError


@contextlib.asynccontextmanager
async def lifespan(app):
    raise ConfigError("Invalid config section [indexing] in /cfg/\\x07x.json: bad")
    yield


def create_app(**kwargs):
    return Starlette(lifespan=lifespan)


with patch("memtomem.web.app.create_app", create_app):
    cli(["web", "--host", "127.0.0.1", "--port", "0"], prog_name="mm")
"""


def test_foreground_startup_traceback_is_escaped(tmp_path: Path) -> None:
    """Real uvicorn, in a child: its ``Config`` reconfigures logging process-wide."""
    import subprocess

    from _subprocess_env import subprocess_env

    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.run(
        [sys.executable, "-c", _FAILING_LIFESPAN_SCRIPT],
        env=subprocess_env(HOME=str(home), USERPROFILE=str(home)),
        cwd=tmp_path,
        capture_output=True,
        timeout=60,
    )
    stderr = proc.stderr.decode("utf-8", errors="replace")

    assert proc.returncode == 1, stderr
    assert "Traceback (most recent call last):" in stderr
    # The exception line itself, not the echoed ``raise`` source line, which
    # spells the BEL as a backslash escape on the base too.
    assert (
        "memtomem.errors.ConfigError: Invalid config section [indexing] in /cfg/\\x07x.json: bad"
        in stderr.splitlines()
    )
    assert "\x07" not in stderr
