#!/usr/bin/env python3
"""Does a memory tool make a coding agent pass more hidden tests? One command answers.

    python3 tools/memory-bench/bench.py run --data <data root> --arms none,memtomem --budget 5

Each run rebuilds a real repository at a past commit, gives a headless Claude Code one task and
one memory arm, takes the resulting diff, and runs the tests that came with the real fix in a
separate copy. Standard library only; needs ``git``, ``uv`` and a signed-in ``claude``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from arm_claude_mem import ClaudeMem
from arm_mempalace import MemPalace
from arms import AGENT_FILES, ARMS, Context, Setup, add_variant

ARMS |= {arm.name: arm for arm in (ClaudeMem(), MemPalace())}

BUILTIN_TOOLS = "Bash,Read,Edit,Write,ToolSearch,Skill"
TIMEOUT_S = 3600  # a stuck run, not a slow machine; --run-budget is the real limit
TEST_TIMEOUT_S = 900
# Outside HOME, because the agent's sandbox denies all of HOME.
ROOT = Path(os.environ.get("MEMBENCH_ROOT", Path(tempfile.gettempdir()).anchor + "tmp/membench"))
ROOT = ROOT.resolve()
GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=bench"]
GIT += ["-c", "user.email=bench@localhost", "-c", "commit.gpgsign=false"]


def git(*args: str, cwd: Path, **kwargs) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    done = subprocess.run(
        [*GIT, *args], cwd=cwd, env=env, capture_output=True, text=True, errors="replace", **kwargs
    )
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {done.stderr.strip()[-800:]}")
    return done.stdout


# ── data ──────────────────────────────────────────────────────────────


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_jsonl(path: Path) -> list[dict]:
    # Not splitlines(): it also breaks on U+2028, which a JSON string may hold raw.
    return [json.loads(x) for x in path.read_text(encoding="utf-8").split("\n") if x.strip()]


class Repo:
    def __init__(self, data: Path, name: str) -> None:
        self.dir = data / name
        self.name = name
        self.meta = load_json(self.dir / "repo.json")
        self.corpus = load_jsonl(self.dir / "corpus.jsonl")
        self.tasks = [load_json(p) for p in sorted((self.dir / "tasks").glob("*.json"))]
        self.lock = threading.RLock()  # venv() checks out a workspace, which needs mirror()

    def answer(self, task_id: str) -> dict:
        return load_json(self.dir / "answers" / task_id / "answer.json")

    def visible(self, task: dict) -> list[dict]:
        hidden = set(task.get("exclude", []))
        return [r for r in self.corpus if r["date"] < task["cutoff"] and r["id"] not in hidden]

    def mirror(self) -> Path:
        """A bare clone holding every base and fix commit, never shown to the agent."""
        path = ROOT / "mirrors" / f"{self.name}.git"
        with self.lock:
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                part = path.with_suffix(".partial")
                shutil.rmtree(part, ignore_errors=True)
                source = self.meta["url"]
                git("clone", "-q", "--bare", source, str(part), cwd=path.parent)
                part.rename(path)
        return path

    def venv(self) -> Path:
        """One test environment per repository, built from repo.json ``setup``."""
        text = json.dumps([self.meta["python"], self.meta["setup"]])
        key = hashlib.sha256(text.encode()).hexdigest()[:10]
        path = ROOT / "envs" / f"{self.name}-{key}"
        with self.lock:
            if not (path / ".ready").exists():
                shutil.rmtree(path, ignore_errors=True)
                env = {**os.environ, "UV_PYTHON_INSTALL_DIR": str(ROOT / "python")}
                env["UV_PYTHON_PREFERENCE"] = "only-managed"
                cmd = ["uv", "venv", "-q", "-p", self.meta["python"], str(path)]
                subprocess.run(cmd, check=True, env=env)
                newest = max(self.tasks, key=lambda t: t["cutoff"])
                source = path / "src"
                self.checkout(newest["base_sha"], source, agent_files=True)
                env["UV_PROJECT_ENVIRONMENT"] = str(path)
                env |= {"VIRTUAL_ENV": str(path), "PATH": f"{path}/bin:{os.environ['PATH']}"}
                for command in self.meta["setup"]:
                    subprocess.run(command, shell=True, check=True, cwd=source, env=env)
                (path / ".ready").touch()
        return path

    def test_env(self, workspace: Path, home: Path) -> dict[str, str]:
        venv = self.venv()
        env = {
            "HOME": str(home),
            "TMPDIR": str(home),
            "PATH": f"{venv}/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "VIRTUAL_ENV": str(venv),
            "LANG": "en_US.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key, value in self.meta.get("env", {}).items():
            env[key] = value.replace("{ws}", str(workspace)).replace("{home}", str(home))
        return env

    def checkout(self, sha: str, target: Path, *, agent_files: bool) -> str:
        """A repository holding only ``sha`` and its ancestors. Returns the starting commit."""
        target.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=target)
        git("fetch", "-q", "--no-tags", str(self.mirror()), sha, cwd=target)
        git("reset", "-q", "--hard", "FETCH_HEAD", cwd=target)
        (target / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
        if not agent_files:
            tracked = git("ls-files", "--", *AGENT_FILES, cwd=target).split("\n")
            if any(tracked):
                git("rm", "-r", "-q", "--ignore-unmatch", "--", *AGENT_FILES, cwd=target)
                git("commit", "-q", "-m", "chore: drop agent files", cwd=target)
        return git("rev-parse", "HEAD", cwd=target).strip()


# ── agent ─────────────────────────────────────────────────────────────


def agent_settings(setup: Setup, workspace: Path, scratch: Path, data: Path) -> dict:
    home = str(Path.home())
    shared_tmp = str(Path(tempfile.gettempdir()).resolve())
    # Real paths only: denying the /tmp symlink also blocks a file the shell tool itself writes,
    # and every command then reports exit code 1.
    deny = {home, str(data.resolve()), str(ROOT), shared_tmp, str(Path("/tmp").resolve())}
    allow = [workspace, scratch, ROOT / "envs", ROOT / "python", *setup.readable]
    settings = {
        "autoMemoryEnabled": False,
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": []},
            "filesystem": {
                "denyRead": sorted(deny),
                "allowRead": [str(p) for p in allow],
                "allowWrite": [str(workspace), str(scratch)],
            },
        },
        "permissions": {
            "deny": [f"Read(/{home}/**)", f"Read(/{data.resolve()}/**)", "WebFetch", "WebSearch"],
            "allow": ["Read", "Edit", "Write", "Bash", "ToolSearch", *setup.allowed],
        },
    }
    for key, value in setup.settings.items():
        settings[key] = value
    return settings


def shield_servers(servers: dict, test_env: dict) -> None:
    """Blank the repository's test variables for MCP servers, which inherit the agent's environment.

    A PYTHONPATH into the workspace made memtomem's server import the task's old copy of itself.
    """
    for server in servers.values():
        for key in test_env:
            server.setdefault("env", {}).setdefault(key, "")


def run_agent(repo: Repo, task: dict, setup: Setup, ws: Path, state: Path, opt) -> dict:
    scratch = state / "tmp"
    scratch.mkdir()
    settings = state / "settings.json"
    settings.write_text(json.dumps(agent_settings(setup, ws, scratch, opt.data)))
    mcp = state / "mcp.json"
    shield_servers(setup.mcp, repo.meta.get("env", {}))
    mcp.write_text(json.dumps({"mcpServers": setup.mcp}))
    cmd = [opt.claude, "-p", setup.prompt_prefix + task["prompt"], "--model", opt.model]
    cmd += ["--setting-sources", "project", "--settings", str(settings)]
    cmd += ["--strict-mcp-config", "--mcp-config", str(mcp), "--tools", BUILTIN_TOOLS]
    cmd += ["--permission-mode", "dontAsk", "--output-format", "stream-json", "--verbose"]
    cmd += ["--no-session-persistence", "--max-budget-usd", str(opt.run_budget)]
    if note := "\n".join(x for x in (repo.meta.get("agent_note"), setup.system_append) if x):
        cmd += ["--append-system-prompt", note]
    for plugin in setup.plugin_dirs:
        cmd += ["--plugin-dir", str(plugin)]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "MEMTOMEM"))}
    for key in ("CLAUDE_CODE_OAUTH_TOKEN",):
        if key in os.environ:
            env[key] = os.environ[key]
    tests = repo.test_env(ws, scratch)
    env |= {k: v for k, v in tests.items() if k not in ("HOME", "PATH")}
    env["TMPDIR"] = env["CLAUDE_CODE_TMPDIR"] = str(scratch)
    env["GIT_CONFIG_GLOBAL"] = env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["XDG_CONFIG_HOME"] = str(scratch)
    env["MCP_TIMEOUT"] = "180000"  # a loaded machine starts servers slowly
    # macOS /usr/bin/git is a shim that writes a cache the sandbox forbids; use the real one.
    clt = "/Library/Developer/CommandLineTools/usr/bin"
    env["PATH"] = f"{tests['VIRTUAL_ENV']}/bin:{clt}:{os.environ['PATH']}"
    trace = state / "trace.jsonl"
    started = time.monotonic()
    with trace.open("wb") as out, (state / "stderr.txt").open("wb") as err:
        proc = subprocess.Popen(
            cmd,
            cwd=ws,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            start_new_session=True,
        )
        family: dict[int, str] = {}
        timed_out = False
        try:
            while proc.poll() is None:
                family |= descendants(proc.pid)
                if time.monotonic() - started > opt.timeout:
                    timed_out = True
                    break
                time.sleep(1)
        finally:
            stop(proc, family)
    result = read_trace(trace)
    result |= {"wall_s": round(time.monotonic() - started, 1), "timed_out": timed_out}
    return result


def processes() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, start time)."""
    listing = subprocess.run(
        ["ps", "-Ao", "pid=,ppid=,lstart="], capture_output=True, text=True, check=True
    )
    rows = (line.split(None, 2) for line in listing.stdout.splitlines())
    return {int(row[0]): (int(row[1]), row[2].strip()) for row in rows if len(row) == 3}


def descendants(root: int) -> dict[int, str]:
    table = processes()
    found, frontier = {}, {root}
    while frontier:
        frontier = {pid for pid, (parent, _) in table.items() if parent in frontier} - set(found)
        found |= {pid: table[pid][1] for pid in frontier}
    return found


def stop(proc: subprocess.Popen, family: dict[int, str]) -> None:
    """Kill the agent and everything it started, including a test run it left behind.

    The shell tool's children sit in process groups of their own. The start time is compared so
    that a reused pid is never killed.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()
    table = processes()
    for pid, begun in family.items():
        if pid in table and table[pid][1] == begun:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def read_trace(path: Path) -> dict:
    """Tokens, cost and tool use from a stream-json trace."""
    calls: dict[str, int] = {}
    final: dict = {}
    servers: list = []
    tokens = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    for line in path.read_text(encoding="utf-8", errors="replace").split("\n"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            servers = event.get("mcp_servers", [])
        elif kind == "assistant":
            for block in event["message"].get("content", []):
                if block.get("type") == "tool_use":
                    calls[block["name"]] = calls.get(block["name"], 0) + 1
        elif kind == "result":
            final = event
    for usage in (final.get("modelUsage") or {}).values():
        tokens["input"] += usage.get("inputTokens", 0)
        tokens["cache_write"] += usage.get("cacheCreationInputTokens", 0)
        tokens["cache_read"] += usage.get("cacheReadInputTokens", 0)
        tokens["output"] += usage.get("outputTokens", 0)
    return {
        "ended": final.get("subtype"),
        "is_error": final.get("is_error", True),
        "result": str(final.get("result", ""))[:2000],
        "cost_usd": final.get("total_cost_usd"),
        "api_s": round(final.get("duration_api_ms", 0) / 1000, 1),
        "turns": final.get("num_turns"),
        "tokens": tokens,
        "tool_calls": calls,
        "servers": servers,
    }


# ── grading ───────────────────────────────────────────────────────────


def confined(cmd: list[str], writable: list[Path]) -> list[str]:
    """No network and no reads of HOME while the agent's code runs under the tests."""
    if sys.platform == "darwin":
        rules = "(version 1)(allow default)(deny network-outbound (remote ip))"
        rules += '(deny file-write*)(allow file-write* (literal "/dev/null")'
        rules += "".join(f'(subpath "{p.resolve()}")' for p in writable) + ")"
        rules += '(allow network-outbound (remote ip "localhost:*"))'
        rules += f'(deny file-read-data (subpath "{Path.home()}"))'
        return ["/usr/bin/sandbox-exec", "-p", rules, *cmd]
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SystemExit("bubblewrap (bwrap) is needed to grade on Linux")
    args = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-net"]
    args += ["--tmpfs", str(Path.home())]
    for path in writable:
        args += ["--bind", str(path), str(path)]
    return [*args, *cmd]


def grade(repo: Repo, task: dict, patch: str, box: Path) -> dict:
    """Apply the agent's diff, lay the real fix's test files over it, run the named tests."""
    answer = repo.answer(task["id"])
    ws = box / "grade"
    repo.checkout(task["base_sha"], ws, agent_files=True)
    if patch.strip():
        file = box / "agent.patch"
        file.write_text(patch, encoding="utf-8", errors="surrogateescape")
        try:
            git("apply", "--whitespace=nowarn", str(file), cwd=ws)
        except RuntimeError as exc:
            return {"passed": False, "why": f"patch did not apply: {exc}"}
    git("fetch", "-q", "--no-tags", str(repo.mirror()), answer["fix_sha"], cwd=ws)
    git("checkout", "-q", "FETCH_HEAD", "--", *answer["test_files"], cwd=ws)
    wanted = [*answer["fail_to_pass"], *answer["pass_to_pass"]]
    home = box / "grade-home"
    home.mkdir()
    env = repo.test_env(ws, home)
    log = box / "tests.log"

    def pytest(targets: list[str]) -> dict[str, str] | str:
        """Status by node id, or why there is none."""
        report = home / "junit.xml"
        report.unlink(missing_ok=True)
        cmd = [str(Path(env["VIRTUAL_ENV"]) / "bin" / "python"), "-m", "pytest", "-q"]
        cmd += ["-p", "no:cacheprovider", "-o", "junit_family=xunit1", f"--junitxml={report}"]
        cmd += [*repo.meta.get("pytest_args", []), *targets]
        try:
            done = subprocess.run(
                confined(cmd, [ws, home]),
                cwd=ws,
                env=env,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=TEST_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "tests timed out"
        with log.open("a", encoding="utf-8") as out:
            out.write(done.stdout[-60000:] + done.stderr[-5000:])
        if not report.exists():
            return f"no test report: {done.stdout[-400:]}{done.stderr[-400:]}"
        return read_junit(report)

    # Whole files are run and the named tests looked up: a node id that no longer exists
    # must count as a failure, not stop the session.
    status = pytest(sorted({node.split("::")[0] for node in wanted}))
    if isinstance(status, str):
        return {"passed": False, "why": status}
    # A loaded machine fails tests that wait on a clock. Every arm gets the same two retries.
    retried = 0
    while retried < 2 and (again := [n for n in wanted if status.get(n) == "failed"]):
        second = pytest(again)
        retried += 1
        if isinstance(second, dict):
            status |= {n: s for n, s in second.items() if s == "passed" and n in again}
    f2p = {n: status.get(n, "missing") for n in answer["fail_to_pass"]}
    p2p = {n: status.get(n, "missing") for n in answer["pass_to_pass"]}
    broken = [n for n, s in p2p.items() if s != "passed"]
    failed = [n for n, s in f2p.items() if s != "passed"]
    return {
        "passed": not broken and not failed,
        "f2p_total": len(f2p),
        "f2p_passed": len(f2p) - len(failed),
        "retries": retried,
        "failed": failed[:20],
        "broken": broken[:20],
    }


def read_junit(path: Path) -> dict[str, str]:
    """Node id -> passed / failed / skipped."""
    status = {}
    for case in ET.parse(path).getroot().iter("testcase"):
        file, dotted = case.get("file") or "", case.get("classname") or ""
        module = file.removesuffix(".py").replace("/", ".")
        inner = dotted.removeprefix(module).strip(".") if module else ""
        parts = [file, *([p for p in inner.split(".") if p]), case.get("name") or ""]
        outcome = "passed"
        for child in case:
            if child.tag in ("failure", "error"):
                outcome = "failed"
            elif child.tag == "skipped" and outcome == "passed":
                outcome = "skipped"
        node = "::".join(parts)
        if status.get(node) != "failed":
            status[node] = outcome
    return status


# ── one run ───────────────────────────────────────────────────────────


def one_run(repo: Repo, foreign: list[dict], task: dict, arm_name: str, trial: int, opt) -> dict:
    out = opt.out / repo.name / task["id"] / arm_name / str(trial)
    done = out / "result.json"
    if done.exists():
        return load_json(done)
    out.mkdir(parents=True, exist_ok=True)
    (ROOT / "work").mkdir(parents=True, exist_ok=True)
    # A neutral name: tool output can print this path.
    box = Path(tempfile.mkdtemp(prefix="w", dir=ROOT / "work"))
    state = box / "s"
    state.mkdir()
    ws = box / repo.name
    record = {"repo": repo.name, "era": repo.meta.get("era"), "task": task["id"]}
    record |= {"class": task["class"], "arm": arm_name, "trial": trial, "model": opt.model}
    cleanup = lambda: None  # noqa: E731
    try:
        if arm_name in ("fix", "noop"):  # harness checks; no model is called
            repo.checkout(task["base_sha"], ws, agent_files=True)
            patch = ""
            if arm_name == "fix":
                patch = (repo.dir / "answers" / task["id"] / "fix.patch").read_text("utf-8")
        else:
            arm = ARMS[arm_name]
            start = repo.checkout(task["base_sha"], ws, agent_files=arm.keep_agent_files)
            records = repo.visible(task)
            wanted = set(repo.answer(task["id"]).get("evidence", []))
            ctx = Context(
                records=records,
                foreign=foreign[-len(records) :],
                records_all=repo.corpus,
                foreign_all=foreign,
                evidence=[r for r in records if r["id"] in wanted],
                workspace=ws,
                state=state,
                cache=ROOT / "cache",
                store_key=f"{repo.name}-{task['id']}",
            )
            with STORE_LOCK:
                began = time.monotonic()
                cleanup = lambda: arm.cleanup(ctx)  # noqa: E731
                setup = arm.prepare(ctx)
                record["memory"] = setup.info
                record["prepare_s"] = round(time.monotonic() - began, 1)
            record |= run_agent(repo, task, setup, ws, state, opt)
            cleanup()
            git("add", "-A", cwd=ws)
            patch = git("diff", "--cached", "--binary", start, cwd=ws)
            shutil.copy2(state / "trace.jsonl", out / "trace.jsonl")
            shutil.copy2(state / "stderr.txt", out / "stderr.txt")
            if record["ended"] is None and not record["timed_out"]:
                raise RuntimeError(f"no result event: {(state / 'stderr.txt').read_text()[-500:]}")
            if record["is_error"] and record["ended"] == "success":
                raise RuntimeError(f"API error: {record['result'][:300]}")
            up = {s["name"] for s in record["servers"] if s.get("status") == "connected"}
            if missing := set(setup.mcp) - up:
                raise RuntimeError(f"the arm's server never connected: {sorted(missing)}")
        (out / "agent.patch").write_text(patch, encoding="utf-8", errors="surrogateescape")
        record["grade"] = grade(repo, task, patch, box)
        log = box / "tests.log"
        if log.exists():
            shutil.copy2(log, out / "tests.log")
        done.write_text(json.dumps(record, indent=1))
    except Exception as exc:  # an infrastructure failure is retried on the next call, not scored
        record["error"] = f"{type(exc).__name__}: {exc}"
        (out / "error.json").write_text(json.dumps(record, indent=1))
    finally:
        cleanup()
        if not opt.keep:
            shutil.rmtree(box, ignore_errors=True)
    return record


STORE_LOCK = threading.Lock()


def cmd_run(opt) -> int:
    names = sorted(p.parent.name for p in opt.data.glob("*/repo.json"))
    if opt.repos:
        names = [n for n in names if n in opt.repos.split(",")]
    repos = {name: Repo(opt.data, name) for name in names}
    if not repos:
        raise SystemExit(f"no repositories under {opt.data}")
    for spec in opt.variant:
        add_variant(spec)
    arms = opt.arms.split(",")
    unknown = [a for a in arms if a not in ARMS and a not in ("fix", "noop")]
    if unknown:
        raise SystemExit(f"unknown arm {unknown}; known: {sorted(ARMS)} + fix, noop")
    foreign = []
    if opt.foreign:
        foreign = load_jsonl(opt.foreign)
    if "memtomem-foreign" in arms and not foreign:
        raise SystemExit("--foreign <corpus.jsonl> is needed for memtomem-foreign")
    jobs = [
        (repo, task, arm, trial)
        for repo in repos.values()
        for task in repo.tasks
        if not opt.tasks or task["id"] in opt.tasks.split(",")
        if not opt.cls or task["class"] == opt.cls
        for arm in arms
        for trial in range(1, opt.trials + 1)
    ]
    # One task's arms run next to each other, in random order: drift in the service or the machine
    # hits them alike, and an unfinished batch still holds complete comparisons.
    rng = random.Random(opt.seed)
    rng.shuffle(jobs)
    order = sorted({job[1]["id"] for job in jobs})
    rng.shuffle(order)
    jobs.sort(key=lambda job: (job[3], order.index(job[1]["id"])))
    for repo in repos.values():
        repo.venv()
    spent = 0.0
    counts = {"passed": 0, "failed": 0, "error": 0, "not run": 0}
    lock = threading.Lock()

    def work(job) -> None:
        nonlocal spent
        repo, task, arm, trial = job
        cached = (opt.out / repo.name / task["id"] / arm / str(trial) / "result.json").exists()
        with lock:
            # Runs in flight can each still cost up to --run-budget.
            stop = not cached and arm in ARMS and spent + opt.run_budget * opt.jobs > opt.budget
            if stop:
                counts["not run"] += 1
                return
        record = one_run(repo, foreign, task, arm, trial, opt)
        verdict = "error" if "error" in record else "failed"
        if verdict == "failed" and record["grade"]["passed"]:
            verdict = "passed"
        with lock:
            counts[verdict] += 1
            if not cached:
                spent += record.get("cost_usd") or 0
            cost = record.get("cost_usd") or 0
            note = record.get("error", "")[:200]
            print(f"{verdict:7}{arm:18}{task['id']:28}#{trial} ${cost:.3f} {note}", flush=True)

    with ThreadPoolExecutor(opt.jobs) as pool:
        list(pool.map(work, jobs))
    print(json.dumps({"spent_usd": round(spent, 3), **counts}))
    return 1 if counts["error"] or counts["not run"] else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="run arms over tasks; finished runs are kept and skipped")
    run.add_argument("--data", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--arms", default="none,claude-md,memtomem")
    run.add_argument("--repos", default="")
    run.add_argument("--tasks", default="")
    run.add_argument("--class", dest="cls", choices=("decision", "plain"))
    run.add_argument("--trials", type=int, default=1)
    run.add_argument("--jobs", type=int, default=4)
    run.add_argument("--model", default="claude-haiku-5-5")
    run.add_argument("--budget", type=float, default=5.0, help="stop starting runs at this cost")
    run.add_argument("--run-budget", type=float, default=1.0, help="cost cap of one run")
    run.add_argument("--timeout", type=int, default=TIMEOUT_S)
    run.add_argument("--foreign", type=Path, help="corpus.jsonl of an unrelated repository")
    run.add_argument("--variant", action="append", default=[], help="label=<memtomem checkout>")
    run.add_argument("--claude", default="claude")
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--keep", action="store_true", help="keep workspaces for debugging")
    run.set_defaults(func=cmd_run)
    opt = parser.parse_args()
    return opt.func(opt)


if __name__ == "__main__":
    sys.exit(main())
