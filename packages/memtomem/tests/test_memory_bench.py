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
    settings = bench.agent_settings(Setup(), tmp_path / "ws", tmp_path / "scratch", data, venv)
    sandbox = settings["sandbox"]
    assert sandbox["network"]["allowedDomains"] == []
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["failIfUnavailable"] is True
    assert {str(Path.home()), str(data.resolve())} <= set(sandbox["filesystem"]["denyRead"])
    assert str(data) not in sandbox["filesystem"]["allowRead"]
    assert {"WebFetch", "WebSearch"} <= set(settings["permissions"]["deny"])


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
            wrapped = bench.confined_server(ask, [own], tmp_path)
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

    return run, fix


def test_the_real_fix_passes_and_an_empty_patch_fails_with_crlf_sources(graded):
    run, fix = graded
    assert b"\r\n" in fix
    assert run(fix)["passed"] is True
    assert run(b"")["passed"] is False


def test_an_agents_conftest_cannot_change_the_grade(bench, graded, monkeypatch):
    run, _ = graded
    cheat = (
        b"diff --git a/tests/conftest.py b/tests/conftest.py\nnew file mode 100644\n"
        b"--- /dev/null\n+++ b/tests/conftest.py\n@@ -0,0 +1,2 @@\n"
        b"+import calc\n+calc.double = lambda x: x * 2\n"
    )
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


def test_a_result_made_with_other_settings_is_refused(bench, graded, repo, tmp_path):
    from types import SimpleNamespace

    opt = SimpleNamespace(out=tmp_path / "out", model="m", claude_version="1", run_budget=1.0)
    task = {"id": "t", "cutoff": "2026-11-03T00:00:00Z", "class": "plain"}
    done = opt.out / "demo" / "t" / "none" / "1"
    done.mkdir(parents=True)
    saved = {"fingerprint": bench.fingerprint(repo, task, "none", opt)}
    (done / "result.json").write_text(json.dumps(saved))
    assert bench.one_run(repo, [], task, "none", 1, opt) == saved
    opt.model = "another"
    with pytest.raises(SystemExit, match="other settings"):
        bench.one_run(repo, [], task, "none", 1, opt)
