"""Connect the coding agents installed on this machine to the memtomem server.

Each agent is connected the way its guide documents: with the agent's own
command where it has one, otherwise by adding one entry to its MCP file. An
agent that already has a memtomem registration is left alone, so a second run
changes nothing and never adds a second server.

Every change returns an ``undo`` record. A file edit is undone byte for byte
while the file is still as it was written, and by removing only the entry after
that.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil

# Agent CLIs found on PATH, fixed arguments, no shell (B404).
import subprocess  # nosec B404
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from memtomem._claude_plugin_contract import LAUNCH_ARGS, LAUNCH_ENV
from memtomem._runtime_paths import scrub_text

Status = Literal["connected", "already", "missing", "failed"]

MARKETPLACE = "memtomem/memtomem"
PLUGIN = "memtomem@memtomem"
AGY_PLUGIN_URL = (
    "https://github.com/memtomem/memtomem/tree/main/packages/memtomem-antigravity-plugin"
)
#: Installing a plugin clones the marketplace repository first.
_INSTALL_TIMEOUT_S = 180
_QUERY_TIMEOUT_S = 30


@dataclass(frozen=True)
class Outcome:
    status: Status
    #: For ``failed``, how to fix it; otherwise an optional remark.
    detail: str = ""
    undo: dict[str, Any] | None = None


@dataclass(frozen=True)
class Agent:
    key: str
    label: str
    installed: Callable[[], bool]
    connect: Callable[[], Outcome]
    #: The file the agent's own CLI rewrites when it is connected, if it has one.
    config_file: Callable[[], Path] | None = None


# ── Running an agent's own CLI ────────────────────────────────────────


@dataclass(frozen=True)
class _Ran:
    ok: bool
    reason: str = ""
    stdout: str = ""


def _run(argv: Sequence[str], *, timeout: float = _QUERY_TIMEOUT_S) -> _Ran:
    executable = shutil.which(argv[0])
    if executable is None:
        return _Ran(False, f"{argv[0]} is not on PATH")
    try:
        result = subprocess.run(  # nosec B603
            [str(Path(executable).absolute()), *argv[1:]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _Ran(False, f"`{argv[0]}` did not finish within {timeout:.0f} seconds")
    except OSError as exc:
        return _Ran(False, f"`{argv[0]}` could not be started ({exc.strerror or 'OS error'})")
    if result.returncode == 0:
        return _Ran(True, stdout=result.stdout)
    # The last non-empty line is where these CLIs put the error.
    lines = [line.strip() for line in (result.stderr + "\n" + result.stdout).splitlines()]
    last = next((line for line in reversed(lines) if line), "")
    return _Ran(False, scrub_text(last)[:200] or f"exit code {result.returncode}", result.stdout)


def _command_line(argv: Sequence[str]) -> str:
    import shlex

    return shlex.join(argv)


# ── Editing an agent's MCP file ───────────────────────────────────────


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _back_up(path: Path, raw: bytes) -> Path:
    """Copy *raw*, the current bytes of *path*, beside it with private permissions."""
    from memtomem.context._atomic import atomic_write_bytes

    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in range(100):
        backup = path.with_name(f"{path.name}.mm-backup-{stamp}{f'-{n}' if n else ''}")
        if not backup.exists():
            atomic_write_bytes(backup, raw, mode=0o600)
            return backup
    raise OSError(f"no free backup name beside {path}")


class _UnusableFile(Exception):
    pass


def _read_object(path: Path) -> tuple[dict[str, Any], bytes | None]:
    """The JSON object in *path* and its bytes; an absent or empty file is ``{}``."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        raise _UnusableFile(f"it cannot be read ({exc.strerror or 'OS error'})") from exc
    if not raw.strip():
        return {}, raw
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _UnusableFile("it is not valid JSON") from exc
    if not isinstance(data, dict):
        raise _UnusableFile("it is not a JSON object")
    return data, raw


def _names_memtomem(name: str, entry: object) -> bool:
    from memtomem.cli._claude_mcp import _candidate

    if name == "memtomem":
        return True
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    if isinstance(command, list):  # OpenCode keeps the whole argv in ``command``.
        entry = {"command": "", "args": [str(token) for token in command]}
    return _candidate(name, entry)


def _add_json_entry(path: Path, section: str, entry: dict[str, Any]) -> Outcome:
    """Add ``section.memtomem`` to the JSON file at *path*, keeping everything else."""
    from memtomem.context._atomic import atomic_write_bytes

    shown = scrub_text(str(path))
    try:
        # Through a symlink to the real file: replacing the link would
        # disconnect a dotfile-managed target.
        target = path.resolve()
        data, raw = _read_object(target)
        servers = data.setdefault(section, {})
        if not isinstance(servers, dict):
            raise _UnusableFile(f'"{section}" in it is not an object')
    except (OSError, RuntimeError, _UnusableFile) as exc:
        return Outcome("failed", f"{shown} was not changed: {exc}. Fix it, then run mm setup again")
    if any(_names_memtomem(name, value) for name, value in servers.items()):
        return Outcome("already")
    servers["memtomem"] = entry
    text = (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    backup: Path | None = None
    try:
        mode = 0o600
        if raw is not None:
            mode = target.stat().st_mode & 0o777
            backup = _back_up(target, raw)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, text, mode=mode)
    except OSError as exc:
        return Outcome(
            "failed",
            f"{shown} could not be written ({exc.strerror or 'OS error'}). "
            "Check its permissions, then run mm setup again",
        )
    return Outcome(
        "connected",
        undo={
            "kind": "json",
            "path": str(target),
            "section": section,
            "entry": entry,
            "written": _digest(text),
            "backup": str(backup) if backup else None,
        },
    )


def _undo_json(record: dict[str, Any]) -> str | None:
    from memtomem.context._atomic import atomic_write_bytes

    path, section = Path(record["path"]), record["section"]
    backup = Path(record["backup"]) if record.get("backup") else None
    try:
        raw = path.read_bytes()
        if _digest(raw) == record["written"]:
            if backup is None:
                path.unlink()
                return None
            original = backup.read_bytes()
            atomic_write_bytes(path, original, mode=path.stat().st_mode & 0o777)
            backup.unlink()
            return None
        data, _raw = _read_object(path)
        servers = data.get(section)
        if not isinstance(servers, dict) or "memtomem" not in servers:
            return None  # Already removed by hand.
        if servers["memtomem"] != record["entry"]:
            return (
                f'{path}: the "memtomem" entry was edited since, so it was left. Remove it by hand'
            )
        del servers["memtomem"]
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        atomic_write_bytes(path, text.encode("utf-8"), mode=path.stat().st_mode & 0o777)
        return None
    except FileNotFoundError:
        return None
    except (OSError, _UnusableFile) as exc:
        return f'{path}: {exc}. Remove its "memtomem" entry by hand'


# ── The server the file-registered agents start ───────────────────────


def server_launch() -> tuple[str, list[str], dict[str, str]]:
    """Command, arguments and env of this installation's own server.

    The interpreter is named by path, so an app that does not share the shell's
    PATH can start it, and the server has the extras this installation has. A
    ``uvx`` run has no lasting interpreter and names the pinned release instead.
    """
    from memtomem.cli.init_cmd import _mcp_server_command, _runtime_profile

    env = {key: LAUNCH_ENV[key] for key in ("MEMTOMEM_TOOL_MODE", "MEMTOMEM_EXTRA_TOOLS")}
    profile = _runtime_profile()
    if profile.mm_binary_origin == "uvx" and profile.cwd_install_type not in ("source", "project"):
        command, args = _mcp_server_command(profile)
        return command, args, env
    return sys.executable, ["-m", "memtomem.server"], env


def _mcp_servers_entry() -> dict[str, Any]:
    command, args, env = server_launch()
    return {"command": command, "args": args, "env": env}


# ── Claude Code ───────────────────────────────────────────────────────


def _claude_config_dir() -> Path:
    custom = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(custom).expanduser() if custom else Path.home() / ".claude"


def _inspect_from_home(client: str) -> Any:
    """The doctor's own inventory, taken where no project settings apply."""
    from memtomem.cli._claude_mcp import inspect_claude_mcp
    from memtomem.cli._mcp_coexistence import inspect_host

    with contextlib.chdir(Path.home()):
        return inspect_claude_mcp() if client == "claude" else inspect_host(client)


def _registration_state(client: str) -> Outcome | None:
    """``already``/``failed`` from the doctor's inventory, ``None`` when unregistered."""
    report = _inspect_from_home(client)
    if report.reusable:
        return Outcome("already")
    if report.complete and not report.current_risk:
        leftovers = {"manual_registration", "plugin_server_disabled", "plugin_disabled"}
        if not any(finding["code"] in leftovers for finding in report.findings):
            return None
    unclear = [f["message"] for f in report.findings if f["code"] == "incomplete"]
    why = unclear[0] if unclear else "memtomem is registered there but disabled or duplicated."
    return Outcome("failed", f"{why} Run `mm doctor --mcp-client {client}`")


def _install_plugin(
    client: str,
    *,
    marketplace_added: bool = True,
    add: Sequence[str] = (),
    install: Sequence[str],
    fallback: Sequence[str],
) -> Outcome:
    """Install the marketplace plugin, or register its server when that fails.

    The fallback uses the plugin's own launch command. The doctor accepts it:
    a plugin installed later is recognised as the same server.
    """
    ran = _run(add, timeout=_INSTALL_TIMEOUT_S) if add else _Ran(True)
    if ran.ok:
        ran = _run(install, timeout=_INSTALL_TIMEOUT_S)
    # Asked again rather than trusted: a timed-out command may have finished,
    # and a successful one may be overruled by a policy.
    state = _registration_state(client)
    if state is not None and state.status == "already":
        return Outcome(
            "connected",
            undo={"kind": f"{client}-plugin", "marketplace": not marketplace_added},
        )
    if state is not None:
        return state
    manual = _run(fallback)
    if manual.ok:
        return Outcome(
            "connected",
            f"tools only, without the workflow skills: the plugin was not installed ({ran.reason})",
            undo={"kind": f"{client}-mcp"},
        )
    commands = " && ".join(_command_line(argv) for argv in (add, install) if argv)
    return Outcome("failed", f"{ran.reason}. Run: {commands}")


def _claude_marketplace_known() -> bool:
    with contextlib.suppress(OSError, ValueError):
        path = _claude_config_dir() / "plugins/known_marketplaces.json"
        return "memtomem" in json.loads(path.read_text(encoding="utf-8"))
    return False


def connect_claude() -> Outcome:
    state = _registration_state("claude")
    if state is not None:
        return state
    env = [part for key, value in LAUNCH_ENV.items() for part in ("-e", f"{key}={value}")]
    return _install_plugin(
        "claude",
        marketplace_added=_claude_marketplace_known(),
        add=("claude", "plugin", "marketplace", "add", MARKETPLACE),
        install=("claude", "plugin", "install", PLUGIN),
        fallback=(
            "claude",
            "mcp",
            "add",
            "memtomem",
            "-s",
            "user",
            *env,
            "--",
            "uvx",
            *LAUNCH_ARGS,
        ),
    )


# ── Codex CLI ─────────────────────────────────────────────────────────


def _codex_config() -> Path:
    from memtomem.cli._mcp_coexistence import _codex_home

    return _codex_home() / "config.toml"


def _codex_marketplace_known() -> bool:
    import tomllib

    with contextlib.suppress(OSError, ValueError):
        data = tomllib.loads(_codex_config().read_text(encoding="utf-8"))
        return "memtomem" in data.get("marketplaces", {})
    return False


def _connect_codex() -> Outcome:
    state = _registration_state("codex")
    if state is not None:
        return state
    env = [part for key, value in LAUNCH_ENV.items() for part in ("--env", f"{key}={value}")]
    return _install_plugin(
        "codex",
        marketplace_added=_codex_marketplace_known(),
        add=("codex", "plugin", "marketplace", "add", MARKETPLACE),
        install=("codex", "plugin", "add", PLUGIN),
        fallback=("codex", "mcp", "add", "memtomem", *env, "--", "uvx", *LAUNCH_ARGS),
    )


# ── Antigravity CLI ───────────────────────────────────────────────────


def _connect_agy() -> Outcome:
    state = _registration_state("agy")
    if state is not None:
        return state
    env = [part for key, value in LAUNCH_ENV.items() for part in ("-e", f"{key}={value}")]
    return _install_plugin(
        "agy",
        install=("agy", "plugin", "install", AGY_PLUGIN_URL),
        fallback=("agy", "mcp", "add", *env, "memtomem", "--", "uvx", *LAUNCH_ARGS),
    )


# ── Cursor, Kimi Code, OpenCode ───────────────────────────────────────


def _cursor_installed() -> bool:
    apps = [Path("/Applications/Cursor.app"), Path.home() / "Applications/Cursor.app"]
    if local := os.environ.get("LOCALAPPDATA"):
        apps.append(Path(local) / "Programs/cursor")
    return bool(
        shutil.which("cursor")
        or (Path.home() / ".cursor").is_dir()
        or any(app.exists() for app in apps)
    )


def _connect_cursor() -> Outcome:
    home = Path.home() / ".cursor"
    if (home / "plugins/local/memtomem").exists():
        return Outcome("already")
    return _add_json_entry(home / "mcp.json", "mcpServers", _mcp_servers_entry())


def _kimi_installed() -> bool:
    from memtomem.context._kimi_home import kimi_code_home

    return bool(shutil.which("kimi") or kimi_code_home().is_dir())


def _connect_kimi() -> Outcome:
    from memtomem.context._kimi_home import kimi_code_home

    return _add_json_entry(kimi_code_home() / "mcp.json", "mcpServers", _mcp_servers_entry())


def _opencode_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "opencode"


def _connect_opencode() -> Outcome:
    # OpenCode merges every one of these files; a commented one is only searched.
    for name in ("config.json", "opencode.json", "opencode.jsonc"):
        with contextlib.suppress(OSError, UnicodeDecodeError):
            text = (_opencode_dir() / name).read_text(encoding="utf-8")
            if "opencode-memtomem" in text or '"memtomem"' in text:
                return Outcome("already")
    command, args, env = server_launch()
    return _add_json_entry(
        _opencode_dir() / "opencode.json",
        "mcp",
        {
            "type": "local",
            "command": [command, *args],
            "enabled": True,
            "timeout": 60000,
            "environment": env,
        },
    )


# ── Hermes Agent, OpenClaw ────────────────────────────────────────────


def _hermes_home() -> Path:
    custom = os.environ.get("HERMES_HOME")
    return Path(custom).expanduser() if custom else Path.home() / ".hermes"


def _hermes_registered() -> bool:
    if (_hermes_home() / "plugins/memtomem").exists():
        return True
    import yaml

    try:
        config = yaml.safe_load((_hermes_home() / "config.yaml").read_text(encoding="utf-8"))
        servers = config["mcp_servers"]
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return False
    return isinstance(servers, dict) and any(_names_memtomem(str(k), v) for k, v in servers.items())


def _connect_hermes() -> Outcome:
    if _hermes_registered():
        return Outcome("already")
    install = ("hermes", "plugins", "install", "memtomem", "--enable")
    ran = _run(install, timeout=_INSTALL_TIMEOUT_S)
    if _hermes_registered():
        return Outcome("connected", undo={"kind": "hermes-plugin"})
    return Outcome(
        "failed",
        f"{ran.reason or 'the plugin is not installed'}. "
        f"Update Hermes Agent to 0.21.5 or later, then run: {_command_line(install)}",
    )


def _connect_openclaw() -> Outcome:
    if (Path.home() / ".openclaw/extensions/memtomem").exists():
        return Outcome("already")
    if _run(("openclaw", "mcp", "show", "memtomem", "--json")).ok:
        return Outcome("already")
    entry = _mcp_servers_entry()
    entry["env"] |= {"PYTHON_DOTENV_DISABLED": "1"}
    ran = _run(("openclaw", "mcp", "set", "memtomem", json.dumps(entry)))
    if ran.ok:
        return Outcome("connected", "restart the Gateway to load it", undo={"kind": "openclaw-mcp"})
    return Outcome("failed", f"{ran.reason}. Run: openclaw mcp doctor")


def _on_path(name: str) -> Callable[[], bool]:
    return lambda: shutil.which(name) is not None


AGENTS: tuple[Agent, ...] = (
    Agent(
        "claude",
        "Claude Code",
        _on_path("claude"),
        connect_claude,
        lambda: _claude_config_dir() / "settings.json",
    ),
    Agent("codex", "Codex CLI", _on_path("codex"), _connect_codex, _codex_config),
    Agent("cursor", "Cursor", _cursor_installed, _connect_cursor),
    Agent("agy", "Antigravity CLI", _on_path("agy"), _connect_agy),
    Agent("opencode", "OpenCode", _on_path("opencode"), _connect_opencode),
    Agent("kimi", "Kimi Code", _kimi_installed, _connect_kimi),
    Agent(
        "hermes",
        "Hermes Agent",
        _on_path("hermes"),
        _connect_hermes,
        lambda: _hermes_home() / "config.yaml",
    ),
    Agent(
        "openclaw",
        "OpenClaw",
        _on_path("openclaw"),
        _connect_openclaw,
        lambda: Path.home() / ".openclaw/openclaw.json",
    ),
)

_UNDO_COMMANDS: dict[str, tuple[tuple[str, ...], ...]] = {
    "claude-plugin": (("claude", "plugin", "uninstall", PLUGIN),),
    "claude-mcp": (("claude", "mcp", "remove", "memtomem", "-s", "user"),),
    "codex-plugin": (("codex", "plugin", "remove", PLUGIN),),
    "codex-mcp": (("codex", "mcp", "remove", "memtomem"),),
    "agy-plugin": (("agy", "plugin", "uninstall", "memtomem"),),
    "agy-mcp": (("agy", "mcp", "remove", "memtomem"),),
    "hermes-plugin": (("hermes", "plugins", "remove", "memtomem"),),
    "openclaw-mcp": (("openclaw", "mcp", "unset", "memtomem"),),
}
_MARKETPLACE_REMOVE: dict[str, tuple[str, ...]] = {
    "claude-plugin": ("claude", "plugin", "marketplace", "remove", "memtomem"),
    "codex-plugin": ("codex", "plugin", "marketplace", "remove", "memtomem"),
}


def connect(agent: Agent) -> Outcome:
    """Connect *agent*; an unexpected error is this agent's failure, not the run's."""
    try:
        if not agent.installed():
            return Outcome("missing")
        before = _read_bytes(agent.config_file)
        outcome = agent.connect()
    except Exception as exc:
        return Outcome("failed", f"{type(exc).__name__}: {scrub_text(str(exc))[:200]}")
    if outcome.undo is None or before is None or agent.config_file is None:
        return outcome
    path = agent.config_file()
    if _read_bytes(agent.config_file) == before:
        return outcome
    with contextlib.suppress(OSError):
        backup = _back_up(path, before)
        outcome.undo["config_backup"] = {"path": str(path), "backup": str(backup)}
    return outcome


def _read_bytes(path_of: Callable[[], Path] | None) -> bytes | None:
    if path_of is None:
        return None
    try:
        return path_of().read_bytes()
    except OSError:
        return None


def kept_backup(record: dict[str, Any]) -> str | None:
    """Drop the config copy of an undone connection, or name it when it still differs.

    The agent's CLI removed the connection, which can leave the file worded
    differently from before. Only then is the copy worth keeping.
    """
    saved = record.get("config_backup")
    if not isinstance(saved, dict):
        return None
    backup = Path(saved["backup"])
    try:
        if backup.read_bytes() == Path(saved["path"]).read_bytes():
            backup.unlink()
            return None
    except OSError:
        pass
    return str(backup) if backup.exists() else None


def undo(record: dict[str, Any]) -> str | None:
    """Reverse one recorded change; the reason when it could not be done."""
    kind = record.get("kind")
    if kind == "json":
        return _undo_json(record)
    commands = _UNDO_COMMANDS.get(str(kind))
    if commands is None:
        return f"unknown record {scrub_text(str(kind))}"
    if record.get("marketplace") and str(kind) in _MARKETPLACE_REMOVE:
        commands = (*commands, _MARKETPLACE_REMOVE[str(kind)])
    for argv in commands:
        ran = _run(argv, timeout=_INSTALL_TIMEOUT_S)
        if not ran.ok:
            return f"{ran.reason}. Run: {_command_line(argv)}"
    return None
