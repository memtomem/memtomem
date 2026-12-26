"""Checking the code a memory cites against the live worktree (ADR-0049).

Each verdict runs against a real Git repository. The cases that matter most are
the ones that must *not* be called stale: a note about another repository, a
note recording a deletion, an edit elsewhere in the cited file.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from helpers import StubCtx

from memtomem.server.context import AppContext
from memtomem.server.tools.meta import mem_do
from memtomem.server.tools.verify_code import mem_verify_code
from memtomem.tools import code_refs
from memtomem.tools.code_refs import (
    Citation,
    CodeVerifier,
    GitCheckError,
    MemoryText,
    extract_citations,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def day(n: float) -> datetime:
    return T0 + timedelta(days=n)


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str, when: datetime = T0) -> str:
        stamp = when.isoformat()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_DATE": stamp,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        return subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false", *args],
            cwd=self.root,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())

    def commit(self, when: datetime) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c", when=when)
        return self.git("rev-parse", "HEAD")


def body(tag: str, lines: int = 20) -> str:
    return "".join(f"{tag} line {i}\n" for i in range(1, lines + 1))


@pytest.fixture
def repo(tmp_path):
    r = Repo(tmp_path / "repo")
    r.write("src/client.py", body("client") + "def retry():\n    pass\n")
    r.write("src/old.py", body("old"))
    r.write("src/pkg/util.py", body("util"))
    r.write("lib/util.py", body("libutil"))
    r.commit(day(0))
    return r


def check(repo: Repo, text: str, when: datetime = day(1), tags=()):
    """The one citation's verdict."""
    (result,) = CodeVerifier(repo.root).check([MemoryText(text, when, tags)])
    assert result is not None
    (one,) = result.citations
    assert result.status == one.status
    return one


class TestExtract:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("see src/a.py.", [Citation("src/a.py")]),
            ("src/a.test.ts, src/b.d.ts", [Citation("src/a.test.ts"), Citation("src/b.d.ts")]),
            ("`src/a.py:12`", [Citation("src/a.py", 12, 12)]),
            ("src/a.py:12-20 and x", [Citation("src/a.py", 12, 20)]),
            ("src/a.py#L3-L9", [Citation("src/a.py", 3, 9)]),
            ("tests/t.py::TestA::test_b[x]", [Citation("tests/t.py", symbol="TestA::test_b")]),
            ("[src/a.py](src/a.py)", [Citation("src/a.py")]),
            ("app/[id]/(main)/page.tsx", [Citation("app/[id]/(main)/page.tsx")]),
            ("./src/a.py", [Citation("src/a.py")]),
            ("C:/work/a.py:3", [Citation("C:/work/a.py", 3, 3)]),
            ("src/a.py에서 고침", [Citation("src/a.py")]),
            ("run `pytest tests/a.py -q`", [Citation("tests/a.py")]),
            ("edit `config.py`", [Citation("config.py")]),
        ],
    )
    def test_reads(self, text, expected):
        assert extract_citations(text) == expected

    @pytest.mark.parametrize(
        "text",
        [
            "https://example.com/src/a.py",
            "~/notes/a.md",
            "../other/a.py",
            "config.py without backticks",
            "`app.config` `0.8.0` `e.g.`",
            "and/or, v1.2/3",
        ],
    )
    def test_leaves_alone(self, text):
        assert extract_citations(text) == []

    def test_long_input_is_linear(self):
        extract_citations("a/" * 50_000 + "a." * 50_000 + "x" * 50_000)


class TestVerdicts:
    def test_unchanged(self, repo):
        assert check(repo, "src/client.py").status == "ok"

    def test_deleted_names_the_commit(self, repo):
        repo.git("rm", "-q", "src/old.py")
        sha = repo.commit(day(2))
        got = check(repo, "src/old.py")
        assert (got.status, got.commit) == ("gone", sha)

    def test_renamed_twice_is_followed_to_the_end(self, repo):
        repo.git("mv", "src/old.py", "src/mid.py")
        repo.commit(day(2))
        repo.write("src/mid.py", body("rewritten entirely", 40))
        repo.commit(day(3))
        repo.git("mv", "src/mid.py", "src/new.py")
        repo.commit(day(4))
        got = check(repo, "src/old.py")
        # A diff of the two ends sees no similarity; the per-commit chain does.
        assert (got.status, got.current_path) == ("moved", "src/new.py")

    def test_renamed_then_deleted_is_gone(self, repo):
        repo.git("mv", "src/old.py", "src/new.py")
        repo.commit(day(2))
        repo.git("rm", "-q", "src/new.py")
        sha = repo.commit(day(3))
        got = check(repo, "src/old.py")
        assert (got.status, got.commit) == ("gone", sha)

    def test_uncommitted_move_and_delete(self, repo):
        repo.git("mv", "src/old.py", "src/new.py")
        (repo.root / "lib/util.py").unlink()
        assert check(repo, "src/old.py").current_path == "src/new.py"
        got = check(repo, "lib/util.py")
        assert (got.status, got.commit) == ("gone", None)
        assert "not committed" in got.detail

    def test_edited_file(self, repo):
        repo.write("src/client.py", "all new\n")
        sha = repo.commit(day(2))
        got = check(repo, "src/client.py")
        assert (got.status, got.commit) == ("changed", sha)

    def test_edit_before_the_memory_does_not_count(self, repo):
        repo.write("src/client.py", "all new\n")
        repo.commit(day(2))
        assert check(repo, "src/client.py", day(3)).status == "ok"

    def test_git_head_tag_beats_the_date(self, repo):
        first = repo.git("rev-parse", "HEAD")
        repo.write("src/client.py", "all new\n")
        repo.commit(day(2))
        got = check(repo, "src/client.py", day(3), [f"git-head-{first}"])
        assert got.status == "changed"
        # A tag naming a commit this clone lacks is not replaced by the date.
        for cited in ("src/client.py", "src/client.py::retry"):
            one = check(repo, cited, day(3), ["git-head-" + "a" * 40])
            assert (one.status, "baseline" in one.detail) == ("unverifiable", True)

    def test_lines_shifted_but_untouched(self, repo):
        text = (repo.root / "src/client.py").read_text()
        repo.write("src/client.py", "new\nnew\n" + text)
        repo.commit(day(2))
        got = check(repo, "src/client.py:5-7")
        assert got.status == "ok"
        assert "src/client.py:7-9" in got.detail

    @pytest.mark.parametrize(
        ("cited", "status"),
        [("10", "changed"), ("8-10", "changed"), ("9", "ok"), ("11", "ok")],
    )
    def test_only_an_edit_to_the_cited_lines_counts(self, repo, cited, status):
        text = (repo.root / "src/client.py").read_text()
        repo.write("src/client.py", text.replace("client line 10\n", "edited\n"))
        repo.commit(day(2))
        assert check(repo, f"src/client.py:{cited}").status == status

    @pytest.mark.parametrize(("cited", "status"), [("5-6", "changed"), ("5", "ok"), ("6", "ok")])
    def test_insertion_counts_only_inside_the_range(self, repo, cited, status):
        text = (repo.root / "src/client.py").read_text()
        repo.write("src/client.py", text.replace("client line 5\n", "client line 5\nnew\n"))
        repo.commit(day(2))
        assert check(repo, f"src/client.py:{cited}").status == status

    def test_symbol_removed(self, repo):
        text = (repo.root / "src/client.py").read_text()
        repo.write("src/client.py", text.replace("retry", "attempt"))
        repo.commit(day(2))
        assert check(repo, "src/client.py::retry").status == "symbol_gone"
        assert check(repo, "src/client.py::never").status == "unverifiable"
        assert check(repo, "src/client.py::attempt").status == "changed"


class TestNotStale:
    def test_another_repository(self, repo):
        assert check(repo, "their/module.py").status == "unverifiable"

    def test_a_note_that_records_a_deletion(self, repo):
        repo.git("rm", "-q", "src/old.py")
        repo.commit(day(2))
        got = check(repo, "Removed src/old.py for good", day(3))
        assert got.status == "unverifiable"
        assert "already gone" in got.detail

    def test_ambiguous_short_path(self, repo):
        assert check(repo, "`util.py`").status == "unverifiable"

    def test_unique_short_path_resolves(self, repo):
        got = check(repo, "pkg/util.py")
        assert (got.status, got.current_path) == ("ok", "src/pkg/util.py")

    def test_file_not_committed_yet(self, repo):
        repo.write("src/fresh.py", "x\n")
        assert check(repo, "src/fresh.py").status == "ok"

    def test_absolute_paths(self, repo):
        top = CodeVerifier(repo.root).top.as_posix()  # ``C:/...`` on Windows
        assert check(repo, f"{top}/src/client.py").status == "ok"
        assert check(repo, "/etc/nothing/a.py").status == "unverifiable"
        assert check(repo, "Z:/nothing/a.py").status == "unverifiable"


@pytest.mark.parametrize("written", [day(-5), day(1)])
def test_file_that_came_and_went_after_the_memory(repo, written):
    """Before the first commit, or before the file: either way nothing to compare with."""
    repo.write("src/fresh.py", body("fresh"))
    repo.commit(day(2))
    repo.git("rm", "-q", "src/fresh.py")
    repo.commit(day(3))
    assert check(repo, "src/fresh.py", written).status == "unverifiable"


def test_short_path_that_two_later_files_had(repo):
    repo.write("p/other.py", body("p"))
    repo.write("q/other.py", body("q"))
    repo.commit(day(2))
    repo.git("rm", "-q", "p/other.py", "q/other.py")
    repo.commit(day(3))
    assert check(repo, "`other.py`").status == "unverifiable"


def test_an_absolute_path_names_one_file(repo):
    repo.git("rm", "-q", "src/old.py")
    repo.commit(day(2))
    top = CodeVerifier(repo.root).top.as_posix()
    assert check(repo, f"{top}/src/old.py").status == "gone"
    assert check(repo, f"{top}/old.py").status == "unverifiable"
    assert check(repo, f"{top}/client.py").status == "unverifiable"
    (result,) = CodeVerifier(repo.root / "src").check([MemoryText(f"{top}/client.py", day(1))])
    assert result.status == "unverifiable"


def test_project_root_below_the_worktree_top_wins(tmp_path):
    r = Repo(tmp_path / "mono")
    r.write("a/src/x.py", body("a"))
    r.write("b/src/x.py", body("b"))
    r.commit(day(0))
    verifier = CodeVerifier(r.root / "a", project_root=r.root / "b")
    (result,) = verifier.check([MemoryText("src/x.py", day(1))])
    assert result.citations[0].current_path == "b/src/x.py"


@pytest.mark.parametrize("place", ["../linked", ".worktrees/linked"])
@pytest.mark.parametrize("project", [".", "b", ".."])
def test_paths_are_relative_to_the_project_from_every_directory(tmp_path, place, project):
    """The top and ``b`` both have ``src/x.py``; only the project decides which is meant."""
    r = Repo(tmp_path / "mono")
    r.write("src/x.py", body("top"))
    r.write("b/src/x.py", body("b"))
    r.commit(day(0))
    r.git("worktree", "add", "-q", "--detach", place)
    expected = "b/src/x.py" if project == "b" else "src/x.py"
    for top in (r.root, r.root / place):
        for cwd in (top, top / "b", top / "b" / "src"):
            verifier = CodeVerifier(cwd, project_root=r.root / project)
            (result,) = verifier.check([MemoryText("src/x.py", day(1))])
            assert (cwd, result.citations[0].current_path) == (cwd, expected)


def test_an_unknown_main_worktree_is_an_error_not_the_top(repo, monkeypatch):
    repo.write("app/keep.txt", "x\n")
    repo.commit(day(0.5))
    repo.git("worktree", "add", "-q", "--detach", "app/linked")
    real = CodeVerifier._git
    monkeypatch.setattr(
        CodeVerifier,
        "_git",
        lambda self, *args: None if "--git-common-dir" in args else real(self, *args),
    )
    with pytest.raises(GitCheckError):
        CodeVerifier(repo.root / "app/linked", project_root=repo.root / "app")


def test_paths_are_relative_to_the_top_without_a_project(tmp_path):
    r = Repo(tmp_path / "mono")
    r.write("src/x.py", body("top"))
    r.write("b/src/x.py", body("b"))
    r.commit(day(0))
    (result,) = CodeVerifier(r.root / "b").check([MemoryText("src/x.py", day(1))])
    assert result.citations[0].current_path == "src/x.py"


def test_names_git_would_read_as_patterns(tmp_path):
    r = Repo(tmp_path / "web")
    r.write("app/[id]/page.tsx", body("page"))
    r.write("app/i/page.tsx", body("other", 5))
    r.commit(day(0))
    r.git("rm", "-q", "app/[id]/page.tsx")
    r.commit(day(2))
    assert check(r, "app/[id]/page.tsx").status == "gone"


def test_memory_without_citations_has_no_result(repo):
    assert CodeVerifier(repo.root).check([MemoryText("just prose", day(1))]) == [None]


def test_outside_git_and_empty_repository_are_errors(tmp_path):
    with pytest.raises(GitCheckError):
        CodeVerifier(tmp_path)
    empty = Repo(tmp_path / "empty")
    with pytest.raises(GitCheckError, match="no commit"):
        CodeVerifier(empty.root)


def test_a_hook_environment_does_not_redirect_the_check(repo, tmp_path, monkeypatch):
    other = Repo(tmp_path / "other")
    monkeypatch.setenv("GIT_DIR", str(other.root / ".git"))
    assert check(repo, "src/client.py").status == "ok"


def test_the_check_leaves_the_repository_alone(repo):
    repo.write("src/client.py", "dirty\n")
    index = repo.root / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    check(repo, "src/client.py src/client.py")
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before


def test_a_history_too_long_to_read_is_disclosed_not_guessed(repo, monkeypatch):
    repo.git("mv", "src/old.py", "src/new.py")
    repo.commit(day(2))
    real = CodeVerifier._git

    def slow_log(self, *args):
        if args[0] == "log":
            raise code_refs._LimitReached("slow")
        return real(self, *args)

    monkeypatch.setattr(CodeVerifier, "_git", slow_log)
    verifier = CodeVerifier(repo.root)
    (result,) = verifier.check([MemoryText("src/old.py other/x.py src/client.py", day(1))])
    assert [c.status for c in result.citations] == ["unverifiable", "unverifiable", "ok"]
    assert "not read" in result.citations[1].detail
    assert not verifier.history_read


class TestReadsOnlyWhatGitHolds:
    """Git never opens a worktree file, so no configured command of its can run."""

    @pytest.fixture
    def filtered(self, repo, tmp_path):
        ran = tmp_path / "ran"
        repo.write(".gitattributes", "*.py filter=x diff=d\n")
        repo.git("rm", "-q", "src/old.py")
        repo.write("lib/util.py", body("rewritten"))
        repo.commit(day(0.5))
        for kind in ("clean", "smudge", "process"):
            repo.git("config", f"filter.x.{kind}", f"echo {kind} >> '{ran.as_posix()}'; cat")
        repo.git("config", "diff.d.textconv", f"echo textconv >> '{ran.as_posix()}'; cat")
        repo.git("config", "diff.external", f"echo diff >> '{ran.as_posix()}'")
        repo.git("config", "core.fsmonitor", f"echo monitor >> '{ran.as_posix()}'; false")
        repo.write("src/client.py", body("edited"))
        return repo, ran

    def test_no_configured_command_runs(self, filtered):
        repo, ran = filtered
        # Proof the setup is live. ``hash-object`` applies the filter a worktree diff applies.
        subprocess.run(["git", "hash-object", "src/client.py"], cwd=repo.root, capture_output=True)
        assert ran.exists()
        ran.unlink()
        cited = "src/client.py:3 src/client.py::retry src/old.py lib/util.py:2 nowhere/x.py"
        verifier = CodeVerifier(repo.root)
        verifier.check([MemoryText(cited, day(0.1)), MemoryText("none", day(1))])
        assert "_copied" in vars(verifier), "the copy walk must have run"
        assert not ran.exists()

    def test_a_file_git_converts_is_not_compared(self, filtered):
        assert check(filtered[0], "src/client.py").status == "unverifiable"

    def test_ident_edited_in_the_worktree(self, repo):
        repo.write(".gitattributes", "*.py ident\n")
        repo.commit(day(0.5))
        assert check(repo, "src/client.py").detail == "unchanged"
        repo.write("src/client.py", body("edited"))
        assert check(repo, "src/client.py").status == "unverifiable"

    def test_utf16_file_does_not_lose_its_names(self, repo):
        repo.write(".gitattributes", "*.ps1 working-tree-encoding=UTF-16LE eol=lf\n")
        (repo.root / "run.ps1").write_bytes("function Foo {}\n".encode("utf-16-le"))
        repo.commit(day(0.5))
        assert check(repo, "`run.ps1::Foo`").status == "unverifiable"

    @pytest.mark.parametrize(
        ("attributes", "autocrlf", "status"),
        [
            ("*.py -text", "true", "changed"),
            ("*.py text", "false", "ok"),
            ("*.py eol=crlf", "false", "ok"),
            ("*.py text=auto", "false", "ok"),
            ("", "true", "ok"),
            ("", "input", "ok"),
            ("", "false", "changed"),
        ],
    )
    def test_crlf_counts_unless_git_converts_it(self, repo, attributes, autocrlf, status):
        repo.git("config", "core.autocrlf", autocrlf)
        repo.write(".gitattributes", f"{attributes}\n")
        repo.commit(day(0.5))
        repo.write("src/old.py", body("old").replace("\n", "\r\n"))
        assert check(repo, "src/old.py").status == status

    def test_nothing_cited_reads_nothing(self, repo, monkeypatch):
        calls = []
        real = CodeVerifier._git
        monkeypatch.setattr(
            CodeVerifier, "_git", lambda self, *a: calls.append(a[0]) or real(self, *a)
        )
        CodeVerifier(repo.root).check([MemoryText("no code here", day(1))])
        assert set(calls) == {"rev-parse"}


class TestNotCheckable:
    def test_sparse_checkout(self, repo):
        repo.git("sparse-checkout", "set", "--no-cone", "/src/")
        assert not (repo.root / "lib").exists()
        one = check(repo, "lib/util.py")
        assert one.status == "unverifiable"
        assert "sparse" in one.detail

    def test_symlinked_directory_out_of_the_worktree(self, repo, tmp_path):
        (tmp_path / "out").mkdir()
        (tmp_path / "out" / "secret.py").write_text("x\n")
        try:
            (repo.root / "link").symlink_to(tmp_path / "out", target_is_directory=True)
        except OSError:
            pytest.skip("symlinks are not available")
        for cited in ("link/secret.py", "link/secret.py::x"):
            one = check(repo, cited)
            assert (one.status, one.detail) == ("unverifiable", "outside this worktree")

    def test_submodule(self, repo, tmp_path):
        inner = Repo(tmp_path / "inner")
        inner.write("a.py", "x\n")
        inner.commit(day(0))
        repo.git(
            "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner.root), "sub"
        )
        repo.commit(day(0.5))
        assert (repo.root / "sub" / "a.py").exists()
        one = check(repo, "sub/a.py")
        assert (one.status, one.detail) == ("unverifiable", "inside a submodule")

    def test_change_made_only_in_a_merge(self, repo):
        repo.git("checkout", "-q", "-b", "side")
        repo.write("side.txt", "s\n")
        repo.commit(day(2))
        repo.git("checkout", "-q", "main")
        repo.write("main.txt", "m\n")
        repo.commit(day(2))
        repo.git("merge", "-q", "--no-commit", "--no-ff", "side", when=day(3))
        repo.git("mv", "src/old.py", "src/new.py")
        repo.commit(day(3))
        assert check(repo, "src/old.py").status == "unverifiable"

    def test_untracked_file_is_not_called_unchanged(self, repo):
        repo.write("src/draft.py", "x\n")
        assert check(repo, "src/draft.py").detail == "exists, not tracked by Git"

    def test_tracked_symlink(self, repo, tmp_path):
        (tmp_path / "secret.py").write_text("x\n")
        try:
            (repo.root / "src/link.py").symlink_to(tmp_path / "secret.py")
        except OSError:
            pytest.skip("symlinks are not available")
        assert check(repo, "src/link.py").status == "unverifiable"
        repo.commit(day(0.5))
        assert check(repo, "src/link.py").status == "unverifiable"

    @pytest.mark.parametrize("failing_call", ["diff-index", "rev-list"])
    def test_an_unread_baseline(self, repo, monkeypatch, failing_call):
        real = CodeVerifier._git
        # Without the history, the baseline itself comes from ``rev-list``.
        fails = ("diff-index",) if failing_call == "diff-index" else ("rev-list", "log")
        monkeypatch.setattr(
            CodeVerifier, "_git", lambda self, *a: None if a[0] in fails else real(self, *a)
        )
        one = check(repo, "src/client.py")
        assert (one.status, "baseline" in one.detail) == ("unverifiable", True)

    @pytest.mark.parametrize("command", ["cat-file", "diff-index"])
    def test_a_failed_git_call_claims_nothing(self, repo, monkeypatch, command):
        repo.write("src/client.py", body("client"))
        repo.commit(day(2))
        real = CodeVerifier._git

        def failing(self, *args):
            if args[0] == command and "--name-status" not in args:
                return None
            return real(self, *args)

        monkeypatch.setattr(CodeVerifier, "_git", failing)
        if command == "cat-file":
            assert check(repo, "src/client.py::retry").status == "unverifiable"
        else:
            one = check(repo, "src/client.py:3")
            assert (one.status, "could not be compared" in one.detail) == ("unverifiable", True)


class TestReusedNames:
    """Once a name was used again, what became of the first file is not guessed at."""

    def test_deleted_restored_by_a_revert_then_renamed(self, repo):
        repo.git("rm", "-q", "src/old.py")
        repo.commit(day(2))
        repo.git("revert", "--no-edit", "HEAD", when=day(3))
        repo.git("mv", "src/old.py", "src/new.py")
        repo.commit(day(4))
        assert check(repo, "src/old.py").status == "unverifiable"

    def test_deleted_on_a_side_branch_but_kept_by_the_merge(self, repo):
        repo.git("checkout", "-q", "-b", "side")
        repo.git("rm", "-q", "src/old.py")
        repo.commit(day(2))
        repo.git("checkout", "-q", "main")
        repo.write("main.txt", "m\n")
        repo.commit(day(2))
        repo.git("merge", "-q", "--no-commit", "--no-ff", "side", when=day(3))
        repo.git("checkout", "HEAD", "--", "src/old.py")
        repo.commit(day(3))
        assert check(repo, "src/old.py").status == "ok"
        repo.git("mv", "src/old.py", "src/new.py")
        repo.commit(day(4))
        assert check(repo, "src/old.py").status == "unverifiable"

    def test_a_later_file_had_the_old_name(self, repo):
        repo.git("mv", "src/old.py", "src/new.py")
        repo.commit(day(2))
        repo.write("src/old.py", "unrelated\n")
        repo.commit(day(3))
        repo.git("rm", "-q", "src/old.py")
        repo.commit(day(4))
        assert check(repo, "src/old.py").status == "unverifiable"

    @pytest.mark.parametrize("committed", [True, False])
    def test_a_later_file_has_a_name_from_the_chain(self, repo, committed):
        repo.git("mv", "src/old.py", "src/mid.py")
        repo.commit(day(2))
        repo.git("mv", "src/mid.py", "src/new.py")
        if committed:
            repo.commit(day(3))
        repo.write("src/mid.py", "unrelated\n")
        if committed:
            repo.commit(day(4))
        assert check(repo, "src/old.py").status == "unverifiable"

    @pytest.mark.parametrize("one_commit", [True, False])
    @pytest.mark.parametrize("by_tag", [True, False])
    def test_another_file_has_the_cited_name_now(self, repo, one_commit, by_tag):
        tags = [f"git-head-{repo.git('rev-parse', 'HEAD')}"] if by_tag else []
        repo.git("mv", "src/client.py", "src/new.py")
        if not one_commit:
            repo.commit(day(2))
        repo.write("src/client.py", "unrelated\n")
        repo.commit(day(3))
        assert check(repo, "src/client.py::retry", tags=tags).status == "unverifiable"
        if not one_commit:
            assert check(repo, "src/client.py", tags=tags).status == "unverifiable"


def reuse_name(repo: Repo) -> None:
    """Rename ``src/client.py`` and give its name to another file, all in one commit."""
    repo.git("mv", "src/client.py", "src/new.py")
    repo.write("src/client.py", body("unrelated", 30))
    repo.commit(day(3))


class TestNameReusedInOneCommit:
    @pytest.mark.parametrize("rewritten", [True, False])
    @pytest.mark.parametrize("then", ["kept", "deleted", "renamed"])
    def test_nothing_definite_is_said(self, repo, rewritten, then):
        reuse_name(repo)
        if rewritten:
            # The two ends no longer show where the contents went.
            repo.write("src/new.py", body("rewritten", 40))
            repo.commit(day(4))
        if then == "deleted":
            repo.git("rm", "-q", "src/client.py")
        elif then == "renamed":
            repo.git("mv", "src/client.py", "src/third.py")
        if then != "kept":
            repo.commit(day(5))
        for cited in ("src/client.py", "src/client.py:3", "src/client.py::retry"):
            assert (cited, check(repo, cited).status) == (cited, "unverifiable")

    def test_a_name_from_the_chain(self, repo):
        repo.git("mv", "src/old.py", "src/client2.py")
        repo.commit(day(2))
        repo.git("mv", "src/client2.py", "src/new.py")
        repo.write("src/client2.py", "unrelated\n")
        repo.commit(day(3))
        repo.git("rm", "-q", "src/client2.py")
        repo.commit(day(4))
        assert check(repo, "src/old.py").status == "unverifiable"

    def test_a_reuse_before_the_memory_does_not_count(self, repo):
        reuse_name(repo)
        repo.git("rm", "-q", "src/client.py")
        repo.commit(day(6))
        assert check(repo, "src/client.py", day(4)).status == "gone"

    @pytest.mark.parametrize("merges", ["separate", "combined"])
    def test_a_merge_does_not_repeat_an_older_reuse(self, repo, merges):
        repo.git("config", "log.diffMerges", merges)
        repo.git("checkout", "-q", "-b", "side")
        repo.write("side.txt", "side\n")
        repo.commit(day(1))
        repo.git("checkout", "-q", "main")
        reuse_name(repo)
        repo.git("merge", "-q", "--no-ff", "-m", "merge", "side", when=day(5))
        repo.git("rm", "-q", "src/client.py")
        repo.commit(day(6))
        assert check(repo, "src/client.py", day(4)).status == "gone"

    def test_a_rename_next_to_a_similar_new_file(self, repo):
        repo.git("mv", "src/client.py", "src/new.py")
        repo.write("src/also.py", body("client", 16))
        repo.commit(day(2))
        one = check(repo, "src/client.py")
        assert (one.status, one.current_path) == ("moved", "src/new.py")

    def test_the_walk_reads_only_copies_and_renames(self, repo, monkeypatch):
        for i in range(40):
            repo.write(f"many/file-{i}.txt", f"{i}\n")
        repo.commit(day(2))
        reuse_name(repo)
        read = []
        real = CodeVerifier._git

        def record(self, *args):
            out = real(self, *args)
            if args[0] == "log" and "-C" in args:
                read.append(out)
            return out

        monkeypatch.setattr(CodeVerifier, "_git", record)
        verifier = CodeVerifier(repo.root)
        note = MemoryText("src/client.py", day(1))
        assert [r.status for r in verifier.check([note, note])] == ["unverifiable"] * 2
        (out,) = read  # once per run
        assert "src/new.py" in out and "many/" not in out

    def test_an_unread_walk_claims_nothing(self, repo, monkeypatch):
        repo.git("rm", "-q", "src/old.py")
        repo.commit(day(2))
        assert check(repo, "src/old.py").status == "gone"
        real = CodeVerifier._git
        for failure in (None, code_refs._LimitReached("limit")):

            def fail(self, *args, failure=failure):
                if "-C" not in args or args[0] != "log":
                    return real(self, *args)
                if failure is not None:
                    raise failure
                return None

            monkeypatch.setattr(CodeVerifier, "_git", fail)
            verifier = CodeVerifier(repo.root)
            (result,) = verifier.check([MemoryText("src/old.py", day(1))])
            assert (result.status, verifier.history_read) == ("unverifiable", False)


class TestNeverThere:
    """What a file did not hold at the baseline is not stale once the file is missing."""

    @pytest.mark.parametrize("renamed", [True, False])
    @pytest.mark.parametrize("committed", [True, False])
    def test_missing_file(self, repo, renamed, committed):
        if renamed:
            repo.git("mv", "src/client.py", "src/new.py")
        else:
            repo.git("rm", "-q", "src/client.py")
        if committed:
            repo.commit(day(2))
        stale = "moved" if renamed else "gone"
        for cited in ("src/client.py", "src/client.py:22", "src/client.py::retry"):
            assert (cited, check(repo, cited).status) == (cited, stale)
        for cited, why in (
            ("src/client.py:23", "had 22 lines"),
            ("src/client.py:20-400", "had 22 lines"),
            ("src/client.py::never", "never mentioned never"),
        ):
            one = check(repo, cited)
            assert (cited, one.status, why in one.detail) == (cited, "unverifiable", True)

    def test_baseline_that_cannot_be_read(self, repo, monkeypatch):
        repo.git("rm", "-q", "src/client.py")
        repo.commit(day(2))
        real = CodeVerifier._git
        monkeypatch.setattr(
            CodeVerifier,
            "_git",
            lambda self, *args: None if args[0] == "cat-file" else real(self, *args),
        )
        for cited in ("src/client.py:3", "src/client.py::retry"):
            assert (cited, check(repo, cited).status) == (cited, "unverifiable")

    def test_untracked_file(self, repo):
        repo.write("src/fresh.py", "def here():\n    pass\n")
        repo.write("src/blob.py", "here\0")
        for cited, status in (
            ("src/fresh.py", "ok"),
            ("src/fresh.py:2", "ok"),
            ("src/fresh.py::here", "ok"),
            ("src/fresh.py:3", "unverifiable"),
            ("src/fresh.py::missing", "unverifiable"),
            ("src/blob.py", "ok"),
            ("src/blob.py::here", "unverifiable"),
        ):
            assert (cited, check(repo, cited).status) == (cited, status)


class TestCitedLines:
    @pytest.mark.parametrize("lines", ["23", "400", "20-23"])
    def test_lines_the_file_never_had(self, repo, lines):
        assert check(repo, "src/client.py:22").status == "ok"
        one = check(repo, f"src/client.py:{lines}")
        assert (one.status, "22 lines" in one.detail) == ("unverifiable", True)

    def test_lines_a_later_file_does_not_have(self, repo):
        repo.write("src/fresh.py", body("fresh", 5))
        repo.commit(day(2))
        assert check(repo, "src/fresh.py:5").status == "ok"
        assert check(repo, "src/fresh.py:6").status == "unverifiable"
        repo.write("src/fresh.py", body("edited", 5))
        assert check(repo, "src/fresh.py:5").status == "changed"
        assert check(repo, "src/fresh.py:6").status == "unverifiable"

    def test_edits_at_both_ends_of_a_large_file(self, repo):
        repo.write("big.py", body("big", 1001))
        repo.commit(day(0.5))
        text = body("big", 1001).replace("line 1\n", "x\n").replace("line 1001\n", "x\n")
        repo.write("big.py", text)
        assert check(repo, "`big.py:501`").status == "unverifiable"


class TestWorktreeEdits:
    def test_only_an_edit_to_the_cited_lines_counts(self, repo):
        text = (repo.root / "src/client.py").read_text()
        repo.write("src/client.py", "new\n" + text.replace("client line 10\n", "edited\n"))
        assert check(repo, "src/client.py").status == "changed"
        assert check(repo, "src/client.py:10").status == "changed"
        got = check(repo, "src/client.py:12-13")
        assert (got.status, "src/client.py:13-14" in got.detail) == ("ok", True)

    def test_on_top_of_a_committed_edit(self, repo):
        text = (repo.root / "src/client.py").read_text()
        repo.write("src/client.py", "one\n" + text)
        repo.commit(day(2))
        repo.write("src/client.py", "two\none\n" + text)
        assert "src/client.py:7" in check(repo, "src/client.py:5").detail

    def test_a_large_edit_is_one_block(self, repo, monkeypatch):
        monkeypatch.setattr(code_refs, "_MAX_DIFF_LINES", 1)
        text = (repo.root / "src/client.py").read_text()
        repo.write("src/client.py", text.replace("line 5\n", "x\n").replace("line 9\n", "x\n"))
        assert [check(repo, f"src/client.py:{n}").status for n in (4, 7, 10)] == [
            "ok",
            "unverifiable",
            "ok",
        ]


class TestLimits:
    def test_too_many_citations(self, repo, monkeypatch):
        monkeypatch.setattr(code_refs, "MAX_CITATIONS", 1)
        verifier = CodeVerifier(repo.root)
        first, second = verifier.check([MemoryText("src/client.py src/old.py", day(1))] * 2)
        assert [c.status for c in first.citations] == ["ok", "unverifiable"]
        assert [c.status for c in second.citations] == ["unverifiable"] * 2
        assert verifier.incomplete

    def test_out_of_time(self, repo):
        verifier = CodeVerifier(repo.root)
        verifier._deadline = 0
        (result,) = verifier.check([MemoryText("src/client.py", day(1))])
        assert result.status == "unverifiable"
        assert "limit" in result.citations[0].detail
        assert verifier.incomplete

    def test_a_file_over_the_limit_is_not_read(self, repo, monkeypatch):
        verifier = CodeVerifier(repo.root)
        assert verifier._read("src/old.py")
        monkeypatch.setattr(code_refs, "_MAX_FILE_BYTES", 10)
        assert verifier._read("src/old.py") is None

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes")
    def test_a_pipe_does_not_block(self, repo):
        (repo.root / "src/old.py").unlink()
        os.mkfifo(repo.root / "src/old.py")
        assert check(repo, "src/old.py").status == "unverifiable"

    def test_only_one_file_is_kept(self, repo):
        verifier = CodeVerifier(repo.root)
        verifier.check([MemoryText("src/client.py src/old.py lib/util.py", day(1))])
        assert verifier._last_copy[0] == "lib/util.py"

    def test_too_much_output(self, repo, monkeypatch):
        verifier = CodeVerifier(repo.root)
        monkeypatch.setattr(code_refs, "_MAX_GIT_OUTPUT_BYTES", 10)
        with pytest.raises(code_refs._LimitReached, match="too much"):
            verifier._git("ls-files")


# ── The tool and the command ──────────────────────────────────────────


@pytest.fixture
async def project(bm25_only_components, repo, monkeypatch):
    """A registered project whose store holds one stale, one fresh and one plain note."""
    comp, _ = bm25_only_components
    tier = repo.root / ".memtomem" / "memories"
    tier.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [tier]
    (tier / "n.md").write_text(
        "## Old module\n\n> created: 2026-01-02T00:00:00+00:00\n\n"
        "Parsing lives in src/old.py and src/client.py.\n\n"
        "## Client\n\n> created: 2026-01-02T00:00:00+00:00\n\nRetries: src/client.py::retry\n\n"
        "## Plain\n\n> created: 2026-01-02T00:00:00+00:00\n\nNo code here at all.\n",
        encoding="utf-8",
    )
    repo.git("mv", "src/old.py", "src/parser.py")
    repo.commit(day(2))
    await comp.index_engine.index_path(tier)
    monkeypatch.chdir(repo.root)
    return comp


async def test_tool_reports_only_what_needs_attention(project):
    ctx = StubCtx(AppContext.from_components(project))
    text = await mem_verify_code(ctx=ctx)
    assert "src/old.py: ➜ moved — now src/parser.py" in text
    assert "➜ moved — Old module\n" in text
    assert "Client" not in text
    assert "Client" in await mem_verify_code(show_all=True, ctx=ctx)

    payload = json.loads(await mem_verify_code(output_format="structured", ctx=ctx))
    assert payload["stale"] == 1
    (memory,) = payload["memories"]
    assert [c["cited"] for c in memory["citations"]] == ["src/old.py"]

    routed = await mem_do(action="verify_code", params={"chunk_ids": [memory["chunk_id"]]}, ctx=ctx)
    assert "Checked 1 memory" in routed and "src/parser.py" in routed


async def test_tool_does_not_confirm_unknown_ids(project):
    ctx = StubCtx(AppContext.from_components(project))
    ghost = "00000000-0000-4000-8000-000000000000"
    assert "1 of the given chunk ids" in await mem_verify_code(chunk_ids=[ghost], ctx=ctx)
    for bad in (["x"], [], "x"):
        assert (await mem_verify_code(chunk_ids=bad, ctx=ctx)).startswith("Error: chunk_ids")


async def test_tool_says_when_older_memories_were_left_out(project):
    ctx = StubCtx(AppContext.from_components(project))
    assert "Older memories were not checked" in await mem_verify_code(limit=1, ctx=ctx)


async def test_tool_needs_a_project(project, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ctx = StubCtx(AppContext.from_components(project))
    assert (await mem_verify_code(ctx=ctx)).startswith("Error: no project context")


async def test_tool_ids_with_a_namespace_filter_still_exclude_system(project):
    ctx = StubCtx(AppContext.from_components(project))
    chunk = (await project.storage.recall_chunks(limit=1, project_context_root=Path.cwd()))[0]
    project.storage._get_db().execute(
        "UPDATE chunks SET namespace = 'archive:x' WHERE id = ?", (str(chunk.id),)
    )
    project.storage._get_db().commit()
    ids = [str(chunk.id)]
    assert "Checked 1 memory" in await mem_verify_code(chunk_ids=ids, ctx=ctx)
    excluded = await mem_verify_code(chunk_ids=ids, namespace="!system", ctx=ctx)
    assert "Checked 0 memories" in excluded


@pytest.fixture
def configured(project, monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}")
    monkeypatch.setattr("memtomem.cli._bootstrap._CONFIG_PATH", config_path)
    monkeypatch.setattr(
        "memtomem.cli.memory_doctor_cmd._load_config_read_only", lambda: project.config
    )
    return project


def test_command_exit_code(configured):
    from memtomem.cli import cli

    runner = CliRunner()
    plain = runner.invoke(cli, ["memory", "verify"])
    assert plain.exit_code == 0, plain.output
    assert "now src/parser.py" in plain.output
    gated = runner.invoke(cli, ["memory", "verify", "--exit-code", "--json"])
    assert gated.exit_code == 1
    assert json.loads(gated.output)["counts"]["moved"] == 1


def test_command_never_creates_or_upgrades_a_store(configured, tmp_path, monkeypatch):
    from memtomem.cli import cli

    runner = CliRunner()
    db = configured.storage._get_db()
    real = Path(configured.config.storage.sqlite_path)

    db.execute("UPDATE _memtomem_meta SET value = '1' WHERE key = 'schema_version'")
    db.commit()
    before = real.read_bytes()
    old = runner.invoke(cli, ["memory", "verify"])
    assert old.exit_code == 1
    assert "older memtomem" in old.output
    assert real.read_bytes() == before

    absent = tmp_path / "none" / "m.db"
    monkeypatch.setattr(configured.config.storage, "sqlite_path", absent)
    missing = runner.invoke(cli, ["memory", "verify"])
    assert missing.exit_code == 1
    assert "no memory store yet" in missing.output
    assert not absent.parent.exists()


async def test_read_only_store_refuses_writes(configured):
    from memtomem.storage.read_only import open_store_read_only

    async with open_store_read_only(configured.config.storage) as store:
        assert await store.recall_chunks(limit=5, project_context_root=Path.cwd())
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            store._get_db().execute("DELETE FROM chunks")


def test_command_in_a_linked_worktree_reads_its_project(configured, repo, tmp_path, monkeypatch):
    from memtomem.cli import cli

    linked = tmp_path / "linked"
    repo.git("worktree", "add", "-q", "--detach", str(linked))
    monkeypatch.chdir(linked)
    for scope in ([], ["--scope", "project_shared"]):
        result = CliRunner().invoke(cli, ["memory", "verify", *scope])
        assert result.exit_code == 0, result.output
        assert "now src/parser.py" in result.output
        assert linked.name in result.output


def test_command_gives_one_answer_in_every_directory(configured, repo, tmp_path, monkeypatch):
    from memtomem.cli import cli

    # ``other/src/client.py`` came and went after the notes were written.
    repo.write("other/src/client.py", body("other"))
    repo.commit(day(0.5))
    repo.git("rm", "-q", "other/src/client.py")
    repo.write("other/keep.txt", "x\n")
    repo.commit(day(3))
    linked = tmp_path / "linked"
    repo.git("worktree", "add", "-q", "--detach", str(linked))
    counts = []
    for cwd in (repo.root, repo.root / "other", linked, linked / "other"):
        monkeypatch.chdir(cwd)
        result = CliRunner().invoke(cli, ["memory", "verify", "--json"])
        assert result.exit_code == 0, result.output
        counts.append(json.loads(result.output)["counts"])
    assert counts[0]["gone"] == 0
    assert counts == [counts[0]] * 4


@pytest.mark.parametrize("place", ["../linked", ".worktrees/linked"])
def test_command_reads_paths_below_a_project_in_a_subdirectory(
    bm25_only_components, repo, monkeypatch, tmp_path, place
):
    """Another ``src/client.py`` at the top must not answer for the project's own."""
    from memtomem.cli import cli

    repo.write("app/src/client.py", body("app"))
    repo.commit(day(0.5))
    comp, _ = bm25_only_components
    tier = repo.root / "app" / ".memtomem" / "memories"
    tier.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [tier]
    (tier / "n.md").write_text(
        "## Note\n\n> created: 2026-01-02T00:00:00+00:00\n\nSee src/client.py.\n",
        encoding="utf-8",
    )
    repo.git("mv", "app/src/client.py", "app/src/moved.py")
    repo.commit(day(2))
    asyncio.run(comp.index_engine.index_path(tier))
    config_path = tmp_path / "config.json"
    config_path.write_text("{}")
    monkeypatch.setattr("memtomem.cli._bootstrap._CONFIG_PATH", config_path)
    monkeypatch.setattr(
        "memtomem.cli.memory_doctor_cmd._load_config_read_only", lambda: comp.config
    )
    repo.git("worktree", "add", "-q", "--detach", place)
    for top in (repo.root, repo.root / place):
        for cwd in (top / "app", top / "app" / "src"):
            monkeypatch.chdir(cwd)
            result = CliRunner().invoke(cli, ["memory", "verify", "--json"])
            assert result.exit_code == 0, result.output
            (memory,) = json.loads(result.output)["memories"]
            (one,) = memory["citations"]
            assert (cwd, one["status"], one["current_path"]) == (cwd, "moved", "app/src/moved.py")


def _add_user_note(comp) -> None:
    """A user-tier note, which tells "no project" from "nothing was read"."""
    (user_dir,) = comp.config.indexing.memory_dirs
    (user_dir / "mine.md").write_text(
        "## Mine\n\n> created: 2026-01-02T00:00:00+00:00\n\nSee src/client.py.\n",
        encoding="utf-8",
    )
    asyncio.run(comp.index_engine.index_path(user_dir))


def _read_by_the_command() -> tuple[int, list[str]]:
    """How many memories a run without ``--scope`` scanned, and the files of those citing code."""
    from memtomem.cli import cli

    result = CliRunner().invoke(cli, ["memory", "verify", "--json", "--all"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    return payload["scanned"], sorted(Path(m["source"]).name for m in payload["memories"])


#: The project's three notes, two of which cite code, and the user note.
WITH_THE_PROJECT = (4, ["mine.md", "n.md", "n.md"])
ONLY_THE_USER_NOTE = (1, ["mine.md"])


@pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")
def test_command_in_a_worktree_two_projects_list_reads_neither(
    configured, repo, tmp_path, monkeypatch
):
    """The lookup gives no project there (ADR-0050), and git is not asked for another answer."""
    from memtomem.cli import cli
    from memtomem.indexing import dir_stats

    linked = tmp_path / "linked"
    repo.git("worktree", "add", "-q", "--detach", str(linked))
    monkeypatch.chdir(linked)
    _add_user_note(configured)
    runner = CliRunner()
    assert _read_by_the_command() == WITH_THE_PROJECT

    # A second registered root that reaches the same git directory. A symlink stands
    # in for a bind mount, with the check that refuses links switched off.
    alias = tmp_path / "alias"
    alias.mkdir()
    (alias / ".git").symlink_to(repo.root / ".git", target_is_directory=True)
    monkeypatch.setattr(dir_stats, "_is_own_directory", lambda _path: True)
    tier = alias / ".memtomem" / "memories"
    tier.mkdir(parents=True)
    indexing = configured.config.indexing
    monkeypatch.setattr(indexing, "project_memory_dirs", [*indexing.project_memory_dirs, tier])
    (tier / "theirs.md").write_text(
        "## Theirs\n\n> created: 2026-01-02T00:00:00+00:00\n\nSee src/client.py.\n",
        encoding="utf-8",
    )
    asyncio.run(configured.index_engine.index_path(tier))

    assert _read_by_the_command() == ONLY_THE_USER_NOTE
    refused = runner.invoke(cli, ["memory", "verify", "--scope", "project_shared"])
    assert refused.exit_code == 1
    assert "Two registered projects list the same git worktree" in refused.output


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs a file mode that denies reading",
)
def test_command_in_a_worktree_whose_record_cannot_be_read_reads_no_project(
    configured, repo, tmp_path, monkeypatch
):
    """Git still names the main worktree there, which the lookup declines to go by."""
    from memtomem.cli import cli

    linked = tmp_path / "linked"
    repo.git("worktree", "add", "-q", "--detach", str(linked))
    monkeypatch.chdir(linked)
    _add_user_note(configured)
    runner = CliRunner()
    assert _read_by_the_command() == WITH_THE_PROJECT

    (record,) = (repo.root / ".git" / "worktrees").glob("*/gitdir")
    record.chmod(0)
    try:
        read = _read_by_the_command()
        refused = runner.invoke(cli, ["memory", "verify", "--scope", "project_shared"])
    finally:
        record.chmod(0o644)
    assert read == ONLY_THE_USER_NOTE
    assert refused.exit_code == 1
    assert "list of git worktrees could not be read" in refused.output


def test_command_judges_the_main_worktree_git_names_by_containment_alone(
    configured, repo, tmp_path, monkeypatch
):
    """The place git names is not this directory, so a worktree found there is not its project."""
    other = Repo(tmp_path / "other")
    other.write("a.py", "x\n")
    other.commit(day(0))
    # The registered repository's worktree, nested in the unregistered one.
    nested = other.root / "sub"
    repo.git("worktree", "add", "-q", "--detach", str(nested))
    linked = tmp_path / "linked"
    other.git("worktree", "add", "-q", "--detach", str(linked))
    (linked / "sub").mkdir()
    _add_user_note(configured)

    monkeypatch.chdir(nested)
    assert _read_by_the_command() == WITH_THE_PROJECT
    # ``linked/sub`` has ``other/sub`` for its counterpart and is no worktree of ``repo``.
    monkeypatch.chdir(linked / "sub")
    assert _read_by_the_command() == ONLY_THE_USER_NOTE


@pytest.fixture
def projects_read(bm25_only_components, monkeypatch, tmp_path):
    """Register projects by root and say whose notes a run from ``cwd`` reads."""
    from memtomem.cli import cli

    comp, _ = bm25_only_components
    config_path = tmp_path / "config.json"
    config_path.write_text("{}")
    monkeypatch.setattr("memtomem.cli._bootstrap._CONFIG_PATH", config_path)
    monkeypatch.setattr(
        "memtomem.cli.memory_doctor_cmd._load_config_read_only", lambda: comp.config
    )

    def register(tier: str = "memories", **roots: Path) -> None:
        tiers = {name: root / ".memtomem" / tier for name, root in roots.items()}
        for tier in tiers.values():
            tier.mkdir(parents=True)
        comp.config.indexing.project_memory_dirs = list(tiers.values())
        for name, tier in tiers.items():
            (tier / f"{name}.md").write_text(
                f"## {name}\n\n> created: 2026-01-02T00:00:00+00:00\n\nSee src/{name}.py.\n",
                encoding="utf-8",
            )
            asyncio.run(comp.index_engine.index_path(tier))

    def read(cwd: Path, *args: str) -> list[str]:
        # Left again afterwards: Windows does not rename a directory a process is in.
        with monkeypatch.context() as inside:
            inside.chdir(cwd)
            result = CliRunner().invoke(cli, ["memory", "verify", "--json", "--all", *args])
        assert result.exit_code == 0, result.output
        return sorted(Path(m["source"]).stem for m in json.loads(result.output)["memories"])

    return register, read


def _repo_with_pkg(root: Path) -> Repo:
    repo = Repo(root)
    repo.write("pkg/a.py", "x\n")
    repo.commit(day(0))
    return repo


@pytest.mark.parametrize("place", ["../linked", ".worktrees/linked"])
def test_command_in_a_linked_worktree_reads_the_inner_project(projects_read, tmp_path, place):
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "main")
    main.git("worktree", "add", "-q", "--detach", place)
    register(outer=main.root, inner=main.root / "pkg")
    for top in (main.root, main.root / place):
        assert (top, read(top)) == (top, ["outer"])
        assert (top, read(top / "pkg")) == (top, ["inner"])


def test_command_prefers_the_main_checkout_to_a_directory_around_both(projects_read, tmp_path):
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "ws" / "main")
    main.git("worktree", "add", "-q", "--detach", "../linked")
    register(around=tmp_path / "ws", main=main.root)
    assert read(tmp_path / "ws" / "linked") == ["main"]


def test_command_keeps_the_project_a_linked_worktree_is_in(projects_read, tmp_path):
    """Only a project inside the one already found is a better answer (ADR-0050 D1)."""
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "main")
    linked, own = tmp_path / "ws" / "linked", tmp_path / "own"
    main.git("worktree", "add", "-q", "--detach", str(linked))
    main.git("worktree", "add", "-q", "--detach", str(own))
    register(ws=tmp_path / "ws", own=own, main=main.root, inner=main.root / "pkg")
    assert read(linked / "pkg") == ["ws"]
    assert read(own / "pkg") == ["own"]


def test_command_keeps_a_worktrees_own_project_around_the_main_checkout(projects_read, tmp_path):
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "linked" / "main")
    # Git adds a worktree only to an empty directory.
    main.git("worktree", "add", "-q", "--detach", str(tmp_path / "moved"))
    (tmp_path / "linked" / "main").rename(tmp_path / "moved" / "main")
    (tmp_path / "linked").rmdir()
    main = Repo(tmp_path / "moved" / "main")
    main.git("worktree", "repair", str(tmp_path / "moved"))
    register(own=tmp_path / "moved", main=main.root)
    assert read(tmp_path / "moved") == ["own"]


@pytest.mark.parametrize("outer_too", [True, False])
def test_command_in_a_directory_only_the_linked_worktree_has(projects_read, tmp_path, outer_too):
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "main")
    linked = tmp_path / "linked"
    main.git("worktree", "add", "-q", "--detach", str(linked))
    (linked / "pkg" / "new").mkdir()
    outer = {"outer": main.root} if outer_too else {}
    register("memories.local", inner=main.root / "pkg", **outer)
    assert read(linked / "pkg" / "new") == ["inner"]
    assert read(linked / "pkg" / "new", "--scope", "project_local") == ["inner"]


def test_command_does_not_take_a_file_in_the_main_worktree_for_the_project(projects_read, tmp_path):
    """``main/pkg`` is still registered, but no project is there any more."""
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "main")
    linked = tmp_path / "linked"
    main.git("worktree", "add", "-q", "--detach", str(linked))
    (linked / "pkg" / "sub").mkdir()
    register(outer=main.root, inner=main.root / "pkg")
    (main.root / "pkg").rename(tmp_path / "gone")
    (main.root / "pkg").write_text("x\n", encoding="utf-8")
    assert read(linked / "pkg" / "sub") == ["outer"]


@pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")
def test_command_does_not_follow_a_link_in_the_main_worktree(projects_read, tmp_path):
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "main")
    linked = tmp_path / "linked"
    main.git("worktree", "add", "-q", "--detach", str(linked))
    other = tmp_path / "other"
    other.mkdir()
    main.git("rm", "-rq", "pkg")
    (main.root / "pkg").symlink_to(other, target_is_directory=True)
    register(other=other)
    assert read(linked / "pkg") == []


def _submodule(tmp_path: Path) -> Repo:
    source = _repo_with_pkg(tmp_path / "source")
    parent = Repo(tmp_path / "parent")
    allow = ("-c", "protocol.file.allow=always")
    parent.git(*allow, "submodule", "--quiet", "add", source.root.as_posix(), "lib")
    parent.commit(day(0))
    # ``git init`` in a checkout is a no-op.
    return Repo(parent.root / "lib")


def test_command_in_a_submodules_linked_worktree_reads_its_project(projects_read, tmp_path):
    register, read = projects_read
    lib = _submodule(tmp_path).root
    linked = tmp_path / "linked"
    Repo(lib).git("worktree", "add", "-q", "--detach", str(linked))
    register(parent=lib.parent, lib=lib, inner=lib / "pkg")
    for top in (lib, linked):
        assert (top, read(top)) == (top, ["lib"])
        assert (top, read(top / "pkg")) == (top, ["inner"])


def test_the_place_core_worktree_names_has_to_be_the_checkout(tmp_path):
    lib = _submodule(tmp_path)
    first, second = tmp_path / "first", tmp_path / "second"
    for linked in (first, second):
        lib.git("worktree", "add", "-q", "--detach", str(linked))
    assert CodeVerifier(first).main_worktree_dir() == lib.root.resolve()
    config = lib.root.parent / ".git" / "modules" / "lib" / "config"
    other = tmp_path / "source"
    for claimed in (second, second / "pkg", lib.root / "pkg", other, tmp_path / "gone"):
        Repo(other).git("config", "--file", str(config), "core.worktree", claimed.as_posix())
        assert (claimed, CodeVerifier(first).main_worktree_dir()) == (claimed, None)


@pytest.mark.parametrize("name", ["bare", "repo/.git"])
def test_a_bare_repository_has_no_main_worktree(tmp_path, name):
    source = _repo_with_pkg(tmp_path / "source")
    bare, linked = tmp_path / name, tmp_path / "linked"
    source.git("clone", "-q", "--bare", ".", str(bare))
    source.git("-C", str(bare), "worktree", "add", "-q", "--detach", str(linked))
    assert CodeVerifier(linked).main_worktree_dir() is None


def test_worktrees_beside_a_bare_dot_git_are_not_each_others_main(tmp_path):
    """``repo/feat/main`` is a directory of the repository, and ``repo/main`` a worktree."""
    source = _repo_with_pkg(tmp_path / "source")
    source.write("main/b.py", "x\n")
    source.commit(day(1))
    bare = tmp_path / "repo" / ".git"
    source.git("clone", "-q", "--bare", ".", str(bare))
    for name in ("main", "feat"):
        source.git("-C", str(bare), "worktree", "add", "-q", "--detach", str(bare.parent / name))
    assert CodeVerifier(bare.parent / "feat" / "main").main_worktree_dir() is None


def test_an_error_names_the_command_and_not_an_option_with_a_path(tmp_path):
    verifier = CodeVerifier(_repo_with_pkg(tmp_path / "repo").root)
    with pytest.raises(GitCheckError) as failed:
        verifier._must(f"--git-dir={tmp_path / 'secret'}", "config", "--get", "core.bare")
    assert str(failed.value).startswith("git config failed;")
    assert "secret" not in str(failed.value)


def test_a_separate_git_directory_names_no_main_worktree(tmp_path):
    source = _repo_with_pkg(tmp_path / "source")
    away, linked = tmp_path / "away", tmp_path / "linked"
    source.git("clone", "-q", "--separate-git-dir", str(tmp_path / "git"), ".", str(away))
    source.git("-C", str(away), "worktree", "add", "-q", "--detach", str(linked))
    assert CodeVerifier(linked).main_worktree_dir() is None


def _replace_git_file(marker: Path, text: str) -> None:
    """Git hides this file on Windows, and a hidden file cannot be opened for ``w``."""
    marker.unlink()
    marker.write_text(text, encoding="utf-8", newline="")


@pytest.mark.parametrize("ending", ["extra\n", "\0\n"])
def test_a_submodule_checkout_with_a_malformed_git_file_is_not_used(tmp_path, ending):
    lib = _submodule(tmp_path)
    linked = tmp_path / "linked"
    lib.git("worktree", "add", "-q", "--detach", str(linked))
    marker = lib.root / ".git"
    text = marker.read_text(encoding="utf-8")
    _replace_git_file(marker, (text if ending == "extra\n" else text.rstrip("\n")) + ending)
    assert CodeVerifier(linked).main_worktree_dir() is None


@pytest.mark.parametrize("break_it", ["record_elsewhere", "malformed_record", "moved"])
def test_command_in_a_worktree_the_repository_does_not_list_reads_no_project(
    projects_read, tmp_path, break_it
):
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "main")
    linked = tmp_path / "linked"
    main.git("worktree", "add", "-q", "--detach", str(linked))
    register(outer=main.root, inner=main.root / "pkg")
    assert read(linked / "pkg") == ["inner"]
    records = main.root / ".git" / "worktrees"
    if break_it == "record_elsewhere":
        kept = records.rename(records.with_name("kept"))
        _replace_git_file(linked / ".git", f"gitdir: {(kept / 'linked').as_posix()}\n")
    elif break_it == "malformed_record":
        with (records / "linked" / "gitdir").open("a", encoding="utf-8") as record:
            record.write("extra\n")
    else:
        linked = linked.rename(tmp_path / "moved")
    assert read(linked / "pkg") == []


@pytest.mark.skipif(sys.platform == "win32", reason="the name is written as UTF-8 bytes")
def test_a_worktree_below_a_name_with_a_line_separator_is_listed(tmp_path):
    main = _repo_with_pkg(tmp_path / "main")
    linked = tmp_path / "a\u2028b" / "linked"
    main.git("worktree", "add", "-q", "--detach", str(linked))
    assert CodeVerifier(linked).main_worktree_dir() == main.root.resolve()


def test_a_stale_listing_does_not_move_the_paths_of_the_project_around_it(tmp_path):
    """The project is known by containment; only choosing one needs the list."""
    r = Repo(tmp_path / "mono")
    r.write("src/x.py", body("top"))
    r.write("app/src/x.py", body("app"))
    r.commit(day(0))
    r.git("worktree", "add", "-q", "--detach", "app/wt")
    moved = (r.root / "app" / "wt").rename(r.root / "app" / "moved")
    (result,) = CodeVerifier(moved, project_root=r.root / "app").check(
        [MemoryText("src/x.py", day(1))]
    )
    assert result.citations[0].current_path == "app/src/x.py"


def test_command_spends_one_time_limit(projects_read, tmp_path, monkeypatch):
    """Finding the project and checking the citations share it (ADR-0049 D6)."""
    register, read = projects_read
    main = _repo_with_pkg(tmp_path / "main")
    register(main=main.root)
    given = []
    real = CodeVerifier.__init__

    def record(self, root, *, max_seconds=code_refs.MAX_SECONDS, **kwargs):
        given.append(max_seconds)
        real(self, root, max_seconds=max_seconds, **kwargs)
        self._deadline -= 45

    monkeypatch.setattr(CodeVerifier, "__init__", record)
    assert read(main.root) == ["main"]
    first, second = given
    assert first == code_refs.MAX_SECONDS
    assert second <= first - 45


@pytest.mark.parametrize("submodule", [False, True])
@pytest.mark.parametrize(
    "link",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks"),
        ),
    ],
)
def test_command_with_another_worktrees_git_file_reads_no_project(
    projects_read, tmp_path, submodule, link
):
    """Git answers there as in the worktree, but the repository lists another place."""
    register, read = projects_read
    main = _submodule(tmp_path) if submodule else _repo_with_pkg(tmp_path / "main")
    linked, borrowed = tmp_path / "linked", tmp_path / "borrowed"
    main.git("worktree", "add", "-q", "--detach", str(linked))
    (borrowed / "pkg").mkdir(parents=True)
    if link:
        (borrowed / ".git").symlink_to(linked / ".git")
    else:
        (borrowed / ".git").write_bytes((linked / ".git").read_bytes())
    register(outer=main.root, inner=main.root / "pkg")
    assert read(linked / "pkg") == ["inner"]
    assert read(borrowed / "pkg") == []


def test_command_outside_every_project(configured, tmp_path, monkeypatch):
    from memtomem.cli import cli

    other = Repo(tmp_path / "other")
    other.write("a.py", "x\n")
    other.commit(day(0))
    monkeypatch.chdir(other.root)
    runner = CliRunner()
    # Not every project's memories against this checkout.
    refused = runner.invoke(cli, ["memory", "verify", "--scope", "project_shared"])
    assert refused.exit_code == 1
    assert "no registered project" in refused.output
    assert "Checked 0 memories" in runner.invoke(cli, ["memory", "verify"]).output
