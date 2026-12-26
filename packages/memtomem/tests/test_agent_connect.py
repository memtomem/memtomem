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
    assert outcome == Outcome("connected", undo={"kind": "claude-plugin", "marketplace": True})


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
    kinds = set(re.findall(r'"kind": f?"([^"]+)"', source))
    expanded = {
        kind.replace("{client}", client)
        for kind in kinds
        for client in (("claude", "codex", "agy") if "{client}" in kind else ("",))
    }
    assert expanded - {"json"} == set(_agent_connect._UNDO_COMMANDS)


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


def test_settings_an_agent_cli_rewrites_are_backed_up(tmp_path: Path) -> None:
    config = tmp_path / "settings.json"
    config.write_text("before", encoding="utf-8")

    def connect() -> Outcome:
        config.write_text("after", encoding="utf-8")
        return Outcome("connected", undo={"kind": "claude-plugin"})

    outcome = _agent_connect.connect(Agent("x", "X", lambda: True, connect, lambda: config))

    assert outcome.undo is not None
    backup = Path(outcome.undo["config_backup"]["backup"])
    assert backup.read_text(encoding="utf-8") == "before"
    assert _agent_connect.kept_backup(outcome.undo) == str(backup)
    config.write_text("before", encoding="utf-8")
    assert _agent_connect.kept_backup(outcome.undo) is None
    assert not backup.exists()
