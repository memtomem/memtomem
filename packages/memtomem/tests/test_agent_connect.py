"""Connecting coding agents, and taking the connection back."""

from __future__ import annotations

import json
import os
import re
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


def test_a_new_file_is_created_and_undo_keeps_it_with_an_empty_section(home: Path) -> None:
    outcome = _agent_connect._connect_cursor()

    path = home / ".cursor/mcp.json"
    entry = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["memtomem"]
    assert outcome.status == "connected"
    assert entry["args"] == ["-m", "memtomem.server"]
    assert Path(entry["command"]).is_absolute()
    assert outcome.undo is not None
    done, text = _agent_connect.undo(outcome.undo)
    assert done and str(path) in text
    assert json.loads(path.read_text(encoding="utf-8")) == {"mcpServers": {}}


def test_an_existing_file_keeps_its_content_and_setup_names_the_copy(home: Path) -> None:
    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    original = '{"mcpServers":{"other":{"command":"x"}},   "keep": "한글"}'.encode()
    path.write_bytes(original)

    outcome = _agent_connect._connect_cursor()

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["other"] == {"command": "x"}
    assert data["keep"] == "한글"
    [backup] = path.parent.glob("*.mm-backup-*")
    assert str(backup) in outcome.detail
    assert backup.read_bytes() == original
    if os.name == "posix":
        assert backup.stat().st_mode & 0o777 == 0o600
    # A copy that is damaged since is no concern of undo.
    backup.write_bytes(b"")
    assert outcome.undo is not None
    assert _agent_connect.undo(outcome.undo)[0]
    assert json.loads(path.read_text(encoding="utf-8")) == json.loads(original)
    assert backup.read_bytes() == b""


def test_undo_after_the_user_edited_the_file_removes_only_the_entry(home: Path) -> None:
    path = home / ".cursor/mcp.json"
    path.parent.mkdir()
    path.write_text('{"mcpServers": {"other": {"command": "x"}}}', encoding="utf-8")
    outcome = _agent_connect._connect_cursor()
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["added-later"] = {"command": "y"}
    path.write_text(json.dumps(data), encoding="utf-8")

    assert outcome.undo is not None
    assert _agent_connect.undo(outcome.undo)[0]

    servers = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]
    assert set(servers) == {"other", "added-later"}


def test_undo_leaves_an_entry_the_user_changed(home: Path) -> None:
    outcome = _agent_connect._connect_cursor()
    path = home / ".cursor/mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["mcpServers"]["memtomem"]["env"]["MINE"] = "1"
    path.write_text(json.dumps(data), encoding="utf-8")

    assert outcome.undo is not None
    done, problem = _agent_connect.undo(outcome.undo)

    assert not done and "edited since" in problem
    assert "MINE" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("after", ["entry removed", "file removed"])
def test_undo_of_an_entry_removed_by_hand_is_done(home: Path, after: str) -> None:
    path = home / ".cursor/mcp.json"
    outcome = _agent_connect._connect_cursor()
    if after == "file removed":
        path.unlink()
    else:
        path.write_text("{}", encoding="utf-8")

    assert outcome.undo is not None
    done, text = _agent_connect.undo(outcome.undo)

    assert done and "nothing was changed" in text
    assert path.exists() is (after == "entry removed")


@pytest.mark.requires_symlinks
def test_undo_edits_a_file_that_is_a_link_now_and_keeps_the_link(home: Path) -> None:
    path = home / ".cursor/mcp.json"
    outcome = _agent_connect._connect_cursor()
    dotfile = home / "dotfile.json"
    path.rename(dotfile)
    path.symlink_to(dotfile)

    assert outcome.undo is not None
    assert _agent_connect.undo(outcome.undo)[0]

    assert path.is_symlink()
    assert json.loads(dotfile.read_text(encoding="utf-8")) == {"mcpServers": {}}


@pytest.mark.parametrize("step", ["connect", "undo"])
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
        done, problem = _agent_connect.undo(record)
        assert not done and "at the same time" in problem
    assert path.read_bytes() == theirs


@pytest.mark.parametrize(
    "content",
    [
        "{broken",
        "[]",
        '{"mcpServers": []}',
        '{"mcpServers": {"a": {"command": "x"}, "a": {"command": "y"}}}',
        '{"timeout": 1e400}',
        '{"timeout": Infinity}',
    ],
)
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


@pytest.mark.parametrize("entry", [None, {}, {"command": "node", "args": ["other.js"]}])
def test_another_server_under_our_name_is_kept_but_is_not_a_connection(
    home: Path, monkeypatch: pytest.MonkeyPatch, entry: object
) -> None:
    path = home / "mcp.json"
    before = json.dumps({"mcpServers": {"memtomem": entry}})
    path.write_text(before, encoding="utf-8")

    outcome = _agent_connect._add_json_entry(path, "mcpServers", {"command": "new"})

    assert outcome.status == "failed" and "does not start memtomem" in outcome.detail
    assert path.read_text(encoding="utf-8") == before
    _record_runs(monkeypatch, _OpenClaw({"memtomem": entry}))
    assert _agent_connect._connect_openclaw().status == "failed"
    (home / ".hermes").mkdir()
    (home / ".hermes/config.yaml").write_text(
        json.dumps({"mcp_servers": {"memtomem": entry}}), encoding="utf-8"
    )
    monkeypatch.delenv("HERMES_HOME", raising=False)
    assert _agent_connect._connect_hermes().status == "failed"


def test_a_server_reached_by_address_is_a_registration(home: Path) -> None:
    servers = {"memtomem": {"url": "http://127.0.0.1:8765/mcp"}}
    assert _agent_connect._state_among(servers) == Outcome("already")


@pytest.mark.parametrize("switch", [{"enabled": False}, {"disabled": True}])
def test_a_registration_that_is_switched_off_is_not_a_connection(home: Path, switch: dict) -> None:
    path = home / "mcp.json"
    before = json.dumps({"mcpServers": {"memtomem": {"command": "memtomem-server", **switch}}})
    path.write_text(before, encoding="utf-8")

    outcome = _agent_connect._add_json_entry(path, "mcpServers", {"command": "new"})

    assert outcome.status == "failed" and "switched off" in outcome.detail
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
        (
            "opencode.jsonc",
            '{\n  // mine\n  "mcp": {"memtomem": {"command": ["memtomem-server"]}}\n}',
        ),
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


def test_an_opencode_server_switched_off_in_a_later_file_is_not_a_connection(home: Path) -> None:
    config = home / ".config/opencode"
    config.mkdir(parents=True)
    (config / "opencode.json").write_text(
        '{"mcp": {"memtomem": {"command": ["memtomem-server"]}}}', encoding="utf-8"
    )
    assert _agent_connect._connect_opencode() == Outcome("already")
    (config / "opencode.jsonc").write_text(
        '{"mcp": {"memtomem": {"enabled": false}}}', encoding="utf-8"
    )

    outcome = _agent_connect._connect_opencode()

    assert outcome.status == "failed" and "switched off" in outcome.detail


def test_the_opencode_plugin_keeps_a_server_that_is_switched_off(home: Path) -> None:
    config = home / ".config/opencode"
    config.mkdir(parents=True)
    (config / "opencode.json").write_text(
        '{"plugin": ["opencode-memtomem"], "mcp": {"memtomem": {"enabled": false}}}',
        encoding="utf-8",
    )

    outcome = _agent_connect._connect_opencode()

    assert outcome.status == "failed" and "switched off" in outcome.detail


@pytest.mark.parametrize("plugin", ["opencode-memtomem-disabled", "my-opencode-memtomem@1"])
def test_an_unrelated_opencode_plugin_is_not_a_connection(home: Path, plugin: str) -> None:
    config = home / ".config/opencode"
    config.mkdir(parents=True)
    (config / "opencode.json").write_text(json.dumps({"plugin": [plugin]}), encoding="utf-8")

    assert _agent_connect._connect_opencode().status == "connected"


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
    assert outcome == Outcome("connected", undo={"kind": "claude-plugin"})


def test_a_successful_command_without_a_registration_is_not_called_connected(
    home: Path, monkeypatch: pytest.MonkeyPatch, states
) -> None:
    """Exit 0 is not the evidence; the inventory afterwards is."""
    states += [None, None, None]
    _record_runs(monkeypatch, lambda _argv: _Ran(True))

    outcome = _agent_connect.connect_claude()

    assert outcome.status == "failed"
    assert "claude plugin install memtomem@memtomem" in outcome.detail


def test_without_the_plugin_the_fallback_passes_the_doctor(
    home: Path, monkeypatch: pytest.MonkeyPatch, states
) -> None:
    from memtomem.cli import _claude_mcp

    states += [None, None, Outcome("already")]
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
    kinds = set(re.findall(r'"kind": "([^"]+)"', source))
    plugins = set(re.findall(r'_install_plugin\(\s*"(\w+)"', source))
    assert plugins == {"claude", "codex", "agy"}
    kinds |= {f"{client}-{kind}" for client in plugins for kind in ("plugin", "mcp")}
    assert kinds == {"json", *_agent_connect.UNDO_COMMANDS}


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


# ── OpenClaw ──────────────────────────────────────────────────────────


class _OpenClaw:
    def __init__(self, servers: dict, *, registers: bool = True) -> None:
        self.servers = servers
        self.registers = registers

    def __call__(self, argv: Sequence[str]) -> _Ran:
        if argv[2] == "list":
            return _Ran(True, stdout=json.dumps(self.servers))
        if self.registers:
            self.servers[argv[3]] = json.loads(argv[4])
        return _Ran(True)


def test_openclaw_is_connected_once_its_own_list_says_so(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_runs(monkeypatch, _OpenClaw({"other": {"command": "x"}}))

    outcome = _agent_connect._connect_openclaw()

    assert outcome.status == "connected"
    assert outcome.undo == {"kind": "openclaw-mcp"}
    assert _agent_connect._connect_openclaw() == Outcome("already")


def test_an_openclaw_command_that_registers_nothing_is_a_failure(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _record_runs(monkeypatch, _OpenClaw({}, registers=False))

    outcome = _agent_connect._connect_openclaw()

    assert outcome.status == "failed" and "registered nothing" in outcome.detail


@pytest.mark.parametrize("answer", [_Ran(False, "no gateway"), _Ran(True, stdout="[]")])
def test_an_openclaw_that_cannot_list_its_servers_is_not_changed(
    home: Path, monkeypatch: pytest.MonkeyPatch, answer: _Ran
) -> None:
    calls = _record_runs(monkeypatch, lambda _argv: answer)

    assert _agent_connect._connect_openclaw().status == "failed"
    assert calls == [["openclaw", "mcp", "list", "--json"]]
