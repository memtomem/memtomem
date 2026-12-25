"""Checking the code a memory cites against the live worktree (ADR-0049).

Each verdict runs against a real Git repository. The cases that matter most are
the ones that must *not* be called stale: a note about another repository, a
note recording a deletion, an edit elsewhere in the cited file.
"""

from __future__ import annotations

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
    (result,) = CodeVerifier(r.root / "b").check([MemoryText("src/x.py", day(1))])
    assert result.citations[0].current_path == "b/src/x.py"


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
        repo.write(".gitattributes", "*.py filter=x\n")
        repo.commit(day(0.5))
        for kind in ("clean", "smudge", "process"):
            repo.git("config", f"filter.x.{kind}", f"echo {kind} >> '{ran.as_posix()}'; cat")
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
        CodeVerifier(repo.root).check([MemoryText(cited, day(1)), MemoryText("none", day(1))])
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
    runner = CliRunner()
    assert "now src/parser.py" in runner.invoke(cli, ["memory", "verify"]).output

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

    plain = runner.invoke(cli, ["memory", "verify"])
    assert plain.exit_code == 0, plain.output
    assert "Checked 0 memories" in plain.output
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
    runner = CliRunner()
    assert "now src/parser.py" in runner.invoke(cli, ["memory", "verify"]).output

    (record,) = (repo.root / ".git" / "worktrees").glob("*/gitdir")
    record.chmod(0)
    try:
        plain = runner.invoke(cli, ["memory", "verify"])
        refused = runner.invoke(cli, ["memory", "verify", "--scope", "project_shared"])
    finally:
        record.chmod(0o644)
    assert plain.exit_code == 0, plain.output
    assert "Checked 0 memories" in plain.output
    assert refused.exit_code == 1
    assert "list of git worktrees could not be read" in refused.output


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
