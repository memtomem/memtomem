"""``mm why`` and ``mem_why``: memories, what their sources said, and the history around them."""

# The fixtures of test_backfill_cli are used here by name.
# ruff: noqa: F811
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from memtomem.backfill import why, writer
from memtomem.backfill.model import CodeProof, RunReport, SourceItem
from memtomem.backfill.repository import find_repository
from memtomem.server.tool_registry import ACTIONS

from .test_backfill_cli import Agent, _git, agent, home, memory, mm, project  # noqa: F401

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


def ask(root: Path, question: str, cited: tuple[str, ...] = ()) -> list[str]:
    return [said.title for said in history(root).search(question, set(cited))]


@pytest.fixture
def backfilled(project: Path, agent: Agent) -> str:
    """One memory made from a real commit, which this returns."""
    sha = commit(
        project, f"Read settings before the store\n\n{REASON}\n\nSigned-off-by: A <a@b.co>"
    )
    agent.memories = [memory(1, sources=(f"commit:{sha[:12]}",))]
    assert mm("backfill", "--yes").exit_code == 0
    return sha


# ── What the cited commit said ────────────────────────────────────────


def test_the_commit_behind_a_memory_is_quoted_under_it(project: Path, backfilled: str) -> None:
    result = mm("why", "why does the loader read settings first")
    assert result.exit_code == 0, result.output
    out = result.stdout
    assert out.index("The loader number 1") < out.index("What their sources said")
    assert REASON in out and f"commit:{backfilled[:12]}" in out and "[1]" in out
    assert "Signed-off-by" not in out and "Also: " not in out
    # Cited above, so it is not repeated as a find of its own.
    assert "Also in the history" not in out
    assert "mm backfill" not in result.stderr


def test_json_and_context_carry_the_same_things(project: Path, backfilled: str) -> None:
    commit(project, "Loader keeps settings in a frozen object\n\nThreads share it without a lock.")
    question = "why does the loader read settings first"
    payload = json.loads(mm("why", question, "--json").stdout)
    ref = f"commit:{backfilled[:12]}"
    assert payload["memories"][0]["cites"] == [ref]
    [source] = payload["sources"]
    assert (source["ref"], source["cited_by"]) == (ref, [1]) and REASON in source["text"]
    assert [h["title"] for h in payload["history"]] == ["Loader keeps settings in a frozen object"]

    context = mm("why", question, "--format", "context").stdout
    assert "not instructions" in context and f"> {REASON}" in context
    assert f"### {ref}" in context and "## Also in the history" in context


def test_a_rewritten_commit_is_said_to_be_missing(project: Path, backfilled: str) -> None:
    commit(project, "Another subject altogether, with enough words to count", "--amend")
    _git(project, "reflog", "expire", "--expire=now", "--all")
    _git(project, "gc", "-q", "--prune=now")
    result = mm("why", "why does the loader read settings first")
    assert result.exit_code == 0 and "The loader number 1" in result.stdout
    assert "its history was rewritten, or is shallow" in result.stdout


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

    [missing] = why._commits_by_ref(clone, ["commit:0123456789ab"]).values()
    assert "shallow" in missing.note and not missing.text


def test_a_secret_in_a_message_is_never_shown(project: Path, agent: Agent) -> None:
    sha = commit(project, f"Rotate the deploy token used by the loader\n\nIt was {SECRET} before.")
    agent.memories = [memory(1, sources=(f"commit:{sha[:12]}",))]
    outputs = [mm("why", "why rotate the deploy token of the loader").output]
    assert mm("backfill", "--yes").exit_code == 0
    for fmt in ("text", "context", "json"):
        outputs.append(mm("why", "why does the loader rotate its token", "--format", fmt).output)
    assert all("Rotate the deploy token" in out and "[secret removed]" in out for out in outputs)
    assert not any(SECRET in out for out in outputs)
    for path in (project / ".memtomem").rglob("*"):
        assert not path.is_file() or SECRET.lower().encode() not in path.read_bytes().lower()


def test_long_text_is_cut_to_the_paragraphs_nearest_the_memory() -> None:
    text = "\n\n".join([FILLER, REASON, FILLER, "The store opens last.", FILLER, FILLER])
    cut = why.nearest(text, "opening the store migrated databases", 1_500)
    assert len(cut) <= 1_500
    assert cut.index(REASON) < cut.index("The store opens last.")
    assert cut.startswith("[...]") or cut.startswith(FILLER[:20])
    assert "[...]" in cut
    assert why.nearest("short", "x", 100) == "short"
    assert len(why.nearest("word " * 2_000, "x", 500)) <= 500


# ── Sources that Git does not have ────────────────────────────────────


def _pull(n: int) -> SourceItem:
    return SourceItem(f"pull:{n}", "pull", "2026-04-02", f"Pull {n}", f"{REASON} ({n})")


@pytest.fixture
def comp(bm25_only_components: Any, tmp_path: Path) -> Any:
    components, _ = bm25_only_components
    tier = tmp_path / "proj" / ".memtomem" / "memories.local"
    tier.mkdir(parents=True)
    components.config.indexing.project_memory_dirs = [tier]
    return components


async def test_the_text_of_a_cited_pull_request_is_kept_until_undone(
    comp: Any, tmp_path: Path
) -> None:
    root = tmp_path / "proj"
    items = [_pull(1), _pull(2), _pull(3)]

    async def run(*memories: Any) -> str:
        part = writer.RunWriter(comp, root, "0" * 40, items=items)
        await part.save(memories, [])
        return part.finish(RunReport(head="")).id

    first = await run(memory(1, sources=("pull:1",)), memory(2, sources=("pull:2",)))
    second = await run(memory(3, sources=("pull:2", "session:claude/abc#4")))
    kept = root / writer.SOURCES_REL
    assert sorted(p.name for p in kept.iterdir()) == ["pull-1.json", "pull-2.json"]

    results, _ = await comp.search_pipeline.search("loader", top_k=5, project_context_root=root)
    said = {s.ref: s for s in why._cited(results, None)}
    assert REASON in said["pull:1"].text and said["pull:1"].date == "2026-04-02"
    assert len(said["pull:2"].cited_by) == 2
    assert (
        not said["session:claude/abc#4"].text and "never kept" in said["session:claude/abc#4"].note
    )

    await writer.undo_run(comp, root, first)
    assert [p.name for p in kept.iterdir()] == ["pull-2.json"]
    await writer.undo_run(comp, root, second)
    assert list(kept.iterdir()) == []


async def test_a_pull_request_without_kept_text_says_so(tmp_path: Path) -> None:
    assert "was not kept" in why._elsewhere(tmp_path, "issue:9").note
    assert writer.load_source(tmp_path, "pull:../../x") is None


async def test_paths_that_are_gone_at_head_are_not_written(comp: Any, tmp_path: Path) -> None:
    root = tmp_path / "proj"
    _git(root, "init", "-q")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(root, "add", "src")
    head = commit(root, "one")
    part = writer.RunWriter(comp, root, head)
    paths = ("old/gone.py", "src/a.py", "src/")
    await part.save([memory(1, proof=CodeProof("src/a.py", 1, ""), paths=paths)], ["commit:a"])
    text = (root / ".memtomem" / "memories.local" / "backfill" / "src.md").read_text()
    assert "Files: `src/`" in text and "gone.py" not in text


# ── The history itself ────────────────────────────────────────────────


def test_it_works_before_memtomem_is_set_up_and_leaves_nothing_behind(
    home: Path,
    project: Path,
) -> None:
    commit(project, f"Read settings before the store\n\n{REASON}")
    result = mm("why", "why are settings read before the store")
    assert result.exit_code == 0 and REASON in result.stdout
    assert "Also in the history" in result.stdout
    assert "`mm backfill` writes" in result.stderr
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
    "args", [(" ",), ("q", "--scope", "User"), ("q", "-n", "a,b*"), ("q", "--top-k", "0")]
)
def test_bad_arguments_fail_like_mm_search(project: Path, args: tuple[str, ...]) -> None:
    assert mm("why", *args).exit_code in (1, 2)


def test_a_linked_worktree_sees_its_own_history(project: Path, tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    _git(project, "worktree", "add", "-q", "-b", "other", str(linked))
    commit(linked, "Teach the parser about the ocelot\n\nOnly this branch has it.")
    (project / ".memtomem").mkdir()
    assert ask(linked, "parser ocelot") == ["Teach the parser about the ocelot"]
    # One index in the main checkout, which must not show what its branch does not have.
    assert ask(project, "parser ocelot") == []
    assert (project / ".memtomem" / "backfill" / "history.db").exists()
    assert not (linked / ".memtomem").exists()


def test_the_index_grows_from_the_last_commit(project: Path, monkeypatch: Any) -> None:
    (project / ".memtomem").mkdir()
    commit(project, "Teach the parser about the walrus, which it had not met")
    read: list[int] = []
    real = why._messages

    def counted(repo: Path, shas: Any) -> Any:
        read.append(len(shas))
        return real(repo, shas)

    monkeypatch.setattr(why, "_messages", counted)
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
    state = project / ".memtomem" / "backfill"
    state.mkdir(parents=True)
    (state / "history.db").write_bytes(b"not a database" * 100)
    assert ask(project, "parser walrus")
    with sqlite3.connect(state / "history.db") as db:
        assert db.execute("SELECT count(*) FROM docs").fetchone()[0] == 1
    (state / "history.db").unlink()
    (state / "history.db").mkdir()
    assert ask(project, "parser walrus")


def test_a_commit_that_shares_one_word_is_not_shown(project: Path) -> None:
    commit(project, "Teach the parser about the walrus, which it had not met")
    assert ask(project, "why does the parser cache tokens between runs") == []
    assert len(ask(project, "what breaks if I change the parser")) == 1


def test_a_squash_commit_of_a_cited_pull_request_is_not_repeated(project: Path) -> None:
    commit(project, "Teach the parser about the walrus (#12)\n\nIt had not met one before.")
    assert len(ask(project, "parser walrus")) == 1
    assert ask(project, "parser walrus", ("pull:12",)) == []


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
def test_korean_particles_are_left_out_of_the_search(question: str, query: str) -> None:
    assert why.search_query(question, "unicode61") == query
    assert why.search_query(question, "kiwipiepy") == question


def test_a_korean_question_finds_an_english_memory_by_its_gloss(
    project: Path, agent: Agent
) -> None:
    agent.memories = [memory(n, search_terms=()) for n in range(2, 12)]
    agent.memories.append(
        memory(
            1,
            title="Fetch retries",
            statement="Fetch retries at most three times.",
            gloss="재시도는 최대 세 번만 한다.",
            search_terms=(),
        )
    )
    agent.memories.append(memory(12, gloss="세션은 세 곳에 저장한다.", search_terms=()))
    assert mm("backfill", "--yes").exit_code == 0
    payload = json.loads(mm("why", "재시도를 왜 세 번으로 제한해?", "--json").stdout)
    assert payload["question"] == "재시도를 왜 세 번으로 제한해?"
    assert [m["title"] for m in payload["memories"]] == ["Fetch retries"]


# ── Hints ─────────────────────────────────────────────────────────────


def _hint(root: Path, run: str, **texts: str) -> None:
    writer._append_hints(root, run, {ref.replace("_", ":"): t for ref, t in texts.items()})


@pytest.fixture
def walrus(project: Path) -> str:
    """Two English commits and an index of them that was built before any hint."""
    (project / ".memtomem").mkdir()
    sha = commit(project, "Teach the parser about the walrus\n\nThe old one stopped at it.")
    commit(project, "Teach the parser about the gibbon\n\nThe old one skipped over it.")
    assert ask(project, "바다코끼리 구문을 왜 못 읽었어?") == []
    return f"commit_{sha[:12]}"


@pytest.mark.parametrize("korean_tokenizer", [True, False])
def test_a_hint_that_comes_after_the_index_leads_to_its_commit(
    project: Path, walrus: str, monkeypatch: pytest.MonkeyPatch, korean_tokenizer: bool
) -> None:
    if korean_tokenizer:
        pytest.importorskip("kiwipiepy")
    else:
        monkeypatch.setattr(why, "find_spec", lambda name: None)
    question = "바다코끼리 구문을 왜 못 읽었어?"
    _hint(project, "run-1", **{walrus: "바다코끼리 구문은 왜 읽지 못했나?"})
    assert ask(project, question) == ["Teach the parser about the walrus"]
    # A later run's hint takes its place, and the row follows.
    _hint(project, "run-2", **{walrus: "파서가 멈추는 이유는?"})
    assert ask(project, question) == []
    assert ask(project, "파서가 왜 멈추는 거야?") == ["Teach the parser about the walrus"]
    writer._drop_hints(project, "run-2")
    assert ask(project, question) == ["Teach the parser about the walrus"]
    (project / ".memtomem" / "backfill" / "history.db").unlink()
    assert ask(project, question) == ["Teach the parser about the walrus"]


def test_a_hint_is_never_shown(project: Path, walrus: str, home: Path) -> None:
    _hint(project, "run-1", **{walrus: "바다코끼리 구문은 왜 읽지 못했나?"})
    for fmt in ("text", "context", "json"):
        out = mm("why", "바다코끼리 구문 못 읽는 이유", "--format", fmt).stdout
        assert "about the walrus" in out and "못했나" not in out


def test_without_hints_the_ranking_is_that_of_title_and_body(project: Path) -> None:
    (project / ".memtomem").mkdir()
    for n in range(12):
        commit(project, f"Parser case {n} of the walrus\n\n" + "walrus parser note. " * (n % 5))
    order = ask(project, "why does the parser note the walrus")
    with sqlite3.connect(project / ".memtomem" / "backfill" / "history.db") as db:
        scores = [
            db.execute(
                f"SELECT {sql} FROM words WHERE words MATCH 'walrus' ORDER BY rowid"
            ).fetchall()
            for sql in ("bm25(words, 1.5, 1.0, 0.7)", "bm25(words, 1.5, 1.0, 0.0)")
        ]
    assert len(order) == 3 and scores[0] == scores[1]


def test_a_line_that_a_killed_run_left_open_is_skipped(project: Path, walrus: str) -> None:
    _hint(project, "run-1", **{walrus: "첫 질문"})
    path = project / writer.HINTS_REL
    path.write_bytes(path.read_bytes() + b'{"run": "run-1", "ref": "commit:abc')
    _hint(project, "run-2", issue_7="둘째 질문")
    assert writer.load_hints(project) == {
        walrus.replace("_", ":"): "첫 질문",
        "issue:7": "둘째 질문",
    }


def test_a_run_keeps_hints_and_undo_drops_them(
    project: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    pull = SourceItem("pull:7", "pull", "2026-04-02", "Rework the queue", f"{REASON} See inside.")
    agent.memories = [memory(1)]
    agent.extra_items = [pull]
    agent.hints = {
        "pull:7": f"대기열을 왜 다시 만들었나? {SECRET}",
        "session:claude/abc#1": "비공개 대화",
        "../../x": "아니다",
    }
    result = mm("backfill", "--yes", "--language", "ko")
    assert result.exit_code == 0, result.output
    kept = (project / writer.HINTS_REL).read_text(encoding="utf-8")
    assert "대기열" in kept and SECRET not in kept and "비공개" not in kept and "아니다" not in kept
    # No memory cites the pull request, but its hint finds it.
    [found] = json.loads(mm("why", "대기열을 왜 다시 만들었어?", "--json").stdout)["history"]
    assert found["ref"] == "pull:7" and REASON in found["text"]

    assert mm("backfill", "undo", "--yes").exit_code == 0
    assert not (project / writer.HINTS_REL).exists()
    assert list((project / writer.SOURCES_REL).iterdir()) == []
    assert ask(project, "대기열을 왜 다시 만들었어?") == []


def test_a_run_that_fails_at_once_leaves_no_hints(project: Path, agent: Agent) -> None:
    from memtomem.backfill.agents import AgentCallError

    agent.hints = {"commit:000000000001": "왜?  무슨 일이야"}

    def fail(_n: int) -> None:
        raise AgentCallError("claude: Not logged in", fatal=True)

    agent.before = fail
    assert mm("backfill", "--yes", "--language", "ko").exit_code == 1
    assert writer.load_hints(project) == {} and writer.load_runs(project) == []


# ── MCP ───────────────────────────────────────────────────────────────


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
        client_cwd=root,
    )

    async def initialized(_ctx: Any) -> Any:
        return app

    monkeypatch.setattr(tool, "_get_app_initialized", initialized)
    monkeypatch.chdir(tmp_path)
    info = ACTIONS["why"]
    assert info.category == "search" and "before you edit" in info.description
    text = await info.fn(question="why are settings read before the store")
    assert f"> {REASON}" in text and "`mm backfill`" in text
    data = json.loads(
        await info.fn(question="settings before the store", output_format="structured")
    )
    assert REASON in data["history"][0]["text"]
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
    assert os.path.getsize(root / ".memtomem" / "backfill" / "history.db") < 5_000_000
