"""Offline checks of ``tools/memory-bench``: cutoffs, sandbox settings, grading, statistics.

No model is called. The runs that need one are described in the tool's README.
"""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[3] / "tools" / "memory-bench"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the bench is POSIX-only")


@pytest.fixture
def bench(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(TOOL))
    monkeypatch.setenv("MEMBENCH_ROOT", str(tmp_path / "root"))
    names = ("arms", "bench", "report")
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
    settings = bench.agent_settings(Setup(), tmp_path / "ws", tmp_path / "scratch", data)
    sandbox = settings["sandbox"]
    assert sandbox["network"]["allowedDomains"] == []
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["failIfUnavailable"] is True
    assert {str(Path.home()), str(data.resolve())} <= set(sandbox["filesystem"]["denyRead"])
    assert str(data) not in sandbox["filesystem"]["allowRead"]
    assert {"WebFetch", "WebSearch"} <= set(settings["permissions"]["deny"])


def test_servers_do_not_inherit_the_workspace_import_path(bench, tmp_path):
    (tmp_path / "memtomem.py").write_text("raise SystemExit('the workspace copy was imported')")
    servers = {"mem": {"command": sys.executable, "env": {"KEEP": "1", "RT": "own"}}}
    test_env = {"PYTHONPATH": str(tmp_path), "RT": "{home}/rt"}
    bench.shield_servers(servers, test_env)
    assert servers["mem"]["env"] == {"KEEP": "1", "RT": "own", "PYTHONPATH": ""}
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


def _row(arm: str, task: str, passed: bool) -> dict:
    return {"arm": arm, "task": task, "repo": "r", "grade": {"passed": passed}, "tool_calls": {}}


def test_report_pairs_arms_by_task_and_ignores_unshared_tasks(bench):
    report = importlib.import_module("report")
    rows = [_row("none", t, False) for t in "abc"] + [_row("mem", t, t != "c") for t in "abc"]
    rows.append(_row("mem", "only-mem", True))
    summary = report.summarize(rows, "none")
    assert summary["tasks"] == 3
    assert summary["arms"]["mem"]["pass_rate_diff"] == pytest.approx(2 / 3)
    low, high = summary["arms"]["mem"]["pass_rate_diff_ci"]
    assert low == 0.0
    assert high == 1.0


def test_report_weighs_tasks_equally_when_trials_differ(bench):
    report = importlib.import_module("report")
    rows = [_row("none", "a", True)] * 3 + [_row("none", "b", False)]
    assert report.summarize(rows, "none")["arms"]["none"]["pass_rate"] == 0.5
