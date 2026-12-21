"""memtomem web — launch the Web UI server."""

from __future__ import annotations

import atexit
import contextlib
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Literal, cast

import click

from memtomem._process_probe import probe_pid

if TYPE_CHECKING:
    from memtomem._instance_registry import RegistrySnapshot
    from memtomem.cli._liveness import ServerState, StalePidUnlink


_WEB_MODE_CHOICES = ("prod", "dev")
_LOOPBACK_BINDS = {"127.0.0.1", "::1", "localhost"}
_WEB_INFO_NAME = "web.json"
# ``procid`` in ``web.json`` is the instance registry's per-process identity
# (``_instance_registry.current_process_id``): 8 lowercase hex characters.
_PROCID_CHARS = frozenset("0123456789abcdef")
_ResolvedMode = Literal["prod", "dev"]


@dataclass(frozen=True)
class _WebRunConfig:
    host: str
    port: int
    open_browser: bool
    timeout: int
    mode: str | None
    dev_flag: bool
    allow_remote_ui: bool
    trusted_origins: tuple[str, ...]
    trusted_hosts: tuple[str, ...]


@dataclass(frozen=True)
class _WebMetadata:
    pid: int | None = None
    port: int | None = None
    started: str | None = None
    procid: str | None = None
    # The writer's OS start token (#3490); ``None`` from a Web UI that predates it.
    birth: str | None = None


def _missing_web_deps() -> str | None:
    """Return the name of the first missing web-UI dependency, or None if all
    required packages are importable. Kept private so the wizard can reuse it.

    Uses ``importlib.util.find_spec`` so the probe is cheap (no module init
    side-effects) and matches the semantic the wizard's
    ``_check_extras`` uses — both sites now answer the
    "is the package installed" question the same way (#363 Phase 3,
    eliminates the historical ``__import__`` vs ``find_spec`` split)."""
    from importlib.util import find_spec

    for mod in ("fastapi", "uvicorn"):
        try:
            present = find_spec(mod) is not None
        except (ImportError, ValueError):
            present = False
        if not present:
            return mod
    return None


def _web_install_hint() -> str:
    """Return the recommended install command for the `[web]` extra. Used by
    both `mm web` errors and the `mm init` wizard's Next Steps section."""
    return 'uv tool install --reinstall "memtomem[web]"'


def _web_pid_file() -> Path:
    from memtomem._runtime_paths import web_pid_path

    return web_pid_path()


def _default_web_log_path() -> Path:
    return Path.home() / ".memtomem" / "logs" / "web.log"


def _write_web_metadata(
    pid_path: Path, pid_file: object, *, pid: int, port: int, started: str
) -> None:
    from memtomem._process_birth import process_birth

    # The OS start token ``mm web stop`` checks before it signals this pid (#3490).
    birth = process_birth(pid) or ""
    payload = f"{pid}\n{port}\n{started}\n{birth}\n"
    pid_file.seek(0)  # type: ignore[attr-defined]
    pid_file.truncate()  # type: ignore[attr-defined]
    pid_file.write(payload)  # type: ignore[attr-defined]
    pid_file.flush()  # type: ignore[attr-defined]
    os.fsync(pid_file.fileno())  # type: ignore[attr-defined]

    from memtomem._instance_registry import current_process_id

    info_file = pid_path.with_name(_WEB_INFO_NAME)
    # ``procid`` ties this pid file to the registry sentinel the lifespan
    # publishes from this same process (#2574), so ``mm upgrade`` and
    # ``mem_status`` can tell the Web UI's registration from a server's
    # without trusting a pid alone. An extra key: older readers ignore it.
    info_payload = {
        "pid": pid,
        "port": port,
        "started": started,
        "procid": current_process_id(),
        "birth": birth or None,
    }
    info_file.write_text(json.dumps(info_payload, sort_keys=True) + "\n", encoding="utf-8")


def _read_web_metadata(pid_file: Path | None = None) -> _WebMetadata:
    """Read only the bounded sidecar fallback.

    PID-file metadata comes from the verified liveness probe; reopening the
    pid path here would split the bytes from the lock and identity checks.
    """
    from memtomem.cli._liveness import _read_bounded_regular_file

    info_file = (pid_file or _web_pid_file()).with_name(_WEB_INFO_NAME)
    raw = _read_bounded_regular_file(info_file)
    if raw is None:
        return _WebMetadata()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        # ``json.JSONDecodeError`` is a ``ValueError``; deep nesting raises ``RecursionError``.
        return _WebMetadata()
    if not isinstance(data, dict):
        return _WebMetadata()
    pid = data.get("pid")
    port = data.get("port")
    procid = data.get("procid")
    birth = data.get("birth")
    return _WebMetadata(
        pid=pid if isinstance(pid, int) else None,
        port=port if isinstance(port, int) else None,
        started=data.get("started") if isinstance(data.get("started"), str) else None,
        procid=procid if _is_procid(procid) else None,
        birth=birth if isinstance(birth, str) and birth else None,
    )


def _is_procid(value: object) -> bool:
    return isinstance(value, str) and len(value) == 8 and set(value) <= _PROCID_CHARS


def verified_web_identity(state: ServerState) -> tuple[int, str] | None:
    """Return the live Web UI's registry identity ``(pid, procid)``, or ``None``.

    ``state`` is a :func:`~memtomem.cli._liveness.check_web_liveness` result.
    The held ``web.pid`` lock proves a Web UI is running; ``web.json`` beside it
    names the process. When the locked payload was readable its pid must agree
    with the sidecar. Windows cannot read a live locked ``web.pid``
    (``pid=None``), so there the sidecar's pid stands alone.

    This is a claim, not a proof: callers must only honour it when a *live*
    registry sentinel carries the same ``(pid, procid)``. A stale sidecar from
    an exited Web UI names a random procid that no live sentinel has, so
    matching keeps every unproven case attributed to nobody (#2574).

    A probe that saw the payload change (``payload_changed``) withholds its
    pid, so the sidecar cannot be checked against it and is not used (#3423).
    """
    if not _identity_eligible(state):
        return None
    # Read only for a state that could use it: a stale sidecar is not parsed at all.
    return _web_identity_from(state, _read_web_metadata(state.pid_file))


def _identity_eligible(state: ServerState) -> bool:
    return (
        state.alive
        and state.probe_error is None
        and state.pid_file is not None
        and not state.payload_changed
    )


def _web_identity_from(state: ServerState, metadata: _WebMetadata) -> tuple[int, str] | None:
    """:func:`verified_web_identity` for a ``web.json`` record the caller already read.

    ``mm web stop`` takes both the identity and the start token from that one record,
    so they cannot come from two different writers. It reads the sidecar again only to
    check that the record still stands (:func:`_record_still_names`), never to take a
    pid or token from it.
    """
    if not _identity_eligible(state):
        return None
    # ``type() is int``: JSON ``true`` parses as a ``bool``, an ``int`` equal to 1.
    if type(metadata.pid) is not int or metadata.pid <= 0 or metadata.procid is None:
        return None
    if state.pid is not None and state.pid != metadata.pid:
        return None
    return metadata.pid, metadata.procid


def _cleanup_web_files(pid_file: Path, lock_fp: object | None) -> None:
    info_file = pid_file.with_name(_WEB_INFO_NAME)
    # Sidecar first, on every platform, while the lock is still held: once the
    # lock is gone a replacement can lock ``web.pid`` and write its own
    # sidecar, which this exit must not delete (#2574 on POSIX, #2610 on
    # Windows — that sidecar is how the replacement's registration is
    # attributed, and ``mm web`` itself never deletes it).
    with contextlib.suppress(OSError):
        info_file.unlink(missing_ok=True)
    if lock_fp is not None:
        # Empty the pid file while the lock is still held. On Windows it is closed
        # before it can be deleted, and a replacement can lock it in between; a probe
        # that read this exiting process's pid and start token then would find a live
        # process that matches them, and signal it instead of the holder (#3490).
        with contextlib.suppress(OSError, ValueError):
            lock_fp.seek(0)  # type: ignore[attr-defined]
            lock_fp.truncate()  # type: ignore[attr-defined]
            lock_fp.flush()  # type: ignore[attr-defined]
    if os.name == "nt":
        # NTFS refuses to delete a file with an open handle, so close first. A
        # replacement that opens ``web.pid`` in between keeps it: the delete
        # then fails with a sharing violation and is ignored.
        if lock_fp is not None:
            with contextlib.suppress(OSError):
                lock_fp.close()  # type: ignore[attr-defined]
        with contextlib.suppress(OSError):
            pid_file.unlink(missing_ok=True)
    else:
        with contextlib.suppress(OSError):
            pid_file.unlink(missing_ok=True)
        if lock_fp is not None:
            with contextlib.suppress(OSError):
                lock_fp.close()  # type: ignore[attr-defined]


@contextlib.contextmanager
def _web_pid_lock(port: int) -> Iterator[None]:
    from memtomem._pid_lock import lock_pid_file
    from memtomem._runtime_paths import ensure_runtime_dir

    pid_file = ensure_runtime_dir() / "web.pid"
    # Waits out a liveness probe's brief hold and re-opens a file deleted
    # between the open and the lock (#2611). Only a holder that outlasts the
    # retry budget reads as a running Web UI; a lock-call I/O failure is
    # reported as itself, not as "already running".
    try:
        lock_fp = lock_pid_file(pid_file, label="web pid")
    except OSError as exc:
        raise click.ClickException(f"cannot lock the Web UI pid file {pid_file}: {exc}") from exc
    if lock_fp is None:
        raise click.ClickException(f"memtomem Web UI is already running (pid file: {pid_file})")

    started = datetime.now(UTC).isoformat()
    _write_web_metadata(pid_file, lock_fp, pid=os.getpid(), port=port, started=started)

    cleaned = False
    old_sigterm = None

    def _cleanup() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        _cleanup_web_files(pid_file, lock_fp)

    def _handle_sigterm(_signum: int, _frame: object) -> None:
        _cleanup()
        os._exit(0)

    if os.name != "nt":
        old_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _handle_sigterm)
    atexit.register(_cleanup)

    try:
        yield
    finally:
        if os.name != "nt" and old_sigterm is not None:
            with contextlib.suppress(ValueError):
                signal.signal(signal.SIGTERM, old_sigterm)
        _cleanup()


def _check_web_deps() -> None:
    missing = _missing_web_deps()
    if missing is not None:
        click.secho(
            f"Error: Web UI requires the [web] extra (missing: {missing}).",
            fg="red",
        )
        click.echo(
            "The base install does not include web dependencies."
            " To add them, reinstall with the [web] extra:"
        )
        click.echo(f"  {_web_install_hint()}")
        click.echo('  Or, if using pip: pip install "memtomem[web]"')
        raise SystemExit(1)


def _resolve_mode(mode: str | None, dev_flag: bool) -> _ResolvedMode:
    if mode is not None and dev_flag:
        raise click.UsageError("--mode and --dev are mutually exclusive")

    from memtomem.web.app import WebMode, resolve_web_mode_from_env

    resolved_mode: WebMode
    if dev_flag:
        resolved_mode = "dev"
    elif mode is not None:
        resolved_mode = cast(_ResolvedMode, mode.lower())
    else:
        try:
            resolved_mode = resolve_web_mode_from_env(strict=True)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="MEMTOMEM_WEB__MODE") from exc
    return resolved_mode


def _validate_bind(host: str, allow_remote_ui: bool) -> None:
    bind_is_loopback = host in _LOOPBACK_BINDS
    if bind_is_loopback or allow_remote_ui:
        return
    raise click.UsageError(
        f"--host {host} exposes the Web UI off-loopback. Pass "
        "--allow-remote-ui to acknowledge, paired with --trusted-origin "
        "and --trusted-host so the CSRF/Origin/Host allow-list covers "
        "the remote shape. See https://github.com/memtomem/memtomem/issues/787 ."
    )


def _run_foreground(config: _WebRunConfig) -> None:
    """Launch the memtomem Web UI (FastAPI + SPA)."""
    _check_web_deps()
    resolved_mode = _resolve_mode(config.mode, config.dev_flag)
    _validate_bind(config.host, config.allow_remote_ui)

    import asyncio
    import uvicorn

    from memtomem.server.lifespan import _setup_logging
    from memtomem.web.app import _lifespan, create_app

    # Same handler setup as the MCP server, so ``MEMTOMEM_LOG_LEVEL`` /
    # ``MEMTOMEM_LOG_FORMAT`` apply to ``mm web`` too. Without it, memtomem's
    # own records below WARNING (``web.request`` 4xx lines, CSRF audit lines)
    # reach no handler at all.
    _setup_logging()

    click.echo(
        f"Starting memtomem Web UI at http://{config.host}:{config.port} (mode={resolved_mode})"
    )

    async def after_started(
        server: uvicorn.Server,
        serve_task: asyncio.Task[None],
        timeout: float,
    ) -> None:
        if not config.open_browser:
            return

        if timeout == 0:
            click.secho(
                "Warning: No timeout for Web opening (timeout is set to 0).",
                fg="yellow",
            )
            deadline = float("inf")
        else:
            deadline = time.monotonic() + timeout
        while not server.started:
            if serve_task.done():
                return
            if time.monotonic() >= deadline:
                click.secho(
                    "Warning: Web server did not start within the timeout period; not opening browser.",
                    fg="yellow",
                )
                return
            await asyncio.sleep(0.1)
        while not await asyncio.to_thread(_readiness_ok, config.host, config.port):
            if serve_task.done() or time.monotonic() >= deadline:
                click.secho(
                    "Warning: Web backend did not become ready; not opening browser.",
                    fg="yellow",
                )
                return
            await asyncio.sleep(0.1)
        import webbrowser

        webbrowser.open(f"http://{config.host}:{config.port}")

    async def start_server() -> None:
        app_instance = create_app(lifespan=_lifespan, mode=resolved_mode)
        # Push the operator-supplied allow-lists into the app state so
        # ``CSRFGuardMiddleware`` (RFC #787) can read them. Done here
        # rather than via env vars so the CLI surface stays the
        # source-of-truth and the app factory keeps being usable
        # standalone (tests, asgi mounts) with the safe defaults.
        if config.trusted_origins:
            app_instance.state.csrf_trusted_origins = frozenset(config.trusted_origins)
        if config.trusted_hosts:
            app_instance.state.csrf_trusted_hosts = frozenset(config.trusted_hosts)
        web_config = uvicorn.Config(
            _escape_startup_failure(app_instance),
            host=config.host,
            port=config.port,
        )
        web_server = uvicorn.Server(web_config)

        serve_task = asyncio.create_task(web_server.serve())
        opener_task = asyncio.create_task(
            after_started(web_server, serve_task, timeout=float(config.timeout))
        )
        await asyncio.gather(serve_task, opener_task)
        if not web_server.started:
            raise _startup_failure(app_instance)

    with _web_pid_lock(config.port):
        asyncio.run(start_server())


def _escape_startup_failure(app: Any) -> Any:
    """Wrap *app* so a lifespan startup failure reaches uvicorn's log escaped (#4027).

    Starlette sends ``lifespan.startup.failed`` with the formatted traceback as its
    ``message``, and uvicorn logs that text as is. The traceback carries the
    exception's text, which can hold a configured path with control characters.
    Only that message is replaced, by a copy with control characters escaped and
    line breaks kept; every other message and scope passes through unchanged.
    """

    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "lifespan":
            await app(scope, receive, send)
            return

        async def escaping_send(message: Any) -> None:
            text = message.get("message")
            if message["type"] == "lifespan.startup.failed" and isinstance(text, str) and text:
                message = {**message, "message": _shown_lines(text)}
            await send(message)

        await app(scope, receive, escaping_send)

    return wrapped


def _startup_failure(app_instance: Any) -> click.ClickException:
    """The error a foreground ``mm web`` ends with when its lifespan failed (#4013).

    For a ``ConfigError`` the lifespan kept, the message is its public message
    when it has one, otherwise its text with control characters escaped. The
    configuration hint other commands print follows it. Any other failure keeps
    the generic line; uvicorn has already logged it above.
    """
    from memtomem.cli._errors import _hint_for
    from memtomem.errors import ConfigError

    exc = getattr(app_instance.state, "startup_config_error", None)
    if not isinstance(exc, ConfigError):
        return click.ClickException("Web UI failed during startup. See the startup log above.")
    message = exc.public_message or _shown(exc)
    return click.ClickException(f"{message}\n  Hint: {_hint_for(exc)}")


def _connect_host(host: str) -> str:
    if host in {"0.0.0.0", ""}:
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


def _pick_free_port(host: str) -> int:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    bind_host = "::1" if host == "::" else _connect_host(host)
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((bind_host, 0))
        return int(sock.getsockname()[1])


def _wait_for_tcp(host: str, port: int, *, timeout: float, child: subprocess.Popen[bytes]) -> bool:
    deadline = time.monotonic() + timeout
    connect_host = _connect_host(host)
    while time.monotonic() < deadline:
        if child.poll() is not None:
            return False
        try:
            with socket.create_connection((connect_host, port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _readiness_ok(host: str, port: int) -> bool:
    conn = http.client.HTTPConnection(_connect_host(host), port, timeout=0.5)
    try:
        conn.request("GET", "/api/readiness")
        response = conn.getresponse()
        response.read()
        return response.status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


_StartupWait = tuple[Literal["ready", "exited", "timeout"], int | None]


def _wait_for_readiness(
    host: str,
    port: int,
    *,
    timeout: float,
    child: subprocess.Popen[bytes],
) -> _StartupWait:
    """Wait for the background child to answer readiness.

    Returns ``("ready", None)``, ``("exited", code)`` when one of this loop's
    own ``poll()`` calls saw the child exit, or ``("timeout", None)`` once the
    loop has ended without seeing one, whatever a later ``poll()`` says
    (#4013). The clock is read before each poll, so a poll delayed past the
    deadline can still report an exit; that exit is real, and it is reported.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = child.poll()
        if code is not None:
            return ("exited", code)
        if _readiness_ok(host, port):
            return ("ready", None)
        time.sleep(0.1)
    return ("timeout", None)


def _tail_file(path: Path, *, limit: int = 4000) -> str:
    try:
        with path.open("rb") as fp:
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            fp.seek(max(0, size - limit), os.SEEK_SET)
            return fp.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _child_argv(config: _WebRunConfig) -> list[str]:
    argv = [
        sys.executable,
        "-c",
        "from memtomem.cli import cli; cli()",
        "web",
        "--_internal-foreground",
        "--host",
        config.host,
        "--port",
        str(config.port),
        "--timeout",
        str(config.timeout),
        "--mode",
        _resolve_mode(config.mode, config.dev_flag),
    ]
    if config.allow_remote_ui:
        argv.append("--allow-remote-ui")
    for origin in config.trusted_origins:
        argv.extend(["--trusted-origin", origin])
    for trusted_host in config.trusted_hosts:
        argv.extend(["--trusted-host", trusted_host])
    return argv


def _spawn_background(config: _WebRunConfig, log_file: Path | None) -> None:
    _check_web_deps()
    _validate_bind(config.host, config.allow_remote_ui)

    port = _pick_free_port(config.host) if config.port == 0 else config.port
    child_config = _WebRunConfig(
        host=config.host,
        port=port,
        open_browser=False,
        timeout=config.timeout,
        mode=config.mode,
        dev_flag=config.dev_flag,
        allow_remote_ui=config.allow_remote_ui,
        trusted_origins=config.trusted_origins,
        trusted_hosts=config.trusted_hosts,
    )
    log_path = log_file or _default_web_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)

    kwargs: dict[str, Any]
    if os.name == "nt":
        kwargs = {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP,  # type: ignore[attr-defined]
            "close_fds": True,
        }
    else:
        kwargs = {"start_new_session": True, "close_fds": True}

    with log_path.open("ab", buffering=0) as log_fp:
        child = subprocess.Popen(
            _child_argv(child_config),
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=log_fp,
            **kwargs,
        )

    timeout = float(config.timeout if config.timeout > 0 else 30)
    state, exit_code = _wait_for_readiness(config.host, port, timeout=timeout, child=child)
    if state != "ready":
        tail = _tail_file(log_path)
        if child.poll() is None:
            with contextlib.suppress(OSError):
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    child.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    child.wait(timeout=2)
        # The child may have failed *because* another Web UI holds web.pid,
        # so only a file nobody holds is removed (#2610).
        cleanup_note = _cleanup_after_failed_start()
        if state == "exited":
            message = (
                f"Web UI exited during startup (exit code {exit_code}). See log: {_shown(log_path)}"
            )
        else:
            message = f"Web UI did not start within {timeout:g}s. See log: {_shown(log_path)}"
        if cleanup_note:
            message = f"{message}\n{cleanup_note}"
        if tail:
            # Trimmed after escaping, and of line feeds only: a trailing control
            # character is shown as its escape rather than dropped.
            shown_tail = _shown_lines(tail, crlf=True).rstrip("\n")
            message = f"{message}\n\nLast log output:\n{shown_tail}"
        raise click.ClickException(message)

    click.echo(f"started pid={child.pid} port={port} log={_shown(log_path)}")
    if config.open_browser:
        import webbrowser

        webbrowser.open(f"http://{config.host}:{port}")


def _wait_for_pid_file_release(timeout: float) -> bool:
    from memtomem.cli._liveness import check_web_liveness

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not check_web_liveness().alive:
            return True
        time.sleep(0.1)
    return not check_web_liveness().alive


def _remove_stale_web_pid_file(pid_file: Path | None = None) -> StalePidUnlink:
    """Delete ``web.pid`` only while holding its lock, and only that file (#2610).

    A liveness probe releases its lock before it returns, so a new ``mm web``
    can lock ``web.pid`` between a "not running" answer and the delete. A
    delete by path would then remove the file the new Web UI holds, and every
    pid-file probe would stop seeing it. ``web.json`` is left alone: its
    contents are used only beside a live ``web.pid`` holder (see
    :func:`verified_web_identity`), and the owner's exit
    (:func:`_cleanup_web_files`) or the next start's
    :func:`_write_web_metadata` replaces it.

    Raises what :func:`~memtomem.cli._liveness.unlink_stale_pid_file` raises.
    """
    from memtomem.cli._liveness import unlink_stale_pid_file

    return unlink_stale_pid_file(pid_file or _web_pid_file())


def _stale_unlink_errors() -> tuple[type[BaseException], ...]:
    from memtomem._instance_registry import BarrierTimeout
    from memtomem.cli._liveness import UnsafeProbePathError

    return (UnsafeProbePathError, BarrierTimeout, OSError)


def _shown(value: object) -> str:
    """Render a path or an exception for the terminal (control characters escaped)."""
    from memtomem._runtime_paths import scrub_text

    return scrub_text(str(value))


def _shown_lines(text: str, *, crlf: bool = False) -> str:
    """*text* with control characters escaped line by line, line feeds kept (#4027).

    Splits on ``"\\n"`` only: ``str.splitlines`` would also split on vertical tab,
    form feed, ``\\x1c``-``\\x1e``, NEL and the Unicode separators, turning them into
    line breaks instead of escapes. ``crlf`` folds each ``"\\r\\n"`` pair into one line
    break first, for a log a Windows child wrote in text mode; any other carriage
    return is escaped, so it cannot rewind a line.
    """
    from memtomem._runtime_paths import scrub_text

    if crlf:
        text = text.replace("\r\n", "\n")
    return "\n".join(scrub_text(line) for line in text.split("\n"))


def _stale_unlink_failure(pid_file: Path, exc: BaseException) -> str:
    from memtomem._instance_registry import BarrierTimeout

    message = f"Cannot remove the stale pid file at {_shown(pid_file)}: {_shown(exc)}."
    if isinstance(exc, BarrierTimeout):
        message += " `mm uninstall` or `mm reset` is running; retry when it finishes."
    return message


def _cleanup_after_failed_start() -> str | None:
    """Remove a stale ``web.pid`` after a failed background start.

    Returns a line for the error message when something was left in place.
    """
    pid_file = _web_pid_file()
    try:
        outcome = _remove_stale_web_pid_file(pid_file)
    except _stale_unlink_errors() as exc:
        return f"Could not clean up {_shown(pid_file)}: {_shown(exc)}"
    if outcome == "held":
        return f"Another Web UI holds {_shown(pid_file)}; its files were left in place."
    if outcome == "replaced":
        return f"{_shown(pid_file)} changed while cleaning up; it was left in place."
    return None


def _stop_reads_pid_from_sidecar() -> bool:
    """Whether ``mm web stop`` must take the pid from ``web.json``.

    Windows cannot read a locked ``web.pid``, so the probe returns no pid
    there and the sidecar is the only source. POSIX reads the locked file.
    A function, not an inline ``os.name`` check, so both shards test both arms.
    """
    return os.name == "nt"


def _web_info_file(state: ServerState) -> Path:
    return (state.pid_file or _web_pid_file()).with_name(_WEB_INFO_NAME)


def _record_still_names(pid_file: Path | None, record: _WebMetadata) -> bool:
    """Whether ``web.json`` still carries *record*, the one ``mm web stop`` targeted (#3927).

    A Web UI deletes its record while it still holds ``web.pid`` (:func:`_cleanup_web_files`)
    and a replacement writes its own only after locking, so while the pinned target is
    alive an unchanged record means it has not begun to give the lock up. A record that
    is gone, replaced, or unreadable does not match. A record that outlived its writer's
    lock (a delete that failed, a Web UI killed without cleanup) still matches: there the
    stop behaves as it did before this check.
    """
    current = _read_web_metadata(pid_file)
    # ``type() is int``, as in :func:`_web_identity_from`: JSON ``true`` equals ``1``.
    if type(current.pid) is not int:
        return False
    return (current.pid, current.procid, current.birth) == (
        record.pid,
        record.procid,
        record.birth,
    )


def _pid_file_still_names(pid_file: Path | None, pid: int, birth: str | None) -> bool:
    """Whether *pid_file* is still held and still names ``(pid, birth)`` (#4235).

    On POSIX ``mm web stop`` takes its target from ``web.pid``. While it pins the
    pid, the holder can exit (emptying and unlinking ``web.pid``) and a replacement
    can lock a new ``web.pid``; re-probing confirms that *pid_file* is still locked
    with the same pid and start token, with no probe error or mid-probe change. It
    does not say who holds the lock: a replacement that has locked the file but not
    yet rewritten it still shows the old payload.
    """
    from memtomem.cli._liveness import probe_pid_file

    if pid_file is None:
        return False
    reprobe = probe_pid_file(pid_file)
    return (
        reprobe.alive
        and reprobe.probe_error is None
        and not reprobe.payload_changed
        and type(reprobe.pid) is int
        and reprobe.pid == pid
        and reprobe.birth == birth
    )


def _unconfirmed_source_detail(
    state: ServerState, record: _WebMetadata | None, *, after_pin: bool
) -> tuple[str, str]:
    """Return ``(source, reason)`` for an unconfirmed ``mm web stop`` holder."""
    if record is not None:
        detail = (
            "the record it was taken from is gone, changed, or could not be read"
            if after_pin
            else "the record is gone, changed, or could not be read"
        )
        return _shown(_web_info_file(state)), detail
    return (
        _shown(state.pid_file or _web_pid_file()),
        "the pid file is gone, unlocked, changed, or could not be read",
    )


def _registry_confirms(identity: tuple[int, str], snapshot: RegistrySnapshot) -> bool:
    """Whether a live registry sentinel carries this ``(pid, procid)``."""
    live = {(info.pid, info.procid) for info in (*snapshot.instances, *snapshot.presence)}
    return identity in live


def _sidecar_target(state: ServerState, metadata: _WebMetadata) -> tuple[int, str | None]:
    """Return ``(pid, birth)`` from *metadata* only when the instance registry confirms it.

    ``web.json`` may be a previous Web UI's: a new one locks ``web.pid``
    before it rewrites the sidecar, and ``mm web`` never deletes the sidecar
    by path (#2610). Its pid may since have been reused by another process, so
    it is used only when a live registry sentinel carries the same
    ``(pid, procid)``, the proof :func:`verified_web_identity` asks for. That
    proof is not enough on its own (a concurrent registry scan can make a dead
    sentinel read as live, #3490), so the caller still checks the start token, and once
    the pid is pinned, that the record still stands (:func:`_record_still_names`).
    """
    from memtomem._instance_registry import snapshot_all_instances

    identity = _web_identity_from(state, metadata)
    snapshot = snapshot_all_instances()
    if identity is not None and snapshot.complete and _registry_confirms(identity, snapshot):
        return identity[0], metadata.birth
    if not snapshot.complete:
        reason = "the instance registry could not be read completely"
    else:
        reason = "its pid has no live registration yet (it may be starting)"
    raise click.ClickException(
        f"Web UI holds its pid file, but {reason}. No signal was sent; retry in a "
        "moment, or stop it through your operating system's process tools."
    )


def _web_status() -> None:
    from memtomem.cli._liveness import check_web_liveness

    state = check_web_liveness()
    # A probe that saw web.pid change withholds its metadata (#3423), and
    # web.json may still be the predecessor's: do not fill the gaps from it.
    metadata = _WebMetadata() if state.payload_changed else _read_web_metadata(state.pid_file)
    pid = state.pid if state.pid is not None else metadata.pid
    port = state.port if state.port is not None else metadata.port
    started = state.started if state.started is not None else metadata.started
    if state.alive:
        status = "running"
        if state.probe_error is not None:
            status += f" (unverified: {state.probe_error})"
        elif state.payload_changed:
            status += " (pid file changed while it was being checked; retry for details)"
        click.echo(
            f"{status}  pid={pid if pid is not None else '?'}  "
            f"port={port if port is not None else '?'}  "
            f"started={started if started is not None else '?'}"
        )
        raise SystemExit(0)
    if state.pid_file is not None:
        click.echo(f"stopped  (stale pid file at {state.pid_file})")
        raise SystemExit(3)
    click.echo("stopped")
    raise SystemExit(3)


def _web_stop() -> None:
    from memtomem.cli._liveness import check_web_liveness

    state = check_web_liveness()
    if state.probe_error is not None:
        from memtomem._runtime_paths import scrub_text

        tracked_path = state.pid_file if state.pid_file is not None else _web_pid_file()
        raise click.ClickException(
            f"Cannot verify whether the Web UI is running: {state.probe_error}\n"
            "No signal was sent. Stop the Web UI through its service manager "
            "or your operating system's process tools, then repair or remove "
            f"the unsafe runtime/pid entry at {scrub_text(str(tracked_path))} "
            "and retry."
        )
    if not state.alive:
        if state.pid_file is not None:
            _stop_remove_stale_pid_file(state.pid_file)
        click.echo("not running")
        raise SystemExit(0)
    if state.payload_changed:
        # The lock may have changed hands while it was probed (#3423), and
        # ``web.json`` is rewritten after ``web.pid``, so it may still name the
        # predecessor. Neither file vouches for a pid; a fresh probe can.
        raise click.ClickException(
            "The Web UI pid file changed while it was being checked (a Web UI may have "
            "just started). No signal was sent; retry in a moment."
        )
    if state.pid is None and not _stop_reads_pid_from_sidecar():
        # POSIX reads the pid from the locked file itself. A held lock with no
        # readable pid in it may be a Web UI that has locked but not yet written,
        # and ``web.json`` may still be a killed predecessor's (#2587): its pid
        # could now be anyone's, so do not signal it.
        raise click.ClickException(
            f"Web UI holds {_shown(state.pid_file)}, but that file did not yield a "
            "readable pid. No signal was sent; retry in a moment."
        )
    pid, birth = state.pid, state.birth
    # The sidecar record the target was taken from, or ``None`` when the probe read the
    # pid from ``web.pid`` itself.
    record: _WebMetadata | None = None
    if pid is None:
        # Windows cannot read a locked pid file, so the pid comes from the
        # sidecar, which may be a predecessor's: require registry proof. The
        # target is taken from this one read; a stale sidecar is never parsed by
        # a stop that does not need it.
        record = _read_web_metadata(state.pid_file)
        if record.pid is None:
            raise click.ClickException(
                "Web UI appears to be running, but the pid is unreadable. "
                f"Inspect {_web_pid_file()}."
            )
        pid, birth = _sidecar_target(state, record)

    def still_holder() -> bool:
        # Checked right before each signal: the start token (and, for a sidecar
        # target, the registry) says which Web UI wrote the source, not that it
        # still holds ``web.pid``; it may be exiting while a replacement locks
        # the file (#3927 for ``web.json``, #4235 for ``web.pid``). It can still
        # begin to exit between this check and the signal.
        if record is not None:
            return _record_still_names(state.pid_file, record)
        return _pid_file_still_names(state.pid_file, pid, birth)

    # Set when an escalation was withheld because the source could not be confirmed.
    handed_off = False

    from memtomem import _process_birth

    # Whichever file supplied the pid, it is signalled only while the OS still
    # reports the start token its writer recorded (#3490): a held lock does not
    # say the recorded pid is the holder's. Once the pid is pinned, and again
    # before escalating, the source (``web.json`` on Windows, ``web.pid`` on
    # POSIX) is re-checked to confirm it still names the same holder.
    with _process_birth.pinned_process(pid, birth) as target:
        if target is None:
            raise click.ClickException(
                f"Web UI holds its pid file, but pid {pid} could not be verified as the "
                "process that recorded it (it may have exited, its pid may have been "
                "reused, a new Web UI may not have written its pid yet, or an older "
                "memtomem wrote the file). No signal was sent; retry in a moment, or "
                "stop it through your operating system's process tools."
            )
        if not still_holder():
            source, detail = _unconfirmed_source_detail(state, record, after_pin=True)
            raise click.ClickException(
                f"Could not confirm pid {pid} against {source} after pinning it: {detail}. "
                "No signal was sent; retry in a moment."
            )
        if os.name == "nt":
            try:
                os.kill(pid, signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
            except OSError:
                pass
            # The handle ``pinned_process`` holds keeps the pid from being reused
            # until the block ends, and ``still_recorded`` asks that same handle.
            # ``taskkill /T`` also needs the pid to still be the holder.
            if not _wait_for_pid_file_release(10) and target.still_recorded():
                if still_holder():
                    subprocess.run(["taskkill", "/F", "/PID", str(pid), "/T"], check=False)
                    _wait_for_pid_file_release(2)
                else:
                    handed_off = True
        else:
            # On Linux, when a pidfd is available, the signals go through the one
            # ``pinned_process`` opened before its check (#3926); otherwise to the
            # number. The re-probe above takes time, so the generation is checked
            # again after it, right before each send: signalled by number, a pid that
            # died and was reused during the re-probe would otherwise be another
            # process.
            if not target.still_recorded():
                raise click.ClickException(
                    f"pid {pid} could no longer be verified as the process that recorded "
                    f"{_shown(state.pid_file or _web_pid_file())} after it was checked (it "
                    "may have exited, or its start token could not be read). "
                    "No signal was sent; run `mm web status`, then `mm web stop` again."
                )
            try:
                target.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError as exc:
                raise click.ClickException(f"cannot signal pid {pid}: {exc}") from exc
            # ``== "alive"``, not ``!= "dead"``: this gates a SIGKILL, and the
            # probe's third answer means "could not tell". Escalating on it would
            # signal a pid we have no evidence is still the process we started —
            # and on a recycled pid, someone else's (#2234). Failing to kill is
            # reported honestly by the liveness re-check below.
            if (
                not _wait_for_pid_file_release(10)
                and probe_pid(pid) == "alive"
                and target.still_recorded()
            ):
                if not still_holder():
                    handed_off = True
                elif target.still_recorded():
                    try:
                        target.send_signal(signal.SIGKILL)
                    except ProcessLookupError:
                        pass  # exited since the check; the liveness re-check below decides
                    except OSError as exc:
                        raise click.ClickException(
                            f"pid {pid} did not exit after SIGTERM, and SIGKILL could not be "
                            f"sent: {exc}"
                        ) from exc
                    _wait_for_pid_file_release(2)

    final_state = check_web_liveness()
    if not final_state.alive:
        click.echo(f"stopped pid={pid}")
        # The stop itself succeeded; a cleanup that could not run is a warning.
        if state.pid_file is not None:
            try:
                outcome = _remove_stale_web_pid_file(state.pid_file)
            except _stale_unlink_errors() as exc:
                click.echo(_stale_unlink_failure(state.pid_file, exc), err=True)
            else:
                if outcome == "held":
                    click.echo(
                        f"A new Web UI has since locked {_shown(state.pid_file)}; left in place.",
                        err=True,
                    )
                elif outcome == "replaced":
                    click.echo(
                        f"{_shown(state.pid_file)} changed after the stop; left in place.", err=True
                    )
        return
    if handed_off:
        # A source that could not be confirmed does not prove pid ``pid`` let the lock
        # go, so this reports what was observed and nothing about who holds it.
        if final_state.probe_error is not None:
            lock = f"The pid file could not be checked: {_shown(final_state.probe_error)}."
        else:
            lock = f"{_shown(final_state.pid_file)} was locked when checked again."
        source, detail = _unconfirmed_source_detail(state, record, after_pin=False)
        raise click.ClickException(
            f"Could not confirm that pid {pid} stopped. Before forcing it to stop, pid {pid} "
            f"could not be confirmed against {source} ({detail}), so it was not forced to stop. "
            f"{lock} Run `mm web status`, then `mm web stop` again."
        )
    raise click.ClickException(f"failed to stop pid {pid}")


def _stop_remove_stale_pid_file(pid_file: Path) -> None:
    """``mm web stop`` found no holder: remove the stale ``web.pid`` or explain.

    Exits 2 after removing it and 0 when it was already gone. Fails without
    removing anything when a Web UI locked it after the probe (``held``) or
    the path changed (``replaced``), or when the removal cannot run.
    """
    try:
        outcome = _remove_stale_web_pid_file(pid_file)
    except _stale_unlink_errors() as exc:
        raise click.ClickException(
            f"{_stale_unlink_failure(pid_file, exc)} Nothing was removed."
        ) from exc
    if outcome == "removed":
        click.echo("stopped  (removed stale pid file)")
        raise SystemExit(2)
    if outcome == "held":
        raise click.ClickException(
            f"A Web UI locked {_shown(pid_file)} after the liveness check (it may be starting). "
            "Nothing was removed; run `mm web stop` again to stop it."
        )
    if outcome == "replaced":
        raise click.ClickException(
            f"The pid file at {_shown(pid_file)} changed after the liveness check. Nothing was "
            "removed; run `mm web status` and retry."
        )


@click.group("web", invoke_without_command=True)
@click.option("--host", default="127.0.0.1", help="Host to bind to")
@click.option("--port", default=8080, type=int, help="Port to bind to")
@click.option(
    "--open", "open_browser", is_flag=True, help="Open the Web UI in your browser after startup."
)
@click.option(
    "--timeout", default=30, type=int, help="Timeout for web opening (seconds). Zero is no timeout."
)
@click.option(
    "--mode",
    type=click.Choice(_WEB_MODE_CHOICES, case_sensitive=False),
    default=None,
    help="UI surface to expose. 'prod' (default) shows the polished page set; "
    "'dev' adds opt-in maintainer pages. Overrides MEMTOMEM_WEB__MODE.",
)
@click.option(
    "--dev",
    "dev_flag",
    is_flag=True,
    help="Shortcut for --mode dev. Mutually exclusive with --mode.",
)
@click.option(
    "--allow-remote-ui",
    is_flag=True,
    help="Acknowledge that --host is exposing the Web UI off-loopback. "
    "Required when --host is non-loopback (RFC #787) — startup refuses "
    "otherwise. Pair with --trusted-origin / --trusted-host so the CSRF / "
    "Origin / Host allow-list has explicit entries for the remote shape.",
)
@click.option(
    "--trusted-origin",
    "trusted_origins",
    multiple=True,
    metavar="HOST",
    help="Add a hostname to the CSRF Origin/Referer allow-list; an entry covers "
    "every port of that hostname. A loopback origin passes without an entry "
    "only when it is the UI's own (the scheme, host and port the request was "
    "addressed to); every other origin has to be named here. Repeat the flag "
    "for multiple hosts.",
)
@click.option(
    "--trusted-host",
    "trusted_hosts",
    multiple=True,
    metavar="HOST",
    help="Add a hostname to the CSRF Host-header allow-list. Defends DNS "
    "rebinding when running with --allow-remote-ui. Loopback is always "
    "trusted. Repeat for multiple hosts.",
)
@click.option("-b", "--background", is_flag=True, help="Run the Web UI in the background.")
@click.option(
    "--log-file",
    type=click.Path(path_type=Path, dir_okay=False, writable=True),
    default=None,
    help="Log file for --background. Defaults to ~/.memtomem/logs/web.log.",
)
@click.option("--_internal-foreground", "internal_foreground", is_flag=True, hidden=True)
@click.pass_context
def web(
    ctx: click.Context,
    host: str,
    port: int,
    open_browser: bool,
    timeout: int,
    mode: str | None,
    dev_flag: bool,
    allow_remote_ui: bool,
    trusted_origins: tuple[str, ...],
    trusted_hosts: tuple[str, ...],
    background: bool,
    log_file: Path | None,
    internal_foreground: bool,
) -> None:
    """Launch and manage the memtomem Web UI (FastAPI + SPA)."""
    if ctx.invoked_subcommand is not None:
        return
    if background and internal_foreground:
        raise click.UsageError("--background and --_internal-foreground are mutually exclusive")
    if log_file is not None and not background:
        raise click.UsageError("--log-file requires --background")

    config = _WebRunConfig(
        host=host,
        port=port,
        open_browser=open_browser,
        timeout=timeout,
        mode=mode,
        dev_flag=dev_flag,
        allow_remote_ui=allow_remote_ui,
        trusted_origins=trusted_origins,
        trusted_hosts=trusted_hosts,
    )
    if background:
        _spawn_background(config, log_file)
    else:
        _run_foreground(config)


@web.command("status")
def web_status() -> None:
    """Show whether the Web UI daemon is running."""
    _web_status()


@web.command("stop")
def web_stop() -> None:
    """Stop a background or foreground Web UI process tracked by pid file."""
    _web_stop()
