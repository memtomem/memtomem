"""``mm backfill``'s reading and checking, with a stand-in for the coding agent."""

from __future__ import annotations

import json
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from memtomem.backfill import agents, check, extract, hints, pipeline
from memtomem.backfill.agents import AgentCallError, Answer, Usage, json_objects
from memtomem.backfill.model import SourceItem
from memtomem.backfill.tree import Tree
from memtomem.errors import ConfigError

REASON = (
    "Cap retries at three. A fourth attempt hits the gateway's 30 second limit, so the "
    "client sees a timeout instead of the real error."
)


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def _commit(root: Path, path: str, text: str, message: str) -> str:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return "commit:" + _git(root, "rev-parse", "HEAD")[:12]


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "shop"
    root.mkdir()
    _git(root, "init", "-q")
    ref = _commit(
        root, "src/retry.py", "MAX_RETRIES = 3\n\n\ndef send():\n    pass\n", f"Cap\n\n{REASON}"
    )
    return root, ref


class FakeAgent:
    """Answers each kind of prompt from a function, and remembers what it was asked."""

    name = "fake"

    def __init__(self, ref: str, **override: object) -> None:
        self.claim: dict[str, object] = {
            "ref": ref,
            "title": "Retry limit",
            "statement": "send() retries at most three times (MAX_RETRIES).",
            "why": "A fourth attempt hits the gateway's 30 second limit.",
            "kind": "rule",
            "quote": "A fourth attempt hits the gateway's 30 second limit",
            "paths": ["src/retry.py"],
            "symbols": ["MAX_RETRIES"],
            "terms": ["timeout", "backoff"],
        }
        self.verdict: dict[str, object] = {
            "supported": True,
            "status": "current",
            "path": "src/retry.py",
            "line": 1,
            "statement": "",
            "worth": 5,
        }
        self.refutation: dict[str, object] = {"verdict": "ok", "problem": ""}
        for name, value in override.items():
            getattr(self, name).update(value)
        self.prompts: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def ask(self, system: str, prompt: str, **how: object) -> Answer:
        with self._lock:
            self.prompts.append((system, prompt))
        if system == extract.SYSTEM:
            return Answer(json.dumps(self.claim), 10, 5)
        if system == hints.SYSTEM:
            ref = self.claim["ref"]
            return Answer(json.dumps({"ref": ref, "asks": ["왜 세 번까지만 재시도해?"]}), 10, 5)
        ids = re.findall(r'<note id="(\d+)"', prompt)
        row = self.verdict if system == check.CHECK_SYSTEM else self.refutation
        return Answer("\n".join(json.dumps({"id": int(n), **row}) for n in ids), 10, 5)


def _run(root: Path, agent: FakeAgent, monkeypatch: pytest.MonkeyPatch, **kwargs: object):
    monkeypatch.setattr(pipeline, "pick_agent", lambda name: "fake")
    options = pipeline.BackfillOptions(sessions=False, github=False, workers=2)
    return pipeline.run(root, options, runner=agent, **kwargs)  # type: ignore[arg-type]


def test_a_checked_memory_cites_its_commit_and_the_line_that_proves_it(project, monkeypatch):
    root, ref = project
    memories, report, done = _run(root, FakeAgent(ref), monkeypatch)

    [memory] = memories
    assert memory.sources == (ref,)
    assert (memory.proof.path, memory.proof.line) == ("src/retry.py", 1)
    assert memory.proof.quote == "MAX_RETRIES = 3"
    assert done == {ref}
    assert (report.kept, report.candidates, report.agent_calls) == (1, 1, 4)
    assert report.head == _git(root, "rev-parse", "HEAD")


def test_the_id_does_not_change_between_runs(project, monkeypatch):
    root, ref = project
    first, _, _ = _run(root, FakeAgent(ref), monkeypatch)
    reworded = FakeAgent(ref, verdict={"statement": "MAX_RETRIES caps send() at three tries."})
    second, _, _ = _run(root, reworded, monkeypatch)
    assert second[0].statement == "MAX_RETRIES caps send() at three tries."
    assert first[0].id == second[0].id


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"claim": {"quote": "the gateway was replaced by a queue last spring"}}, "no_quote"),
        ({"claim": {"ref": "commit:000000000000"}}, "unusable"),
        ({"verdict": {"supported": False}}, "unsupported"),
        ({"verdict": {"status": "changed"}}, "changed"),
        ({"verdict": {"status": "unknown"}}, "not_in_code"),
        # A line the checker was not shown is no proof, even if it exists.
        ({"verdict": {"line": 4000}}, "not_in_code"),
        ({"verdict": {"path": "src/other.py"}}, "not_in_code"),
        ({"verdict": {"worth": 2}}, "trivial"),
        ({"claim": {"why": ""}}, "trivial"),
        ({"refutation": {"verdict": "wrong"}}, "refuted"),
    ],
)
def test_what_is_not_proven_is_dropped_and_counted(project, monkeypatch, override, reason):
    root, ref = project
    memories, report, done = _run(root, FakeAgent(ref, **override), monkeypatch)
    assert memories == []
    assert report.dropped == {reason: 1}
    # It was read and judged, so the next run need not pay for it again.
    assert done == {ref}


def test_a_note_about_names_that_are_gone_is_dropped(project, monkeypatch):
    root, ref = project
    claim = {"statement": "send_all() retries at most OLD_LIMIT times.", "symbols": ["OLD_LIMIT"]}
    memories, report, _ = _run(root, FakeAgent(ref, claim=claim), monkeypatch)
    assert memories == []
    assert report.dropped == {"changed": 1}


def test_each_check_gets_the_model_and_the_reach_it_needs(project, monkeypatch):
    root, ref = project
    agent = FakeAgent(ref)
    asked: list[tuple[str, bool, bool]] = []

    def ask(system: str, prompt: str, **how: object) -> Answer:
        asked.append((system, bool(how.get("careful")), how.get("files") is not None))
        return FakeAgent.ask(agent, system, prompt)

    agent.ask = ask  # type: ignore[method-assign]
    _run(root, agent, monkeypatch)
    assert asked == [
        (extract.SYSTEM, False, False),
        (check.CHECK_SYSTEM, False, False),
        (check.REFUTE_SYSTEM, True, False),
        (check.WALK_SYSTEM, False, True),
    ]


def test_known_history_is_not_read_again(project, monkeypatch):
    root, ref = project
    agent = FakeAgent(ref)
    memories, report, done = _run(root, agent, monkeypatch, known_refs=frozenset({ref}))
    assert (memories, done, agent.prompts) == ([], frozenset(), [])
    assert report.sources == {}


def test_a_failed_batch_is_left_for_the_next_run(project, monkeypatch):
    root, ref = project
    other = _commit(root, "src/a.py", "A = 1\n", f"Other\n\n{REASON} Second thoughts apply.")
    monkeypatch.setattr(extract, "BATCH_ITEMS", 1)
    monkeypatch.setattr(agents, "_RETRY_WAITS_S", ())

    class Flaky(FakeAgent):
        def ask(self, system: str, prompt: str, **how: object) -> Answer:
            if system == extract.SYSTEM and other in prompt:
                raise AgentCallError("overloaded")
            return super().ask(system, prompt)

    memories, report, done = _run(root, Flaky(ref), monkeypatch)
    assert len(memories) == 1
    assert done == {ref}
    assert report.failed_calls == 1


def test_a_run_in_which_nothing_worked_says_why(project, monkeypatch):
    root, ref = project

    class SignedOut(FakeAgent):
        def ask(self, system: str, prompt: str, **how: object) -> Answer:
            raise AgentCallError("claude: Not logged in", fatal=True)

    with pytest.raises(AgentCallError, match="Not logged in"):
        _run(root, SignedOut(ref), monkeypatch)


def test_restatements_of_one_fact_are_kept_once(project, monkeypatch):
    root, ref = project
    agent = FakeAgent(ref)
    again = {**agent.claim, "quote": "so the client sees a timeout instead of the real error"}

    def ask(system: str, prompt: str, **how: object) -> Answer:
        if system == extract.SYSTEM:
            return Answer(f"{json.dumps(agent.claim)}\n{json.dumps(again)}")
        return FakeAgent.ask(agent, system, prompt)

    agent.ask = ask  # type: ignore[method-assign]
    memories, report, _ = _run(root, agent, monkeypatch)
    assert len(memories) == 1
    assert report.dropped == {"duplicate": 1}


def test_memories_arrive_while_the_run_goes_on(project, monkeypatch):
    root, ref = project
    seen: list[tuple[int, frozenset[str]]] = []
    _run(root, FakeAgent(ref), monkeypatch, on_memories=lambda m, r: seen.append((len(m), r)))
    assert seen == [(1, frozenset({ref}))]


def test_evidence_shows_the_line_and_says_what_is_gone(project):
    root, ref = project
    _commit(root, "src/retry.py", "MAX_RETRIES = 3\n", "Drop send\n\nIt moved to the client.")
    item = SourceItem(ref, "commit", "2026-01-01", "Cap", REASON, ("src/retry.py",))
    raw = {**FakeAgent(ref).claim, "paths": ["src/retry.py", "src/gone.py"]}
    [candidate] = extract.parse(json.dumps(raw), [item], {})
    [evidence] = Tree(root).evidence([candidate])
    assert "1: MAX_RETRIES = 3" in evidence.text
    assert "not at HEAD: src/gone.py" in evidence.text
    assert ("src/retry.py", 1) in evidence.shown


def test_the_tree_reads_head_not_the_worktree(project):
    root, _ = project
    (root / "src/retry.py").write_text("MAX_RETRIES = 9\n", encoding="utf-8")
    assert Tree(root).files["src/retry.py"][0] == "MAX_RETRIES = 3"


@pytest.mark.parametrize(
    ("quote", "expected"),
    [
        ("A fourth attempt hits the\n  gateway's 30 second limit", True),
        ("a fourth attempt hits the `gateway's` 30 second limit...", True),
        ("A fifth attempt hits the gateway's 30 second limit", False),
        ("three", False),
    ],
)
def test_a_quote_must_be_in_the_source(quote, expected):
    item = SourceItem("commit:1", "commit", "2026-01-01", "Cap", REASON)
    assert extract.quote_is_in(quote, item) is expected


def test_objects_before_a_cut_off_answer_still_count():
    text = 'Sure:\n```json\n{"a": 1}\n{"b": {"c": 2}}\n{"d": "unfin'
    assert json_objects(text) == [{"a": 1}, {"b": {"c": 2}}]


def test_batches_keep_every_item_once():
    items = [SourceItem(f"commit:{n}", "commit", "2026-01-01", "t", "x" * 4000) for n in range(50)]
    groups = list(extract.batches(items))
    assert [i for g in groups for i in g] == items
    assert max(sum(len(i.text) for i in g) for g in groups) <= extract.BATCH_CHARS


def test_pick_agent_names_what_to_install(monkeypatch):
    monkeypatch.setattr(agents.shutil, "which", lambda name: None)
    with pytest.raises(ConfigError, match="Claude Code or Codex CLI"):
        agents.pick_agent()
    with pytest.raises(ConfigError, match="not on PATH"):
        agents.pick_agent("codex")
    with pytest.raises(ConfigError, match="unknown agent"):
        agents.pick_agent("gemini")


def test_retry_stops_at_a_sign_in_problem(monkeypatch):
    calls = []

    class Broken:
        name = "x"

        def ask(self, system: str, prompt: str, **how: object) -> Answer:
            calls.append(1)
            raise AgentCallError("no", fatal=len(calls) == 2)

    monkeypatch.setattr(agents.time, "sleep", lambda s: None)
    usage = Usage()
    with pytest.raises(AgentCallError):
        agents.ask_with_retry(Broken(), "", "", usage)
    assert (len(calls), usage.failed) == (2, 2)


def test_a_check_that_gets_lost_costs_its_notes_only(project, monkeypatch):
    root, ref = project
    monkeypatch.setattr(agents, "_RETRY_WAITS_S", ())

    class Lost(FakeAgent):
        def ask(self, system: str, prompt: str, **how: object) -> Answer:
            if how.get("files"):
                raise AgentCallError("too many turns")
            return super().ask(system, prompt)

    memories, report, done = _run(root, Lost(ref), monkeypatch)
    assert (memories, done, report.dropped) == ([], {ref}, {"not_checked": 1})


def test_the_agent_looks_around_in_committed_files_only(project, monkeypatch):
    root, ref = project
    (root / ".env").write_text("TOKEN=1\n", encoding="utf-8")
    (root / "src/retry.py").write_text("MAX_RETRIES = 9\n", encoding="utf-8")
    seen: dict[str, str] = {}

    class Looks(FakeAgent):
        def ask(self, system: str, prompt: str, **how: object) -> Answer:
            if isinstance(files := how.get("files"), Path):
                seen.update(
                    (f.relative_to(files).as_posix(), f.read_text(encoding="utf-8"))
                    for f in files.rglob("*")
                    if f.is_file()
                )
            return super().ask(system, prompt)

    memories, _, _ = _run(root, Looks(ref), monkeypatch)
    assert len(memories) == 1
    assert list(seen) == ["src/retry.py"]
    assert seen["src/retry.py"].startswith("MAX_RETRIES = 3\n")


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in program is a shell script")
@pytest.mark.parametrize("name", ["claude", "codex"])
def test_the_agent_gets_no_tools_and_an_empty_directory(name, tmp_path, monkeypatch):
    reply = {
        "claude": '{"result": "{}", "usage": {"input_tokens": 3, "output_tokens": 2}}',
        "codex": '{"type":"item.completed","item":{"type":"agent_message","text":"{}"}}\n'
        '{"type":"turn.completed","usage":{"input_tokens":3,"output_tokens":2}}',
    }[name]
    log = tmp_path / "log"
    program = tmp_path / "bin" / name
    program.parent.mkdir()
    program.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{log}'\nls -A >> '{log}'\ncat > '{log}.in'\n"
        f"cat <<'EOF'\n{reply}\nEOF\n",
        encoding="utf-8",
    )
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{program.parent}:/usr/bin:/bin")

    answer = agents.make_runner(name).ask("system words", "history words")
    assert answer == Answer("{}", 3, 2)
    argv = log.read_text(encoding="utf-8").splitlines()
    # The prompt goes through stdin: history can be longer than a command line may be.
    assert "history words" in Path(f"{log}.in").read_text(encoding="utf-8")
    assert "history words" not in argv
    files = tmp_path / "files"
    files.mkdir()
    (files / "a.py").touch()
    agents.make_runner(name).ask("s", "h", files=files)
    looking = log.read_text(encoding="utf-8").splitlines()
    assert looking[-1] == "a.py"
    if name == "claude":
        assert argv[argv.index("--tools") + 1] == ""
        assert looking[looking.index("--tools") + 1] == "Read,Grep,Glob"
        assert not any("allow" in word or "permission" in word for word in looking)
        assert argv[argv.index("--setting-sources") + 1] == ""
        assert "--no-session-persistence" in argv
    else:
        assert argv[argv.index("--sandbox") + 1] == "read-only"
        assert "--ephemeral" in argv


def test_the_last_reader_says_it_again_in_the_persons_language(project, monkeypatch):
    root, ref = project
    agent = FakeAgent(ref, refutation={"gloss": "send()는 최대 세 번만 다시 시도한다."})
    monkeypatch.setattr(pipeline, "pick_agent", lambda name: "fake")
    options = pipeline.BackfillOptions(sessions=False, github=False, language="Korean")
    asks: dict[str, str] = {}
    memories, _, _ = pipeline.run(root, options, runner=agent, on_hints=asks.update)
    assert memories[0].gloss == "send()는 최대 세 번만 다시 시도한다."
    assert asks == {ref: "왜 세 번까지만 재시도해?"}
    in_korean = [system for system, prompt in agent.prompts if "Korean" in prompt]
    assert sorted(in_korean) == sorted([hints.SYSTEM, check.REFUTE_SYSTEM])


def test_hints_that_fail_cost_no_memories(project, monkeypatch):
    root, ref = project
    monkeypatch.setattr(agents, "_RETRY_WAITS_S", ())

    class NoHints(FakeAgent):
        def ask(self, system: str, prompt: str, **how: object) -> Answer:
            if system == hints.SYSTEM:
                raise AgentCallError("overloaded")
            return super().ask(system, prompt)

    monkeypatch.setattr(pipeline, "pick_agent", lambda name: "fake")
    options = pipeline.BackfillOptions(sessions=False, github=False, language="Korean")
    asks: list[dict[str, str]] = []
    memories, _, done = pipeline.run(root, options, runner=NoHints(ref), on_hints=asks.append)
    assert (len(memories), done, asks) == (1, {ref}, [{}])


def test_hints_for_history_that_was_not_asked_about_are_ignored():
    item = SourceItem("commit:1", "commit", "2026-01-01", "Cap", REASON)
    answer = '{"ref": "commit:2", "asks": ["x"]}\n{"ref": "commit:1", "asks": ["a\\nb", 3]}'
    assert hints.parse(answer, [item]) == {"commit:1": "a b"}
