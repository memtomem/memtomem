"""``mm backfill`` from the command line: a real store and repository, a stand-in for the agent."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from memtomem import config as _cfg
from memtomem.backfill import agents, pipeline, writer
from memtomem.backfill.model import CodeProof, Memory, RunReport, SourceItem
from memtomem.backfill.pipeline import Plan
from memtomem.backfill.repository import Repository
from memtomem.cli import _bootstrap, backfill_cmd, cli

from .helpers import init_git_repo, set_home


def memory(n: int, **changes: Any) -> Memory:
    base = Memory(
        id=f"{n:012x}",
        title=f"Startup order {n}",
        statement=f"The loader number {n} reads its settings before it opens the store.",
        why="Opening first would migrate a store nobody asked for.",
        kind=("decision", "rule", "trap", "fix")[n % 4],
        sources=(f"commit:{n:012x}",),
        quote="reads its settings",
        date="2026-05-01",
        paths=("src/loader.py",),
        proof=CodeProof("src/loader.py", 1, "settings"),
        search_terms=("bootstrapping",),
    )
    return replace(base, **changes)


class Agent:
    """In place of ``pipeline.plan`` and ``pipeline.run``; remembers how it was asked.

    Each memory is a batch of its own. ``before`` is called ahead of batch *n*, to look at the
    store or break something while the run goes on.
    """

    def __init__(self) -> None:
        self.memories = [memory(n) for n in range(1, 6)]
        self.runs: list[pipeline.BackfillOptions] = []
        self.roots: list[Path] = []
        self.before: Callable[[int], None] = lambda n: None
        self.extra_items: list[SourceItem] = []
        self.hints: dict[str, str] = {}

    def plan(self, root: Path, options: Any, known_refs: frozenset[str] = frozenset()) -> Plan:
        fresh = [m for m in self.memories if not set(m.sources) <= known_refs]
        items = [SourceItem(m.sources[0], "commit", m.date, m.title, "", m.paths) for m in fresh]
        items += self.extra_items
        sources = {"commit": len(fresh)}
        return Plan("claude", items, sources, {}, calls=4, tokens=123_456, minutes=2.4)

    def run(
        self, root: Path, options: Any, on_progress: Any, known_refs: Any, *, runner: Any,
        prepared: Plan, on_memories: Any, on_hints: Any,
    ) -> tuple[list[Memory], RunReport, frozenset[str]]:  # fmt: skip
        self.runs.append(options)
        self.roots.append(root)
        fresh = [m for m in self.memories if not set(m.sources) <= known_refs]
        on_progress("read", 0, len(fresh))
        if options.language and self.hints:
            on_hints(self.hints)
        for n, m in enumerate(fresh, 1):
            self.before(n)
            on_memories([m], frozenset(m.sources))
            on_progress("read", n, len(fresh))
        head = _git(root, "rev-parse", "HEAD").strip()
        report = RunReport(head=head, candidates=9, kept=len(fresh), agent_calls=7)
        if self.extra_items:
            on_memories([], frozenset(i.ref for i in self.extra_items))
        return fresh, report, frozenset(r for m in fresh for r in m.sources)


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


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> Agent:
    fake = Agent()
    monkeypatch.setattr(pipeline, "plan", fake.plan)
    monkeypatch.setattr(pipeline, "run", fake.run)
    monkeypatch.setattr(backfill_cmd, "_SAVE_SECONDS", 0.0)
    return fake


def mm(*args: str, input: str | None = None) -> Result:
    return CliRunner().invoke(cli, list(args), input=input)


def files(project: Path) -> Path:
    return project / ".memtomem" / "memories.local" / "backfill"


def test_from_nothing_to_a_search_result_with_one_question(
    home: Path, project: Path, agent: Agent
) -> None:
    result = mm("backfill", input="y\n")

    assert result.exit_code == 0, result.output
    assert result.output.count("[y/N]") == 1
    before, after = result.output.split("Start?")
    for shown in ("5 commits", "Claude Code", "120,000 tokens", "2 minutes", "Anthropic"):
        assert shown in before
    assert "creates ~/.memtomem" in before and ".gitignore" in before
    assert "5 memories written" in after
    assert "4 other findings were left out" in after
    assert after.count("The loader number") == 3
    assert "mm search" in after and "mm backfill undo" in after
    assert "INFO" not in result.output

    found = mm("search", "bootstrapping")
    assert "The loader number" in found.output, found.output
    assert _git(project, "status", "--porcelain").split() == ["??", ".gitignore"]


def test_saying_no_changes_nothing(home: Path, project: Path, agent: Agent) -> None:
    result = mm("backfill", input="n\n")
    assert result.exit_code == 1
    assert agent.runs == []
    assert list(home.iterdir()) == []
    assert not (project / ".memtomem").exists() and not (project / ".gitignore").exists()


@pytest.mark.parametrize("flags", [(), ("--json",)])
def test_a_dry_run_changes_nothing(
    home: Path, project: Path, agent: Agent, flags: tuple[str, ...]
) -> None:
    result = mm("backfill", "--dry-run", *flags)
    assert result.exit_code == 0, result.output
    assert agent.runs == [] and list(home.iterdir()) == []
    assert not (project / ".memtomem").exists()
    if flags:
        payload = json.loads(result.stdout)
        assert payload["dry_run"] and payload["sources"] == {"commit": 5}
        assert payload["tokens_estimate"] == 123_456


def test_json_prints_one_object_and_the_options_reach_the_pipeline(
    project: Path, agent: Agent
) -> None:
    result = mm(
        "backfill", "--yes", "--json", "--agent", "codex", "--model", "m", "--limit", "7",
        "--no-sessions", "--no-github", "--since", "2026-02-03",
    )  # fmt: skip
    payload = json.loads(result.stdout)
    assert payload["ok"] is True and payload["outcome"] == {"added": 5}
    [options] = agent.runs
    assert (options.agent, options.model, options.limit) == ("codex", "m", 7)
    assert (options.sessions, options.github, options.since) == (False, False, "2026-02-03")


def test_a_second_run_reads_only_what_is_new(project: Path, agent: Agent) -> None:
    assert mm("backfill", "--yes").exit_code == 0
    again = mm("backfill", "--yes")
    assert "Nothing new to read" in again.output and len(agent.runs) == 1

    agent.memories.append(memory(9))
    third = mm("backfill", "--yes")
    assert "new since the last run: 1 commit\n" in third.output
    assert "1 memory written" in third.output


def test_status_and_undo(project: Path, agent: Agent) -> None:
    assert "No backfill runs" in mm("backfill", "status").output
    assert mm("backfill", "--yes").exit_code == 0
    path = files(project) / "src.md"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("loader number 2 ", "loader number two "), encoding="utf-8")

    status = mm("backfill", "status")
    assert "5 memories, 4 unchanged, 1 edited by you" in status.output
    declined = mm("backfill", "undo", input="n\n")
    assert declined.exit_code == 1 and "loader number 1 " in path.read_text(encoding="utf-8")

    undone = mm("backfill", "undo", "--yes")
    assert undone.exit_code == 0, undone.output
    assert "Removed 4 memories" in undone.output
    assert "Kept 1 that you edited:\n  src.md: Startup order 2" in undone.output
    left = path.read_text(encoding="utf-8")
    assert "loader number two " in left and "loader number 1 " not in left
    found = mm("search", "bootstrapping", "--json")
    assert "number two" in found.output and "number 3 " not in found.output

    assert "there is no backfill run to undo" in mm("backfill", "undo", "--yes").output
    [row] = json.loads(mm("backfill", "status", "--json").stdout)["runs"]
    assert row["status"] == "undone"


def test_an_option_in_front_of_undo_is_refused(project: Path, agent: Agent) -> None:
    assert mm("backfill", "--yes").exit_code == 0
    result = mm("backfill", "--dry-run", "undo", "--yes")
    assert result.exit_code == 2 and "--dry-run" in result.output
    assert (files(project) / "src.md").exists()


def test_undo_of_an_unknown_run(project: Path) -> None:
    result = mm("backfill", "undo", "../../x", "--yes", "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout)["ok"] is False


def test_outside_a_repository(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    (tmp_path / "plain").mkdir()
    monkeypatch.chdir(tmp_path / "plain")
    result = mm("backfill")
    assert result.exit_code == 1 and "not in a Git working tree" in result.output


def test_without_an_agent(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "plan", lambda *a, **k: agents.pick_agent("auto"))
    monkeypatch.setattr(agents.shutil, "which", lambda name: None)
    repo = Repository(project, project)
    monkeypatch.setattr(backfill_cmd, "_repository", lambda: repo)
    result = mm("backfill")
    assert result.exit_code == 1
    assert "Claude Code or Codex CLI" in result.output and "config" not in result.output


@pytest.mark.parametrize("since", ["yesterday", "2026-13-01", "2026-1", "01/02/2026"])
def test_since_must_be_a_date(project: Path, agent: Agent, since: str) -> None:
    result = mm("backfill", "--since", since)
    assert result.exit_code == 2 and "--since" in result.output


@pytest.mark.parametrize(
    ("args", "locale", "language"),
    [
        ((), {}, ""),
        ((), {"LANG": "ko_KR.UTF-8"}, "Korean"),
        ((), {"LANG": "ko_KR.UTF-8", "LC_ALL": "C.UTF-8"}, ""),
        ((), {"LANG": "en_GB.UTF-8"}, ""),
        ((), {"LC_MESSAGES": "zh_TW.UTF-8"}, "Traditional Chinese"),
        (("--language", "none"), {"LANG": "ko_KR.UTF-8"}, ""),
        (("--language", "ja"), {"LANG": "ko_KR.UTF-8"}, "Japanese"),
        (("--language", "German"), {}, "German"),
    ],
)
@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no locale variables")
def test_the_language_is_the_persons_unless_they_say(
    project: Path,
    agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    locale: dict[str, str],
    language: str,
) -> None:
    for name, value in locale.items():
        monkeypatch.setenv(name, value)
    result = mm("backfill", "--yes", *args)
    assert result.exit_code == 0, result.output
    assert agent.runs[0].language == language
    line = f"each memory is also written in {language}"
    assert (line in result.output) is bool(language)


def test_an_unknown_language_is_refused(project: Path, agent: Agent) -> None:
    result = mm("backfill", "--language", "klingon")
    assert result.exit_code == 2 and "ko" in result.output and agent.runs == []


@pytest.mark.parametrize(
    ("args", "shown"),
    [((), "haiku reads, sonnet does the last check"), (("--model", "opus"), "model opus")],
)
def test_the_plan_names_the_models(
    project: Path, agent: Agent, args: tuple[str, ...], shown: str
) -> None:
    assert shown in mm("backfill", "--dry-run", *args).output


def test_what_the_pipeline_asks_for_reaches_the_agent() -> None:
    asked: list[dict[str, Any]] = []

    class Runner:
        name = "claude"

        def ask(self, system: str, prompt: str, **options: Any) -> str:
            asked.append(options)
            return "answer"

    wrapped = backfill_cmd._Agent(Runner())
    assert wrapped.ask("s", "p", careful=True, files=Path("x")) == "answer"
    assert wrapped.ask("s", "p") == "answer"
    assert asked == [{"careful": True, "files": Path("x")}, {}]


def _fail(n: int, error: BaseException) -> Callable[[int], None]:
    def before(batch: int) -> None:
        if batch == n:
            raise error

    return before


def test_an_agent_that_fails_leaves_no_run(project: Path, agent: Agent) -> None:
    agent.before = _fail(1, agents.AgentCallError("claude: Not logged in", fatal=True))
    result = mm("backfill", "--yes", "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"ok": False, "reason": "claude: Not logged in"}
    assert writer.load_runs(project) == []


# ── Saved while it runs ───────────────────────────────────────────────


def test_memories_can_be_searched_from_another_process_during_the_run(
    project: Path, agent: Agent
) -> None:
    seen: list[str] = []

    def search(n: int) -> None:
        if n == 3:
            code = "from memtomem.cli import cli; cli()"
            for args in (
                ["search", "bootstrapping"],
                ["backfill", "status"],
                ["backfill", "undo", "-y"],
            ):
                done = subprocess.run(
                    [sys.executable, "-c", code, *args], cwd=project, capture_output=True, text=True
                )
                seen.append(done.stdout + done.stderr)

    agent.before = search
    result = mm("backfill", "--yes")
    assert result.exit_code == 0, result.output
    found, status, undo = seen
    assert "loader number 1 " in found and "loader number 2 " in found
    assert "loader number 3 " not in found
    assert "running" in status and "2 memories, 2 sources read" in status
    assert "another mm backfill is running" in undo
    assert "The first memory is ready" in result.output
    assert result.output.index("The first memory") < result.output.index("5 memories written")


@pytest.mark.parametrize("deferred", [False, True])
def test_ctrl_c_keeps_what_is_saved_and_the_next_run_goes_on(
    project: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch, deferred: bool
) -> None:
    if deferred:
        # The signal arrives in the middle of the third save, which must still end.
        real = writer._change_file
        calls: list[int] = []

        async def interrupted(*args: Any, **kwargs: Any) -> list[str]:
            calls.append(1)
            if len(calls) == 3:
                signal.raise_signal(signal.SIGINT)
            return await real(*args, **kwargs)

        monkeypatch.setattr(writer, "_change_file", interrupted)
    else:
        # The third memory has arrived but waits for its save when the signal comes.
        def interrupt(n: int) -> None:
            if n == 3:
                monkeypatch.setattr(backfill_cmd, "_SAVE_SECONDS", 1000.0)
            if n == 4:
                signal.raise_signal(signal.SIGINT)

        agent.before = interrupt
    result = mm("backfill", "--yes")
    assert result.exit_code == 130, result.output
    assert "you stopped it. 3 sources read, 2 left" in result.output
    assert "3 memories written" in result.output and "mm backfill undo" in result.output
    [record] = writer.load_runs(project)
    assert record.status == "stopped" and record.report["kept"] == 3
    assert len(record.processed_refs) == 3
    assert "stopped early" in mm("backfill", "status").output
    assert "loader number 3 " in mm("search", "bootstrapping").output
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler

    agent.before = lambda n: None
    again = mm("backfill", "--yes")
    assert "new since the last run: 2 commits" in again.output, again.output
    text = (files(project) / "src.md").read_text(encoding="utf-8")
    assert again.exit_code == 0 and text.count("The loader number") == 5


@pytest.mark.parametrize("as_json", [False, True])
def test_a_sign_in_error_halfway_keeps_what_is_saved(
    project: Path, agent: Agent, as_json: bool
) -> None:
    agent.before = _fail(3, agents.AgentCallError("claude: usage limit reached", fatal=True))
    result = mm("backfill", "--yes", *(["--json"] if as_json else []))
    assert result.exit_code == 1
    if as_json:
        payload = json.loads(result.stdout)
        assert (payload["ok"], payload["unread"]) == (False, 3)
        assert payload["stopped"] == "claude: usage limit reached"
    else:
        assert "claude: usage limit reached" in result.output
        assert "2 sources read, 3 left" in result.output
    [record] = writer.load_runs(project)
    assert (record.status, len(record.memories)) == ("stopped", 2)
    undone = mm("backfill", "undo", "--yes")
    assert "Removed 2 memories" in undone.output
    assert writer.known_refs(project) == frozenset()


def test_a_batch_that_failed_for_good_is_reported_with_its_reason(
    project: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pipeline returns as usual then, with the batch's sources left out."""

    class Broken:
        name = "claude"

        def ask(self, system: str, prompt: str, *, careful: bool = False) -> Any:
            raise agents.AgentCallError("claude: overloaded")

    monkeypatch.setattr(agents, "make_runner", lambda *a: Broken())
    real = agent.run

    def run(*args: Any, runner: Any, **kwargs: Any) -> Any:
        with pytest.raises(agents.AgentCallError):
            runner.ask("", "")
        agent.memories.pop()
        return real(*args, runner=runner, **kwargs)

    monkeypatch.setattr(pipeline, "run", run)
    result = mm("backfill", "--yes")
    assert result.exit_code == 1
    assert "4 sources read, 1 left" in result.output and "claude: overloaded" in result.output


def test_a_defect_halfway_keeps_what_is_saved(project: Path, agent: Agent) -> None:
    agent.before = _fail(3, ValueError("boom"))
    result = mm("backfill", "--yes")
    assert result.exit_code == 1 and "boom" in result.output
    assert "2 memories saved before the run failed" in result.output
    [record] = writer.load_runs(project)
    assert (record.status, len(record.processed_refs)) == ("stopped", 2)


def test_a_killed_run_is_continued(project: Path, agent: Agent) -> None:
    class Killed(BaseException):
        pass

    agent.before = _fail(3, Killed())
    with pytest.raises(Killed):
        CliRunner().invoke(cli, ["backfill", "--yes"], catch_exceptions=False)
    [record] = writer.load_runs(project)
    assert (record.status, len(record.processed_refs)) == ("writing", 2)
    assert "cut off" in mm("backfill", "status").output
    agent.before = lambda n: None
    assert "3 memories written" in mm("backfill", "--yes").output


def test_the_final_report_replaces_the_interim_one(project: Path, agent: Agent) -> None:
    assert mm("backfill", "--yes").exit_code == 0
    [record] = writer.load_runs(project)
    assert record.report["agent_calls"] == 7 and len(record.memories) == 5


def test_a_tier_git_would_track_is_refused_before_the_agent_runs(
    project: Path, agent: Agent
) -> None:
    (project / ".gitignore").write_bytes(b"\xff\xfe not text")
    result = mm("backfill", "--yes")
    assert result.exit_code == 1 and ".gitignore" in result.output
    assert agent.runs == []


def test_from_a_subdirectory(project: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    (project / "src" / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    monkeypatch.chdir(project / "src")
    assert mm("backfill", "--yes").exit_code == 0
    assert (files(project) / "src.md").exists()
    assert Path.cwd() == project / "src"


def test_a_linked_worktree_reads_itself_and_writes_to_the_main_checkout(
    project: Path, agent: Agent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked = tmp_path / "linked"
    _git(project, "worktree", "add", "-q", "-b", "other", str(linked))
    monkeypatch.chdir(linked)
    result = mm("backfill", "--yes")
    assert result.exit_code == 0, result.output
    assert agent.roots == [linked.resolve()]
    assert (files(project) / "src.md").exists() and not (linked / ".memtomem").exists()
    assert "The loader number" in mm("search", "bootstrapping").output


def test_mm_memory_verify_reads_the_citations(
    home: Path, project: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent.memories = [memory(1)]
    assert mm("backfill", "--yes").exit_code == 0
    result = mm("memory", "verify", "--all", "--json")
    assert result.exit_code == 0, result.output
    [row] = json.loads(result.stdout)["memories"]
    assert row["status"] == "ok" and "src/loader.py" in json.dumps(row)


def test_mm_add_to_a_file_being_written_waits_and_loses_nothing(
    home: Path, project: Path, agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert mm("backfill", "--yes").exit_code == 0
    agent.memories = [memory(n) for n in range(100, 110)]
    adds: list[subprocess.Popen[str]] = []
    real = writer._save

    def save_with_an_add_waiting(root: Path, record: writer.RunRecord) -> None:
        real(root, record)
        if record.files and not adds:  # the file's lock is held here, just before the write
            code = "from memtomem.cli import cli; cli()"
            options = ("--title", "Mine", "--scope", "project_local", "--file", "backfill/src.md")
            argv = [sys.executable, "-c", code, "add", "Written by hand.", *options]
            adds.append(
                subprocess.Popen(
                    argv, cwd=project, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
                )
            )
            time.sleep(4)
            assert adds[0].poll() is None

    monkeypatch.setattr(writer, "_save", save_with_an_add_waiting)
    result = mm("backfill", "--yes")
    output = adds[0].communicate(timeout=120)[0]

    assert result.exit_code == 0, result.output
    assert adds[0].returncode == 0, output
    text = (files(project) / "src.md").read_text(encoding="utf-8")
    assert "Written by hand." in text and text.count("The loader number") == 15
    assert "Written by hand" in mm("search", "Written by hand").output
    assert mm("backfill", "undo", "--yes").exit_code == 0
    text = (files(project) / "src.md").read_text(encoding="utf-8")
    assert "Written by hand." in text and text.count("The loader number") == 5


@pytest.mark.parametrize(
    ("in_repository", "non_interactive", "shown"),
    [(True, False, True), (True, True, False), (False, False, False)],
)
def test_the_wizard_points_to_backfill_only_inside_a_repository(
    tmp_path: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    in_repository: bool,
    non_interactive: bool,
    shown: bool,
) -> None:
    from memtomem.cli import init_cmd

    from .test_init_cmd import _make_init_state

    monkeypatch.setattr(init_cmd, "_in_git_repository", lambda: in_repository)
    state = {**_make_init_state(tmp_path), "non_interactive": non_interactive}
    init_cmd._write_config_and_summary(state, home)
    assert ("mm backfill" in capsys.readouterr().out) is shown
