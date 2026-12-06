"""Required settings inputs and the selected scope must be accessible (#2645)."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.context import error_redact
from memtomem.context.settings import diff_settings, generate_all_settings, host_write_targets
from memtomem.server.tools.context import mem_context_diff

from .helpers import set_home


pytestmark = pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="requires enforced POSIX mode bits",
)


@contextmanager
def _deny(path):
    mode = stat.S_IMODE(path.stat().st_mode)
    path.chmod(0)
    try:
        yield
    finally:
        path.chmod(mode)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".git").mkdir()
    (root / ".memtomem").mkdir()
    (root / ".memtomem/settings.json").write_text("{}")
    (root / ".claude").mkdir()
    (root / ".claude/settings.local.json").write_text('{"keep":true}')
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setattr(error_redact, "_HOME", str(home))
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("operation", [host_write_targets, generate_all_settings, diff_settings])
def test_required_canonical_in_unsearchable_directory(project, operation):
    with _deny(project / ".memtomem"), pytest.raises(PermissionError) as error:
        operation(project, scope="project_local")
    assert Path(error.value.filename) == project / ".memtomem/settings.json"


@pytest.mark.parametrize("command", ["sync", "generate", "diff"])
@pytest.mark.parametrize("directory", [".memtomem", ".claude"])
def test_cli_names_inaccessible_path(project, command, directory):
    with _deny(project / directory):
        result = CliRunner().invoke(
            cli, ["context", command, "--include=settings", "--scope=project_local"]
        )
    assert result.exit_code == 1, result.output
    assert "Error:" in result.output and "not accessible" in result.output, result.output
    assert str(project / directory) in result.output.split("Error:")[-1]
    assert (project / ".claude/settings.local.json").read_text() == '{"keep":true}'


@pytest.mark.parametrize(
    "denied", [".memtomem/settings.json", ".claude/settings.local.json", ".claude"]
)
async def test_mcp_diff_names_inaccessible_input(project, denied):
    with _deny(project / denied):
        result = await mem_context_diff(include="settings", scope="project_local")
    assert result.startswith("Error:") and "not accessible" in result
    expected = (
        ".memtomem/settings.json"
        if denied.startswith(".memtomem")
        else ".claude/settings.local.json"
    )
    assert expected in result and str(project) not in result


@pytest.mark.parametrize("name", ["config.d", "config.json", "config.d/runtime.json"])
async def test_scope_lookup_refuses_an_inaccessible_config(project, name):
    config_dir = Path.home() / ".memtomem"
    config_dir.mkdir()
    if name == "config.d":
        path = config_dir / name
        path.mkdir()
    elif name == "config.json":
        # config.d is absent and reachable, but config.json's parent through
        # the symlink is unsearchable. Keep the two probes independent.
        path = Path.home() / "private"
        path.mkdir()
        (config_dir / name).symlink_to(path / name)
    else:
        path = config_dir / name
        path.parent.mkdir()
        path.write_text('{"hooks":{"target_scope":"project_local"}}')
    with _deny(path):
        result = CliRunner().invoke(cli, ["context", "diff", "--include=settings"])
        mcp = await mem_context_diff(include="settings")
    assert result.exit_code == 1 and "not accessible" in result.output
    assert str(config_dir / name) in result.output
    assert mcp.startswith("Error:") and "not accessible" in mcp
    assert f"~/.memtomem/{name}" in mcp and str(Path.home()) not in mcp


def test_sync_reports_an_inaccessible_sidecar(project):
    target = project / ".claude/settings.local.json"
    lock = target.with_name(".settings.local.json.lock")
    lock.touch()
    with _deny(lock):
        result = CliRunner().invoke(
            cli, ["context", "sync", "--include=settings", "--scope=project_local"]
        )
    assert result.exit_code == 1
    assert f"Path is not accessible: {lock}" in result.output
    assert target.read_text() == '{"keep":true}'


def test_generate_reports_denied_access_through_a_target_symlink(project):
    target = project / ".claude/settings.local.json"
    private = project / "private"
    private.mkdir()
    target.rename(private / target.name)
    target.symlink_to(private / target.name)
    with _deny(private):
        result = CliRunner().invoke(
            cli, ["context", "generate", "--include=settings", "--scope=project_local", "--yes"]
        )
    assert result.exit_code == 1
    assert f"Path is not accessible: {target}" in result.output
    assert target.is_symlink() and target.read_text() == '{"keep":true}'
