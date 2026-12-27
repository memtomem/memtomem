"""``mm mem init`` — project memory tier init/register verb (#1700).

Pins the ADR-0011 opt-in contract:

1. The verb creates ``<project>/.memtomem/memories[.local]`` and registers
   it in ``indexing.project_memory_dirs`` via a locked, atomic
   read-modify-write on ``config.json``.
2. Registration is an explicit trust operation: a project marker
   (``.git`` / ``pyproject.toml``) is hard-required, ``project_shared``
   passes Gate B, and for ``project_local`` the ``.gitignore`` guard is
   established *before* registration (a failed write aborts, leaving
   nothing registered).
3. ``register_project_memory_dir`` survives concurrent registrations
   (cross-process lock) and preserves fragment-contributed entries
   (config.json is REPLACE-on-load, so the aggregate list is pinned).
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem import config as _cfg
from memtomem.cli.context_cmd import _GITIGNORE_MARKER, _GITIGNORE_PATTERNS
from memtomem.config import (
    Mem2MemConfig,
    load_config_d,
    load_config_overrides,
    register_project_memory_dir,
)
from memtomem.memory_scope import is_project_tier_registered, project_tier_dir

from .helpers import init_git_repo, set_home


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HOME + ``_override_path`` pointing into it."""
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    override = home / ".memtomem" / "config.json"
    monkeypatch.setattr(_cfg, "_override_path", lambda: override)
    return home


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A marker-bearing project root, with cwd inside it."""
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def git_project(project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """``project`` with a real ``git init`` in place of the empty ``.git`` marker.

    For the project_local runs that get as far as the question to Git; every other
    test keeps the marker, so what it checks does not depend on a Git executable.
    """
    shutil.rmtree(project / ".git")
    init_git_repo(monkeypatch, project)
    return project


def _invoke(args: list[str], **kwargs):
    from memtomem.cli.mem_cmd import mem

    return CliRunner().invoke(mem, args, **kwargs)


def _loaded_config() -> Mem2MemConfig:
    cfg = Mem2MemConfig()
    load_config_d(cfg, quiet=True)
    load_config_overrides(cfg, migrate=False)
    return cfg


# ---------------------------------------------------------------------------
# CLI contract
# ---------------------------------------------------------------------------


def test_init_project_local_creates_registers_and_gitignores(home: Path, git_project: Path) -> None:
    project = git_project
    result = _invoke(["init"])
    assert result.exit_code == 0, result.output

    tier = project / ".memtomem" / "memories.local"
    assert tier.is_dir()

    # Registered — round-trip through the real loader, and the exact
    # membership check every write surface uses.
    cfg = _loaded_config()
    assert is_project_tier_registered(tier, cfg.indexing.project_memory_dirs)

    # .gitignore guard block landed (before registration — see ordering test).
    gitignore = (project / ".gitignore").read_text(encoding="utf-8")
    assert ".memtomem/*.local/" in gitignore

    # Under HOME the persisted entry is tilde-relativized (portable-paths
    # parity with ``memory_dirs``) — but this project lives OUTSIDE the
    # isolated HOME, so the raw entry stays absolute here; parity is pinned
    # separately in test_register_relativizes_under_home.

    # The note describes how running processes see the tier. Neither needs a
    # restart. The MCP server reconciles roots on each tool call that reaches
    # the store (test_server_watch_roots_reconcile.py); ``mem_do(action="help")``
    # answers before that, hence "memory operation". mm web reloads its config
    # on GET /api/config, which settings-config.js sends on every page load
    # (test_web_hot_reload.py, project-tier tests).
    assert "on its next memory operation" in result.output
    assert "the next time its page loads" in result.output
    assert "restart" not in result.output


def test_init_is_idempotent(home: Path, git_project: Path) -> None:
    assert _invoke(["init"]).exit_code == 0
    rerun = _invoke(["init"])
    assert rerun.exit_code == 0
    assert "Already initialized" in rerun.output

    cfg = _loaded_config()
    entries = [str(d) for d in cfg.indexing.project_memory_dirs]
    assert len(entries) == len(set(entries)) == 1


def test_init_requires_project_marker(home: Path, tmp_path: Path, monkeypatch) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.chdir(bare)
    result = _invoke(["init"])
    assert result.exit_code != 0
    assert "git init" in result.output
    assert not (bare / ".memtomem").exists()
    assert _loaded_config().indexing.project_memory_dirs == []


def test_init_project_shared_gate_b(home: Path, project: Path) -> None:
    # Declined interactive confirm → abort, nothing created or registered.
    refused = _invoke(["init", "--scope", "project_shared"], input="n\n")
    assert refused.exit_code != 0
    assert not (project / ".memtomem" / "memories").exists()
    assert _loaded_config().indexing.project_memory_dirs == []

    # Explicit flag → proceeds.
    ok = _invoke(["init", "--scope", "project_shared", "--confirm-project-shared"])
    assert ok.exit_code == 0, ok.output
    tier = project / ".memtomem" / "memories"
    assert tier.is_dir()
    assert is_project_tier_registered(tier, _loaded_config().indexing.project_memory_dirs)


def test_init_gitignore_failure_aborts_before_registration(home: Path, project: Path) -> None:
    """Codex design-gate Major: git protection FIRST, registration last.

    ``.gitignore`` as a directory makes the append raise ``OSError``
    deterministically (no chmod, works under root CI). The verb must
    abort with the local tier neither created nor registered.
    """
    (project / ".gitignore").mkdir()
    result = _invoke(["init"])
    assert result.exit_code != 0
    assert "Aborting before registration" in result.output
    assert not (project / ".memtomem" / "memories.local").exists()
    assert _loaded_config().indexing.project_memory_dirs == []


def test_init_project_local_pyproject_only_refused(home: Path, tmp_path, monkeypatch) -> None:
    """project_local needs a git repo: a pyproject-only project cannot
    gitignore the draft tier, so a later ``git init`` would track it.
    Refuse rather than register-and-warn (Codex review of #1700)."""
    root = tmp_path / "pyproj"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    monkeypatch.chdir(root)
    result = _invoke(["init"])
    assert result.exit_code != 0
    assert "git init" in result.output
    assert not (root / ".memtomem").exists()
    assert _loaded_config().indexing.project_memory_dirs == []


@pytest.mark.parametrize("has_pyproject", [True, False])
def test_init_project_local_vanished_git_refused_before_registration(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch, has_pyproject: bool
) -> None:
    """If ``.git`` disappears between the initial gate and ``_append_gitignore_marker``,
    neither ``.memtomem`` nor registration is created (#3836)."""
    from memtomem.cli import mem_cmd

    if has_pyproject:
        (project / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")

    real_append = mem_cmd._append_gitignore_marker

    def vanish_git_then_append(root: Path) -> tuple[bool, str]:
        shutil.rmtree(root / ".git")
        return real_append(root)

    monkeypatch.setattr(mem_cmd, "_append_gitignore_marker", vanish_git_then_append)
    result = _invoke(["init"])
    assert result.exit_code != 0
    assert "git init" in result.output
    assert not (project / ".memtomem").exists()
    assert not (project / ".gitignore").exists()
    assert _loaded_config().indexing.project_memory_dirs == []


@pytest.mark.parametrize(
    ("args", "entry"),
    [
        ([], ".memtomem"),
        ([], ".memtomem/memories.local"),
        (["--scope", "project_shared", "--confirm-project-shared"], ".memtomem"),
        (["--scope", "project_shared", "--confirm-project-shared"], ".memtomem/memories"),
    ],
)
def test_init_file_at_tier_path_refuses_before_gitignore_or_registration(
    home: Path, project: Path, args: list[str], entry: str
) -> None:
    """A non-directory entry at ``.memtomem`` or the tier dir refuses with no
    ``.gitignore`` write and no registration (#3836)."""
    blocker = project / entry
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("keep\n", encoding="utf-8")

    result = _invoke(["init", *args])
    assert result.exit_code != 0
    assert "is not a directory" in result.output
    assert blocker.read_text(encoding="utf-8") == "keep\n"
    assert not (project / ".gitignore").exists()
    assert _loaded_config().indexing.project_memory_dirs == []


def test_init_non_utf8_gitignore_refuses_before_registration(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-UTF-8 ``.gitignore`` is refused cleanly both upfront and on a race (#3836)."""
    from memtomem.cli import mem_cmd

    gitignore = project / ".gitignore"
    raw = b"\xff\xfe bad\n"
    gitignore.write_bytes(raw)

    result = _invoke(["init"])
    assert result.exit_code != 0
    assert "Aborting before registration" in result.output
    assert gitignore.read_bytes() == raw
    assert not (project / ".memtomem").exists()
    assert _loaded_config().indexing.project_memory_dirs == []

    # Race after gitignore_marker_state returns "absent": _append_gitignore_marker's
    # UnicodeDecodeError must also abort cleanly.
    monkeypatch.setattr(mem_cmd, "gitignore_marker_state", lambda _root: "absent")
    race_result = _invoke(["init"])
    assert race_result.exit_code != 0
    assert "Aborting before registration" in race_result.output
    assert gitignore.read_bytes() == raw
    assert not (project / ".memtomem").exists()
    assert _loaded_config().indexing.project_memory_dirs == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_init_fifo_gitignore_refuses_without_blocking(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A FIFO at ``.gitignore`` refuses immediately in a bounded run (#3836)."""
    from memtomem.cli import mem_cmd

    fifo = project / ".gitignore"
    os.mkfifo(fifo)

    done = subprocess.run(
        [sys.executable, "-c", "from memtomem.cli import cli; cli()", "mem", "init"],
        cwd=project,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert done.returncode != 0
    assert "Aborting before registration" in done.stderr
    assert not (project / ".memtomem").exists()
    assert _loaded_config().indexing.project_memory_dirs == []

    # Race after gitignore_marker_state returns "absent": _append_gitignore_marker
    # must also refuse without blocking.
    monkeypatch.setattr(mem_cmd, "gitignore_marker_state", lambda _root: "absent")
    race_result = _invoke(["init"])
    assert race_result.exit_code != 0
    assert "Aborting before registration" in race_result.output
    assert not (project / ".memtomem").exists()
    assert _loaded_config().indexing.project_memory_dirs == []


def test_init_project_shared_pyproject_only_allowed(home: Path, tmp_path, monkeypatch) -> None:
    """project_shared has no gitignore dependency (its tier is meant to be
    tracked), so a pyproject-only project may still initialize it."""
    root = tmp_path / "pyproj_shared"
    root.mkdir()
    (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    monkeypatch.chdir(root)
    result = _invoke(["init", "--scope", "project_shared", "--confirm-project-shared"])
    assert result.exit_code == 0, result.output
    tier = root / ".memtomem" / "memories"
    assert is_project_tier_registered(tier, _loaded_config().indexing.project_memory_dirs)


def test_init_resolves_write_surface_project_context(home: Path, git_project: Path) -> None:
    """The exact seam ``mem_add`` uses: after init, the cwd resolves to the
    project root via the registered dirs (no server restart needed for
    fresh-process CLI writes)."""
    from memtomem.server.tools.search import _resolve_project_context_from_dirs

    project = git_project
    assert _invoke(["init"]).exit_code == 0
    cfg = _loaded_config()
    resolved = _resolve_project_context_from_dirs(cfg.indexing.project_memory_dirs)
    assert resolved is not None
    assert resolved == project.resolve()


# ---------------------------------------------------------------------------
# project_local: Git's answer decides "protected", not the marker comment (#3796)
# ---------------------------------------------------------------------------

_BLOCK = (_GITIGNORE_MARKER, *_GITIGNORE_PATTERNS)


def _write_gitignore(root: Path, *lines: str) -> None:
    (root / ".gitignore").write_text("\n".join(lines) + "\n", encoding="utf-8")


# Distinguish an unignored tier from a failed Git command or the wrong working tree.
_NOT_IGNORED = "Git does not report"
_UNANSWERED = "could not ask Git"
_OTHER_WORKTREE = "not for the project root"
_ALIASED_IN_INDEX = "Git already tracks"


def _assert_refused_before_registration(result, reason: str) -> None:
    assert result.exit_code != 0, result.output
    assert reason in result.output, result.output
    assert "Aborting before registration" in result.output
    assert _loaded_config().indexing.project_memory_dirs == []


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, check=True, timeout=60
    ).stdout


def _fake_git(
    monkeypatch: pytest.MonkeyPatch,
    *,
    returncode=0,
    stderr="",
    raises=None,
    toplevel=None,
    ls_files=None,
):
    """Replace ``subprocess.run`` and return the ``(args, kwargs)`` of each call.

    ``shutil.which`` answers with an absolute path too, so a run reaches the replaced
    ``subprocess.run`` on a machine without Git; a test that wants another answer from
    ``which`` sets it after this call.
    """
    calls: list[tuple[list[str], dict]] = []

    def run(args, **kwargs):
        calls.append((list(args), kwargs))
        if raises is not None:
            raise raises
        if args[-1] == "--show-toplevel":
            if isinstance(toplevel, subprocess.CompletedProcess):
                return toplevel
            out = os.fsencode(args[2]) + b"\n" if toplevel is None else toplevel
            return subprocess.CompletedProcess(args, 0, out, b"")
        if "ls-files" in args and ls_files is not None:
            return ls_files
        return subprocess.CompletedProcess(args, returncode, b"", stderr.encode("utf-8"))

    monkeypatch.setattr(
        shutil, "which", lambda *_a, **_k: os.path.join(os.sep, "usr", "bin", "git")
    )
    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param((_GITIGNORE_MARKER,), id="marker-comment-only"),
        pytest.param((*_BLOCK, "!.memtomem/memories.local/"), id="directory-re-included"),
        pytest.param((_GITIGNORE_MARKER, ".memtomem/memories.local/*"), id="files-only-rule"),
    ],
)
def test_init_refuses_when_git_does_not_ignore_the_tier(
    home: Path, git_project: Path, lines: tuple[str, ...]
) -> None:
    """The marker comment is not the guard: Git is asked about the tier directory."""
    _write_gitignore(git_project, *lines)
    before = (git_project / ".gitignore").read_bytes()

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _NOT_IGNORED)
    assert (git_project / ".gitignore").read_bytes() == before
    assert ".memtomem/*.local/" in result.output
    assert "git check-ignore -v -n -- .memtomem/memories.local" in result.output
    # Nothing in the caller's environment changed the question, so the message does
    # not tell the user to unset anything.
    assert "GIT_DIR" not in result.output


def test_init_refuses_when_a_file_under_the_tier_is_tracked(home: Path, git_project: Path) -> None:
    _write_gitignore(git_project, *_BLOCK)
    tier = git_project / ".memtomem" / "memories.local"
    tier.mkdir(parents=True)
    (tier / "note.md").write_text("x\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "-f", "--", ".memtomem/memories.local/note.md"],
        cwd=git_project,
        check=True,
        timeout=60,
    )

    _assert_refused_before_registration(_invoke(["init"]), _NOT_IGNORED)


def test_init_accepts_any_rule_that_ignores_the_tier(home: Path, git_project: Path) -> None:
    """The marker comment is there, the pattern lines are not, and another line ignores
    the tier: Git's answer is what counts, so the run registers and leaves the file alone."""
    gitignore = git_project / ".gitignore"
    gitignore.write_text(f"{_GITIGNORE_MARKER}\n.memtomem/\n", encoding="utf-8")
    before = gitignore.read_bytes()

    result = _invoke(["init"])

    assert result.exit_code == 0, result.output
    assert gitignore.read_bytes() == before
    tier = git_project / ".memtomem" / "memories.local"
    assert is_project_tier_registered(tier, _loaded_config().indexing.project_memory_dirs)


def test_init_refused_rerun_keeps_the_registration_and_claims_no_directory_state(
    home: Path, git_project: Path
) -> None:
    assert _invoke(["init"]).exit_code == 0
    tier = git_project / ".memtomem" / "memories.local"
    (tier / "note.md").write_text("x\n", encoding="utf-8")
    _write_gitignore(git_project, _GITIGNORE_MARKER)
    registered = _loaded_config().indexing.project_memory_dirs
    assert len(registered) == 1

    result = _invoke(["init"])

    assert result.exit_code != 0, result.output
    assert _NOT_IGNORED in result.output
    assert "Aborting before registration" in result.output
    assert "did not change the registration" in result.output
    assert "created" not in result.output.lower()
    assert "empty" not in result.output.lower()
    assert _loaded_config().indexing.project_memory_dirs == registered


def test_init_asks_about_the_repository_at_the_root_not_the_callers_git_variables(
    home: Path, git_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run started from a Git hook inherits ``GIT_DIR`` and ``GIT_WORK_TREE`` of the
    repository that hook belongs to. Here that repository ignores the tier and the
    project does not, so an answer taken from it would register the project."""
    other = tmp_path / "other"
    init_git_repo(monkeypatch, other)
    _write_gitignore(other, *_BLOCK)
    # Git answers for a directory that is not there as "not ignored", which would refuse
    # the project whatever environment the check ran in.
    (other / ".memtomem" / "memories.local").mkdir(parents=True)
    _write_gitignore(git_project, _GITIGNORE_MARKER)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _NOT_IGNORED)
    # The diagnostic commands run in the user's shell with those variables set, where
    # they would answer for the other repository, so the message says to unset them.
    assert "GIT_DIR" in result.output
    assert "unset" in result.output


def test_a_users_default_ignore_file_does_not_make_the_marker_only_project_ignored(
    home: Path, git_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git reads ``$XDG_CONFIG_HOME/git/ignore`` when ``core.excludesFile`` is unset. A
    developer whose file ignores ``.memtomem/`` must not turn the refusal below into a
    success, so ``init_git_repo`` pins the repository's own ``core.excludesFile``."""
    ignore = tmp_path / "xdg" / "git" / "ignore"
    ignore.parent.mkdir(parents=True)
    ignore.write_text(".memtomem/\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    _write_gitignore(git_project, _GITIGNORE_MARKER)

    _assert_refused_before_registration(_invoke(["init"]), _NOT_IGNORED)


def test_init_drops_the_four_repository_variables_and_keeps_the_rest_of_the_environment(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the variables that name a repository are dropped; configuration the caller
    passed through ``GIT_CONFIG_*`` stays in Git's view (a documented limit)."""
    kept = {"GIT_CONFIG_COUNT": "0", "MM_TEST_SENTINEL": "kept"}
    dropped = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
    calls = _fake_git(monkeypatch)
    for name in dropped:
        monkeypatch.setenv(name, "/nonexistent")
    for name, value in kept.items():
        monkeypatch.setenv(name, value)

    assert _invoke(["init"]).exit_code == 0

    assert [args[3:] for args, _ in calls] == [
        ["check-ignore", "--quiet", "--", ".memtomem/memories.local"],
        ["rev-parse", "--show-toplevel"],
        ["--icase-pathspecs", "ls-files", "-z", "--", ".memtomem"],
    ]
    for _, kwargs in calls:
        env = kwargs["env"]
        assert [name for name in dropped if name in env] == []
        assert {name: env.get(name) for name in kept} == kept


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_init_refuses_when_the_dot_git_directory_is_not_a_repository(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An empty ``.git`` is the marker but not a repository: Git cannot answer. The
    # ceiling keeps Git from finding a repository above the test's temp directory.
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(project.parent.resolve()))
    monkeypatch.setenv("LC_ALL", "C")  # the diagnosis below is Git's English text

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _UNANSWERED)
    assert "not a git repository" in result.output
    assert "git was not found" not in result.output


def test_init_refuses_when_git_is_not_installed(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_git(monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: None)

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _UNANSWERED)
    assert "git was not found on PATH" in result.output
    assert calls == []


@pytest.mark.parametrize(
    ("fake", "expected"),
    [
        pytest.param({"returncode": 2}, "status 2", id="no-diagnostic"),
        pytest.param(
            {"returncode": 128, "stderr": "fatal: dubious ownership\n"},
            "fatal: dubious ownership",
            id="git-error",
        ),
        pytest.param({"raises": subprocess.TimeoutExpired(["git"], 20)}, "no answer", id="timeout"),
        pytest.param(
            {"raises": PermissionError("denied")}, "PermissionError: denied", id="oserror"
        ),
    ],
)
def test_init_refuses_when_git_gives_no_answer(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch, fake: dict, expected: str
) -> None:
    _fake_git(monkeypatch, **fake)

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _UNANSWERED)
    assert expected in result.output


def test_init_runs_the_git_that_which_found_and_hands_the_root_to_git_not_to_cwd(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``shutil.which`` returns a relative path when ``PATH`` has a relative entry, and
    that path only names the file it found from the directory it was found in. Run with
    ``cwd`` set to the project it would name a file inside the project (measured: the
    project's ``bin/git`` ran instead of the one that was found). So the executable is
    passed on exactly as found, from the caller's directory, and the root goes to
    ``git -C``."""
    found = os.path.join("link", os.pardir, "bin", "git")
    subdirectory = project / "sub"
    subdirectory.mkdir()
    monkeypatch.chdir(subdirectory)
    calls = _fake_git(monkeypatch)
    monkeypatch.setattr(shutil, "which", lambda *_a, **_k: found)

    result = _invoke(["init"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 3
    for args, kwargs in calls:
        assert args[:2] == [found, "-C"]
        assert Path(args[2]).resolve() == project.resolve()
        assert "cwd" not in kwargs


# ---------------------------------------------------------------------------
# project_local: the answer has to be about the root's own working tree (#3889)
# ---------------------------------------------------------------------------


def _assert_wrong_worktree(root: Path, other: Path) -> None:
    _write_gitignore(root, _GITIGNORE_MARKER)
    (root / ".memtomem" / "memories.local").mkdir(parents=True)
    # Verify that check-ignore alone would pass and Git actually found the other tree.
    _git(root, "check-ignore", "--quiet", "--", ".memtomem/memories.local")
    top = _git(root, "rev-parse", "--show-toplevel").removesuffix(b"\n")
    assert other.samefile(os.fsdecode(top))

    _assert_refused_before_registration(_invoke(["init"]), _OTHER_WORKTREE)


def test_init_refuses_when_a_repository_above_the_root_answers(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty .git marks the project but Git continues up to the parent repository."""
    parent = tmp_path / "parent"
    init_git_repo(monkeypatch, parent)
    _write_gitignore(parent, ".memtomem/")
    root = parent / "nested"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.resolve()))

    _assert_wrong_worktree(root, parent)


def test_init_refuses_when_core_worktree_names_another_directory(
    home: Path, git_project: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    (other / ".memtomem" / "memories.local").mkdir(parents=True)
    _write_gitignore(other, *_BLOCK)
    _git(git_project, "config", "core.worktree", str(other))

    _assert_wrong_worktree(git_project, other)


def test_init_registers_a_linked_worktree(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A linked worktree's .git is a file and its top-level directory is its own."""
    main = tmp_path / "main"
    init_git_repo(monkeypatch, main)
    _git(
        main,
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "user.name=t",
        "commit",
        "--allow-empty",
        "-qm",
        "init",
    )
    linked = tmp_path / "linked worktree"
    _git(main, "worktree", "add", "-q", "--detach", str(linked))
    assert (linked / ".git").is_file()
    monkeypatch.chdir(linked)

    result = _invoke(["init"])

    assert result.exit_code == 0, result.output
    tier = linked / ".memtomem" / "memories.local"
    assert is_project_tier_registered(tier, _loaded_config().indexing.project_memory_dirs)


@pytest.mark.parametrize(
    "toplevel",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b".\n", id="relative"),
        pytest.param(b"\xff\n", id="invalid-path"),
        pytest.param(subprocess.CompletedProcess([], 128, b"", b"fatal: failed"), id="git-error"),
    ],
)
def test_init_refuses_when_the_worktree_cannot_be_verified(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch, toplevel
) -> None:
    _fake_git(monkeypatch, toplevel=toplevel)

    _assert_refused_before_registration(_invoke(["init"]), _UNANSWERED)


@pytest.mark.skipif(os.name == "nt", reason="trailing spaces are not portable on Windows")
def test_init_preserves_trailing_whitespace_in_the_worktree_path(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project "
    init_git_repo(monkeypatch, root)
    monkeypatch.chdir(root)

    result = _invoke(["init"])

    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# project_local: the index may spell the tier differently (#3888)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spelling", "note"),
    [
        (".memtomem/MEMORIES.LOCAL", "note.md"),
        (".MEMTOMEM/memories.local", "nested/note.md"),
        (".MemToMem/Memories.Local", "note.md"),
        (".memtomem/memorie\u017f.local", "note.md"),
        (".memtomem/memories", "note.md"),
        (".memtomem/memories.local.bak", "note.md"),
    ],
)
def test_init_checks_which_directory_the_index_spelling_names(
    home: Path, git_project: Path, spelling: str, note: str
) -> None:
    """Create the lowercase name first. A different spelling in Git may be the same tier."""
    root = git_project
    _write_gitignore(root, *_BLOCK)
    tier = root / ".memtomem" / "memories.local"
    tier.mkdir(parents=True)
    other = root / spelling
    path = other / note
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")
    # Pin the index spelling independently of the filesystem and core.ignorecase.
    indexed = f"{spelling}/{note}"
    blob = _git(root, "hash-object", "-w", "--", indexed).decode().strip()
    _git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{indexed}")
    before = _git(root, "ls-files", "-z")
    assert before == os.fsencode(indexed) + b"\0"
    if "/" in note:
        path.unlink()  # The entry in the index outlives the file.
    _git(root, "check-ignore", "--quiet", "--", ".memtomem/memories.local")

    result = _invoke(["init"])

    if other.samefile(tier):
        _assert_refused_before_registration(result, _ALIASED_IN_INDEX)
        assert "git --icase-pathspecs ls-files -- .memtomem" in result.output
        assert "GIT_DIR" not in result.output
        assert "note.md" not in result.output
    else:
        assert result.exit_code == 0, result.output
        assert is_project_tier_registered(tier, _loaded_config().indexing.project_memory_dirs)
    assert _git(root, "ls-files", "-z") == before


def test_init_allows_tracked_file_directly_under_memtomem(home: Path, git_project: Path) -> None:
    """Listing tracked files under ``.memtomem`` must ignore top-level files there."""
    root = git_project
    _write_gitignore(root, *_BLOCK)
    meta = root / ".memtomem" / "README.md"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text("docs\n", encoding="utf-8")
    _git(root, "add", "-f", "--", ".memtomem/README.md")

    result = _invoke(["init"])

    assert result.exit_code == 0, result.output
    tier = root / ".memtomem" / "memories.local"
    assert is_project_tier_registered(tier, _loaded_config().indexing.project_memory_dirs)


@pytest.mark.parametrize(
    ("env_vars", "expected_names"),
    [
        pytest.param({}, (), id="none"),
        pytest.param(
            {"GIT_DIR": "/other/.git", "GIT_INDEX_FILE": "/other/index"},
            ("GIT_DIR", "GIT_INDEX_FILE"),
            id="subset",
        ),
        pytest.param(
            {
                "GIT_DIR": "/other/.git",
                "GIT_WORK_TREE": "/other",
                "GIT_COMMON_DIR": "/other/.git",
                "GIT_INDEX_FILE": "/other/index",
            },
            ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"),
            id="all",
        ),
    ],
)
def test_init_alias_refusal_names_inherited_git_variables(
    home: Path,
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_vars: dict[str, str],
    expected_names: tuple[str, ...],
) -> None:
    """The alias refusal names any inherited Git repository variables to unset."""
    all_vars = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
    for name in all_vars:
        monkeypatch.delenv(name, raising=False)
    for name, value in env_vars.items():
        monkeypatch.setenv(name, value)
    _fake_git(
        monkeypatch,
        ls_files=subprocess.CompletedProcess([], 0, b".memtomem/memories.local/note.md\0", b""),
    )

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _ALIASED_IN_INDEX)
    assert "git --icase-pathspecs ls-files -- .memtomem" in result.output
    if expected_names:
        expected_note = (
            f"Run it with {', '.join(expected_names)} unset: the check above was made without them."
        )
        assert expected_note in result.output
    else:
        assert "unset" not in result.output
    for name in all_vars:
        assert (name in result.output) == (name in env_vars)


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("parent", [True, False])
def test_init_does_not_follow_a_distinct_index_spelling_through_a_symlink(
    home: Path, git_project: Path, parent: bool
) -> None:
    root = git_project
    _write_gitignore(root, *_BLOCK)
    tier = root / ".memtomem" / "memories.local"
    tier.mkdir(parents=True)
    other = root / (".MEMTOMEM/memories.local" if parent else ".memtomem/MEMORIES.LOCAL")
    if other.exists():
        pytest.skip("the two spellings already name the same directory")
    other.mkdir(parents=True)
    note = other / "note.md"
    note.write_text("x\n", encoding="utf-8")
    _git(root, "add", "-f", "--", note.relative_to(root).as_posix())
    note.unlink()
    other.rmdir()
    if parent:
        other.parent.rmdir()
        other.parent.symlink_to(tier.parent, target_is_directory=True)
    else:
        other.symlink_to(tier, target_is_directory=True)

    result = _invoke(["init"])

    assert result.exit_code == 0, result.output
    assert is_project_tier_registered(tier, _loaded_config().indexing.project_memory_dirs)


def test_init_refuses_when_git_cannot_list_the_index(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No answer about the index is a refusal, not an assumption that the index is clean."""
    _fake_git(
        monkeypatch,
        ls_files=subprocess.CompletedProcess([], 128, b"", b"fatal: index file corrupt\n"),
    )

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _UNANSWERED)
    assert "fatal: index file corrupt" in result.output


def test_indexed_tier_alias_skips_short_entries_and_deduplicates_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Direct unit contract for ``_indexed_tier_alias`` edge cases and prefix deduplication."""
    from memtomem.cli.mem_cmd import _indexed_tier_alias

    tier = ".memtomem/memories.local"
    (tmp_path / ".memtomem" / "memories.local").mkdir(parents=True)
    (tmp_path / ".memtomem" / "memories").mkdir(parents=True)

    assert _indexed_tier_alias(tmp_path, tier, b"") is False
    assert (
        _indexed_tier_alias(
            tmp_path, tier, b".memtomem\0.memtomem/README.md\0.memtomem/memories.local\0"
        )
        is False
    )
    assert _indexed_tier_alias(tmp_path, tier, b".memtomem/deleted/note.md\0") is False

    real_samestat = os.path.samestat
    calls = 0

    def counting_samestat(s1: os.stat_result, s2: os.stat_result) -> bool:
        nonlocal calls
        calls += 1
        return real_samestat(s1, s2)

    monkeypatch.setattr(os.path, "samestat", counting_samestat)
    repeated = b".memtomem/memories/a.md\0.memtomem/memories/b.md\0.memtomem/memories/sub/c.md\0"
    assert _indexed_tier_alias(tmp_path, tier, repeated) is False
    assert calls == 2

    mixed = b".memtomem/memories/a.md\0.memtomem/memories.local/nested/note.md\0"
    assert _indexed_tier_alias(tmp_path, tier, mixed) is True


def test_indexed_tier_alias_skips_unsafe_components_without_touching_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Index components that are not a single relative native filename (such as a POSIX
    entry with backslashes like ``\\\\server\\share`` on Windows, drive-prefixed names,
    ``..``, or ``.``) are treated as non-matching without calling ``lstat``."""
    from memtomem.cli.mem_cmd import _indexed_tier_alias

    tier = ".memtomem/memories.local"
    (tmp_path / ".memtomem" / "memories.local").mkdir(parents=True)

    unsafe_entries = [
        b".memtomem/../note.md",
        b"../memories.local/note.md",
        b".memtomem/./note.md",
        b".memtomem//note.md",
        b".memtomem/" + b"x" * 256 + b"/note.md",
    ]
    if os.name == "nt":
        unsafe_entries.extend(
            [
                b".memtomem/\\\\server\\share/note.md",
                b"\\\\server\\share/memories.local/note.md",
                b".memtomem/sub\\dir/note.md",
                b".memtomem/C:memories.local/note.md",
                b".memtomem/C:/note.md",
                b".memtomem/NUL/note.md",
                b".memtomem/CON.txt/note.md",
                b".memtomem/COM1/note.md",
                b".memtomem/file:stream/note.md",
                b".memtomem/memories.local:stream/note.md",
                b"NUL/memories.local/note.md",
            ]
        )

    def fail_lstat(self: Path) -> os.stat_result:
        raise AssertionError(f"unexpected filesystem lstat on {self!r}")

    monkeypatch.setattr(Path, "lstat", fail_lstat)
    for entry in unsafe_entries:
        assert _indexed_tier_alias(tmp_path, tier, entry + b"\0") is False


@pytest.mark.parametrize(
    ("component", "expected"),
    [
        ("NUL", True),
        ("nul", True),
        ("CON.txt", True),
        ("COM1", True),
        ("LPT9", True),
        ("CONIN$", True),
        ("file:stream", True),
        ("memories.local:stream", True),
        ("NUL.", True),
        ("NUL ", True),
        ("memories.local.", False),
        ("memories.local ", False),
        ("a*b", True),
        (".memtomem", False),
        ("memories.local", False),
        ("memories.local.bak", False),
        ("memorie\u017f.local", False),
    ],
)
def test_is_windows_reserved_filename(component: str, expected: bool) -> None:
    """Windows device names, stream syntax, and invalid characters are classified directly."""
    from memtomem.cli.mem_cmd import _is_windows_reserved_filename

    assert _is_windows_reserved_filename(component) is expected


def test_a_long_name_with_ignorable_characters_is_still_compared() -> None:
    """HFS+ ignores U+200C, so this 257-byte name can be the tier; it is 95 UTF-16 units."""
    from memtomem.cli.mem_cmd import _is_single_native_filename

    assert _is_single_native_filename("memories.local" + "\u200c" * 81)
    assert not _is_single_native_filename("x" * 256)


@pytest.mark.skipif(os.name != "nt", reason="only Win32 strips trailing dots and spaces")
@pytest.mark.parametrize("component", ["memories.local.", "memories.local "])
def test_indexed_tier_alias_finds_a_name_win32_normalizes_to_the_tier(
    tmp_path: Path, component: str
) -> None:
    from memtomem.cli.mem_cmd import _indexed_tier_alias

    tier = ".memtomem/memories.local"
    (tmp_path / ".memtomem" / "memories.local").mkdir(parents=True)

    entry = f".memtomem/{component}/note.md".encode() + b"\0"
    assert _indexed_tier_alias(tmp_path, tier, entry) is True


def _make_win_oserror(winerror: int) -> OSError:
    exc = OSError(errno.EINVAL, "windows error")
    exc.winerror = winerror  # type: ignore[attr-defined]
    return exc


@pytest.mark.parametrize(
    "exc_factory",
    [
        pytest.param(lambda: OSError(errno.EILSEQ, "illegal byte sequence"), id="eilseq"),
        pytest.param(
            lambda: UnicodeEncodeError("utf-8", "\udcff", 0, 1, "surrogates not allowed"),
            id="unicode-encode",
        ),
        pytest.param(lambda: _make_win_oserror(123), id="winerror-123-invalid-name"),
    ],
)
def test_indexed_tier_alias_ignores_unrepresentable_names_and_continues_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc_factory
) -> None:
    """Unrepresentable names count as no match, and scanning continues to later real aliases."""
    from memtomem.cli.mem_cmd import _indexed_tier_alias

    tier = ".memtomem/memories.local"
    (tmp_path / ".memtomem" / "memories.local").mkdir(parents=True)
    bad_path = tmp_path / ".memtomem" / "unrepresentable"
    real_lstat = Path.lstat

    def fake_lstat(self: Path) -> os.stat_result:
        if self == bad_path:
            raise exc_factory()
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", fake_lstat)

    assert _indexed_tier_alias(tmp_path, tier, b".memtomem/unrepresentable/note.md\0") is False
    assert (
        _indexed_tier_alias(
            tmp_path,
            tier,
            b".memtomem/unrepresentable/note.md\0.memtomem/memories.local/note.md\0",
        )
        is True
    )


@pytest.mark.parametrize(
    "exc_factory",
    [
        pytest.param(lambda: PermissionError(errno.EACCES, "denied"), id="eacces"),
        pytest.param(lambda: OSError(errno.EIO, "input/output error"), id="eio"),
        # The whole path can be too long while the name is a real alias.
        pytest.param(lambda: OSError(errno.ENAMETOOLONG, "path too long"), id="enametoolong"),
        pytest.param(lambda: OSError(errno.ELOOP, "too many links"), id="eloop"),
        pytest.param(lambda: OSError(errno.EBADF, "bad descriptor"), id="ebadf"),
        pytest.param(lambda: OSError(errno.ENOTDIR, "not a directory"), id="enotdir"),
        pytest.param(lambda: _make_win_oserror(1), id="winerror-1-invalid-function"),
        pytest.param(lambda: _make_win_oserror(21), id="winerror-21-not-ready"),
        pytest.param(lambda: _make_win_oserror(87), id="winerror-87-invalid-parameter"),
        pytest.param(lambda: _make_win_oserror(1921), id="winerror-1921-cant-resolve"),
    ],
)
def test_init_refuses_on_inconclusive_error_during_alias_check(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch, exc_factory
) -> None:
    """An error that does not rule the entry out as the tier must still refuse registration."""
    _fake_git(
        monkeypatch,
        ls_files=subprocess.CompletedProcess([], 0, b".memtomem/other/note.md\0", b""),
    )
    probe_target = project / ".memtomem" / "other"
    real_lstat = Path.lstat

    def failing_lstat(self: Path) -> os.stat_result:
        if self == probe_target:
            raise exc_factory()
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", failing_lstat)

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _UNANSWERED)
    assert "could not compare indexed directories" in result.output


def test_init_ignores_overlong_tracked_component_under_memtomem(
    home: Path, git_project: Path
) -> None:
    """A tracked path longer than NAME_MAX under .memtomem cannot alias the tier (#4341)."""
    root = git_project
    _write_gitignore(root, *_BLOCK)
    tier = root / ".memtomem" / "memories.local"
    tier.mkdir(parents=True)
    blob = _git(root, "hash-object", "-w", "--", ".gitignore").decode().strip()
    overlong = f".memtomem/{'x' * 300}/note.md"
    _git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{overlong}")

    result = _invoke(["init"])

    assert result.exit_code == 0, result.output
    assert is_project_tier_registered(tier, _loaded_config().indexing.project_memory_dirs)


def test_init_overlong_tracked_component_does_not_hide_later_real_alias(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scanning continues past an unrepresentable entry to find a later tracked alias (#4341)."""
    overlong = f".memtomem/{'x' * 300}/note.md"
    listing = os.fsencode(overlong) + b"\0.memtomem/memories.local/note.md\0"
    _fake_git(
        monkeypatch,
        ls_files=subprocess.CompletedProcess([], 0, listing, b""),
    )

    result = _invoke(["init"])

    _assert_refused_before_registration(result, _ALIASED_IN_INDEX)


def test_init_help_names_uncovered_windows_alias_cases() -> None:
    """``mm mem init --help`` documents that 8.3 short names and NTFS junctions are uncovered."""
    from memtomem.cli import cli

    result = CliRunner().invoke(cli, ["mem", "init", "--help"])
    assert result.exit_code == 0, result.output
    collapsed = " ".join(result.output.split())
    assert "8.3 short names" in collapsed
    assert "NTFS junctions" in collapsed


def test_local_tier_parent_has_no_non_ascii_case_aliases(tmp_path: Path) -> None:
    """Pin the invariant behind ``git --icase-pathspecs ls-files -z -- .memtomem``:
    Git's ASCII-only pathspec covers the parent directory only while none of its
    characters has a non-ASCII Unicode case alias or NFD decomposition."""
    parent = project_tier_dir("project_local", tmp_path).parent.relative_to(tmp_path).as_posix()
    assert parent.isascii()
    assert unicodedata.normalize("NFD", parent) == parent
    lower_chars = {ch.lower() for ch in parent}
    upper_chars = {ch.upper() for ch in parent}
    aliases = [
        ch
        for cp in range(0x80, 0x110000)
        if (ch := chr(cp)).casefold() in lower_chars
        or ch.lower() in lower_chars
        or ch.upper() in upper_chars
    ]
    assert aliases == []


# ---------------------------------------------------------------------------
# register_project_memory_dir — unit + persistence contracts
# ---------------------------------------------------------------------------


def test_register_rejects_non_tier_paths(home: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a project memory tier"):
        register_project_memory_dir(tmp_path / "random_dir")
    with pytest.raises(ValueError, match="not a project memory tier"):
        # Right leaf name, wrong parent.
        register_project_memory_dir(tmp_path / "memories")


def test_register_rejects_root_level_memtomem(home: Path) -> None:
    """A root-level ``/.memtomem/memories`` has the right leaf + parent
    names but no project component above ``.memtomem`` — the scope
    classifier (positive offset before ``/.memtomem``) would never match
    it, so registration must reject it (Codex review of #1700)."""
    with pytest.raises(ValueError, match="not a project memory tier"):
        register_project_memory_dir(Path("/.memtomem/memories"))


def test_register_returns_false_when_already_present(home: Path, tmp_path: Path) -> None:
    tier = tmp_path / "p" / ".memtomem" / "memories"
    assert register_project_memory_dir(tier) is True
    assert register_project_memory_dir(tier) is False
    raw = json.loads(_cfg._override_path().read_text(encoding="utf-8"))
    assert len(raw["indexing"]["project_memory_dirs"]) == 1


def test_register_relativizes_under_home(home: Path) -> None:
    tier = home / "work" / "proj" / ".memtomem" / "memories.local"
    assert register_project_memory_dir(tier) is True
    raw = json.loads(_cfg._override_path().read_text(encoding="utf-8"))
    assert raw["indexing"]["project_memory_dirs"] == ["~/work/proj/.memtomem/memories.local"]


def test_register_preserves_fragment_entries(home: Path, tmp_path: Path) -> None:
    """config.json REPLACES the fragment-appended list on load, so the
    helper must persist the aggregate — otherwise the write would mask
    fragment registrations on the next load (Codex design-gate item)."""
    frag_tier = tmp_path / "frag_proj" / ".memtomem" / "memories"
    config_d = home / ".memtomem" / "config.d"
    config_d.mkdir(parents=True)
    (config_d / "10-frag.json").write_text(
        json.dumps({"indexing": {"project_memory_dirs": [str(frag_tier)]}}),
        encoding="utf-8",
    )

    # Registering the fragment's own entry is a no-op: already effective.
    assert register_project_memory_dir(frag_tier) is False
    assert not _cfg._override_path().exists()

    # Registering a NEW entry pins the aggregate (fragment + new).
    new_tier = tmp_path / "new_proj" / ".memtomem" / "memories.local"
    assert register_project_memory_dir(new_tier) is True
    cfg = _loaded_config()
    resolved = {Path(d).expanduser().resolve() for d in cfg.indexing.project_memory_dirs}
    assert frag_tier.resolve() in resolved
    assert new_tier.resolve() in resolved


def test_register_preserves_unrelated_config_keys(home: Path, tmp_path: Path) -> None:
    override = _cfg._override_path()
    override.parent.mkdir(parents=True)
    override.write_text(
        json.dumps({"indexing": {"memory_dirs": ["~/memories"]}, "decay": {"enabled": False}}),
        encoding="utf-8",
    )
    register_project_memory_dir(tmp_path / "p" / ".memtomem" / "memories")
    raw = json.loads(override.read_text(encoding="utf-8"))
    assert raw["indexing"]["memory_dirs"] == ["~/memories"]
    assert raw["decay"] == {"enabled": False}


def test_register_concurrent_processes_lose_nothing(home: Path, tmp_path: Path) -> None:
    """Codex design-gate Major: the whole read→append→write runs inside
    the config write lock, so N concurrent registrations (distinct
    projects, separate processes — the lock is cross-process) must all
    survive. A naive read-outside-lock implementation loses entries."""
    n = 4
    override = _cfg._override_path()
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from memtomem.config import register_project_memory_dir\n"
        "register_project_memory_dir(Path(sys.argv[1]), config_path=Path(sys.argv[2]))\n"
    )
    tiers = [tmp_path / f"proj{i}" / ".memtomem" / "memories" for i in range(n)]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(t), str(override)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for t in tiers
    ]
    for p in procs:
        _, err = p.communicate(timeout=120)
        assert p.returncode == 0, err.decode()

    raw = json.loads(override.read_text(encoding="utf-8"))
    persisted = {Path(d).expanduser().resolve() for d in raw["indexing"]["project_memory_dirs"]}
    assert persisted == {t.resolve() for t in tiers}


def test_save_config_overrides_does_not_clobber_registration(home: Path, tmp_path: Path) -> None:
    """``project_memory_dirs`` stays OUT of ``_EXTRA_MUTATION_FIELDS``: a
    long-running process (``mm web``) that loaded config *before* a
    registration would otherwise pop the key on its next unrelated save
    (stale live == comparand). Generic saves must leave the key alone."""
    from memtomem.config import save_config_overrides

    # A process loads its config BEFORE the registration happens.
    stale_cfg = _loaded_config()
    assert stale_cfg.indexing.project_memory_dirs == []

    tier = tmp_path / "p" / ".memtomem" / "memories"
    register_project_memory_dir(tier)

    # The stale process saves an unrelated override.
    stale_cfg.search.default_top_k = 99
    save_config_overrides(stale_cfg)

    raw = json.loads(_cfg._override_path().read_text(encoding="utf-8"))
    assert raw["indexing"]["project_memory_dirs"], "registration was clobbered by a generic save"
    assert raw["search"] == {"default_top_k": 99}


class _FoldedPath(type(Path())):  # type: ignore[misc]
    """A ``Path`` that compares and hashes case-insensitively, like ``WindowsPath``."""

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _FoldedPath):
            return NotImplemented
        return str(self).casefold() == str(other).casefold()

    def __hash__(self) -> int:
        return hash(str(self).casefold())


def test_resolved_dirs_keeps_case_only_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_resolved_dirs must not collapse case-only sibling directories (#4091)."""
    monkeypatch.setattr(_cfg, "Path", _FoldedPath)
    upper = _FoldedPath(tmp_path / "Vault" / ".memtomem" / "memories")
    lower = _FoldedPath(tmp_path / "vault" / ".memtomem" / "memories")

    resolved = _cfg._resolved_dirs([upper, lower])
    assert resolved == {str(upper.resolve()), str(lower.resolve())}
    assert len(resolved) == 2


def test_register_keeps_case_only_sibling_projects_separate(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two case-only sibling project tiers register independently (#4091)."""
    monkeypatch.setattr(_cfg, "Path", _FoldedPath)
    upper = _FoldedPath(tmp_path / "Vault" / ".memtomem" / "memories")
    lower = _FoldedPath(tmp_path / "vault" / ".memtomem" / "memories")

    assert _cfg.register_project_memory_dir(upper) is True
    assert _cfg.project_memory_dir_registered(upper) is True
    assert _cfg.project_memory_dir_registered(lower) is False

    assert _cfg.register_project_memory_dir(lower) is True
    assert _cfg.project_memory_dir_registered(lower) is True
    assert _cfg.register_project_memory_dir(lower) is False

    raw = json.loads(_cfg._override_path().read_text(encoding="utf-8"))
    assert raw["indexing"]["project_memory_dirs"] == [str(upper.resolve()), str(lower.resolve())]


def test_register_keeps_case_only_sibling_from_fragment(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fragment-registered tier does not block registering a case-only sibling (#4091)."""
    upper = _FoldedPath(tmp_path / "Vault" / ".memtomem" / "memories")
    lower = _FoldedPath(tmp_path / "vault" / ".memtomem" / "memories")
    config_d = home / ".memtomem" / "config.d"
    config_d.mkdir(parents=True)
    (config_d / "10-frag.json").write_text(
        json.dumps({"indexing": {"project_memory_dirs": [str(upper)]}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(_cfg, "Path", _FoldedPath)
    assert _cfg.project_memory_dir_registered(upper) is True
    assert _cfg.project_memory_dir_registered(lower) is False

    assert _cfg.register_project_memory_dir(lower) is True
    raw = json.loads(_cfg._override_path().read_text(encoding="utf-8"))
    assert raw["indexing"]["project_memory_dirs"] == [str(upper.resolve()), str(lower.resolve())]


def test_register_case_only_home_sibling_is_not_saved_home_relative(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tier under a case-only sibling of HOME is saved absolute, not as ``~/...`` (#4145).

    ``~/...`` expands to HOME's own directory on reload, so saving the sibling that way
    registers the wrong project, and a later registration of the sibling misses its entry
    and appends a duplicate.
    """
    root = tmp_path.resolve()
    # ``home`` keeps config.json under ``<tmp>/home``; only HOME itself moves, so nothing
    # is written under (or has to create) ``Alice`` or ``alice``.
    set_home(monkeypatch, root / "Alice")
    monkeypatch.setattr(_cfg, "Path", _FoldedPath)
    mine = _FoldedPath(root / "Alice" / "repo" / ".memtomem" / "memories")
    sibling = _FoldedPath(root / "alice" / "repo" / ".memtomem" / "memories")

    assert _cfg.register_project_memory_dir(sibling) is True
    raw = json.loads(_cfg._override_path().read_text(encoding="utf-8"))
    assert raw["indexing"]["project_memory_dirs"] == [str(sibling.resolve())]

    # Reload: the saved entry still names the sibling, not HOME's directory.
    assert _cfg.project_memory_dir_registered(sibling) is True
    assert _cfg.project_memory_dir_registered(mine) is False
    # Re-register: found, no duplicate.
    assert _cfg.register_project_memory_dir(sibling) is False

    # HOME's own project still collapses to ``~/...`` beside it.
    assert _cfg.register_project_memory_dir(mine) is True
    raw = json.loads(_cfg._override_path().read_text(encoding="utf-8"))
    assert raw["indexing"]["project_memory_dirs"] == [
        str(sibling.resolve()),
        "~/repo/.memtomem/memories",
    ]
    assert _cfg.register_project_memory_dir(mine) is False
    assert _cfg.register_project_memory_dir(sibling) is False


@pytest.mark.parametrize(
    "bad_value",
    [
        "/vault/.memtomem/memories",
        123,
        True,
        {"path": "/vault/.memtomem/memories"},
    ],
)
def test_register_refuses_non_list_project_memory_dirs(
    home: Path, tmp_path: Path, bad_value: object
) -> None:
    """A non-null, non-list ``indexing.project_memory_dirs`` must fail closed (#4387)."""
    override = _cfg._override_path()
    override.parent.mkdir(parents=True, exist_ok=True)
    before = json.dumps({"indexing": {"auto_discover": False, "project_memory_dirs": bad_value}})
    override.write_text(before, encoding="utf-8")

    tier = tmp_path / "proj" / ".memtomem" / "memories"
    with pytest.raises(ValueError, match=r"indexing\.project_memory_dirs"):
        _cfg.project_memory_dir_registered(tier)
    with pytest.raises(ValueError, match=r"indexing\.project_memory_dirs"):
        register_project_memory_dir(tier)

    assert override.read_text(encoding="utf-8") == before


def test_mm_mem_init_refuses_non_list_project_memory_dirs_and_preserves_config(
    home: Path, project: Path
) -> None:
    """CLI ``mm mem init`` refuses and leaves config.json untouched when the field is not a list (#4387)."""
    override = _cfg._override_path()
    override.parent.mkdir(parents=True, exist_ok=True)
    before = json.dumps(
        {"indexing": {"auto_discover": False, "project_memory_dirs": "/vault/.memtomem/memories"}}
    )
    override.write_text(before, encoding="utf-8")

    result = _invoke(["init", "--scope", "project_shared", "--confirm-project-shared"])
    assert result.exit_code == 1
    assert "indexing.project_memory_dirs" in result.output
    assert override.read_text(encoding="utf-8") == before
