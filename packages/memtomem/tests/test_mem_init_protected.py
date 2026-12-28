"""``mm mem init`` against ``indexing.read_only_memory_dirs`` (#4525).

A project root that overlaps a protected directory is refused by the configuration, so
registering one could keep memtomem from starting. ``_refused`` and ``_failed`` ask the dry
run and the command the same question and compare the whole sandbox (HOME and project).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from memtomem import config as _cfg
from memtomem import config_signature
from memtomem.cli import cli, mem_cmd
from memtomem.errors import ConfigError
from memtomem.memory_scope import is_project_tier_registered

from .helpers import init_git_repo, set_home
from .test_mem_init import _FoldedPath

READ_ONLY = "MEMTOMEM_INDEXING__READ_ONLY_MEMORY_DIRS"
PROJECT_DIRS = "MEMTOMEM_INDEXING__PROJECT_MEMORY_DIRS"
SCOPES = {
    "project_local": ("--scope", "project_local"),
    "project_shared": ("--scope", "project_shared", "--confirm-project-shared"),
}
WORK = str(Path("~/work"))  # as a message shows the entry: the way it was written
TIERS = {"project_local": "memories.local", "project_shared": "memories"}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".memtomem" / "config.d").mkdir(parents=True)
    (home / "vault").mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setattr(_cfg, "_override_path", lambda: home / ".memtomem" / "config.json")
    for name in list(os.environ):
        if name.upper().startswith("MEMTOMEM_INDEXING"):
            monkeypatch.delenv(name)
    return home


@pytest.fixture
def project(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = home / "work" / "proj"
    root.mkdir(parents=True)
    init_git_repo(monkeypatch, root)
    monkeypatch.chdir(root)
    return root


@pytest.fixture(params=sorted(SCOPES))
def scope(request: pytest.FixtureRequest) -> str:
    return request.param


def _mm(scope: str, *args: str) -> Result:
    return CliRunner().invoke(cli, ["mem", "init", *SCOPES[scope], *args])


def _tree(base: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(base).as_posix(): path.read_bytes() if path.is_file() else None
        for path in base.rglob("*")
    }


def _save(home: Path, indexing: dict[str, Any], **sections: Any) -> None:
    body = {"indexing": {"auto_discover": False, **indexing}, **sections}
    (home / ".memtomem" / "config.json").write_text(json.dumps(body), encoding="utf-8")


def _fragment(home: Path, name: str, indexing: dict[str, Any]) -> None:
    path = home / ".memtomem" / "config.d" / name
    path.write_text(json.dumps({"indexing": indexing}), encoding="utf-8")


def _load() -> _cfg.Mem2MemConfig:
    return config_signature._build_config(quiet=True)


def _refused(home: Path, scope: str) -> dict[str, Any]:
    """Both forms refuse because a root matches; neither writes. Returns the report."""
    before = _tree(home)
    dry = _mm(scope, "--dry-run", "--json")
    run = _mm(scope)
    assert _tree(home) == before
    assert dry.exit_code == 0, dry.output
    report = json.loads(dry.stdout)
    assert report["ready"] is False
    assert report["refusal"]["reason"] == "tier_protected"
    assert run.exit_code == 1
    assert run.stderr.strip().endswith(f"Error: {report['refusal']['message']}")
    return report


def _failed(home: Path, scope: str) -> str:
    """Both forms stop because the configuration does not load; neither writes."""
    before = _tree(home)
    dry = _mm(scope, "--dry-run", "--json")
    run = _mm(scope)
    assert _tree(home) == before
    assert dry.exit_code == run.exit_code == 1, (dry.output, run.output)
    message = json.loads(dry.stdout)["error"]
    assert isinstance(run.exception, SystemExit), run.exception
    assert run.stderr.strip().endswith(f"Error: {message}")
    return message


def _registers(project: Path, scope: str) -> None:
    dry = _mm(scope, "--dry-run", "--json")
    assert json.loads(dry.stdout)["refusal"] is None, dry.output
    run = _mm(scope)
    assert run.exit_code == 0, run.output
    tier = project / ".memtomem" / TIERS[scope]
    assert tier.is_dir()
    assert _cfg.project_memory_dir_registered(tier)


# ---------------------------------------------------------------------------
# The configuration loads, and a root matches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["config.json", "config.d"])
def test_project_below_a_protected_directory(
    home: Path, project: Path, scope: str, where: str
) -> None:
    protection = {"read_only_memory_dirs": ["~/work"]}
    if where == "config.json":
        _save(home, protection)
    else:
        _save(home, {})
        _fragment(home, "10.json", protection)
    report = _refused(home, scope)
    assert report["registered"] is False
    assert WORK in report["refusal"]["message"]
    assert _load().indexing.read_only_memory_dirs == [Path(WORK)]


@pytest.mark.parametrize(
    ("also", "reason"),
    [
        (None, "tier_protected"),
        ("broken marker", "entry_files_blocked"),
        ("ignored marker", "entry_files_overruled"),
    ],
)
def test_entry_files_setup_is_refused_before_it_writes(
    home: Path, project: Path, also: str | None, reason: str
) -> None:
    """Both forms name the same reason, also when the setup itself cannot work either."""
    _save(home, {"read_only_memory_dirs": ["~/work"]})
    if also == "ignored marker":
        (project / ".gitignore").write_text(".memtomem/shared-memory.json\n", encoding="utf-8")
    if also == "broken marker":
        marker = project / ".memtomem" / "shared-memory.json"
        marker.parent.mkdir()
        marker.write_text("{", encoding="utf-8")
    before = _tree(home)
    dry = _mm("project_shared", "--entry-files", "--dry-run", "--json")
    run = _mm("project_shared", "--entry-files")
    assert _tree(home) == before
    refusal = json.loads(dry.stdout)["refusal"]
    assert refusal["reason"] == reason
    assert run.exit_code == 1
    assert f"Error: {refusal['message']}" in run.stderr


@pytest.mark.parametrize("arrives", ["newer marker", "ignore rule"])
def test_entry_files_setup_reads_again_before_it_writes(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch, arrives: str
) -> None:
    """Another process can change the setup after the command's first look at it."""
    marker = project / ".memtomem" / "shared-memory.json"
    newer = '{"layout": "entry-files", "version": 2}'
    check = mem_cmd._check_registration

    def meanwhile(tier_dir: Path) -> tuple[bool, str | None]:
        if arrives == "newer marker":
            marker.parent.mkdir()
            marker.write_text(newer, encoding="utf-8")
        else:
            (project / ".gitignore").write_text(".memtomem/\n", encoding="utf-8")
        return check(tier_dir)

    _save(home, {})
    monkeypatch.setattr(mem_cmd, "_check_registration", meanwhile)
    run = _mm("project_shared", "--entry-files")
    assert run.exit_code == 1, run.output
    if arrives == "newer marker":
        assert marker.read_text(encoding="utf-8") == newer
    else:
        assert not marker.exists() and "the setup was not written" in run.stderr
    assert not (project / ".gitattributes").exists()
    assert not is_project_tier_registered(
        project / ".memtomem" / "memories", _load().indexing.project_memory_dirs
    )


def test_protected_directory_inside_the_tier(home: Path, project: Path, scope: str) -> None:
    inside = project / ".memtomem" / TIERS[scope] / "frozen"
    _save(home, {"read_only_memory_dirs": [str(inside)]})
    assert str(inside) in _refused(home, scope)["refusal"]["message"]


def test_variable_itself_protects(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(home, {})
    monkeypatch.setenv(READ_ONLY, '["~/work"]')
    assert WORK in _refused(home, scope)["refusal"]["message"]


@pytest.mark.parametrize(
    ("variable", "value"),
    [(READ_ONLY, "[]"), ("MEMTOMEM_INDEXING", '{"read_only_memory_dirs": []}')],
)
def test_saved_entry_hidden_by_a_variable(
    home: Path,
    project: Path,
    scope: str,
    variable: str,
    value: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _save(home, {"read_only_memory_dirs": ["~/work"]})
    monkeypatch.setenv(variable, value)
    message = _refused(home, scope)["refusal"]["message"]
    assert WORK in message
    assert f"once {variable} no longer replaces it" in message


def test_project_list_variable_does_not_hide_the_overlap(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(home, {"read_only_memory_dirs": ["~/work"]})
    monkeypatch.setenv(PROJECT_DIRS, "[]")
    _refused(home, scope)


def test_tier_registered_and_protected(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report keeps the real registration; the variable is what lets this load."""
    tier = project / ".memtomem" / TIERS[scope]
    tier.mkdir(parents=True)
    _save(home, {"read_only_memory_dirs": ["~/work"], "project_memory_dirs": [str(tier)]})
    monkeypatch.setenv(PROJECT_DIRS, "[]")
    assert _refused(home, scope)["registered"] is True


def test_root_that_registration_would_copy(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a saved list, registration saves every root in use, not only the tier.

    The variable hides the protection, so the vault root is in use. Without the variable
    the fragment naming that root is ignored; a copy in config.json would not be.
    """
    protection = {"read_only_memory_dirs": ["~/vault"]}
    _save(home, protection)
    _fragment(home, "10.json", protection)
    _fragment(home, "20.json", {"project_memory_dirs": ["~/vault/.memtomem/memories"]})
    monkeypatch.setenv(READ_ONLY, "[]")
    message = _refused(home, scope)["refusal"]["message"]
    assert message.startswith(str(Path("~/vault/.memtomem/memories")))
    assert READ_ONLY in message


def test_copied_root_that_differs_from_the_tier_only_in_case(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registration keeps both (#4091), so ``WindowsPath`` equality must not merge them here."""
    root = tmp_path.resolve()
    upper = _FoldedPath(root / "Repo" / ".memtomem" / "memories")
    lower = _FoldedPath(root / "repo" / ".memtomem" / "memories")
    protection = {"read_only_memory_dirs": [str(upper)]}
    _save(home, protection)
    _fragment(home, "10.json", protection)
    _fragment(home, "20.json", {"project_memory_dirs": [str(upper)]})
    monkeypatch.setenv(READ_ONLY, "[]")
    monkeypatch.setattr(_cfg, "Path", _FoldedPath)
    registered, message = mem_cmd._check_registration(lower)
    assert registered is False
    assert message is not None
    assert message.startswith(f"{upper}, which registering would save too, overlaps {upper}")


# ---------------------------------------------------------------------------
# The configuration does not load
# ---------------------------------------------------------------------------


def test_tier_registered_and_protected_without_the_variable(
    home: Path, project: Path, scope: str
) -> None:
    tier = project / ".memtomem" / TIERS[scope]
    _save(home, {"read_only_memory_dirs": ["~/work"], "project_memory_dirs": [str(tier)]})
    with pytest.raises(ConfigError):
        _load()
    assert "read_only_memory_dirs" in _failed(home, scope)


def test_unrelated_saved_overlap(home: Path, project: Path, scope: str) -> None:
    """This was a traceback after the project had been written to."""
    _save(home, {"read_only_memory_dirs": ["~/vault"], "memory_dirs": ["~/vault/notes"]})
    with pytest.raises(ConfigError):
        _load()
    assert "read_only_memory_dirs" in _failed(home, scope)


def test_unrelated_saved_overlap_hidden_by_a_variable(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(home, {"read_only_memory_dirs": ["~/vault"], "memory_dirs": ["~/vault/notes"]})
    monkeypatch.setenv(READ_ONLY, "[]")
    _load()
    message = _failed(home, scope)
    assert READ_ONLY in message
    assert "Nothing was changed" in message


def test_overlap_in_use_is_reported_before_a_hidden_load_that_fails(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _save(home, {"read_only_memory_dirs": ["~/vault"], "memory_dirs": ["~/vault/notes"]})
    monkeypatch.setenv(READ_ONLY, '["~/work"]')
    assert WORK in _refused(home, scope)["refusal"]["message"]
    monkeypatch.setenv(READ_ONLY, "[]")
    _failed(home, scope)


@pytest.mark.parametrize("content", ["{", "[]"])
def test_config_that_does_not_parse(home: Path, project: Path, scope: str, content: str) -> None:
    """The tolerant loads would take this file for one that protects nothing."""
    (home / ".memtomem" / "config.json").write_text(content, encoding="utf-8")
    tier = project / ".memtomem" / TIERS[scope]
    with pytest.raises(ValueError) as reading:
        _cfg.project_memory_dir_registered(tier)
    assert _failed(home, scope) == str(reading.value)


def test_command_with_a_saved_list_needs_the_whole_configuration(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Protection can come from ``config.d`` or a variable, so a saved list is not enough."""
    _save(home, {"project_memory_dirs": []})
    with monkeypatch.context() as patch:

        def fail(*args: object, **kwargs: object) -> None:
            raise ConfigError("the load failed")

        patch.setattr(config_signature, "_build_config", fail)
        assert _failed(home, scope) == "the load failed"
    _registers(project, scope)


def test_registration_whose_own_load_fails_is_an_error(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The configuration can change after the check; without a saved list it is loaded again."""

    def fail(_: Path) -> bool:
        raise ConfigError("the load failed")

    monkeypatch.setattr(mem_cmd, "register_project_memory_dir", fail)
    run = _mm(scope)
    assert run.exit_code == 1
    assert isinstance(run.exception, SystemExit), run.exception
    assert run.stderr.strip().endswith("Error: the load failed")


# ---------------------------------------------------------------------------
# Still registers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("protected", ["~/vault", "~/work/proj/docs", "~/work/proj2"])
def test_protected_directory_elsewhere(
    home: Path, project: Path, scope: str, protected: str
) -> None:
    _save(home, {"read_only_memory_dirs": [protected]})
    _registers(project, scope)
    tier = project / ".memtomem" / TIERS[scope]
    assert is_project_tier_registered(tier, _load().indexing.project_memory_dirs)


def test_rejected_section_elsewhere(home: Path, project: Path, scope: str) -> None:
    _save(home, {"read_only_memory_dirs": ["~/vault"]}, embedding={"dimension": "many"})
    _registers(project, scope)


def test_saved_root_that_only_the_variables_put_in_conflict(
    home: Path, project: Path, scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """config.json holds that root already, so this registration does not add the overlap."""
    vault = home / "vault" / ".memtomem" / "memories"
    _save(home, {"project_memory_dirs": [str(vault)]})
    monkeypatch.setenv(PROJECT_DIRS, "[]")
    monkeypatch.setenv(READ_ONLY, '["~/vault"]')
    _registers(project, scope)


def test_saved_list_with_a_null_entry(home: Path, project: Path, scope: str) -> None:
    _save(home, {"project_memory_dirs": [None]})
    _fragment(home, "10.json", {"read_only_memory_dirs": ["~/vault"]})
    _registers(project, scope)


# ---------------------------------------------------------------------------
# The registration read
# ---------------------------------------------------------------------------


def test_new_roots_are_what_a_registration_adds(home: Path, project: Path) -> None:
    tier = (project / ".memtomem" / "memories").resolve()
    other = home / "other" / ".memtomem" / "memories"
    _fragment(home, "10.json", {"project_memory_dirs": [str(other)]})
    found = _cfg.inspect_project_memory_dir(tier)
    assert (found.registered, found.new_roots) == (False, (tier, other))

    _save(home, {"project_memory_dirs": [str(other)]})
    found = _cfg.inspect_project_memory_dir(tier)
    assert (found.registered, found.new_roots) == (False, (tier,))

    assert _cfg.register_project_memory_dir(tier) is True
    found = _cfg.inspect_project_memory_dir(tier)
    assert (found.registered, found.new_roots) == (True, ())


def test_registration_read_of_a_saved_list_makes_no_full_load(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_full_load(*args: object, **kwargs: object) -> None:
        raise AssertionError("the registration read made a full configuration load")

    _save(home, {"project_memory_dirs": []})
    monkeypatch.setattr(config_signature, "_build_config", no_full_load)
    tier = project / ".memtomem" / "memories"
    assert _cfg.project_memory_dir_registered(tier) is False
    assert _cfg.register_project_memory_dir(tier) is True
    assert _cfg.project_memory_dir_registered(tier) is True
