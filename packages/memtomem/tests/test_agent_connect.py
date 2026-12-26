"""Connecting coding agents, and taking the connection back."""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from memtomem._claude_plugin_contract import LAUNCH_ARGS, LAUNCH_ENV
from memtomem.cli import _agent_connect
from memtomem.cli._agent_connect import Agent, Outcome, _Ran

from .helpers import set_home


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "KIMI_CODE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(home)
    return home


def _record_runs(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[Sequence[str]], _Ran]
) -> list[list[str]]:
    calls: list[list[str]] = []

    def run(argv: Sequence[str], **_kwargs: object) -> _Ran:
        calls.append(list(argv))
        return answer(argv)

    monkeypatch.setattr(_agent_connect, "_run", run)
    return calls


# ── MCP files ─────────────────────────────────────────────────────────


def test_a_new_file_is_created_and_undo_removes_it(home: Path) -> None:
    outcome = _agent_connect._connect_cursor()

    path = home / ".cursor/mcp.json"
    entry = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["memtomem"]
    assert outcome.status == "connected"
    assert entry["args"] == ["-m", "memtomem.server"]
    assert Path(entry["command"]).is_absolute()
    assert outcome.undo is not None
    assert _agent_connect.undo(outcome.undo) is None
    assert not path.exists()


def test_an_existing_file_keeps_its_content_and_undo_restores_its_bytes(home: Path) -> None:
    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    original = '{"mcpServers":{"other":{"command":"x"}},   "keep": "한글"}'.encode()
    path.write_bytes(original)

    outcome = _agent_connect._connect_cursor()

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["other"] == {"command": "x"}
    assert data["keep"] == "한글"
    assert outcome.undo is not None
    backup = Path(outcome.undo["backup"])
    assert backup.read_bytes() == original
    if os.name == "posix":
        assert backup.stat().st_mode & 0o777 == 0o600
    assert _agent_connect.undo(outcome.undo) is None
    assert path.read_bytes() == original
    assert not backup.exists()


def test_undo_after_the_user_edited_the_file_removes_only_the_entry(home: Path) -> None:
    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text('{"mcpServers": {"other": {"command": "x"}}}', encoding="utf-8")
    outcome = _agent_connect._connect_cursor()
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["added-later"] = {"command": "y"}
    path.write_text(json.dumps(data), encoding="utf-8")

    assert outcome.undo is not None
    assert _agent_connect.undo(outcome.undo) is None

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert set(servers) == {"other", "added-later"}


def test_undo_leaves_an_entry_the_user_changed(home: Path) -> None:
    outcome = _agent_connect._connect_cursor()
    path = home / ".cursor/mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["memtomem"]["env"]["MINE"] = "1"
    path.write_text(json.dumps(data), encoding="utf-8")

    assert outcome.undo is not None
    problem = _agent_connect.undo(outcome.undo)

    assert problem is not None and "edited since" in problem
    assert "MINE" in path.read_text(encoding="utf-8")


def test_undo_without_its_backup_removes_only_the_entry(home: Path) -> None:
    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text('{"mcpServers": {"other": {"command": "x"}}}', encoding="utf-8")
    outcome = _agent_connect._connect_cursor()
    assert outcome.undo is not None
    Path(outcome.undo["backup"]).unlink()

    assert _agent_connect.undo(outcome.undo) is None

    assert json.loads(path.read_text(encoding="utf-8")) == {
        "mcpServers": {"other": {"command": "x"}}
    }


@pytest.mark.requires_symlinks
def test_undo_leaves_a_link_the_user_put_in_place_of_the_file(home: Path) -> None:
    path = home / ".cursor/mcp.json"
    outcome = _agent_connect._connect_cursor()
    dotfile = home / "dotfile.json"
    path.rename(dotfile)
    path.symlink_to(dotfile)
    before = dotfile.read_bytes()

    assert outcome.undo is not None
    problem = _agent_connect.undo(outcome.undo)

    assert problem is not None and "is a link now" in problem
    assert path.is_symlink() and dotfile.read_bytes() == before


@pytest.mark.parametrize("step", ["connect", "undo", "undo after an edit"])
def test_an_edit_saved_meanwhile_is_not_lost(
    home: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Another program saves the file after it was read and before it is replaced."""
    from memtomem.context import _atomic

    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text('{"mcpServers": {"other": {"command": "x"}}}', encoding="utf-8")
    record = None
    if step != "connect":
        record = _agent_connect._connect_cursor().undo
    if step == "undo after an edit":
        path.write_bytes(path.read_bytes() + b"\n")
    theirs = b'{"mcpServers": {"theirs": {"command": "y"}}}'
    real = _atomic.atomic_write_bytes

    def saved_meanwhile(target: Path, *args: object, **kwargs: object) -> object:
        if target == path.resolve():
            path.write_bytes(theirs)
        return real(target, *args, **kwargs)

    monkeypatch.setattr(_atomic, "atomic_write_bytes", saved_meanwhile)

    if record is None:
        assert _agent_connect._connect_cursor().status == "failed"
        assert [p.name for p in path.parent.iterdir()] == ["mcp.json"]
    else:
        assert "at the same time" in (_agent_connect.undo(record) or "")
    assert path.read_bytes() == theirs


@pytest.mark.parametrize("content", ["{broken", "[]", '{"mcpServers": []}'])
def test_an_unusable_file_is_reported_and_not_touched(home: Path, content: str) -> None:
    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")

    outcome = _agent_connect._connect_cursor()

    assert outcome.status == "failed"
    assert "mm setup again" in outcome.detail
    assert path.read_text(encoding="utf-8") == content
    assert [p.name for p in path.parent.iterdir()] == ["mcp.json"]


@pytest.mark.parametrize(
    "servers",
    [
        {"memtomem": {"command": "memtomem-server"}},
        {"notes": {"command": "uvx", "args": ["--from", "memtomem", "memtomem-server"]}},
        {"notes": {"command": ["uvx", "--from", "memtomem", "memtomem-server"]}},
    ],
)
def test_an_existing_registration_is_kept_under_any_name(home: Path, servers: dict) -> None:
    path = home / "mcp.json"
    before = json.dumps({"mcpServers": servers})
    path.write_text(before, encoding="utf-8")

    outcome = _agent_connect._add_json_entry(path, "mcpServers", {"command": "new"})

    assert outcome == Outcome("already")
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.requires_symlinks
def test_a_linked_file_is_written_through_the_link(home: Path) -> None:
    real = home / "dotfiles.json"
    real.write_text("{}", encoding="utf-8")
    link = home / ".cursor/mcp.json"
    link.parent.mkdir()
    link.symlink_to(real)

    assert _agent_connect._connect_cursor().status == "connected"

    assert link.is_symlink()
    assert "memtomem" in real.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("opencode.json", '{"plugin": ["opencode-memtomem@0.3.49"]}'),
        ("opencode.jsonc", '{\n  // mine\n  "mcp": {"memtomem": {"type": "local"}}\n}'),
    ],
)
def test_opencode_already_connected_by_plugin_or_commented_file(
    home: Path, name: str, text: str
) -> None:
    config = home / ".config/opencode"
    config.mkdir(parents=True)
    (config / name).write_text(text, encoding="utf-8")

    assert _agent_connect._connect_opencode() == Outcome("already")
    assert [p.name for p in config.iterdir()] == [name]


def test_a_removed_opencode_server_in_a_comment_is_not_a_connection(home: Path) -> None:
    config = home / ".config/opencode"
    config.mkdir(parents=True)
    (config / "opencode.jsonc").write_text(
        '{\n  // "memtomem" was removed, and so was opencode-memtomem\n'
        '  "theme": "a // b, }", /* "mcp": {"memtomem": {}} */\n}\n',
        encoding="utf-8",
    )

    assert _agent_connect._connect_opencode().status == "connected"


def test_an_unreadable_opencode_file_is_not_guessed_at(home: Path) -> None:
    config = home / ".config/opencode"
    config.mkdir(parents=True)
    (config / "opencode.jsonc").write_text('{"mcp": {"memtomem"', encoding="utf-8")

    outcome = _agent_connect._connect_opencode()

    assert outcome.status == "failed"
    assert "is unknown" in outcome.detail
    assert [p.name for p in config.iterdir()] == ["opencode.jsonc"]


def test_opencode_entry_has_its_own_shape(home: Path) -> None:
    assert _agent_connect._connect_opencode().status == "connected"

    path = home / ".config/opencode/opencode.json"
    entry = json.loads(path.read_text(encoding="utf-8"))["mcp"]["memtomem"]
    assert entry["type"] == "local"
    assert entry["command"][1:] == ["-m", "memtomem.server"]
    assert entry["environment"]["MEMTOMEM_EXTRA_TOOLS"] == LAUNCH_ENV["MEMTOMEM_EXTRA_TOOLS"]


# ── Plugins ───────────────────────────────────────────────────────────


@pytest.fixture
def states(monkeypatch: pytest.MonkeyPatch) -> list[Outcome | None]:
    """The doctor's answers, before and after the install."""
    answers: list[Outcome | None] = []
    monkeypatch.setattr(_agent_connect, "_registration_state", lambda _client: answers.pop(0))
    return answers


def test_claude_gets_the_plugin(home: Path, monkeypatch: pytest.MonkeyPatch, states) -> None:
    states += [None, Outcome("already")]
    calls = _record_runs(monkeypatch, lambda _argv: _Ran(True))

    outcome = _agent_connect.connect_claude()

    assert calls == [
        ["claude", "plugin", "marketplace", "add", "memtomem/memtomem"],
        ["claude", "plugin", "install", "memtomem@memtomem"],
    ]
    files = [str(home / ".claude/settings.json"), str(home / ".claude.json")]
    assert outcome == Outcome(
        "connected", undo={"kind": "claude-plugin", "files": files, "marketplace": True}
    )


def test_a_marketplace_that_was_there_is_not_removed_by_undo(
    home: Path, monkeypatch: pytest.MonkeyPatch, states
) -> None:
    known = home / ".claude/plugins/known_marketplaces.json"
    known.parent.mkdir(parents=True)
    known.write_text('{"memtomem": {}}', encoding="utf-8")
    states += [None, Outcome("already")]
    calls = _record_runs(monkeypatch, lambda _argv: _Ran(True))
    outcome = _agent_connect.connect_claude()
    calls.clear()

    assert outcome.undo is not None
    assert _agent_connect.undo(outcome.undo) is None

    assert calls == [["claude", "plugin", "uninstall", "memtomem@memtomem"]]


def test_a_successful_command_without_a_registration_is_not_called_connected(
    home: Path, monkeypatch: pytest.MonkeyPatch, states
) -> None:
    """Exit 0 is not the evidence; the inventory afterwards is."""
    states += [None, None]
    _record_runs(monkeypatch, lambda argv: _Ran("mcp" not in argv, "blocked by policy"))

    outcome = _agent_connect.connect_claude()

    assert outcome.status == "failed"
    assert "claude plugin install memtomem@memtomem" in outcome.detail


def test_without_the_plugin_the_fallback_passes_the_doctor(
    home: Path, monkeypatch: pytest.MonkeyPatch, states
) -> None:
    from memtomem.cli import _claude_mcp

    states += [None, None]
    calls = _record_runs(monkeypatch, lambda argv: _Ran(argv[1] == "mcp", "no network"))

    outcome = _agent_connect.connect_claude()

    assert outcome.status == "connected"
    assert "no network" in outcome.detail
    argv = calls[-1]
    server = argv[argv.index("--") + 1 :]
    assert server == ["uvx", *LAUNCH_ARGS]
    entry = {"command": server[0], "args": server[1:], "env": dict(LAUNCH_ENV)}
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"memtomem": entry}}), encoding="utf-8"
    )
    monkeypatch.setattr(_claude_mcp, "_plugin_rows", lambda *_a: [])
    monkeypatch.setattr(_claude_mcp, "_managed_paths", lambda: [])
    assert _claude_mcp.inspect_claude_mcp().exit_code == 0


def test_the_wizards_mcp_choice_1_is_what_the_doctor_flags(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Why the wizard's default is the plugin: the control for the test above."""
    from memtomem.cli import _claude_mcp

    entry = {"command": "/venv/bin/python", "args": ["-m", "memtomem.server"]}
    (home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"memtomem": entry}}), encoding="utf-8"
    )
    monkeypatch.setattr(_claude_mcp, "_plugin_rows", lambda *_a: [])
    monkeypatch.setattr(_claude_mcp, "_managed_paths", lambda: [])
    assert _claude_mcp.inspect_claude_mcp().exit_code == 1


def test_every_kind_of_record_can_be_undone() -> None:
    source = Path(_agent_connect.__file__).read_text(encoding="utf-8")
    kinds = set(re.findall(r'_undo_record\(f?"([^"]+)"', source))
    expanded = {
        kind.replace("{client}", client)
        for kind in kinds
        for client in (("claude", "codex", "agy") if "{client}" in kind else ("",))
    }
    assert expanded == set(_agent_connect._UNDO_COMMANDS)


# ── One agent among several ───────────────────────────────────────────


def test_an_absent_agent_is_not_connected() -> None:
    def fail() -> Outcome:
        raise AssertionError("connected an agent that is not installed")

    assert _agent_connect.connect(Agent("x", "X", lambda: False, fail)) == Outcome("missing")


def test_an_unexpected_error_belongs_to_that_agent() -> None:
    def fail() -> Outcome:
        raise RuntimeError("boom")

    outcome = _agent_connect.connect(Agent("x", "X", lambda: True, fail))

    assert outcome.status == "failed"
    assert "boom" in outcome.detail


# ── Agents connected through their own CLI ────────────────────────────


class _Clis:
    """The MCP commands of the agent CLIs, acting on files under the test's home."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.broken: set[str] = set()
        self.calls: list[list[str]] = []

    def path(self, client: str) -> Path:
        name = {
            "claude": ".claude.json",
            "codex": ".codex/config.toml",
            "agy": ".gemini/config/mcp_config.json",
            "openclaw": ".openclaw/openclaw.json",
        }[client]
        return self.home / name

    def servers(self, client: str) -> dict:
        path = self.path(client)
        if not path.exists():
            return {}
        text = path.read_text(encoding="utf-8")
        if client == "codex":
            return tomllib.loads(text).get("mcp_servers", {})
        return json.loads(text)["mcpServers"]

    def save(self, client: str, servers: dict) -> None:
        path = self.path(client)
        path.parent.mkdir(parents=True, exist_ok=True)
        if client == "codex":
            text = "".join(
                f"[mcp_servers.{name}]\ncommand = {json.dumps(entry['command'])}\n"
                for name, entry in servers.items()
            )
        else:
            text = json.dumps({"mcpServers": servers})
        path.write_text(text, encoding="utf-8")

    def run(self, argv: Sequence[str], **_kwargs: object) -> _Ran:
        client, area, verb = argv[0], argv[1], argv[2]
        self.calls.append(list(argv))
        if area != "mcp" or verb in self.broken:
            return _Ran(False, "no network")
        servers = self.servers(client)
        if verb == "list":
            return _Ran(True, stdout=json.dumps(servers))
        if verb in ("add", "set"):
            servers["memtomem"] = {"command": "uvx"}
        elif servers.pop("memtomem", None) is None:
            return _Ran(False, "no such server")
        self.save(client, servers)
        return _Ran(True)


@pytest.fixture
def clis(home: Path, monkeypatch: pytest.MonkeyPatch) -> _Clis:
    clis = _Clis(home)
    monkeypatch.setattr(_agent_connect, "_run", clis.run)
    monkeypatch.setattr(_agent_connect, "_registration_state", lambda _client: None)
    return clis


_CONNECT = {
    "claude": _agent_connect.connect_claude,
    "codex": _agent_connect._connect_codex,
    "agy": _agent_connect._connect_agy,
    "openclaw": _agent_connect._connect_openclaw,
}
every_client = pytest.mark.parametrize("client", list(_CONNECT))


@every_client
def test_undo_removes_the_server_it_added(clis: _Clis, client: str) -> None:
    clis.save(client, {"other": {"command": "x"}})
    before = clis.path(client).read_bytes()
    outcome = _CONNECT[client]()
    assert outcome.status == "connected" and outcome.undo is not None
    assert "memtomem" in clis.servers(client)
    [saved] = outcome.undo["config_backups"]
    assert Path(saved["backup"]).read_bytes() == before

    assert _agent_connect.undo(outcome.undo) is None

    assert clis.servers(client) == {"other": {"command": "x"}}
    assert _agent_connect.kept_backup(outcome.undo) is None
    assert not Path(saved["backup"]).exists()


@every_client
def test_undo_leaves_a_server_the_user_put_under_the_name(clis: _Clis, client: str) -> None:
    outcome = _CONNECT[client]()
    clis.save(client, {"memtomem": {"command": "mine"}})

    assert outcome.undo is not None
    problem = _agent_connect.undo(outcome.undo)

    assert problem is not None and "edited since" in problem
    assert f"run: {client} mcp " in problem
    assert clis.servers(client) == {"memtomem": {"command": "mine"}}


@every_client
def test_undo_of_a_server_removed_by_hand_is_done(clis: _Clis, client: str) -> None:
    outcome = _CONNECT[client]()
    clis.save(client, {})

    assert outcome.undo is not None
    assert _agent_connect.undo(outcome.undo) is None


@pytest.mark.parametrize(
    ("client", "variable"), [("claude", "CLAUDE_CONFIG_DIR"), ("codex", "CODEX_HOME")]
)
def test_undo_does_not_act_on_another_settings_folder(
    clis: _Clis, monkeypatch: pytest.MonkeyPatch, client: str, variable: str
) -> None:
    outcome = _CONNECT[client]()
    clis.calls.clear()
    monkeypatch.setenv(variable, str(clis.home / "second"))

    assert outcome.undo is not None
    assert "not in the folder" in (_agent_connect.undo(outcome.undo) or "")
    assert clis.calls == []


def test_an_openclaw_that_cannot_list_its_servers_is_not_changed(clis: _Clis) -> None:
    clis.save("openclaw", {"memtomem": {"command": "mine"}})
    clis.broken.add("list")

    assert _agent_connect._connect_openclaw().status == "failed"
    assert clis.servers("openclaw") == {"memtomem": {"command": "mine"}}


def test_nothing_is_run_when_the_settings_cannot_be_backed_up(
    clis: _Clis, monkeypatch: pytest.MonkeyPatch
) -> None:
    clis.save("codex", {"other": {"command": "x"}})

    def full(_path: Path, _raw: bytes) -> Path:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(_agent_connect, "_back_up", full)

    outcome = _agent_connect._connect_codex()

    assert outcome.status == "failed"
    assert "nothing was changed" in outcome.detail and "No space left" in outcome.detail
    assert clis.calls == []


def test_a_failed_command_that_rewrote_the_settings_leaves_a_backup(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = home / ".codex/config.toml"
    config.parent.mkdir()
    config.write_text("# mine\n", encoding="utf-8")
    monkeypatch.setattr(_agent_connect, "_registration_state", lambda _client: None)

    def half_done(_argv: Sequence[str]) -> _Ran:
        config.write_text("", encoding="utf-8")
        return _Ran(False, "crashed")

    _record_runs(monkeypatch, half_done)

    outcome = _agent_connect._connect_codex()

    [backup] = config.parent.glob("*.mm-backup-*")
    assert backup.read_text(encoding="utf-8") == "# mine\n"
    assert outcome.status == "failed" and str(backup) in outcome.detail
