"""Checking the code a memory cites against the live worktree (ADR-0049).

Each verdict runs against a real Git repository. The cases that matter most are
the ones that must *not* be called stale: a note about another repository, a
note recording a deletion, an edit elsewhere in the cited file.
"""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner
from helpers import StubCtx

from memtomem.server.context import AppContext
from memtomem.server.tools.meta import mem_do
from memtomem.server.tools.verify_code import mem_verify_code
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
        # A tag naming a commit this clone lacks falls back to the date.
        assert check(repo, "src/client.py", day(3), ["git-head-" + "a" * 40]).status == "ok"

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


def test_written_uncommitted_then_committed_then_deleted(repo):
    repo.write("src/fresh.py", body("fresh"))
    repo.commit(day(2))
    repo.git("rm", "-q", "src/fresh.py")
    sha = repo.commit(day(3))
    got = check(repo, "src/fresh.py", day(1))
    assert (got.status, got.commit) == ("gone", sha)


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
    from memtomem.tools import code_refs

    repo.git("mv", "src/old.py", "src/new.py")
    repo.commit(day(2))
    real = CodeVerifier._git

    def slow_log(self, *args):
        if args[0] == "log":
            raise code_refs._GitTimeout("slow")
        return real(self, *args)

    monkeypatch.setattr(CodeVerifier, "_git", slow_log)
    verifier = CodeVerifier(repo.root)
    assert not verifier.history_read
    (result,) = verifier.check([MemoryText("src/old.py other/x.py", day(1))])
    # The baseline still shows the file is missing; only where it went is unknown.
    assert [c.status for c in result.citations] == ["gone", "unverifiable"]
    assert "not read" in result.citations[1].detail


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


def test_command_exit_code(project, monkeypatch):
    from memtomem.cli import cli

    @asynccontextmanager
    async def components():
        yield project

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", components)
    runner = CliRunner()
    plain = runner.invoke(cli, ["memory", "verify"])
    assert plain.exit_code == 0, plain.output
    assert "now src/parser.py" in plain.output
    gated = runner.invoke(cli, ["memory", "verify", "--exit-code", "--json"])
    assert gated.exit_code == 1
    assert json.loads(gated.output)["counts"]["moved"] == 1
