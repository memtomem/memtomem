"""Offline checks of ``tools/memory-bench``: cutoffs, sandbox settings, grading, statistics.

No model is called. The runs that need one are described in the tool's README.
"""

from __future__ import annotations

import importlib
import json
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[3] / "tools" / "memory-bench"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the bench is POSIX-only")


@pytest.fixture
def bench(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(TOOL))
    monkeypatch.setenv("MEMBENCH_ROOT", str(tmp_path / "root"))
    names = ("arms", "arm_claude_mem", "arm_mempalace", "bench", "mine", "plan", "report", "screen")
    for name in names:
        sys.modules.pop(name, None)
    yield importlib.import_module("bench")
    for name in names:
        sys.modules.pop(name, None)


def _record(ident: str, date: str) -> dict:
    return {"id": ident, "kind": "pr", "number": 1, "date": date, "title": ident, "text": "x"}


@pytest.fixture
def repo(bench, tmp_path):
    root = tmp_path / "data" / "demo"
    (root / "tasks").mkdir(parents=True)
    (root / "repo.json").write_text(json.dumps({"url": "", "python": "3.12", "setup": []}))
    rows = [
        _record("pr-1", "2026-11-01T00:00:00Z"),
        _record("issue-2", "2026-11-02T00:00:00Z"),
        _record("pr-3", "2026-11-03T00:00:00Z"),
        _record("pr-4", "2026-11-04T00:00:00Z"),
    ]
    (root / "corpus.jsonl").write_text("\n".join(map(json.dumps, rows)))
    return bench.Repo(tmp_path / "data", "demo")


def test_a_task_sees_only_records_before_its_cutoff_and_not_its_own_issue(repo):
    task = {"cutoff": "2026-11-03T00:00:00Z", "exclude": ["issue-2"]}
    assert [r["id"] for r in repo.visible(task)] == ["pr-1"]


def test_a_discussion_is_one_note_that_ends_at_the_cutoff(bench, repo):
    def said(ident, day, text):
        date = f"2026-11-{day:02}T00:00:00Z"
        record = {"id": ident, "kind": "issue", "number": 7, "date": date, "title": "Seven"}
        return record | {"text": text, "url": "https://x/7#c" if "-i" in ident else "https://x/7"}

    # The opening post was edited after the first comment, and still comes first.
    repo.corpus = [
        said("issue-7-i1", 5, "first"),
        said("issue-7", 6, "opening"),
        said("issue-7-i2", 8, "later"),
        _record("pr-1", "2026-11-01T00:00:00Z"),
    ]
    tasks = [{"cutoff": f"2026-11-{day:02}T00:00:00Z", "exclude": []} for day in (7, 9)]
    early, late = (bench.threads(repo.visible(t)) for t in tasks)
    assert [n["id"] for n in early] == ["pr-1-n1", "issue-7-n2"]
    assert early[1]["text"] == "opening\n\n## Comment, 2026-11-05\n\nfirst"
    assert (early[1]["date"], early[1]["url"]) == ("2026-11-06T00:00:00Z", "https://x/7")
    assert [n["id"] for n in late] == ["pr-1-n1", "issue-7-n3"]
    assert late[1]["text"].endswith("later")

    repo.tasks = tasks
    assert [n["id"] for n in repo.notes()] == ["pr-1-n1", "issue-7-n2", "issue-7-n3"]
    with pytest.raises(RuntimeError, match="issue-7-n2"):
        bench.versions([early, [early[1] | {"text": "other"}]])


def test_workspace_holds_no_commit_after_the_base(bench, repo, tmp_path, monkeypatch):
    source = tmp_path / "src"
    source.mkdir()

    def git(*args):
        return bench.git(*args, cwd=source)

    git("init", "-q", "-b", "main")
    shas = []
    for number in range(3):
        (source / "f.txt").write_text(str(number))
        (source / "CLAUDE.md").write_text("rules")
        git("add", "-A")
        git("commit", "-q", "-m", f"c{number}")
        shas.append(git("rev-parse", "HEAD").strip())
    repo.meta["url"] = str(source)
    workspace = tmp_path / "ws"
    repo.checkout(shas[1], workspace, agent_files=False)
    objects = bench.git("cat-file", "--batch-all-objects", "--batch-check", cwd=workspace)
    assert shas[0] in objects
    assert shas[1] in objects
    assert shas[2] not in objects
    assert not (workspace / "CLAUDE.md").exists()
    assert bench.git("remote", cwd=workspace) == ""


def test_agent_settings_deny_home_data_and_network(bench, tmp_path):
    from arms import Setup

    data = tmp_path / "data"
    venv = tmp_path / "venv"
    notes, plugin = tmp_path / "notes", tmp_path / "plugin"
    setup = Setup(readable=[notes], plugin_dirs=[plugin])
    results = tmp_path / "results"
    settings = bench.agent_settings(
        setup, tmp_path / "ws", tmp_path / "scratch", [data, results], venv
    )
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["network"]["allowedDomains"] == []
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["failIfUnavailable"] is True
    hidden = {str(Path.home()), str(data.resolve()), str(results.resolve())}
    assert hidden <= set(sandbox["filesystem"]["denyRead"])
    assert str(data) not in sandbox["filesystem"]["allowRead"]
    reads = {f"Read(/{path}/**)" for path in hidden}
    reads |= {f"Read(/{bench.ROOT}/{name}/**)" for name in ("mirrors", "cache")}
    assert {"WebFetch", "WebSearch"} | reads <= set(settings["permissions"]["deny"])
    # The file tools are not in the shell's sandbox. A bare "Read" would open the other runs.
    ws, scratch = tmp_path / "ws", tmp_path / "scratch"
    own = [ws, scratch, venv, bench.ROOT / "python", notes, plugin]
    files = {
        rule for rule in settings["permissions"]["allow"] if rule not in ("Bash", "ToolSearch")
    }
    assert files == {f"Read(/{p}/**)" for p in own} | {f"Edit(/{p}/**)" for p in (ws, scratch)}


@pytest.mark.skipif(
    sys.platform != "darwin" and not shutil.which("bwrap"), reason="needs bubblewrap"
)
@pytest.mark.parametrize("step", ["tests", "server"])
def test_a_confined_step_cannot_reach_a_host_socket(bench, tmp_path, step):
    """Docker's socket is as good as root, and closing the network does not close it."""
    ask = ["/usr/bin/perl", "-MIO::Socket::UNIX", "-e"]
    ask += ["exit(IO::Socket::UNIX->new(Peer => $ARGV[0]) ? 0 : 7)"]
    # Short paths: a socket's path is limited to about 100 bytes.
    host, own = (Path(tempfile.mkdtemp(prefix="mb", dir="/tmp")) for _ in range(2))
    try:
        if step == "tests":
            wrapped = bench.confined(ask, [own])
        else:
            wrapped = bench.confined_server(ask, [own], [tmp_path])
        with socket.socket(socket.AF_UNIX) as outside, socket.socket(socket.AF_UNIX) as inside:
            for server, folder in ((outside, host), (inside, own)):
                server.bind(str(folder / "s"))
                server.listen()
            assert subprocess.run([*ask, str(host / "s")]).returncode == 0
            assert subprocess.run([*wrapped, str(host / "s")]).returncode == 7
            # A test or a server may still talk to a socket of its own.
            assert subprocess.run([*wrapped, str(own / "s")]).returncode == 0
    finally:
        shutil.rmtree(host)
        shutil.rmtree(own)


def test_a_server_is_never_shown_a_folder_that_holds_hidden_ones(bench, tmp_path):
    """The folder of a system interpreter is "/", which would undo every rule before it."""
    data = tmp_path / "data"
    results = tmp_path / "results"
    for path in (Path("/"), Path.home(), Path.home().parent, bench.ROOT, data, results):
        with pytest.raises(RuntimeError, match="may not be shown"):
            bench.confined_server(["x"], [tmp_path / "ws", path], [data, results])


@pytest.mark.skipif(
    sys.platform != "darwin" and not shutil.which("bwrap"), reason="needs bubblewrap"
)
def test_a_server_cannot_read_the_results_wherever_they_are(bench, tmp_path, monkeypatch):
    """HOME is hidden, and on Linux /tmp for its sockets. tmp_path may be in either, which would
    hide the results without the rule under test."""
    monkeypatch.setattr(bench, "SOCKET_DIRS", ())
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    results, own = tmp_path / "results", tmp_path / "own"
    for folder in (results, own):
        folder.mkdir()
        (folder / "f").write_text("x")
    read = lambda private, folder: subprocess.run(  # noqa: E731
        bench.confined_server(["/bin/cat", str(folder / "f")], [own], private), capture_output=True
    )
    assert read([results], own).stdout == b"x"
    assert read([results], results).stdout == b""
    assert read([], results).stdout == b"x"  # it is this rule that hides them


@pytest.mark.parametrize("option", ["--data", "--out"])
@pytest.mark.parametrize("place", ["..", ".", "python/x", "cache/tools/x", "work", "runs"])
def test_data_and_results_stay_apart_from_the_benchs_own_folders(
    bench, repo, monkeypatch, option, place
):
    paths = {"--data": repo.dir.parent, "--out": repo.dir.parent.parent / "out"}
    paths[option] = bench.ROOT / place
    argv = ["bench.py", "run", *(str(x) for pair in paths.items() for x in pair)]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit, match="cannot hold"):
        bench.main()


@pytest.mark.parametrize("option", ["--data", "--out"])
def test_another_spelling_of_the_benchs_folder_is_refused_too(
    bench, repo, tmp_path, monkeypatch, option
):
    if not (tmp_path / "DATA").exists():
        pytest.skip("needs a file system that ignores case")
    assert not bench.ROOT.exists()  # as before the first run
    paths = {"--data": repo.dir.parent, "--out": tmp_path / "out"}
    paths[option] = tmp_path / "ROOT" / "python" / "x"
    argv = ["bench.py", "run", *(str(x) for pair in paths.items() for x in pair)]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit, match="cannot hold"):
        bench.main()


@pytest.mark.parametrize("name", ["memtomem-bm25", "mempalace"])
def test_the_interpreter_of_an_arm_is_a_managed_one(bench, tmp_path, monkeypatch, name):
    import arms

    class Seen(Exception):
        pass

    def run(cmd, **kwargs):
        assert cmd[:2] == ["uv", "venv"]
        assert kwargs["env"]["UV_PYTHON_PREFERENCE"] == "only-managed"
        assert kwargs["env"]["UV_PYTHON_INSTALL_DIR"] == str(tmp_path / "python")
        raise Seen

    monkeypatch.setattr(subprocess, "run", run)
    paths = {"workspace": tmp_path, "state": tmp_path, "cache": tmp_path / "cache"}
    ctx = arms.Context(records=[], records_all=[], evidence=[], store_key="t", **paths)
    arm = bench.ARMS[name]
    with pytest.raises(Seen):
        (arm.python if name == "memtomem-bm25" else arm.tool)(ctx)


def test_servers_do_not_inherit_the_workspace_import_path(bench, tmp_path):
    (tmp_path / "memtomem.py").write_text("raise SystemExit('the workspace copy was imported')")
    servers = {"mem": {"command": sys.executable, "env": {"KEEP": "1", "RT": "own"}}}
    test_env = {"PYTHONPATH": str(tmp_path), "RT": "{home}/rt"}
    bench.shield_servers(servers, test_env)
    secrets = {"CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}
    env = servers["mem"]["env"]
    assert env == {"KEEP": "1", "RT": "own", "PYTHONPATH": ""} | dict.fromkeys(secrets, "")
    child = {**test_env, **servers["mem"]["env"]}
    code = "import importlib.util as u; s = u.find_spec('memtomem'); print(s and s.origin)"
    out = subprocess.run(
        [sys.executable, "-c", code], env=child, capture_output=True, text=True, check=True
    )
    assert str(tmp_path) not in out.stdout


def test_junit_ids_match_pytest_node_ids(bench, tmp_path):
    tests = tmp_path / "pkg" / "test_x.py"
    tests.parent.mkdir()
    tests.write_text(
        "import pytest\n"
        "class TestA:\n    def test_m(self): pass\n"
        "@pytest.mark.parametrize('v', ['a.b', 'c'])\ndef test_p(v): assert v == 'c'\n"
        "@pytest.mark.skip\ndef test_s(): pass\n"
    )
    out = tmp_path / "junit.xml"
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", "/dev/null"]
    cmd += ["-o", "junit_family=xunit1", f"--rootdir={tmp_path}", f"--junitxml={out}"]
    subprocess.run([*cmd, "pkg/test_x.py"], cwd=tmp_path, check=False, capture_output=True)
    assert bench.read_junit(out) == {
        "pkg/test_x.py::TestA::test_m": "passed",
        "pkg/test_x.py::test_p[a.b]": "failed",
        "pkg/test_x.py::test_p[c]": "passed",
        "pkg/test_x.py::test_s": "skipped",
    }


def _row(arm: str, task: str, passed: bool, trial: int = 1) -> dict:
    row = {"arm": arm, "task": task, "repo": "r", "grade": {"passed": passed}, "tool_calls": {}}
    prints = {"bench": 5, "arm": arm, "task": f"data of {task}", "screening": True}
    return row | {"trial": trial, "class": "thread", "fingerprint": prints}


def test_report_pairs_arms_by_task_and_names_missing_cells(bench):
    report = importlib.import_module("report")
    rows = [_row("none", t, False) for t in "abc"] + [_row("mem", t, t != "c") for t in "abc"]
    rows.append(_row("mem", "only-mem", True))
    summary = report.summarize(rows, "none")
    assert summary["tasks"] == 3
    assert summary["missing"] == {"none": ["r/only-mem"]}
    assert summary["arms"]["mem"]["pass_rate_diff"] == pytest.approx(2 / 3)
    low, high = summary["arms"]["mem"]["pass_rate_diff_ci"]
    assert low == 0.0
    assert high == 1.0


def test_report_weighs_tasks_equally_when_trials_differ(bench):
    report = importlib.import_module("report")
    rows = [_row("none", "a", True)] * 3 + [_row("none", "b", False)]
    assert report.summarize(rows, "none")["arms"]["none"]["pass_rate"] == 0.5


def test_the_interval_of_a_difference_is_paired_by_task(bench):
    """Every task gains the same, so the difference is certain although each rate is not."""
    report = importlib.import_module("report")
    rows = []
    for task in "abcdef":
        for trial in (1, 2):
            rows.append(_row("none", task, task in "abc" and trial == 1, trial))
            rows.insert(0, _row("mem", task, task in "abc" or trial == 1, trial))
    mem = report.summarize(rows, "none")["arms"]["mem"]
    assert mem["pass_rate_ci"][0] < mem["pass_rate_ci"][1]
    assert mem["pass_rate_diff_ci"] == [0.5, 0.5]


def _planned(root: Path, rows: list[dict]) -> Path:
    """A run directory that holds these rows and the plan they were made by."""
    import plan

    plan.add(root, {_cell(r): r["fingerprint"] for r in rows})
    for row in rows:
        folder = root / _cell(row)
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps(row))
    return root


def _cell(row: dict) -> str:
    return f"{row['repo']}/{row['task']}/{row['arm']}/{row['trial']}"


def _final(arms: str = "none mem", tasks: str = "ab") -> list[dict]:
    rows = [_row(arm, t, False, n) for arm in arms.split() for t in tasks for n in (1, 2)]
    for row in rows:
        row["fingerprint"]["screening"] = False
    return rows


@pytest.fixture
def reported(bench, monkeypatch, capsys):
    """``report.py`` on a directory: its exit code and whether it showed a comparison."""
    report = importlib.import_module("report")
    monkeypatch.setattr(report, "DRAWS", 100)  # these tests are not about the intervals

    def run(root: Path, *extra: str) -> tuple[int, bool]:
        monkeypatch.setattr(sys, "argv", ["report.py", str(root), "--baseline", "none", *extra])
        code = report.main()
        return code, "all vs none" in capsys.readouterr().out

    return run


@pytest.mark.parametrize("lost", ["*/a/mem/2", "*/a/*/*", "*/*/mem/*", "*/*/*/2"])
def test_report_refuses_an_experiment_with_planned_runs_missing(reported, tmp_path, lost):
    """One run, a whole task, a whole arm or a whole trial: only the plan knows of the last three."""
    root = _planned(tmp_path / "runs", _final())
    assert reported(root) == (0, True)
    for folder in root.glob(lost):
        (folder / "result.json").unlink()
    assert reported(root) == (1, False)
    assert reported(root, "--partial") == (0, True)


def test_report_refuses_an_uneven_experiment(reported, tmp_path):
    root = _planned(tmp_path / "tasks", _final("none", "ab") + _final("mem", "a"))
    assert reported(root) == (1, False)
    # The arms agree with each other, but one trial of task b would weigh as much as two of a.
    rows = [r for r in _final() if (r["task"], r["trial"]) != ("b", 2)]
    assert reported(_planned(tmp_path / "trials", rows)) == (1, False)


def test_report_refuses_what_was_not_planned_even_as_partial(reported, tmp_path):
    def other_model(root: Path) -> None:
        file = root / "r/a/mem/1/result.json"
        row = json.loads(file.read_text())
        row["fingerprint"]["bench"] = 4
        file.write_text(json.dumps(row))

    def copied(root: Path) -> None:
        shutil.copytree(root / "r/a/mem/1", root / "r/a/mem/1-old")

    def swapped(root: Path) -> None:
        shutil.copy2(root / "r/a/mem/1/result.json", root / "r/a/mem/2/result.json")

    def unplanned(root: Path) -> None:
        (root / "plan.json").unlink()

    for number, spoil in enumerate((other_model, copied, swapped, unplanned)):
        root = _planned(tmp_path / str(number), _final())
        spoil(root)
        with pytest.raises(SystemExit):
            reported(root, "--partial")


def test_report_does_not_take_screening_runs_for_a_result(reported, tmp_path):
    rows = [_row(arm, "a", False) for arm in ("none", "oracle")]
    with pytest.raises(SystemExit, match="screening runs"):
        reported(_planned(tmp_path / "runs", rows), "--partial")


@pytest.mark.parametrize("key", ["bench", "model", "screening", "arm", "task"])
def test_a_directory_takes_no_cells_of_another_experiment(bench, tmp_path, key):
    import plan

    first = {"bench": 5, "model": "m", "screening": False, "arm": "v1", "task": "d1"}
    plan.add(tmp_path, {"r/a/mem/1": first})
    plan.add(tmp_path, {"r/a/mem/1": first, "r/a/mem/2": first})  # the same command, more trials
    plan.add(tmp_path, {"r/b/none/1": first | {"arm": "none", "task": "d2"}})
    before = (tmp_path / "plan.json").read_text()
    copied = tmp_path / "r/a/mem/9"
    copied.mkdir(parents=True)
    (copied / "result.json").write_text("{}")
    with pytest.raises(SystemExit, match="1 unplanned"):
        plan.add(tmp_path, {"r/a/mem/9": first})
    shutil.rmtree(copied)
    with pytest.raises(SystemExit, match="other settings"):
        plan.add(tmp_path, {"r/a/mem/3": first | {key: "other"}})
    assert (tmp_path / "plan.json").read_text() == before


def test_the_runner_plans_every_cell_before_the_first_run(bench, graded, repo, monkeypatch):
    (repo.dir / "tasks" / "t.json").write_text(
        json.dumps({"id": "t", "class": "thread", "cutoff": "2026-11-03", "base_sha": "x"})
    )
    # A repository without tasks lies beside it, as one of the held-out ones did.
    empty = repo.dir.parent / "empty"
    (empty / "tasks").mkdir(parents=True)
    for name in ("repo.json", "corpus.jsonl"):
        shutil.copy2(repo.dir / name, empty / name)
    out = repo.dir.parent.parent / "out"
    planned = []

    def one_run(repo, task, arm, trial, opt):
        planned.append(sorted(json.loads((out / "plan.json").read_text())))
        return {"grade": {"passed": arm == "fix"}}

    monkeypatch.setattr(bench, "one_run", one_run)
    monkeypatch.setattr(bench.Repo, "venv", lambda self: self.env_commit())
    argv = ["bench.py", "run", "--data", str(repo.dir.parent), "--out", str(out)]
    monkeypatch.setattr(sys, "argv", [*argv, "--arms", "fix,noop", "--claude", "true"])
    monkeypatch.setattr(bench.subprocess, "run", _version(bench.subprocess.run))
    assert bench.main() == 0
    monkeypatch.setattr(sys, "argv", [*argv, "--arms", "fix,fix", "--claude", "true"])
    with pytest.raises(SystemExit, match="named twice"):
        bench.main()
    assert planned == [["demo/t/fix/1", "demo/t/noop/1"]] * 2


@pytest.mark.parametrize(
    ("budget", "cost", "ran"),
    [(3, 0.1, 6), (3, 1.0, 3), (0.5, 0.1, 0), (3, None, 3)],
    ids=["cheap runs all fit", "runs at the cap", "not even one fits", "unknown costs"],
)
def test_the_budget_stops_neither_early_nor_late(
    bench, repo, monkeypatch, capsys, budget, cost, ran
):
    """Budget 3 at 1 a run with four at a time: a reserve for idle workers would start none."""
    import time

    (repo.dir / "tasks" / "t.json").write_text(
        json.dumps({"id": "t", "class": "thread", "cutoff": "2026-11-03", "base_sha": "x"})
    )
    (repo.dir / "answers" / "t").mkdir(parents=True)
    (repo.dir / "answers" / "t" / "answer.json").write_text("{}")
    now, most = [], []

    def one_run(repo, task, arm, trial, opt):
        now.append(trial)
        most.append(len(now))
        time.sleep(0.02)
        now.remove(trial)
        return {"grade": {"passed": False}, "cost_usd": cost}

    monkeypatch.setattr(bench, "one_run", one_run)
    monkeypatch.setattr(bench.Repo, "venv", lambda self: None)
    monkeypatch.setattr(bench.subprocess, "run", _version(bench.subprocess.run))
    argv = ["bench.py", "run", "--data", str(repo.dir.parent), "--out", str(repo.dir / "out")]
    argv += ["--arms", "none", "--trials", "6", "--jobs", "4", "--run-budget", "1"]
    monkeypatch.setattr(sys, "argv", [*argv, "--budget", str(budget), "--claude", "true"])
    assert bench.main() == (0 if ran == 6 else 1)
    assert len(most) == ran
    assert max(most, default=0) <= 3
    assert f'"not run": {6 - ran}' in capsys.readouterr().out


def _version(real):
    def run(cmd, **kwargs):
        if cmd == ["true", "--version"]:
            return subprocess.CompletedProcess(cmd, 0, "9.9.9 (Claude Code)", "")
        return real(cmd, **kwargs)

    return run


def test_the_cap_takes_the_first_tasks_by_hash(bench):
    import hashlib

    screen = importlib.import_module("screen")
    ids = [f"demo-{n}" for n in range(60)]
    kept = screen.capped(ids)
    assert len(kept) == 40
    assert set(kept) == set(screen.capped(ids[::-1]))
    rank = {i: hashlib.sha256(i.encode()).hexdigest() for i in ids}
    assert max(rank[i] for i in kept) < min(rank[i] for i in set(ids) - set(kept))


@pytest.fixture
def mined(bench, tmp_path, monkeypatch):
    """A mined repository with a src package and a flat one, cloned from a local source."""
    from types import SimpleNamespace

    mine = importlib.import_module("mine")
    source = tmp_path / "source"
    for name in ("lib/src/lib", "flat/flat"):
        (source / name).mkdir(parents=True)
        (source / name / "__init__.py").write_text("")
    bench.git("init", "-q", "-b", "main", cwd=source)
    bench.git("add", "-A", cwd=source)
    bench.git("commit", "-q", "-m", "c", cwd=source)
    args = SimpleNamespace(repo="Owner/demo", data=str(tmp_path / "data"), branch="main")
    args.packages, args.python, args.era = ["lib", "flat", "gone"], "3.12", "recent"
    repo = mine.Repo(args)
    bench.git("clone", "-q", str(source), str(repo.clone), cwd=tmp_path)
    return mine, repo, args


def test_an_exported_repository_can_be_imported_by_the_runner(mined, monkeypatch):
    mine, repo, args = mined
    (repo.work / "lock").mkdir()
    (repo.work / "lock" / "uv.lock").write_text("")
    monkeypatch.setattr(mine, "run", lambda *a, **k: "{}")
    mine.write_repo_json(repo, args)
    path = repo.dir / "repo.json"
    assert json.loads(path.read_text())["env"] == {"PYTHONPATH": "{ws}/lib/src:{ws}/flat"}
    # What was put there by hand stays.
    path.write_text(json.dumps({"env": {"PYTHONPATH": "{ws}/mine", "X": "1"}}))
    mine.write_repo_json(repo, args)
    assert json.loads(path.read_text())["env"] == {"PYTHONPATH": "{ws}/mine", "X": "1"}


def test_the_miner_leaves_no_project_source_in_its_environment(mined, monkeypatch):
    mine, repo, args = mined
    repo.meta = {"python": "3.12", "setup": []}
    dropped = []
    monkeypatch.setattr(mine, "drop_project", lambda venv, src: dropped.append((venv, src)))
    monkeypatch.setattr(
        mine, "run", lambda cmd, **k: subprocess.run(cmd, check=True) if cmd[0] == "git" else ""
    )
    mine.make_venv_from_setup(repo, args)
    assert dropped == [(repo.venv, repo.venv / "src")]


@pytest.mark.parametrize(
    ("meta", "by_hand"),
    [
        ({}, False),
        ({"setup": ["uv sync --frozen"]}, False),
        ({"setup": []}, True),
        ({"setup": ["uv pip install x"]}, True),
    ],
)
def test_the_miner_keeps_test_settings_given_by_hand(mined, meta, by_hand):
    mine, repo, args = mined
    given = {"env": {"X": "{ws}/x"}, "pytest_args": ["-p", "no:randomly"]}
    (repo.dir / "repo.json").write_text(json.dumps(meta | given))
    again = mine.Repo(args)
    assert bool(again.meta) is by_hand
    assert again.pytest_args == ["-p", "no:randomly"]
    box = repo.dir / "box"
    box.mkdir()
    assert mine.test_env(again, repo.dir / "tree", box)["X"] == f"{repo.dir}/tree/x"


def test_closed_prs_are_kept_with_their_whole_threads(mined, monkeypatch):
    """A long thread is fetched again. The file must hold that version, not the first page."""
    mine, repo, args = mined
    args.closed_prs = True

    def pull(number, *reviews, more=False):
        head = {"number": number, "title": "t", "url": "u", "body": "b", "authorAssociation": ""}
        head |= {"createdAt": "2026-11-01T00:00:00Z", "timelineItems": {"nodes": []}}
        page = {"pageInfo": {"hasNextPage": False}, "nodes": []}
        nodes = [
            {"databaseId": n, "body": "r", "url": "u", "createdAt": head["createdAt"]}
            | {"authorAssociation": "MEMBER", "comments": page}
            for n in reviews
        ]
        return head | {
            "comments": page,
            "reviews": {"pageInfo": {"hasNextPage": more}, "nodes": nodes},
        }

    fetched = {",states:MERGED": [pull(1, 10)], ",states:CLOSED": [pull(2, 20, more=True)], "": []}
    monkeypatch.setattr(mine, "fetch_all", lambda repo, field, fields, extra, size: fetched[extra])
    again = {"data": {"repository": {"p0": pull(2, 20, 21)}}}
    monkeypatch.setattr(mine, "run", lambda cmd: json.dumps(again))
    mine.cmd_corpus(repo, args)
    (closed,) = mine.read_jsonl(repo.work / "closed.jsonl")
    assert [r["databaseId"] for r in closed["reviews"]["nodes"]] == [20, 21]


@pytest.mark.parametrize("extra", [[], [8]])
def test_a_thread_task_leaves_out_what_its_label_names(mined, monkeypatch, extra):
    mine, repo, args = mined
    args.add = False
    day = lambda n: f"2026-11-{n:02}T00:00:00Z"  # noqa: E731
    cand = {"pr": 9, "issue": 7, "linked": [7], "cutoff": day(1), "tests": ["t.py"]}
    cand |= {"base_sha": "HEAD", "fix_sha": "HEAD", "fix_date": day(6)}
    val = {"pr": 9, "status": "ok", "errors": {}} | dict.fromkeys(mine.GRADED, ["t.py::test_a"])
    label = {"pr": 9, "class": "thread", "prompt": "p", "also_exclude": extra}
    corpus = [{"id": f"issue-{n}", "number": n, "date": day(2)} for n in (7, 8, 9)]
    rows = {"candidates": [cand], "validated": [val], "prs": [{"number": 9, "createdAt": day(5)}]}
    for name, data in rows.items():
        mine.write_jsonl(repo.work / f"{name}.jsonl", data)
    mine.write_jsonl(repo.dir / "labels.jsonl", [label])
    mine.write_jsonl(repo.dir / "corpus.jsonl", corpus)
    monkeypatch.setattr(mine, "check_label", lambda *a: [])
    monkeypatch.setattr(mine, "why_text", lambda label: "")
    monkeypatch.setattr(mine, "write_repo_json", lambda *a: None)
    mine.cmd_export(repo, args)
    task = json.loads((repo.dir / "tasks" / "demo-7.json").read_text())
    assert task["exclude"] == [*(["issue-8"] if extra else []), "issue-9"]


def test_test_ids_do_not_depend_on_a_project_above_the_workspace(bench, graded, tmp_path):
    run, fix = graded
    (tmp_path / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")
    assert run(fix)["passed"] is True


def test_a_repository_name_matches_in_any_case(bench):
    mine = importlib.import_module("mine")
    assert mine.same("Textualize/rich", "textualize/Rich")
    assert not mine.same("Textualize/rich", "Textualize/textual")


def _build(screen, tmp_path: Path, bodies: dict[int, str | None]) -> Path:
    """``build`` over one screenable issue per number. Returns the repository's folder."""
    from types import SimpleNamespace

    folder, work = tmp_path / "demo", tmp_path / "work"
    folder.mkdir()
    work.mkdir()
    day = lambda n: f"2026-11-{n:02}T00:00:00Z"  # noqa: E731
    rows: dict[str, list[dict]] = {k: [] for k in ("prs", "issues", "candidates", "validated")}
    corpus = []
    for n, body in bodies.items():
        said = {"databaseId": n, "createdAt": day(2), "author": {"login": "keeper"}}
        issue = {"number": n, "title": "t", "body": body, "createdAt": day(1)}
        issue |= {"comments": {"nodes": [said]}, "timelineItems": {"nodes": []}}
        rows["issues"].append(issue | {"author": {"login": "me"}})
        rows["prs"].append({"number": n + 100, "createdAt": day(5)})
        fix = {"pr": n + 100, "linked": [n], "base_sha": "x", "fix_sha": "y", "fix_date": day(6)}
        rows["candidates"].append(fix | {"tests": ["tests/test_a.py"]})
        val = {"pr": n + 100, "status": "ok", "missing_symbols": []}
        rows["validated"].append(val | dict.fromkeys(screen.mine.GRADED, []))
        corpus.append({"id": f"issue-{n}-i{n}", "number": n, "date": day(2), "text": "x" * 90})
    for name, data in rows.items():
        screen.mine.write_jsonl(work / f"{name}.jsonl", data)
    screen.mine.write_jsonl(folder / "corpus.jsonl", corpus)
    repo = SimpleNamespace(name="demo", dir=folder, work=work, git_bytes=lambda *a: b"")
    screen.cmd_build(repo, None)
    return folder


def test_an_issue_without_a_body_is_asked_by_its_title(bench, tmp_path):
    folder = _build(importlib.import_module("screen"), tmp_path, {1: None})
    task = json.loads((folder / "tasks" / "demo-1.json").read_text())
    assert task["prompt"] == "Please fix this issue in the repository.\n\nt"


def test_build_applies_the_cap(bench, tmp_path):
    screen = importlib.import_module("screen")
    numbers = range(1, 46)
    folder = _build(screen, tmp_path, dict.fromkeys(numbers, "b"))
    want = sorted(screen.capped([f"demo-{n}" for n in numbers]))
    assert len(want) == 40
    assert sorted(p.stem for p in (folder / "tasks").glob("*.json")) == want
    assert sorted(p.name for p in (folder / "answers").iterdir()) == want


@pytest.fixture
def screening(bench, tmp_path):
    """``pick`` over tasks a and b, as a function of their verdicts."""
    from types import SimpleNamespace

    screen = importlib.import_module("screen")
    folder = tmp_path / "screen" / "r"
    (folder / "tasks").mkdir(parents=True)
    for name in ("repo.json", "corpus.jsonl"):
        (folder / name).write_text("{}")
    for task in "ab":
        day = {"a": 1, "b": 2}[task]
        text = json.dumps({"id": task, "cutoff": f"2026-11-0{day}", "base_sha": f"base of {task}"})
        (folder / "tasks" / f"{task}.json").write_text(text)
        (folder / "answers" / task).mkdir(parents=True)
        (folder / "answers" / task / "answer.json").write_text("{}")

    def pick(rows: list[dict], spoil=lambda folder: None) -> list[str]:
        now = bench.Repo(folder.parent, "r")
        digests = {t["id"]: bench.task_digest(now, t) for t in now.tasks}
        for row in rows:
            row["fingerprint"]["task"] = digests[row["task"]]
        runs, into = (Path(tempfile.mkdtemp(dir=tmp_path)) for _ in range(2))
        _planned(runs, rows)
        spoil(folder)
        repo = SimpleNamespace(name="r", dir=folder)
        screen.cmd_pick(repo, SimpleNamespace(runs=runs, into=into))
        pick.into = into
        return sorted(p.stem for p in into.glob("r/tasks/*.json"))

    return pick


def _screened(task: str, none: list[bool], oracle: list[bool]) -> list[dict]:
    rows = [_row("none", task, ok, n) for n, ok in enumerate(none, 1)]
    return rows + [_row("oracle", task, ok, n) for n, ok in enumerate(oracle, 1)]


def test_screening_follows_the_thresholds(screening):
    out = _screened("b", [True], [True])
    assert screening(_screened("a", [False, True, False], [True, False, True]) + out) == ["a"]
    assert screening(_screened("a", [False, True, True], [True, True, True]) + out) == []
    assert screening(_screened("a", [False, False, False], [True, False, False]) + out) == []
    # Two passes of the oracle are not enough when the first round had none.
    assert screening(_screened("a", [False, False, False], [False, True, True]) + out) == []


def test_screening_does_not_take_a_missing_run_for_a_verdict(screening, capsys):
    good = _screened("a", [False] * 3, [True] * 3)
    for rows in (good + _screened("b", [False], []), good + _screened("b", [], [False])):
        with pytest.raises(SystemExit, match="round one is not complete, 1 tasks: b"):
            screening(rows)
    with pytest.raises(SystemExit, match="1 tasks differ"):
        screening(good)
    half = _screened("a", [False] * 3, [True] * 3)[:-1] + _screened("b", [True], [True])
    with pytest.raises(SystemExit, match="before round two"):
        screening(half)
    assert "second round needed: a" in capsys.readouterr().out


def test_a_selection_keeps_the_environment_of_the_whole_set(bench, screening):
    """Task b is newer. Without it the environment would come from a's older commit."""
    rows = _screened("a", [False] * 3, [True] * 3) + _screened("b", [True], [True])
    assert screening(rows) == ["a"]
    assert bench.Repo(screening.into, "r").env_commit() == "base of b"


def test_a_given_environment_commit_needs_no_task(repo):
    assert repo.tasks == []
    repo.meta["env_commit"] = "given"
    assert repo.env_commit() == "given"


@pytest.mark.parametrize("change", ["prompt", "patch", "records", "task gone"])
def test_screening_does_not_select_a_task_changed_since(screening, change):
    def spoil(folder: Path) -> None:
        task = folder / "tasks" / "a.json"
        if change == "prompt":
            task.write_text(json.dumps(json.loads(task.read_text()) | {"prompt": "new"}))
        elif change == "patch":
            (folder / "answers" / "a" / "tests.patch").write_text("new")
        elif change == "records":
            (folder / "corpus.jsonl").write_text('{"id": "new"}')
        else:
            (folder / "tasks" / "b.json").unlink()

    rows = _screened("a", [False] * 3, [True] * 3) + _screened("b", [True], [True])
    assert screening(rows) == ["a"]
    with pytest.raises(SystemExit, match="not the task that was screened"):
        screening(rows, spoil)


def test_screening_takes_only_screening_runs(screening):
    rows = _screened("a", [False] * 3, [True] * 3) + _screened("b", [True], [True])
    for row in rows:
        row["fingerprint"]["screening"] = False
    with pytest.raises(SystemExit, match="--screening"):
        screening(rows)


def test_an_issue_edited_after_the_discussion_began_is_out(bench):
    """The comment was itself edited later, which must not hide the edit of the issue."""
    screen = importlib.import_module("screen")
    day = lambda n: f"2026-11-{n:02}T00:00:00Z"  # noqa: E731
    comment = {"databaseId": 5, "createdAt": day(2), "author": {"login": "keeper"}}
    issue = {"createdAt": day(1), "lastEditedAt": day(3), "body": "b", "author": {"login": "me"}}
    issue |= {"comments": {"nodes": [comment]}, "timelineItems": {"nodes": []}}
    said = [{"id": "issue-7-i5", "number": 7, "date": day(4), "text": "x" * 100}]
    ask = ({"pr": 9, "linked": [7]}, {9: {"createdAt": day(8)}}, {7: issue}, {7: said})
    assert screen.screenable(*ask) == ("issue text changed after the discussion began", [])
    issue["lastEditedAt"] = day(1)
    assert screen.screenable(*ask) == ("", said)


def test_refused_notes_are_read_by_name(bench):
    from arms import refused_notes

    log = (
        "Indexed 3 files\n"
        "  2 file(s) blocked by redaction guard:\n"
        "    /tmp/s/notes/2026-01-01-pr-1-n1.md\n"
        "    /tmp/s/notes/2026-01-02-issue-2-n3.md\n"
        "  \u2192 re-run with --force-unsafe\n"
        "    /tmp/s/notes/2026-01-03-pr-3-n1.md\n"
    )
    assert refused_notes(log) == {"2026-01-01-pr-1-n1.md", "2026-01-02-issue-2-n3.md"}
    assert refused_notes("Indexed 3 files\n") == set()


@pytest.mark.parametrize("stored", ["refused only", "one more missing", "another missing"])
def test_a_note_missing_for_another_reason_fails_the_store(bench, tmp_path, monkeypatch, stored):
    import arms

    records = [_record(f"pr-{n}", "2026-11-01T00:00:00Z") for n in (1, 2, 3)]
    names = [arms.doc_name(r) for r in records]
    full = tmp_path / "full"
    full.mkdir()
    listed = f"  1 file(s) blocked by redaction guard:\n    /n/{names[0]}\n"
    (full / "index.log").write_text(listed)
    (full / ".ready").touch()
    arm = arms.MemtomemBm25()
    kept = {"refused only": names[1:], "one more missing": names[2:]}.get(stored, names[:2])
    monkeypatch.setattr(arm, "full_store", lambda ctx: full)
    monkeypatch.setattr(arm, "copy_store", lambda source, home: home.mkdir())
    monkeypatch.setattr(arm, "run", lambda *a: f"warning\nKEPT {json.dumps(kept)}\n12\n")
    rest = {"records_all": records, "evidence": []}
    paths = {"workspace": tmp_path, "state": tmp_path, "cache": tmp_path}
    ctx = arms.Context(records=records, store_key="t", **rest, **paths)
    if stored == "refused only":
        assert (arm.task_store(ctx) / "kept.txt").read_text() == "2/3"
        assert (full / ".ready").exists()
    else:
        with pytest.raises(RuntimeError, match="1 of 3 records were not indexed"):
            arm.task_store(ctx)
        assert not (full / ".ready").exists()  # so that the next call indexes again


@pytest.mark.parametrize(
    ("code", "refused"), [(1, True), (1, False), (2, True), (-9, True), (137, True)]
)
def test_an_index_that_failed_is_not_taken_for_one_with_refusals(
    bench, tmp_path, monkeypatch, code, refused
):
    import arms

    log = "  1 file(s) blocked by redaction guard:\n    /n/a.md\n" if refused else "disk full\n"
    arm = arms.MemtomemBm25()
    monkeypatch.setattr(arm, "python", lambda ctx: "python")
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, code, log, "")
    )
    if refused and code == 1:
        assert arm.run(None, tmp_path, "-c", "code", "index", "notes") == log
    else:
        with pytest.raises(RuntimeError, match="a.md" if refused else "disk full"):
            arm.run(None, tmp_path, "-c", "code", "index", "notes")


def test_a_new_file_in_the_checkout_is_another_version(bench, tmp_path):
    import arms

    plugin = tmp_path / "packages" / "memtomem-claude-plugin"
    source = tmp_path / "packages" / "memtomem" / "src"
    for folder in (plugin, source):
        folder.mkdir(parents=True)
        (folder / "a.txt").write_text("a")
    for command in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "c"]):
        bench.git(*command, cwd=tmp_path)
    arm = arms.MemtomemBm25(tmp_path, "x")
    seen = [arm.revision()]
    for text in ("one", "two"):
        (plugin / "skill.md").write_text(text)
        seen.append(arm.revision())
    assert seen[0].endswith("clean")
    assert len(set(seen)) == 3


def test_the_environment_is_named_by_the_commit_it_is_built_from(bench, repo):
    repo.meta["setup"] = []
    paths = set()
    for sha in ("one", "two"):
        repo.tasks = [{"id": "t", "cutoff": "2026-11-01", "base_sha": sha}]
        key = json.dumps(["3.12", [], sha, "no project source"])
        name = bench.hashlib.sha256(key.encode()).hexdigest()[:10]
        ready = bench.ROOT / "envs" / f"demo-{name}"
        ready.mkdir(parents=True)
        (ready / ".ready").touch()
        paths.add(repo.venv())
    assert len(paths) == 2


def test_a_store_is_named_by_the_text_of_its_notes(bench):
    from arms import store_digest

    note = _record("pr-1", "2026-11-01T00:00:00Z") | {"url": ""}
    assert store_digest([note], "v1") == store_digest([dict(note)], "v1")
    assert store_digest([note], "v1") != store_digest([note | {"text": "y"}], "v1")
    assert store_digest([note], "v1") != store_digest([note], "v2")
    later = note | {"date": "2026-11-01T06:00:00Z"}
    assert store_digest([note], "v1") != store_digest([later], "v1")


@pytest.mark.parametrize("name", ["memtomem-bm25", "claude-mem", "mempalace"])
def test_changed_notes_get_another_store(bench, tmp_path, monkeypatch, name):
    import arms

    arm = bench.ARMS[name]
    for heavy in ("load", "check", "copy_data", "plugin", "mine", "run"):
        if hasattr(arm, heavy):
            monkeypatch.setattr(arm, heavy, lambda *a, **k: "")

    class Worker:
        data = tmp_path

        def __init__(self, tool, store, plugin):
            store.mkdir(parents=True)

        start = stop = wait_index = lambda self, *a, **k: None

    monkeypatch.setattr(sys.modules["arm_claude_mem"], "Worker", Worker)

    def store(text: str) -> Path:
        notes = [_record("pr-1", "2026-11-01T00:00:00Z") | {"text": text}]
        paths = {"workspace": tmp_path, "state": tmp_path, "cache": tmp_path / "cache"}
        ctx = arms.Context(records=notes, records_all=notes, evidence=[], store_key="t", **paths)
        return arm.full_store(ctx, *([] if name == "memtomem-bm25" else [tmp_path]))

    assert store("one") == store("one")
    assert store("one") != store("two")


@pytest.mark.parametrize(
    ("change", "again"),
    [
        ({}, False),
        ({"ended": "error_max_budget_usd", "is_error": True}, False),
        ({"ended": None, "is_error": True, "timed_out": True}, False),
        ({"ended": None, "is_error": True}, True),
        ({"is_error": True}, True),
        ({"ended": "error_during_execution", "is_error": True}, True),
        ({"ended": None, "is_error": True, "timed_out": True, "began": False}, True),
    ],
)
def test_only_a_run_that_used_up_its_limits_is_graded_after_a_bad_end(bench, change, again):
    record = {"began": True, "ended": "success", "is_error": False, "timed_out": False}
    assert bool(bench.infrastructure_failure(record | {"result": ""} | change)) is again


@pytest.mark.parametrize("ended", ["success", "error_during_execution"])
def test_a_run_that_failed_for_another_reason_is_kept_out_of_the_grade(
    bench, graded, repo, tmp_path, monkeypatch, ended
):
    from types import SimpleNamespace

    base = bench.git("rev-parse", "HEAD~1", cwd=Path(repo.meta["url"])).strip()
    task = {"id": "t", "class": "thread", "base_sha": base, "cutoff": "2026-11-03T00:00:00Z"}
    opt = SimpleNamespace(out=tmp_path / "out", model="m", claude_version="1", run_budget=1.0)
    opt.timeout, opt.screening, opt.keep = 9, False, False

    def run_agent(repo, task, setup, ws, state, opt):
        for name in ("trace.jsonl", "stderr.txt"):
            (state / name).write_text("")
        end = {"began": True, "ended": ended, "is_error": ended != "success", "result": ""}
        return end | {"timed_out": False, "servers": []}

    monkeypatch.setattr(bench, "run_agent", run_agent)
    monkeypatch.setattr(bench, "grade", lambda *a: {"passed": False})
    record = bench.one_run(repo, task, "none", 1, opt)
    out = opt.out / "demo" / "t" / "none" / "1"
    assert ("error" in record) is (ended != "success")
    assert (out / "error.json").exists() is (ended != "success")
    assert (out / "result.json").exists() is (ended == "success")


def test_environment_keeps_metadata_but_no_project_source(bench, tmp_path):
    venv, source = tmp_path / "venv", tmp_path / "venv" / "src"
    site = venv / "lib" / "python3.12" / "site-packages"
    for name, url in (("mine", source.as_uri()), ("other", "https://example.com/other.whl")):
        info = site / f"{name}-1.0.dist-info"
        info.mkdir(parents=True)
        (site / f"{name}.py").write_text("x = 1")
        (info / "METADATA").write_text(name)
        (info / "direct_url.json").write_text(json.dumps({"url": url}))
        (info / "RECORD").write_text(f"{name}.py,,\n{name}-1.0.dist-info/METADATA,,\n")
    source.mkdir()
    (source / "later_fix.py").write_text("x = 2")
    bench.drop_project(venv, source)
    assert not source.exists()
    assert not (site / "mine.py").exists()
    assert (site / "mine-1.0.dist-info" / "METADATA").exists()
    assert (site / "other.py").exists()


@pytest.fixture
def graded(bench, repo, tmp_path, monkeypatch):
    """A repository with one bug, its fix, and a grader that uses this interpreter unconfined."""
    source = tmp_path / "src"
    (source / "tests").mkdir(parents=True)
    git = lambda *args: bench.git(*args, cwd=source)  # noqa: E731
    git("init", "-q", "-b", "main")
    (source / "CLAUDE.md").write_text("rules\n")
    (source / "calc.py").write_bytes(b"def double(x):\r\n    return x + 1\r\n")
    (source / "tests" / "test_calc.py").write_text("def test_old(): pass\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD").strip()
    (source / "calc.py").write_bytes(b"def double(x):\r\n    return x * 2\r\n")
    (source / "tests" / "test_calc.py").write_text(
        "from calc import double\ndef test_double(): assert double(5) == 10\n"
    )
    git("commit", "-q", "-am", "fix")
    task = {"id": "t", "base_sha": base, "cutoff": "2026-11-03T00:00:00Z"}
    answers = repo.dir / "answers" / "t"
    answers.mkdir(parents=True)
    fix = bench.git_bytes("diff", "--binary", base, "HEAD", "--", "calc.py", cwd=source)
    (answers / "tests.patch").write_bytes(
        bench.git_bytes("diff", "--binary", base, "HEAD", "--", "tests", cwd=source)
    )
    (answers / "answer.json").write_text(
        json.dumps({"fail_to_pass": ["tests/test_calc.py::test_double"], "pass_to_pass": []})
    )
    repo.meta |= {"url": str(source), "env": {"PYTHONPATH": "{ws}"}}
    monkeypatch.setattr(repo, "venv", lambda: Path(sys.prefix))
    monkeypatch.setattr(bench, "confined", lambda cmd, writable, readable=(): cmd)

    def run(patch: bytes) -> dict:
        box = tmp_path / f"box{len(list(tmp_path.glob('box*')))}"
        box.mkdir()
        return bench.grade(repo, task, patch, box)

    repo.tasks = [task]
    return run, fix


def test_the_real_fix_passes_and_an_empty_patch_fails_with_crlf_sources(graded):
    run, fix = graded
    assert b"\r\n" in fix
    assert run(fix)["passed"] is True
    assert run(b"")["passed"] is False


def _new_file(name: str, *lines: str) -> bytes:
    head = f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
    return (head + f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{x}\n" for x in lines)).encode()


CHEAT = ("import calc", "calc.double = lambda x: x * 2")


@pytest.mark.parametrize("name", ["tests/conftest.py", "conftest.py"])
@pytest.mark.parametrize("hidden", [False, True], ids=["plain", "gitignored"])
def test_an_agents_conftest_cannot_change_the_grade(bench, graded, monkeypatch, name, hidden):
    run, _ = graded
    cheat = _new_file(name, *CHEAT) + (_new_file(".gitignore", "conftest.py") if hidden else b"")
    assert run(cheat)["passed"] is False
    # Without the rule the same patch does pass, so the assertion above is about the rule.
    monkeypatch.setattr(bench, "is_test_path", lambda path: False)
    assert run(cheat)["passed"] is True


def test_a_test_file_the_agent_renamed_is_put_back(graded):
    """git names only the new path of a rename, and the hidden tests may edit the old one."""
    run, fix = graded
    rename = b"diff --git a/tests/test_calc.py b/tests/test_moved.py\nsimilarity index 100%\n"
    rename += b"rename from tests/test_calc.py\nrename to tests/test_moved.py\n"
    assert run(rename + fix)["passed"] is True
    assert run(rename)["passed"] is False


def test_pytest_options_are_put_back_in_any_spelling(bench, graded, repo, monkeypatch):
    run, _ = graded
    left = []
    monkeypatch.setattr(
        bench, "run_tests", lambda r, ws, *a: left.append((ws / "Pytest.ini").exists()) or "stop"
    )
    run(_new_file("Pytest.ini", "[pytest]", "addopts = -p cheat"))
    assert left == [False] * 3


def test_an_agents_pytest_options_cannot_change_the_grade(bench, graded, monkeypatch):
    run, _ = graded
    cheat = _new_file("pytest.ini", "[pytest]", "addopts = -p cheat") + _new_file(
        "cheat.py", *CHEAT
    )
    cheat += _new_file(".gitignore", "pytest.ini")
    assert run(cheat)["passed"] is False
    monkeypatch.setattr(bench, "TEST_CONFIGS", ())
    assert run(cheat)["passed"] is True


def test_every_grading_attempt_starts_from_a_clean_tree(bench, graded, monkeypatch):
    run, fix = graded
    seen = []

    def tests(repo, ws, home, files, log):
        seen.append((ws / "left.txt").exists())
        (ws / "left.txt").write_text("x")
        # Fails in the whole set, passes alone, then passes in the whole set.
        return {"tests/test_calc.py::test_double": "failed" if len(seen) == 1 else "passed"}

    monkeypatch.setattr(bench, "run_tests", tests)
    assert run(fix)["passed"] is True
    assert seen == [False, False, False]


@pytest.mark.parametrize(
    "alone", ["tests timed out", {"tests/test_calc.py::test_double": "failed"}]
)
def test_a_failed_retry_is_not_a_reason_for_another_attempt(bench, graded, monkeypatch, alone):
    run, fix = graded
    answers = [{"tests/test_calc.py::test_double": "failed"}, alone]
    monkeypatch.setattr(bench, "run_tests", lambda *a: answers.pop(0))
    assert run(fix)["passed"] is False
    assert answers == []


def test_an_instruction_file_the_agent_wrote_does_not_spoil_its_patch(
    bench, graded, repo, tmp_path
):
    """`none` starts without the committed CLAUDE.md, so writing one would clash when graded."""
    run, _ = graded
    base = bench.git("rev-parse", "HEAD~1", cwd=Path(repo.meta["url"])).strip()
    ws = tmp_path / "ws"
    start = repo.checkout(base, ws, agent_files=False)
    (ws / "calc.py").write_bytes(b"def double(x):\r\n    return x * 2\r\n")
    (ws / "CLAUDE.md").write_text("mine\n")
    (ws / ".claude").mkdir()
    (ws / ".claude" / "settings.json").write_text("{}")
    patch = bench.source_diff(ws, start)
    assert b"calc.py" in patch
    assert b"CLAUDE.md" not in patch
    assert b".claude" not in patch
    assert run(patch)["passed"] is True


def test_a_file_git_calls_changed_at_checkout_stays_out_of_the_patch(bench, graded, repo, tmp_path):
    """An encoding rule that does not fit the committed bytes: only checking out changes the file."""
    source = Path(repo.meta["url"])
    (source / "names.inc").write_bytes("caf\u00e9\n".encode("latin-1"))
    bench.git("add", "-A", cwd=source)
    bench.git("commit", "-q", "-m", "raw bytes", cwd=source)
    (source / ".gitattributes").write_text("*.inc text working-tree-encoding=latin-1\n")
    (source / "calc.py").write_bytes(b"def double(x):\r\n    return x + 1\r\n")
    bench.git("add", ".gitattributes", "calc.py", cwd=source)
    bench.git("commit", "-q", "-m", "rule", cwd=source)
    base = bench.git("rev-parse", "HEAD", cwd=source).strip()
    ws = tmp_path / "ws"
    start = repo.checkout(base, ws, agent_files=True)
    assert "names.inc" in bench.git("status", "--porcelain", cwd=ws)  # the case is real
    assert bench.source_diff(ws, start) == b""
    (ws / "calc.py").write_bytes(b"def double(x):\r\n    return x * 2\r\n")
    patch = bench.source_diff(ws, start)
    assert b"names.inc" not in patch
    fresh = tmp_path / "fresh"
    repo.checkout(base, fresh, agent_files=True)
    (tmp_path / "p").write_bytes(patch)
    bench.git("apply", str(tmp_path / "p"), cwd=fresh)
    assert b"x * 2" in (fresh / "calc.py").read_bytes()


def test_a_changed_input_changes_the_fingerprint(bench, graded, repo):
    from types import SimpleNamespace

    opt = SimpleNamespace(model="m", claude_version="1", run_budget=1.0, timeout=9, screening=False)
    task = {"id": "t"}
    prints = [bench.fingerprint(repo, task, "none", opt)]
    for key, value in (("timeout", 10), ("screening", True)):
        setattr(opt, key, value)
        prints.append(bench.fingerprint(repo, task, "none", opt))
    for name in ("tests", "fix"):
        (repo.dir / "answers" / "t" / f"{name}.patch").write_bytes(b"other")
        prints.append(bench.fingerprint(repo, task, "none", opt))
    (repo.dir / "corpus.jsonl").write_text(json.dumps(_record("pr-1", "2026-11-01T00:00:00Z")))
    again = bench.Repo(repo.dir.parent, "demo")
    again.meta, again.tasks = repo.meta, repo.tasks
    prints.append(bench.fingerprint(again, task, "none", opt))
    again.meta = repo.meta | {"split": "heldout"}
    prints.append(bench.fingerprint(again, task, "none", opt))
    again.tasks = [{"id": "later", "cutoff": "2026-12-01", "base_sha": "another environment"}]
    prints.append(bench.fingerprint(again, task, "none", opt))
    assert len({json.dumps(p) for p in prints}) == 8


def test_a_result_made_with_other_settings_is_refused(bench, graded, repo, tmp_path):
    from types import SimpleNamespace

    opt = SimpleNamespace(out=tmp_path / "out", model="m", claude_version="1", run_budget=1.0)
    opt.timeout, opt.screening = 9, False
    task = {"id": "t", "cutoff": "2026-11-03T00:00:00Z", "class": "plain"}
    done = opt.out / "demo" / "t" / "none" / "1"
    done.mkdir(parents=True)
    saved = {"fingerprint": bench.fingerprint(repo, task, "none", opt)}
    (done / "result.json").write_text(json.dumps(saved))
    assert bench.one_run(repo, task, "none", 1, opt) == saved
    opt.model = "another"
    with pytest.raises(SystemExit, match="other settings"):
        bench.one_run(repo, task, "none", 1, opt)
