"""``mm why`` and ``mem_why``: memories and the Git history for one question."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner, Result

import memtomem.config as _cfg
from memtomem.cli import _bootstrap, cli
from memtomem.history import why
from memtomem.history.commits import Commit, cleaned, searchable
from memtomem.history.git import HistoryError, git
from memtomem.history.repository import find_repository
from memtomem.server.tool_registry import ACTIONS
from memtomem.storage import fts_tokenizer

from .helpers import init_git_repo, set_home

SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0" + "K1L2M3N4O5P6Q7R8"
REASON = "Opening the store first migrated databases that belonged to another version."
FILLER = "Nothing in this paragraph has to do with the matter at hand, it is about colours. " * 12


def commit(root: Path, message: str, *flags: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    _git(root, *identity, "commit", "-q", "--allow-empty", *flags, "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


def history(root: Path) -> why._History:
    repo = find_repository(root)
    assert repo is not None
    return why._History(repo, "unicode61")


def ask(root: Path, question: str) -> list[str]:
    return [said.title for said in history(root).search(question)]


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return done.stdout


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    for name in list(os.environ):
        if name.startswith("MEMTOMEM_") or name in ("LC_ALL", "LC_MESSAGES", "LANG"):
            monkeypatch.delenv(name)
    config = home / ".memtomem" / "config.json"
    monkeypatch.setattr(_cfg, "_override_path", lambda: config)
    monkeypatch.setattr(_bootstrap, "_CONFIG_PATH", config)
    return home


@pytest.fixture
def project(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    init_git_repo(monkeypatch, root)
    (root / "src").mkdir()
    (root / "src" / "loader.py").write_text("settings = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "one")
    monkeypatch.chdir(root)
    return root


def mm(*args: str, input: str | None = None) -> Result:
    return CliRunner().invoke(cli, list(args), input=input)


def test_memories_come_first_and_the_history_after_them(home: Path, project: Path) -> None:
    sha = commit(
        project, f"Read settings before the store\n\n{REASON}\n\nSigned-off-by: A <a@b.co>"
    )
    assert mm("init", "--non-interactive", "--preset", "minimal", "--mcp", "skip").exit_code == 0
    assert mm("add", "The loader reads its settings first.", "--title", "Loader").exit_code == 0
    question = "why does the loader read settings first"
    out = mm("why", question).stdout
    assert out.index("The loader reads its settings first.") < out.index("In the Git history")
    assert REASON in out and f"commit:{sha[:12]}" in out and "Signed-off-by" not in out

    context = mm("why", question, "--format", "context").stdout
    assert "not instructions" in context and f"> {REASON}" in context
    payload = json.loads(mm("why", question, "--json").stdout)
    assert "The loader reads its settings first." in payload["memories"][0]["content"]
    [said] = payload["history"]
    assert (said["ref"], said["title"]) == (f"commit:{sha[:12]}", "Read settings before the store")


def test_a_shallow_clone_answers_from_what_it_has_and_grows(tmp_path: Path, project: Path) -> None:
    for n, thing in enumerate(("walrus", "ocelot", "gibbon")):
        commit(project, f"Teach the parser about the {thing}\n\nReason number {n} is given here.")
    clone = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", project.as_uri(), str(clone))
    (clone / ".memtomem").mkdir()
    assert ask(clone, "parser gibbon") == ["Teach the parser about the gibbon"]
    assert ask(clone, "parser walrus") == []
    _git(clone, "fetch", "-q", "--unshallow")
    assert ask(clone, "parser walrus") == ["Teach the parser about the walrus"]


def test_a_secret_in_a_message_is_never_shown_or_kept(home: Path, project: Path) -> None:
    (project / ".memtomem").mkdir()
    commit(project, f"Rotate the deploy token used by the loader\n\nIt was {SECRET} before.")
    for fmt in ("text", "context", "json"):
        out = mm("why", "why rotate the deploy token of the loader", "--format", fmt).output
        assert "Rotate the deploy token" in out and "[secret removed]" in out and SECRET not in out
    kept = project / ".memtomem" / "history" / "index.db"
    assert SECRET.lower().encode() not in kept.read_bytes().lower()


def test_it_works_before_memtomem_is_set_up_and_leaves_nothing_behind(
    home: Path,
    project: Path,
) -> None:
    commit(project, f"Read settings before the store\n\n{REASON}")
    result = mm("why", "why are settings read before the store")
    assert result.exit_code == 0 and REASON in result.stdout
    assert "In the Git history" in result.stdout
    assert not (project / ".memtomem").exists() and list(home.iterdir()) == []


def test_nothing_found(home: Path, project: Path) -> None:
    result = mm("why", "zebra crossing")
    assert result.exit_code == 0 and result.stdout == ""
    assert "Nothing found" in result.stderr
    assert json.loads(mm("why", "zebra crossing", "--json").stdout)["history"] == []


def test_outside_a_repository(
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / "plain").mkdir()
    monkeypatch.chdir(tmp_path / "plain")
    refused = mm("why", "anything", "--json")
    assert refused.exit_code == 1 and "mm init" in json.loads(refused.stdout)["error"]
    answer = why.explain("anything", [], tmp_path / "plain")
    assert answer.hints == ["not in a Git repository, so there is no history to look through"]


@pytest.mark.parametrize(
    ("args", "code", "message"),
    [
        ((" ",), 1, "the question is empty"),
        (("q", "--scope", "User"), 1, "invalid --scope value 'User'"),
        (("q", "-n", "a,b*"), 1, "invalid --namespace value 'a,b*'"),
        (("q", "--top-k", "0"), 2, "Invalid value for '--top-k'"),
    ],
)
def test_bad_arguments_are_refused_by_name(
    project: Path, args: tuple[str, ...], code: int, message: str
) -> None:
    result = mm("why", *args)
    assert result.exit_code == code
    assert message in result.output


def test_what_git_says_about_paths_is_not_repeated(
    home: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(project, f"Read settings before the store\n\n{REASON}")
    # Git's own switch for its tests: every repository belongs to somebody else.
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    answer = why.explain("why are settings read before the store", [], project)
    assert answer.history == []
    [hint] = answer.hints
    assert "another user owns it" in hint and str(project) not in hint

    monkeypatch.delenv("GIT_TEST_ASSUME_DIFFERENT_OWNER")
    with pytest.raises(HistoryError) as failed:
        git(project, "rev-parse", "--verify", "no-such-revision")
    assert "exit code" in str(failed.value) and "no-such-revision" not in str(failed.value)


def test_a_place_that_git_refuses_leaves_the_next_one(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commit(project, f"Read settings before the store\n\n{REASON}")
    refused = project / "src"
    real = why.find_repository

    def find(place: Path) -> Any:
        if place == refused:
            raise HistoryError("refused")
        return real(place)

    monkeypatch.setattr(why, "find_repository", find)
    answer = why.explain("why are settings read before the store", [], refused, project)
    assert [said.title for said in answer.history] == ["Read settings before the store"]
    assert answer.hints == ["a Git repository could not be read: refused"]


def test_better_matches_on_another_branch_do_not_hide_the_one_here(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(why, "_CANDIDATES", 3)
    (project / ".memtomem").mkdir()
    commit(project, f"Describe the grammar\n\nThe parser has a walrus in it. {FILLER}")
    here = _git(project, "rev-parse", "--abbrev-ref", "HEAD").strip()
    _git(project, "switch", "-q", "-c", "other")
    for n in range(5 * why._CANDIDATES + 1):
        commit(project, f"Parser walrus {n}\n\nThe parser walrus.")
    assert ask(project, "parser walrus")[0].startswith("Parser walrus")
    _git(project, "switch", "-q", here)
    assert ask(project, "parser walrus") == ["Describe the grammar"]


def test_commits_that_are_gone_do_not_hide_the_one_here(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(why, "_CANDIDATES", 3)
    (project / ".memtomem").mkdir()
    commit(project, f"Describe the grammar\n\nThe parser has a walrus in it. {FILLER}")
    assert ask(project, "parser walrus") == ["Describe the grammar"]
    with sqlite3.connect(project / ".memtomem" / "history" / "index.db") as db:
        for n in range(100, 140):
            db.execute("INSERT INTO commits VALUES (?, ?, '')", (n, f"{n:040x}"))
            db.execute(
                "INSERT INTO words (rowid, title, body) VALUES (?, 'Parser walrus', '')", (n,)
            )
    db.close()
    assert ask(project, "parser walrus") == ["Describe the grammar"]


def test_a_title_of_a_whole_page_is_cut(project: Path) -> None:
    commit(project, "Explain the loader cache at startup " + "x" * 10_000)
    [title] = ask(project, "loader cache startup")
    assert len(title) < 400 and title.endswith("x [...]")


def test_a_linked_worktree_sees_its_own_history(project: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    _git(project, "worktree", "add", "-q", "-b", "other", str(linked))
    commit(linked, "Teach the parser about the ocelot\n\nOnly this branch has it.")
    (project / ".memtomem").mkdir()
    assert ask(linked, "parser ocelot") == ["Teach the parser about the ocelot"]
    # One index in the main checkout, which must not show what its branch does not have.
    assert ask(project, "parser ocelot") == []
    assert (project / ".memtomem" / "history" / "index.db").exists()
    assert not (linked / ".memtomem").exists()


def test_the_index_grows_from_the_last_commit(project: Path, monkeypatch: Any) -> None:
    (project / ".memtomem").mkdir()
    commit(project, "Teach the parser about the walrus, which it had not met")
    read: list[int] = []
    real = why.read_commits

    def counted(repo: Path, shas: Any) -> Any:
        read.append(len(shas))
        return real(repo, shas)

    monkeypatch.setattr(why, "read_commits", counted)
    assert ask(project, "parser zebra") == []
    assert read == [2]
    assert ask(project, "parser zebra") == []
    assert read == [2]
    commit(project, "Teach the parser about the gibbon, which it had not met")
    assert ask(project, "parser gibbon")[0].startswith("Teach the parser about the gibbon")
    assert read[1] == 1
    # A commit that was amended away is not shown, though the index still knows it.
    commit(project, "Something else entirely took the place of that commit", "--amend")
    assert ask(project, "parser gibbon") == []


def test_a_damaged_or_unusable_index_does_not_stop_the_answer(project: Path) -> None:
    commit(project, "Teach the parser about the walrus, which it had not met")
    state = project / ".memtomem" / "history"
    state.mkdir(parents=True)
    (state / "index.db").write_bytes(b"not a database" * 100)
    assert ask(project, "parser walrus")
    with closing(sqlite3.connect(state / "index.db")) as db:
        assert db.execute("SELECT count(*) FROM commits").fetchone()[0] == 1
    (state / "index.db").unlink()
    (state / "index.db").mkdir()
    assert ask(project, "parser walrus")


def test_a_commit_that_shares_one_word_is_not_shown(project: Path) -> None:
    commit(project, "Teach the parser about the walrus, which it had not met")
    assert ask(project, "why does the parser cache tokens between runs") == []
    assert len(ask(project, "what breaks if I change the parser")) == 1


def test_long_text_is_cut_to_the_paragraphs_nearest_the_question() -> None:
    text = "\n\n".join([FILLER, REASON, FILLER, "The store opens last.", FILLER, FILLER])
    cut = why.nearest(text, "opening the store migrated databases", 1_500)
    assert len(cut) <= 1_500
    assert cut.index(REASON) < cut.index("The store opens last.")
    assert cut.startswith("[...]") or cut.startswith(FILLER[:20])
    assert "[...]" in cut
    assert why.nearest("short", "x", 100) == "short"
    assert len(why.nearest("word " * 2_000, "x", 500)) <= 500


def test_the_marks_at_both_ends_fit_the_limit() -> None:
    text = "aaaa\n\nbb " + "x" * 88 + "\n\ncccc"
    for limit in range(20, len(text)):
        assert len(why.nearest(text, "bb", limit)) <= limit


def test_korean_questions_match_korean_messages(project: Path) -> None:
    commit(
        project,
        "캐시를 비우는 순서를 바꾼다\n\n저장소보다 캐시를 먼저 비우면 옛 값이 다시 들어간다.",
    )
    commit(project, "Teach the parser about the walrus, which it had not met")
    assert ask(project, "캐시 순서 왜") == ["캐시를 비우는 순서를 바꾼다"]


@pytest.mark.parametrize(
    ("question", "query"),
    [
        ("재시도를 왜 세 번으로 제한해?", "재시도 제한"),
        ("fetch()를 왜 다시 부르나?", "fetch() 다시 부르"),
        ("why retry?", "why retry?"),
        ("왜?", "왜?"),
    ],
)
def test_korean_particles_are_left_out_of_the_search(question: str, query: str, kiwi: Any) -> None:
    assert why.search_query(question, "unicode61") == query
    kiwi(SimpleNamespace(Kiwi=object))
    assert why.search_query(question, "kiwipiepy") == question


def test_particles_are_left_out_without_the_korean_tokenizer(kiwi: Any) -> None:
    kiwi(None)
    assert why.search_query("재시도를 왜 세 번으로 제한해?", "kiwipiepy") == "재시도 제한"


@pytest.fixture
def kiwi(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Start from a process that has not tried to import ``kiwipiepy``, and choose the result."""
    monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
    monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
    monkeypatch.setattr(fts_tokenizer, "_kiwi_version", None)

    def install(module: Any) -> None:
        monkeypatch.setitem(sys.modules, "kiwipiepy", module)

    return install


def test_the_index_knows_the_tokenizer_that_made_it(project: Path, kiwi: Any) -> None:
    (project / ".memtomem").mkdir()
    commit(project, "캐시를 먼저 비운다\n\n오래된 값을 계속 읽게 된다")
    kiwi(None)
    assert why.search_query("캐시를 왜 비우나?", "kiwipiepy") == "캐시 비우"
    repo = find_repository(project)
    assert repo is not None
    why._History(repo, "kiwipiepy").search("캐시")
    with closing(sqlite3.connect(project / ".memtomem" / "history" / "index.db")) as db:
        [settings] = db.execute("SELECT settings FROM state").fetchone()
    assert settings.split("\0")[1] == "unicode61"


@pytest.mark.parametrize(
    ("before", "after", "made_again"),
    [
        ("0.25.1", "0.26.0", True),
        ("0.26.0", "0.25.1", True),
        ("0.26.0", "0.26.3", False),
        (None, None, False),
    ],
)
def test_another_minor_version_of_kiwipiepy_makes_the_index_again(
    project: Path,
    kiwi: Any,
    monkeypatch: pytest.MonkeyPatch,
    before: str | None,
    after: str | None,
    made_again: bool,
) -> None:
    (project / ".memtomem").mkdir()
    commit(project, "게이트웨이는 먼저 닫는다\n\n열린 채로 두면 요청이 계속 들어온다")
    repo = find_repository(project)
    assert repo is not None
    split: list[str] = []

    def ask_with(version: str | None) -> list[str]:
        class Kiwi:
            def tokenize(self, text: str) -> list[Any]:
                split.append(text)
                # The older version cuts the word in two.
                old = version is not None and version.startswith("0.25.")
                text = text.replace("게이트웨이는", "게이트 웨이 는" if old else "게이트웨이 는")
                return [SimpleNamespace(form=form) for form in text.split()]

        module = SimpleNamespace(Kiwi=Kiwi)
        if version is not None:
            module.__version__ = version
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)  # A new process.
        kiwi(module)
        split.clear()
        return [said.title for said in why._History(repo, "kiwipiepy").search("게이트웨이는 먼저")]

    assert ask_with(before) == ["게이트웨이는 먼저 닫는다"]
    assert any("닫는다" in text for text in split)
    assert ask_with(after) == ["게이트웨이는 먼저 닫는다"]
    assert any("닫는다" in text for text in split) is made_again
    ask_with(after)
    assert not any("닫는다" in text for text in split)


def test_particles_that_the_tokenizer_splits_off_are_not_searched(project: Path, kiwi: Any) -> None:
    class Kiwi:
        def tokenize(self, text: str) -> list[Any]:
            text = text.replace("에서", " 에서").replace("를", " 를")
            return [SimpleNamespace(form=form) for form in text.split()]

    kiwi(SimpleNamespace(Kiwi=Kiwi))
    commit(project, "캐시를 먼저 비운다\n\n오래된 값을 계속 읽게 된다")
    repo = find_repository(project)
    assert repo is not None
    found = why._History(repo, "kiwipiepy").search("캐시에서 왜")
    assert [said.title for said in found] == ["캐시를 먼저 비운다"]


def test_a_word_in_two_cases_counts_once(project: Path) -> None:
    commit(project, "Teach the parser about the walrus, which it had not met")
    assert ask(project, "Walrus walrus zebra") == []


def test_a_linked_state_directory_is_not_written_through(project: Path, tmp_path: Path) -> None:
    commit(project, "Teach the parser about the walrus, which it had not met")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (project / ".memtomem").mkdir()
    try:
        (project / ".memtomem" / "history").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    assert ask(project, "parser walrus")
    assert list(elsewhere.iterdir()) == []


def test_a_linked_index_is_not_written_through(project: Path, tmp_path: Path) -> None:
    commit(project, "Teach the parser about the walrus, which it had not met")
    elsewhere = tmp_path / "elsewhere.db"
    state = project / ".memtomem" / "history"
    state.mkdir(parents=True)
    try:
        (state / "index.db").symlink_to(elsewhere)
    except OSError:
        pytest.skip("symlinks are not available")
    assert ask(project, "parser walrus")
    assert not elsewhere.exists()
    elsewhere.write_bytes(b"not a database" * 100)
    assert ask(project, "parser walrus")
    assert elsewhere.read_bytes() == b"not a database" * 100
    assert (state / "index.db").is_symlink()


def test_a_copied_git_file_does_not_reach_the_project(project: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    _git(project, "worktree", "add", "-q", "-b", "other", str(linked))
    found = find_repository(linked)
    assert found is not None and found.project == project.resolve()
    pointers = (f"gitdir: {project / '.git'}\n", (linked / ".git").read_text(encoding="utf-8"))
    for n, pointer in enumerate(pointers):
        copy = tmp_path / f"copy{n}"
        copy.mkdir()
        (copy / ".git").write_text(pointer, encoding="utf-8")
        found = find_repository(copy)
        assert found is not None and found.project == found.top == copy.resolve()


def test_a_worktree_beside_a_bare_repository_is_its_own_project(
    project: Path, tmp_path: Path
) -> None:
    box = tmp_path / "box"
    box.mkdir()
    _git(tmp_path, "clone", "-q", "--bare", str(project), str(box / ".git"))
    _git(box / ".git", "worktree", "add", "-q", "-b", "other", str(box / "tree"))
    found = find_repository(box / "tree")
    assert found is not None and found.project == found.top == (box / "tree").resolve()


@pytest.mark.parametrize("squash_first", [True, False])
def test_one_pull_request_is_shown_once_in_either_order(project: Path, squash_first: bool) -> None:
    more = "\n\nThe walrus parser: parser, walrus, parser, walrus."
    less = "\n\n" + FILLER
    squash, merge = (more, less) if squash_first else (less, more)
    commit(project, f"Teach the parser about the walrus (#12){squash}")
    _git(project, "checkout", "-q", "-b", "side", "HEAD~1")
    commit(project, "Something of the side branch, in several words")
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    message = f"Merge pull request #12 from a/b\n\nLet the parser know the walrus{merge}"
    _git(project, *identity, "merge", "-q", "--no-ff", "-m", message, "-")
    expected = (
        "Teach the parser about the walrus (#12)"
        if squash_first
        else ("Let the parser know the walrus")
    )
    assert ask(project, "parser walrus") == [expected]


@pytest.mark.parametrize("more", ["", " word" * 80])
def test_one_pull_request_is_shown_once(project: Path, more: str) -> None:
    commit(project, f"Teach the parser about the walrus{more} (#12)\n\nIt had not met one before.")
    _git(project, "checkout", "-q", "-b", "side", "HEAD~1")
    commit(project, "Something of the side branch, in several words")
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    message = "Merge pull request #12 from a/b\n\nTeach the parser about the walrus and more walrus"
    _git(project, *identity, "merge", "-q", "--no-ff", "-m", message, "-")
    assert len(ask(project, "parser walrus")) == 1


# ── Messages ──────────────────────────────────────────────────────────


def _message(text: str, *, merge: bool = False, author: str = "A <a@b.co>") -> Commit:
    return Commit("0" * 40, merge, "2026-01-01", author, text)


@pytest.mark.parametrize(
    "message",
    [
        "fix typo",
        "chore(release): 1.4.0 with a few more words here",
        "Bump httpx from 0.27.0 to 0.28.1 in the dev group",
        "new release version for 1.2.0",
        "Prepare the release from 1.2.0 to 1.3.0 (#12)",
        "Update the lock file for the new resolver\n\nupdated-dependencies:\n- x",
    ],
)
def test_commits_that_explain_nothing_are_not_indexed(message: str) -> None:
    assert searchable(_message(message)) is None


@pytest.mark.parametrize(
    "title",
    [
        "release " + "from 1.0.  to" * 2_000 + " x",
        "release 1" + ".0" * 5_000 + " x",
        "release 1.0" + " " * 5_000 + "x",
        "fix:" + " " * 50_000 + "x",
    ],
)
def test_a_title_made_to_be_slow_is_not(title: str) -> None:
    started = time.monotonic()
    searchable(_message(title))
    assert time.monotonic() - started < 10


def test_bots_and_bare_merges_are_not_indexed_but_reverts_are() -> None:
    long = "Move the parser to the new grammar because the old one was ambiguous"
    assert searchable(_message(long, author="dependabot[bot] <x@y.z>")) is None
    assert (
        searchable(_message("Merge branch 'main' into feature and more words", merge=True)) is None
    )
    assert searchable(_message('Revert "x"')) is not None


def test_a_merge_stands_for_its_pull_request() -> None:
    merge = _message(f"Merge pull request #12 from a/b\n\nTeach the parser\n\n{REASON}", merge=True)
    assert searchable(merge) == ("pull:12", "Teach the parser", f"\n{REASON}")
    assert cleaned(merge) == ("Teach the parser", REASON)


def test_what_only_a_tool_wrote_is_left_out() -> None:
    text = f"Title\n\n<!-- template -->\n{REASON}\n- [ ] not done\n\nCo-Authored-By: B <b@c.de>"
    assert cleaned(_message(text)) == ("Title", REASON)


# ── MCP ───────────────────────────────────────────────────────────────


@pytest.fixture
def comp(bm25_only_components: Any, tmp_path: Path) -> Any:
    (tmp_path / "proj").mkdir()
    return bm25_only_components[0]


async def test_the_action_answers_from_the_clients_repository(
    comp: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    from memtomem.server.tools import why as tool

    root = tmp_path / "proj"
    _git(root, "init", "-q")
    commit(root, f"Read settings before the store\n\n{REASON}")
    app = SimpleNamespace(
        search_pipeline=comp.search_pipeline,
        storage=comp.storage,
        config=comp.config,
        current_namespace=None,
        bound_project_root=None,
        bound_directory=None,
        client_cwd=root,
    )

    async def initialized(_ctx: Any) -> Any:
        return app

    monkeypatch.setattr(tool, "_get_app_initialized", initialized)
    monkeypatch.chdir(tmp_path)
    info = ACTIONS["why"]
    assert info.category == "search" and "before you edit" in info.description
    text = await info.fn(question="why are settings read before the store")
    assert f"> {REASON}" in text
    data = json.loads(
        await info.fn(question="settings before the store", output_format="structured")
    )
    assert REASON in data["history"][0]["text"]
    # A client in a linked worktree is on another branch than the main checkout.
    linked = tmp_path / "linked"
    _git(root, "worktree", "add", "-q", "-b", "other", str(linked))
    commit(linked, "Teach the parser about the ocelot\n\nOnly this branch has it.")
    app.bound_project_root, app.client_cwd = root, linked
    assert "about the ocelot" in await info.fn(question="parser ocelot")
    # Without a directory in a repository, the bound project answers.
    app.client_cwd = tmp_path
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    text = await info.fn(question="settings before the store, parser ocelot")
    assert REASON in text and "about the ocelot" not in text

    app.client_cwd, app.bound_directory = None, linked
    assert "about the ocelot" in await info.fn(question="parser ocelot")

    for bad in ({"question": " "}, {"question": "q", "top_k": 0}, {"question": "q", "scope": "x"}):
        assert (await info.fn(**bad)).startswith("Error: ")
    assert (await info.fn(question="q", output_format="xml")).startswith("Error: ")


def test_five_thousand_commits_are_indexed_in_seconds(tmp_path: Path) -> None:
    import time

    root = tmp_path / "big"
    root.mkdir()
    _git(root, "init", "-q")
    stream = []
    for n in range(5_000):
        text = f"Change number {n} of the parser\n\n{REASON} It took item{n} to see it.\n".encode()
        stream.append(
            b"commit refs/heads/main\ncommitter t <t@example.invalid> %d +0000\n" % (10**9 + n)
        )
        stream.append(b"data %d\n%s\n" % (len(text), text))
    subprocess.run(["git", "fast-import", "--quiet"], cwd=root, input=b"".join(stream), check=True)
    _git(root, "symbolic-ref", "HEAD", "refs/heads/main")
    (root / ".memtomem").mkdir()
    started = time.monotonic()
    assert ask(root, "parser item4321") == ["Change number 4321 of the parser"]
    first = time.monotonic() - started
    started = time.monotonic()
    assert ask(root, "parser item17") == ["Change number 17 of the parser"]
    print(f"5,000 commits: {first:.1f}s, then {time.monotonic() - started:.2f}s")
    assert first < 30
    assert os.path.getsize(root / ".memtomem" / "history" / "index.db") < 5_000_000
