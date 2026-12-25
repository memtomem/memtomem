"""``mm context sync --include <kind>`` leaves the instruction files alone.

A run that names kinds pushes those kinds and nothing else: ``context.md`` is
not parsed and ``CLAUDE.md`` / ``AGENTS.md`` keep their bytes. Project memory
is pushed by a run without ``--include``. The ``--all-projects`` twin of these
checks lives in ``test_cli_context_sync_all_projects.py`` (its registry
harness).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem.cli.context_cmd import context as context_group
from memtomem.context.parser import CONTEXT_FILENAME
from memtomem.context.scope_resolver import canonical_artifact_dir

from .helpers import set_home

CONTEXT_BODY = "# Project Context\n\n## Project\n\n- Name: demo\n\n## Commands\n\n- Test: pytest\n"
CLAUDE_BODY = "# CLAUDE.md\n\n## Commands\n\n- Test: pytest\n"
AGENTS_BODY = "# AGENTS.md\n\n## Commands\n\n- Test: pytest\n- 테스트는 pnpm test로 돌린다.\n"
SKILL_BODY = "---\nname: release-note\ndescription: Write a release note\n---\nbody\n"
AGENT_BODY = "---\nname: reviewer\ndescription: Code review agent\n---\nYou review code.\n"
NOT_PUSHED = "project memory not pushed"
MISSING = "skipping project memory"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.delenv("MEMTOMEM_HOOKS__TARGET_SCOPE", raising=False)
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / ".claude").mkdir()
    ctx = root / CONTEXT_FILENAME
    ctx.parent.mkdir(parents=True, exist_ok=True)
    ctx.write_text(CONTEXT_BODY, encoding="utf-8")
    (root / "CLAUDE.md").write_text(CLAUDE_BODY, encoding="utf-8")
    (root / "AGENTS.md").write_text(AGENTS_BODY, encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _seed_skill(root: Path) -> Path:
    d = canonical_artifact_dir("skills", "project_shared", root) / "release-note"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(SKILL_BODY, encoding="utf-8")
    return root / ".claude" / "skills" / "release-note" / "SKILL.md"


def _seed_agent(root: Path) -> Path:
    d = canonical_artifact_dir("agents", "project_shared", root)
    d.mkdir(parents=True)
    (d / "reviewer.md").write_text(AGENT_BODY, encoding="utf-8")
    return root / ".claude" / "agents" / "reviewer.md"


def _seed_command(root: Path) -> Path:
    d = canonical_artifact_dir("commands", "project_shared", root)
    d.mkdir(parents=True)
    (d / "ship.md").write_text("---\ndescription: Ship it\n---\nShip it.\n", encoding="utf-8")
    return root / ".claude" / "commands" / "ship.md"


def _seed_settings(root: Path) -> Path:
    rule = {"matcher": "", "hooks": [{"type": "command", "command": "echo ok"}]}
    (root / ".memtomem" / "settings.json").write_text(
        json.dumps({"hooks": {"PostToolUse": [rule]}}), encoding="utf-8"
    )
    return root / ".claude" / "settings.json"


def _seed_mcp_server(root: Path) -> Path:
    d = root / ".memtomem" / "mcp-servers"
    d.mkdir(parents=True)
    (d / "pg.json").write_text(json.dumps({"command": "npx"}) + "\n", encoding="utf-8")
    return root / ".mcp.json"


def _instruction_bytes(root: Path) -> tuple[bytes, bytes]:
    return (root / "CLAUDE.md").read_bytes(), (root / "AGENTS.md").read_bytes()


def _sync(*args: str):
    return CliRunner().invoke(context_group, ["sync", *args])


def test_include_skills_keeps_instruction_files(project: Path) -> None:
    target = _seed_skill(project)
    before = _instruction_bytes(project)

    result = _sync("--include", "skills", "--scope", "project_shared")

    assert result.exit_code == 0, result.output
    assert _instruction_bytes(project) == before
    assert target.is_file()
    assert NOT_PUSHED in result.output


@pytest.mark.parametrize(
    ("kind", "seed", "extra"),
    [
        ("agents", _seed_agent, ()),
        ("commands", _seed_command, ()),
        ("settings", _seed_settings, ("--yes",)),
        ("mcp-servers", _seed_mcp_server, ()),
    ],
)
def test_every_other_kind_keeps_instruction_files(
    project: Path, kind: str, seed, extra: tuple[str, ...]
) -> None:
    target = seed(project)
    before = _instruction_bytes(project)

    result = _sync("--include", kind, "--scope", "project_shared", *extra)

    assert result.exit_code == 0, result.output
    assert _instruction_bytes(project) == before
    assert target.is_file(), result.output
    assert NOT_PUSHED in result.output


def test_bare_sync_still_pushes_project_memory(project: Path) -> None:
    claude_before, agents_before = _instruction_bytes(project)

    result = _sync()

    assert result.exit_code == 0, result.output
    claude, agents = _instruction_bytes(project)
    assert claude != claude_before
    assert agents != agents_before
    assert NOT_PUSHED not in result.output


def test_include_without_context_md_prints_no_project_memory_line(project: Path) -> None:
    (project / CONTEXT_FILENAME).unlink()
    target = _seed_skill(project)

    result = _sync("--include", "skills", "--scope", "project_shared")

    assert result.exit_code == 0, result.output
    assert target.is_file()
    assert NOT_PUSHED not in result.output
    assert MISSING not in result.output


def test_include_does_not_parse_context_md(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = _seed_skill(project)

    def _fail(*_args: object, **_kwargs: object) -> dict[str, str]:
        raise AssertionError("context.md was parsed during a filtered sync")

    monkeypatch.setattr("memtomem.cli.context_cmd.parse_context", _fail)

    result = _sync("--include", "skills", "--scope", "project_shared")

    assert result.exit_code == 0, result.output
    assert target.is_file()


@pytest.mark.parametrize("value", ["", " , "])
def test_include_naming_no_kind_is_refused(project: Path, value: str) -> None:
    before = _instruction_bytes(project)

    result = _sync("--include", value)

    assert result.exit_code == 2, result.output
    assert "--include names no kind" in result.output
    assert _instruction_bytes(project) == before
