"""``mm mem init --dry-run`` — a read-only report of the current state (#3797).

Every report goes through the top-level ``mm`` entry point, and ``_dry_run``
compares the whole sandbox (HOME and project) before and after each one.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from memtomem import config as _cfg
from memtomem import privacy
from memtomem.cli import cli, mem_cmd
from memtomem.cli.context_cmd import _GITIGNORE_MARKER, gitignore_marker_state

from .helpers import init_git_repo, set_home

SHARED = ("--scope", "project_shared")
CONFIRMED = (*SHARED, "--confirm-project-shared")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setattr(_cfg, "_override_path", lambda: home / ".memtomem" / "config.json")
    monkeypatch.delenv("MEMTOMEM_INDEXING__PROJECT_MEMORY_DIRS", raising=False)
    return home


@pytest.fixture
def project(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def git_project(project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``project`` with a real ``git init`` in place of the empty ``.git`` marker.

    For the project_local runs that get as far as the question to Git. The reports and
    the refusals before that keep the marker, so they do not depend on a Git executable.
    """
    shutil.rmtree(project / ".git")
    init_git_repo(monkeypatch, project)
    return project


def _mm(*args: str) -> Result:
    return CliRunner().invoke(cli, ["mem", "init", *args])


def _tree(base: Path) -> dict[str, tuple[int, int, bytes | str]]:
    """Every entry under *base*: mode, mtime, and a file's bytes or a link's target."""
    found: dict[str, tuple[int, int, bytes | str]] = {}
    for path in [base, *base.rglob("*")]:
        st = path.lstat()
        payload: bytes | str = b""
        if path.is_symlink():
            payload = os.readlink(path)
        elif path.is_file():
            payload = path.read_bytes()
        found[path.relative_to(base).as_posix()] = (st.st_mode, st.st_mtime_ns, payload)
    return found


def _dry_run(base: Path, *args: str) -> dict[str, Any]:
    before = _tree(base)
    result = _mm("--dry-run", "--json", *args)
    assert _tree(base) == before
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _refusal(base: Path, *args: str) -> str:
    report = _dry_run(base, *args)
    assert report["ready"] is False
    assert report["refusal"] is not None, report
    return report["refusal"]["reason"]


def _write_config(home: Path, value: object) -> None:
    path = home / ".memtomem" / "config.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"indexing": {"project_memory_dirs": value}}), encoding="utf-8")


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError:
        pytest.skip("symlinks are not available")


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


def test_fresh_project_reports_every_field(tmp_path: Path, home: Path, project: Path) -> None:
    assert _dry_run(tmp_path) == {
        "dry_run": True,
        "scope": "project_local",
        "project_root": str(Path.cwd()),
        "tier_dir": str((project / ".memtomem" / "memories.local").resolve()),
        "tier_dir_exists": False,
        "config_path": str(home / ".memtomem" / "config.json"),
        "config_dir_resolved": str((home / ".memtomem").resolve()),
        "registered": False,
        "gitignore": "absent",
        "needs_confirmation": False,
        "ready": False,
        "refusal": None,
    }


def test_subdirectory_reports_the_root_above_it(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "src").mkdir()
    monkeypatch.chdir(project / "src")
    assert _dry_run(tmp_path)["project_root"] == str(Path.cwd().parent)


def test_ready_after_a_real_run(tmp_path: Path, git_project: Path) -> None:
    assert _mm().exit_code == 0
    report = _dry_run(tmp_path)
    assert report["ready"] is True
    assert report["registered"] is True
    assert report["tier_dir_exists"] is True
    assert report["gitignore"] == "present"


def test_not_ready_without_the_marker(tmp_path: Path, git_project: Path) -> None:
    project = git_project
    assert _mm().exit_code == 0
    (project / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    report = _dry_run(tmp_path)
    assert report["gitignore"] == "absent"
    assert report["registered"] is True
    assert report["ready"] is False


def test_not_ready_without_the_directory(tmp_path: Path, git_project: Path) -> None:
    project = git_project
    assert _mm().exit_code == 0
    (project / ".memtomem" / "memories.local").rmdir()
    report = _dry_run(tmp_path)
    assert report["tier_dir_exists"] is False
    assert report["registered"] is True
    assert report["ready"] is False


def test_not_ready_without_the_registration(tmp_path: Path, home: Path, git_project: Path) -> None:
    assert _mm().exit_code == 0
    _write_config(home, [])
    report = _dry_run(tmp_path)
    assert report["tier_dir_exists"] is True
    assert report["gitignore"] == "present"
    assert report["registered"] is False
    assert report["ready"] is False


def test_marker_comment_alone_reports_present(tmp_path: Path, project: Path) -> None:
    """The field is the marker check, not Git's answer (#3796)."""
    (project / ".gitignore").write_text(f"{_GITIGNORE_MARKER}\n", encoding="utf-8")
    assert _dry_run(tmp_path)["gitignore"] == "present"


def test_human_output_names_the_same_facts(tmp_path: Path, project: Path) -> None:
    before = _tree(tmp_path)
    result = _mm("--dry-run")
    assert _tree(tmp_path) == before
    assert result.exit_code == 0
    lines = {
        key.strip(): value.strip()
        for key, sep, value in (line.partition(": ") for line in result.stdout.splitlines())
        if sep
    }
    assert lines["Project root"] == str(Path.cwd())
    assert lines["Registered (a run would not add it)"] == "no"
    assert lines[".gitignore marker"] == "absent"
    assert lines["Ready"] == "no"
    assert not any(key.startswith("Refusal") for key in lines)


def test_human_output_names_the_refusal(project: Path) -> None:
    (project / ".git").rmdir()
    (project / "pyproject.toml").write_text("", encoding="utf-8")
    result = _mm("--dry-run")
    assert result.exit_code == 0
    assert "Refusal (no_git_repo): --scope=project_local needs a git repository" in result.stdout
    assert "Registered (a run would not add it): not checked" in result.stdout


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def _same_message_as_run(base: Path, *args: str) -> None:
    message = _dry_run(base, *args)["refusal"]["message"]
    run = _mm(*args)
    assert run.exit_code != 0
    assert run.stderr.strip() == f"Error: {message}"


def test_no_project_root(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.chdir(bare)
    report = _dry_run(tmp_path)
    assert report["refusal"]["reason"] == "no_project_root"
    assert report["tier_dir"] is None
    assert report["registered"] is None
    assert report["config_dir_resolved"] is None
    _same_message_as_run(tmp_path)


def test_looping_config_directory_does_not_hide_a_project_refusal(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python 3.12 raises when it resolves the loop; the project is judged first."""
    _symlink(home / ".memtomem", home / ".memtomem", directory=True)
    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.chdir(bare)
    real_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self == home / ".memtomem":
            raise RuntimeError("Symlink loop")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert _refusal(tmp_path) == "no_project_root"


def test_pyproject_only_project_local(tmp_path: Path, project: Path) -> None:
    (project / ".git").rmdir()
    (project / "pyproject.toml").write_text("", encoding="utf-8")
    assert _refusal(tmp_path) == "no_git_repo"
    _same_message_as_run(tmp_path)


def test_pyproject_only_project_shared(tmp_path: Path, project: Path) -> None:
    (project / ".git").rmdir()
    (project / "pyproject.toml").write_text("", encoding="utf-8")
    assert _dry_run(tmp_path, *CONFIRMED)["refusal"] is None


def test_linked_tier(tmp_path: Path, project: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (project / ".memtomem").mkdir()
    _symlink(project / ".memtomem" / "memories.local", tmp_path / "elsewhere", directory=True)
    assert _refusal(tmp_path) == "tier_relinked"
    _same_message_as_run(tmp_path)


def test_linked_tier_is_reported_before_the_missing_git(tmp_path: Path, project: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    _symlink(project / ".memtomem", tmp_path / "elsewhere", directory=True)
    (project / ".git").rmdir()
    (project / "pyproject.toml").write_text("", encoding="utf-8")
    assert _refusal(tmp_path) == "tier_relinked"
    _same_message_as_run(tmp_path)


def test_linked_gitignore(tmp_path: Path, project: Path) -> None:
    target = tmp_path / "target"
    target.write_text(f"{_GITIGNORE_MARKER}\n", encoding="utf-8")
    _symlink(project / ".gitignore", target)
    assert _refusal(tmp_path) == "gitignore_link"
    _same_message_as_run(tmp_path)


def test_directory_at_gitignore(tmp_path: Path, project: Path) -> None:
    (project / ".gitignore").mkdir()
    assert _refusal(tmp_path) == "gitignore_not_regular"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a POSIX socket file")
def test_socket_at_gitignore(tmp_path: Path, project: Path) -> None:
    """A socket cannot be opened, so only the entry's type tells it apart."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(".gitignore")  # relative: the absolute path can exceed the limit
        assert _refusal(tmp_path) == "gitignore_not_regular"


def test_gitignore_is_reported_before_the_tier_type(tmp_path: Path, project: Path) -> None:
    (project / ".gitignore").mkdir()
    (project / ".memtomem").write_text("", encoding="utf-8")
    assert _refusal(tmp_path) == "gitignore_not_regular"


def test_non_utf8_gitignore(tmp_path: Path, project: Path) -> None:
    (project / ".gitignore").write_bytes(b"\xff\xfe bad\n")
    assert _refusal(tmp_path) == "gitignore_unreadable"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_fifo_at_gitignore_does_not_block(tmp_path: Path, home: Path, project: Path) -> None:
    os.mkfifo(project / ".gitignore")
    before = _tree(tmp_path)
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            "from memtomem.cli import cli; cli()",
            *"mem init --dry-run --json".split(),
        ],
        cwd=project,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert _tree(tmp_path) == before
    assert json.loads(done.stdout)["refusal"]["reason"] == "gitignore_not_regular"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
@pytest.mark.parametrize("swap", ["fifo", "link", "directory"])
def test_gitignore_swapped_after_the_check(
    project: Path, monkeypatch: pytest.MonkeyPatch, swap: str
) -> None:
    """The open neither blocks on a FIFO nor follows a link put there after ``lstat``."""
    entry = project / ".gitignore"
    entry.write_text("", encoding="utf-8")
    target = project / "target"
    target.write_text(f"{_GITIGNORE_MARKER}\n", encoding="utf-8")
    real_open = os.open

    def swapping_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == entry:
            # A blocking open would hang the suite instead of failing this test.
            assert flags & os.O_NONBLOCK
            entry.unlink()
            if swap == "fifo":
                os.mkfifo(entry)
            elif swap == "link":
                entry.symlink_to(target)
            else:
                entry.mkdir()
            opened.append(real_open(path, flags, *args, **kwargs))
            return opened[0]
        return real_open(path, flags, *args, **kwargs)

    opened: list[int] = []
    monkeypatch.setattr(os, "open", swapping_open)
    expected = "unreadable" if swap == "link" else "not_regular"
    assert gitignore_marker_state(project) == expected
    for fd in opened:
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(fd)


@pytest.mark.parametrize("entry", [".memtomem", ".memtomem/memories.local"])
def test_file_where_a_tier_directory_goes(tmp_path: Path, project: Path, entry: str) -> None:
    blocker = project / entry
    blocker.parent.mkdir(exist_ok=True)
    blocker.write_text("", encoding="utf-8")
    report = _dry_run(tmp_path)
    assert report["refusal"]["reason"] == "tier_not_directory"
    assert report["refusal"]["message"] == f"{Path.cwd() / entry} is not a directory."


def test_unregistrable_tier_path(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A filesystem root holding ``.git`` is the real case; a test cannot create one."""

    def refuse(_: Path) -> Path:
        raise ValueError("not a project memory tier directory")

    monkeypatch.setattr(mem_cmd, "canonical_project_tier_dir", refuse)
    assert _refusal(tmp_path) == "tier_path_invalid"


def test_canonical_check_rejects_a_tier_at_the_filesystem_root() -> None:
    root = Path(Path.cwd().anchor)
    with pytest.raises(ValueError, match="not a project memory tier directory"):
        _cfg.canonical_project_tier_dir(root / ".memtomem" / "memories.local")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, []])
def test_config_without_the_tier(tmp_path: Path, home: Path, project: Path, value: object) -> None:
    _write_config(home, value)
    report = _dry_run(tmp_path)
    assert report["registered"] is False


@pytest.mark.parametrize("override", ["absent", None, []])
def test_fragment_registration(tmp_path: Path, home: Path, project: Path, override: object) -> None:
    """A null saved value leaves the fragment's list; an empty list replaces it."""
    tier = project / ".memtomem" / "memories.local"
    tier.mkdir(parents=True)
    fragments = home / ".memtomem" / "config.d"
    fragments.mkdir(parents=True)
    (fragments / "10.json").write_text(
        json.dumps({"indexing": {"project_memory_dirs": [str(tier)]}}), encoding="utf-8"
    )
    if override != "absent":
        _write_config(home, override)
    report = _dry_run(tmp_path)
    assert report["registered"] is (override != [])
    assert _cfg.register_project_memory_dir(tier) is not report["registered"]


@pytest.mark.parametrize("saved", [True, False])
def test_environment_counts_only_without_a_saved_list(
    tmp_path: Path, home: Path, project: Path, monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    """The registrar's rule: a saved list is the answer, even where the environment wins."""
    tier = (project / ".memtomem" / "memories.local").resolve()
    _write_config(home, [] if saved else None)
    monkeypatch.setenv("MEMTOMEM_INDEXING__PROJECT_MEMORY_DIRS", json.dumps([str(tier)]))
    report = _dry_run(tmp_path)
    assert report["registered"] is not saved
    assert _cfg.register_project_memory_dir(tier) is saved


def test_environment_override_does_not_change_ready(
    tmp_path: Path, git_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ready`` is whether a run changes anything, not whether the tier is in use."""
    assert _mm().exit_code == 0
    monkeypatch.setenv("MEMTOMEM_INDEXING__PROJECT_MEMORY_DIRS", "[]")
    assert _dry_run(tmp_path)["ready"] is True
    before = _tree(tmp_path / "proj")
    assert "Already initialized" in _mm().output
    assert _tree(tmp_path / "proj") == before


def test_saved_list_is_reported_without_loading_the_rest(
    tmp_path: Path, home: Path, git_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A saved list is the answer for both a run and the report: no full load is made."""
    import memtomem.config_signature as config_signature

    def no_full_load(*args: object, **kwargs: object) -> None:
        raise AssertionError("the registration read made a full configuration load")

    path = home / ".memtomem" / "config.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"indexing": {"project_memory_dirs": []}}), encoding="utf-8")
    monkeypatch.setattr(config_signature, "_build_config", no_full_load)
    assert _dry_run(tmp_path)["registered"] is False
    result = _mm()
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("content", ["{", "[]"])
def test_unreadable_config_is_an_error_not_a_report(
    tmp_path: Path, home: Path, git_project: Path, content: str
) -> None:
    path = home / ".memtomem" / "config.json"
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")
    before = _tree(tmp_path)
    as_json = _mm("--dry-run", "--json")
    human = _mm("--dry-run")
    assert _tree(tmp_path) == before
    assert as_json.exit_code == human.exit_code == 1
    message = json.loads(as_json.stdout)["error"]
    assert human.stderr.strip() == f"Error: {message}"
    run = _mm()
    assert run.exit_code == 1
    assert run.stderr.strip() == f"Error: {message}"


@pytest.mark.parametrize(
    "bad_value",
    ["/vault/.memtomem/memories", 123, True, {"path": "/vault/.memtomem/memories"}],
)
def test_non_list_project_memory_dirs_is_an_error_and_leaves_config_unchanged(
    tmp_path: Path, home: Path, git_project: Path, bad_value: object
) -> None:
    """A non-null, non-list saved value refuses across dry-run and real run (#4387)."""
    path = home / ".memtomem" / "config.json"
    path.parent.mkdir()
    before_text = json.dumps(
        {"indexing": {"auto_discover": False, "project_memory_dirs": bad_value}}
    )
    path.write_text(before_text, encoding="utf-8")

    before = _tree(tmp_path)
    as_json = _mm("--dry-run", "--json")
    human = _mm("--dry-run")
    assert _tree(tmp_path) == before
    assert as_json.exit_code == human.exit_code == 1
    message = json.loads(as_json.stdout)["error"]
    assert "indexing.project_memory_dirs" in message
    assert human.stderr.strip() == f"Error: {message}"

    run = _mm("--scope", "project_shared", "--confirm-project-shared")
    assert run.exit_code == 1
    assert run.stderr.strip().endswith(f"Error: {message}")
    assert path.read_text(encoding="utf-8") == before_text


@pytest.mark.parametrize("source", ["config.json", "config.d"])
def test_model_attribute_key_does_not_stop_the_full_load(
    tmp_path: Path, home: Path, project: Path, source: str
) -> None:
    """With no saved list the registration list comes from a full load, which no longer
    fails on a section key naming a model attribute (#3842).

    The registration is a ``config.d`` value (one in ``config.json`` would be a saved list
    and skip the full load). With the key in the same fragment, ``registered`` shows the
    fragment loader read past it. With the key in ``config.json``, which loads after
    ``config.d``, the case shows only that the load does not fail; that the override
    loader applies the rest of the section is pinned in ``test_config_overrides.py``.
    """
    tier = str((project / ".memtomem" / "memories.local").resolve())
    fragment: dict[str, Any] = {"project_memory_dirs": [tier]}
    (home / ".memtomem" / "config.d").mkdir(parents=True)
    if source == "config.json":
        bad = json.dumps({"indexing": {"model_fields_set": 1}})
        (home / ".memtomem" / "config.json").write_text(bad, encoding="utf-8")
    else:
        fragment = {"model_fields_set": 1, **fragment}
    (home / ".memtomem" / "config.d" / "10.json").write_text(
        json.dumps({"indexing": fragment}), encoding="utf-8"
    )
    assert _dry_run(tmp_path)["registered"] is True
    before = _tree(tmp_path)
    human = _mm("--dry-run")
    assert _tree(tmp_path) == before
    assert human.exit_code == 0, human.output
    assert human.exception is None


def test_failed_full_load_is_an_error_not_a_traceback(
    tmp_path: Path, home: Path, project: Path
) -> None:
    """With no saved list a full load that fails is the report's error."""
    (home / ".memtomem" / "config.d").mkdir(parents=True)
    (home / ".memtomem" / "config.d" / "10.json").write_text(
        json.dumps({"indexing": {"read_only_memory_dirs": "bad"}}), encoding="utf-8"
    )
    before = _tree(tmp_path)
    as_json = _mm("--dry-run", "--json")
    human = _mm("--dry-run")
    assert _tree(tmp_path) == before
    assert as_json.exception is None or isinstance(as_json.exception, SystemExit)
    assert human.exception is None or isinstance(human.exception, SystemExit)
    assert as_json.exit_code == human.exit_code == 1
    message = json.loads(as_json.stdout)["error"]
    assert "read_only_memory_dirs" in message
    assert human.stderr.strip() == f"Error: {message}"


def test_retargeted_config_directory_changes_the_report(
    tmp_path: Path, home: Path, project: Path
) -> None:
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    link = home / ".memtomem"
    _symlink(link, tmp_path / "a", directory=True)
    first = _dry_run(tmp_path)
    link.unlink()
    _symlink(link, tmp_path / "b", directory=True)
    second = _dry_run(tmp_path)
    assert first["config_path"] == second["config_path"]
    assert first["config_dir_resolved"] == str((tmp_path / "a").resolve())
    assert second["config_dir_resolved"] == str((tmp_path / "b").resolve())


# ---------------------------------------------------------------------------
# Consent and flags
# ---------------------------------------------------------------------------


def test_project_shared_never_prompts_or_records_consent(
    tmp_path: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        privacy, "emit_project_shared_confirmation", lambda **kw: emitted.append(kw)
    )
    unconfirmed = _dry_run(tmp_path, *SHARED)
    confirmed = _dry_run(tmp_path, *CONFIRMED)
    assert emitted == []
    assert unconfirmed["needs_confirmation"] is True
    assert confirmed["needs_confirmation"] is False
    # The unconfirmed report carries everything the user is asked about.
    assert {**unconfirmed, "needs_confirmation": False} == confirmed
    assert confirmed["gitignore"] == "not_applicable"
    assert confirmed["refusal"] is None
    # The spy does see the event the real run records.
    assert _mm(*CONFIRMED).exit_code == 0
    assert [event["surface"] for event in emitted] == ["cli_mm_init"]


def test_project_shared_ready_needs_the_flag(tmp_path: Path, project: Path) -> None:
    assert _mm(*CONFIRMED).exit_code == 0
    assert _dry_run(tmp_path, *SHARED)["ready"] is False
    assert _dry_run(tmp_path, *CONFIRMED)["ready"] is True


@pytest.mark.parametrize("args", [(), SHARED, CONFIRMED])
def test_json_without_dry_run_is_refused(
    tmp_path: Path, project: Path, args: tuple[str, ...]
) -> None:
    before = _tree(tmp_path)
    result = _mm("--json", *args)
    assert _tree(tmp_path) == before
    assert result.exit_code == 2
    assert "--json requires --dry-run" in result.stderr
    assert result.stdout == ""
