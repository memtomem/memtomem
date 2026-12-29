#!/usr/bin/env python3
"""Does a memory tool make a coding agent pass more hidden tests? One command answers.

    python3.12 tools/memory-bench/bench.py run --data <data root> --arms none,memtomem --budget 5

Each run rebuilds a real repository at a past commit, gives a headless Claude Code one task and
one memory arm, takes the resulting diff, and runs the tests that came with the real fix in a
separate copy. Standard library only; needs ``git``, ``uv`` and a signed-in ``claude``.
"""

from __future__ import annotations

import argparse
import csv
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
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import plan
from arm_claude_mem import ClaudeMem
from arm_mempalace import MemPalace
from arms import AGENT_FILES, ARMS, SECRETS, Context, Setup, add_variant

ARMS |= {arm.name: arm for arm in (ClaudeMem(), MemPalace())}

BUILTIN_TOOLS = "Bash,Read,Edit,Write,ToolSearch,Skill"
TIMEOUT_S = 3600  # a stuck run, not a slow machine; --run-budget is the real limit
TEST_TIMEOUT_S = 1800
# Raise this when a change can move a result: runs of different versions are never mixed.
BENCH_VERSION = 5
PASSED_ENV = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "TERM")
PASSED_ENV += ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN")
# Outside HOME, because the agent's sandbox denies all of HOME.
ROOT = Path(os.environ.get("MEMBENCH_ROOT", Path(tempfile.gettempdir()).anchor + "tmp/membench"))
ROOT = ROOT.resolve()
GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=bench"]
GIT += ["-c", "user.email=bench@localhost", "-c", "commit.gpgsign=false"]


def git_bytes(*args: str, cwd: Path) -> bytes:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    done = subprocess.run([*GIT, *args], cwd=cwd, env=env, capture_output=True, check=False)
    if done.returncode:
        error = done.stderr.decode(errors="replace").strip()[-800:]
        raise RuntimeError(f"git {' '.join(args)}: {error}")
    return done.stdout


def git(*args: str, cwd: Path) -> str:
    return git_bytes(*args, cwd=cwd).decode(errors="replace")


# ── data ──────────────────────────────────────────────────────────────


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_jsonl(path: Path) -> list[dict]:
    # Not splitlines(): it also breaks on U+2028, which a JSON string may hold raw.
    return [json.loads(x) for x in path.read_text(encoding="utf-8").split("\n") if x.strip()]


def file_digest(paths: list[Path]) -> str:
    found = hashlib.sha256()
    for path in paths:
        found.update(path.read_bytes() if path.exists() else b"")
        found.update(b"\0")
    return found.hexdigest()[:10]


def drop_project(venv: Path, source: Path) -> None:
    """Leave the dependencies and the project's metadata, and remove the project itself.

    The environment is built from the newest task's commit. Left in place, that source would show
    older tasks their own fix, and could be imported in place of the workspace.
    """
    for direct in venv.glob("lib/python*/site-packages/*.dist-info/direct_url.json"):
        url = json.loads(direct.read_text(encoding="utf-8")).get("url", "")
        if not url.startswith(source.as_uri()):
            continue
        info = direct.parent
        for line in (info / "RECORD").read_text(encoding="utf-8").splitlines():
            file = (info.parent / next(csv.reader([line]))[0]).resolve()
            if file.is_relative_to(info.parent) and not file.is_relative_to(info):
                file.unlink(missing_ok=True)
    shutil.rmtree(source)


def threads(records: list[dict]) -> list[dict]:
    """One note per discussion: the opening post, then each comment under its own heading.

    The id carries the number of records inside. A discussion that was still open at a task's
    cutoff is therefore a different note from its later, longer version, and a store that keeps
    notes by name cannot serve a comment the task may not see.
    """
    grouped: dict[int, list[dict]] = {}
    for record in records:
        grouped.setdefault(record["number"], []).append(record)
    notes = []
    for number, group in grouped.items():
        # The opening post has no comment suffix. Its date is that of its last edit.
        group.sort(key=lambda r: (r["id"].count("-") > 1, r["date"]))
        first = group[0]
        kind = "issue" if first["id"].startswith("issue") else "pr"
        parts = [first["text"].strip()]
        parts += [f"## Comment, {r['date'][:10]}\n\n{r['text'].strip()}" for r in group[1:]]
        note = first | {"id": f"{kind}-{number}-n{len(group)}", "kind": kind}
        note |= {"date": max(r["date"] for r in group), "text": "\n\n".join(parts)}
        note["url"] = first.get("url", "").partition("#")[0]
        notes.append(note)
    return sorted(notes, key=lambda n: (n["date"], n["id"]))


def versions(views: Iterable[list[dict]]) -> list[dict]:
    """Every note that some task sees, once: what a store shared by the tasks is built from."""
    found: dict[str, dict] = {}
    for view in views:
        for note in view:
            if found.setdefault(note["id"], note) != note:
                raise RuntimeError(f"two different notes are named {note['id']}")
    return sorted(found.values(), key=lambda n: (n["date"], n["id"]))


class Repo:
    def __init__(self, data: Path, name: str) -> None:
        self.dir = data / name
        self.name = name
        self.meta = load_json(self.dir / "repo.json")
        self.corpus = load_jsonl(self.dir / "corpus.jsonl")
        self.tasks = [load_json(p) for p in sorted((self.dir / "tasks").glob("*.json"))]
        self._notes: list[dict] | None = None
        self.lock = threading.RLock()  # venv() checks out a workspace, which needs mirror()
        self.corpus_digest = file_digest([self.dir / "corpus.jsonl"])

    def answer(self, task_id: str) -> dict:
        return load_json(self.dir / "answers" / task_id / "answer.json")

    def visible(self, task: dict) -> list[dict]:
        hidden = set(task.get("exclude", []))
        return [r for r in self.corpus if r["date"] < task["cutoff"] and r["id"] not in hidden]

    def notes(self) -> list[dict]:
        with self.lock:
            if self._notes is None:
                self._notes = versions(threads(self.visible(t)) for t in self.tasks)
        return self._notes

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

    def env_commit(self) -> str:
        """The commit that the test environment is built from: the newest task's.

        A selection of the tasks names the one of the whole set, because an older commit can
        install less than the tests of a newer one need.
        """
        if given := self.meta.get("env_commit"):
            return given
        return max(self.tasks, key=lambda t: (t["cutoff"], t["id"]))["base_sha"]

    def venv(self) -> Path:
        """One test environment per repository, built from repo.json ``setup``."""
        commit = self.env_commit()
        parts = [self.meta["python"], self.meta["setup"], commit, "no project source"]
        text = json.dumps(parts)
        key = hashlib.sha256(text.encode()).hexdigest()[:10]
        path = ROOT / "envs" / f"{self.name}-{key}"
        with self.lock:
            if not (path / ".ready").exists():
                shutil.rmtree(path, ignore_errors=True)
                env = {**os.environ, "UV_PYTHON_INSTALL_DIR": str(ROOT / "python")}
                env["UV_PYTHON_PREFERENCE"] = "only-managed"
                cmd = ["uv", "venv", "-q", "-p", self.meta["python"], str(path)]
                subprocess.run(cmd, check=True, env=env)
                source = path / "src"
                self.checkout(commit, source, agent_files=True)
                env["UV_PROJECT_ENVIRONMENT"] = str(path)
                env |= {"VIRTUAL_ENV": str(path), "PATH": f"{path}/bin:{os.environ['PATH']}"}
                for command in self.meta["setup"]:
                    subprocess.run(command, shell=True, check=True, cwd=source, env=env)
                drop_project(path, source)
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
        """A repository holding only ``sha`` and its ancestors. Returns the starting tree.

        That is the tree git makes of the files as checked out. It can differ from the commit's
        when .gitattributes does not fit a file; the agent did not make that difference.
        """
        target.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=target)
        git("fetch", "-q", "--no-tags", str(self.mirror()), sha, cwd=target)
        git("reset", "-q", "--hard", "FETCH_HEAD", cwd=target)
        (target / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
        if not agent_files:
            names = [f":(glob)**/{n}" for n in AGENT_FILES]
            names += [f":(glob)**/{n}/**" for n in AGENT_FILES if n.startswith(".")]
            if git("ls-files", "--", *names, cwd=target).strip():
                git("rm", "-r", "-q", "--ignore-unmatch", "--", *names, cwd=target)
                git("commit", "-q", "-m", "chore: drop agent files", cwd=target)
        git("add", "-A", cwd=target)
        start = git("write-tree", cwd=target).strip()
        git("reset", "-q", cwd=target)
        return start


# ── agent ─────────────────────────────────────────────────────────────


def agent_settings(
    setup: Setup, workspace: Path, scratch: Path, private: list[Path], venv: Path
) -> dict:
    """``private``: the task data and the results of all runs, wherever the user keeps them."""
    home = str(Path.home())
    shared_tmp = str(Path(tempfile.gettempdir()).resolve())
    # Real paths only: denying the /tmp symlink also blocks a file the shell tool itself writes,
    # and every command then reports exit code 1.
    private = [path.resolve() for path in private]
    deny = {home, *map(str, private), str(ROOT), shared_tmp, str(Path("/tmp").resolve())}
    if sys.platform != "darwin":
        deny |= set(SOCKET_DIRS)
    allow = [workspace, scratch, venv, ROOT / "python", *setup.readable]
    # The file tools run outside the shell's sandbox: these rules are all that holds them.
    reads = [f"Read(/{path}/**)" for path in (*allow, *setup.plugin_dirs)]
    edits = [f"Edit(/{path}/**)" for path in (workspace, scratch)]
    closed = [home, *private, ROOT / "mirrors", ROOT / "cache"]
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
            "deny": [*(f"Read(/{path}/**)" for path in closed), "WebFetch", "WebSearch"],
            "allow": [*reads, *edits, "Bash", "ToolSearch", *setup.allowed],
        },
    }
    for key, value in setup.settings.items():
        settings[key] = value
    return settings


def shield_servers(servers: dict, test_env: dict) -> None:
    """Blank the repository's test variables for MCP servers, which inherit the agent's environment.

    The sign-in goes too: a server that calls a model would spend outside the run's budget.
    A PYTHONPATH into the workspace made memtomem's server import the task's old copy of itself.
    """
    for server in servers.values():
        for key in test_env:
            server.setdefault("env", {}).setdefault(key, "")
        server.setdefault("env", {}).update(dict.fromkeys(SECRETS, ""))


def run_agent(repo: Repo, task: dict, setup: Setup, ws: Path, state: Path, opt) -> dict:
    scratch = state / "tmp"
    scratch.mkdir()
    settings = state / "settings.json"
    settings.write_text(
        json.dumps(agent_settings(setup, ws, scratch, [opt.data, opt.out], repo.venv()))
    )
    mcp = state / "mcp.json"
    shield_servers(setup.mcp, repo.meta.get("env", {}))
    for server in setup.mcp.values():
        full = [server["command"], *server.get("args", [])]
        full = confined_server(full, [ws, state, *setup.server_reads], [opt.data, opt.out])
        server["command"], server["args"] = full[0], full[1:]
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
    # HOME stays real because the sign-in lives there; the sandbox denies reading it.
    env = {key: os.environ[key] for key in PASSED_ENV if key in os.environ}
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
        _, timed_out = supervise(cmd, ws, env, out, err, opt.timeout)
    result = read_trace(trace)
    result |= {"wall_s": round(time.monotonic() - started, 1), "timed_out": timed_out}
    return result


def supervise(cmd: list[str], cwd: Path, env: dict, out, err, timeout: float) -> tuple[int, bool]:
    """Run a command and leave nothing of it behind. Returns its exit code and "timed out"."""
    started = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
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
            if time.monotonic() - started > timeout:
                timed_out = True
                break
            time.sleep(1)
    finally:
        stop(proc, family)
    return proc.returncode, timed_out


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
    began = False
    tokens = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    for line in path.read_text(encoding="utf-8", errors="replace").split("\n"):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            servers = event.get("mcp_servers", [])
            began = True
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
        "began": began,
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


# Where a host keeps the sockets of its services. Docker's is as good as root, and a network
# namespace does not cover it.
SOCKET_DIRS = ("/run", "/tmp", "/var/tmp")


def unix_socket_rules(reachable: list[Path]) -> str:
    """macOS: no Unix socket but those below ``reachable`` and the name service."""
    paths = "".join(f'(remote unix-socket (subpath "{p.resolve()}"))' for p in reachable)
    paths += '(remote unix-socket (path-literal "/private/var/run/mDNSResponder"))'
    return f"(deny network-outbound (remote unix-socket))(allow network-outbound {paths})"


def confined(cmd: list[str], writable: list[Path], readable: Iterable[Path] = ()) -> list[str]:
    """No network, no host sockets and no reads of HOME while the agent's code runs under tests.

    ``readable`` names what the tests need below a hidden directory.
    """
    if sys.platform == "darwin":
        rules = "(version 1)(allow default)(deny network-outbound (remote ip))"
        rules += '(deny file-write*)(allow file-write* (literal "/dev/null")'
        rules += "".join(f'(subpath "{p.resolve()}")' for p in writable) + ")"
        rules += '(allow network-outbound (remote ip "localhost:*"))'
        rules += f'(deny file-read-data (subpath "{Path.home()}"))' + unix_socket_rules(writable)
        return ["/usr/bin/sandbox-exec", "-p", rules, *cmd]
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SystemExit("bubblewrap (bwrap) is needed to grade on Linux")
    args = [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-net"]
    for hidden in (*SOCKET_DIRS, str(Path.home())):
        args += ["--tmpfs", hidden]
    for path in readable:
        args += ["--ro-bind-try", str(path), str(path)]
    for path in writable:
        args += ["--bind", str(path), str(path)]
    return [*args, *cmd]


def confined_server(cmd: list[str], visible: list[Path], private: list[Path]) -> list[str]:
    """An arm's MCP server, unable to read HOME, the answers, other runs or the full stores.

    MCP servers run outside the agent's sandbox. A tool that takes a path, such as mem_index,
    would otherwise reach records after the task's cutoff.
    """
    hidden = [Path.home(), *(path.resolve() for path in private), ROOT]
    for path in visible:
        if any(kept.is_relative_to(path.resolve()) for kept in hidden):
            raise RuntimeError(f"a server may not be shown {path}: it holds what is hidden from it")
    shown = [*visible, ROOT / "cache" / "tools", ROOT / "python"]
    if sys.platform == "darwin":
        rules = "(version 1)(allow default)(deny network-outbound (remote ip))"
        rules += '(allow network-outbound (remote ip "localhost:*"))(deny file-read-data'
        rules += "".join(f' (subpath "{p}")' for p in hidden) + ")(allow file-read-data"
        rules += "".join(f' (subpath "{p.resolve()}")' for p in shown) + ")"
        rules += unix_socket_rules(visible)
        return ["/usr/bin/sandbox-exec", "-p", rules, *cmd]
    args = ["bwrap", "--bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for path in (*SOCKET_DIRS, *hidden):
        args += ["--tmpfs", str(path)]
    for path in shown:
        args += ["--bind-try", str(path.resolve()), str(path)]
    return [*args, *cmd]


def is_test_path(path: str) -> bool:
    *folders, name = path.lower().split("/")
    if {"test", "tests", "testing", "tests-js", "__tests__"} & set(folders):
        return True
    return name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


# Where pytest looks for its options: the folders of the graded files and those above them.
TEST_CONFIGS = ("pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml")
TEST_CONFIGS += ("pyproject.toml", "tox.ini", "setup.cfg")


def source_diff(workspace: Path, start: str) -> bytes:
    """The agent's change without agent instruction files, which `none` starts without.

    A CLAUDE.md written there would clash with the committed one when graded, for that arm only.
    """
    hidden = [f":(exclude,glob)**/{n}" for n in AGENT_FILES]
    hidden += [f":(exclude,glob)**/{n}/**" for n in AGENT_FILES if n.startswith(".")]
    git("add", "-A", cwd=workspace)
    return git_bytes("diff", "--cached", "--binary", start, "--", ".", *hidden, cwd=workspace)


def graded_tree(repo: Repo, task: dict, patch: bytes, box: Path, ws: Path, files: list[str]) -> str:
    """Build in ``ws`` what the tests run on. Returns why it cannot be built, or ""."""
    configs = {str(up / name) for f in files for up in Path(f).parents for name in TEST_CONFIGS}
    configs = {c.lower() for c in configs}  # a file system may not tell Pytest.ini from pytest.ini
    repo.checkout(task["base_sha"], ws, agent_files=True)
    if patch.strip():
        file = box / "agent.patch"
        file.write_bytes(patch)
        try:
            git("apply", "--whitespace=nowarn", str(file), cwd=ws)
        except RuntimeError as exc:
            return f"patch did not apply: {exc}"
        # The agent's own tests, fixtures, conftest.py and pytest options take no part in the grade.
        # -f: a patch can bring a .gitignore that would hide them from this step.
        git("add", "-A", "-f", cwd=ws)
        names = git("diff", "--cached", "--name-only", "--no-renames", "-z", "HEAD", cwd=ws).split(
            "\0"
        )
        for name in (n for n in names if is_test_path(n) or n.lower() in configs):
            git("rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", name, cwd=ws)
            (ws / name).unlink(missing_ok=True)
            if git("ls-tree", "HEAD", "--", name, cwd=ws):
                git("checkout", "-q", "HEAD", "--", name, cwd=ws)
    tests = repo.dir / "answers" / task["id"] / "tests.patch"
    git("apply", "--whitespace=nowarn", str(tests), cwd=ws)
    return ""


def grade(repo: Repo, task: dict, patch: bytes, box: Path) -> dict:
    """Take the agent's source changes, put the real fix's test tree beside them, run its tests."""
    answer = repo.answer(task["id"])
    wanted = [*answer["fail_to_pass"], *answer["pass_to_pass"]]
    log = box / "tests.log"
    files = sorted({node.split("::")[0] for node in wanted})
    trees = 0

    def attempt_on(names: list[str]) -> dict[str, str] | str:
        """Each try gets its own tree and HOME: an earlier one may have left files behind."""
        nonlocal trees
        trees += 1
        ws, home = box / f"grade-{trees}", box / f"grade-home-{trees}"
        if why := graded_tree(repo, task, patch, box, ws, files):
            return why
        home.mkdir()
        got = run_tests(repo, ws, home, names, log)
        shutil.rmtree(ws, ignore_errors=True)
        return got

    status: dict[str, str] = {}
    why = ""
    # A loaded machine fails tests that wait on a clock. Tests that fail are run once more alone;
    # if they pass there, the whole set gets another try, and one try has to pass by itself.
    # The rule is the same for every arm.
    for attempt in range(3):
        got = attempt_on(files)
        if isinstance(got, str):
            why = got
            if why.startswith("patch did not apply"):
                break
            continue
        status = got
        lost = [n for n in wanted if status.get(n) != "passed"]
        if not lost or any(n not in status for n in lost):
            break
        alone = attempt_on(lost)
        if isinstance(alone, str) or any(alone.get(n) != "passed" for n in lost):
            break
    if not status:
        return {"passed": False, "why": why}
    f2p = {n: status.get(n, "missing") for n in answer["fail_to_pass"]}
    p2p = {n: status.get(n, "missing") for n in answer["pass_to_pass"]}
    broken = [n for n, s in p2p.items() if s != "passed"]
    failed = [n for n, s in f2p.items() if s != "passed"]
    return {
        "passed": not broken and not failed,
        "f2p_total": len(f2p),
        "f2p_passed": len(f2p) - len(failed),
        "attempts": attempt + 1,
        "failed": failed[:20],
        "broken": broken[:20],
    }


def run_tests(
    repo: Repo, ws: Path, home: Path, files: list[str], log: Path
) -> dict[str, str] | str:
    """Status by node id, or why there is none.

    Whole files are run and the named tests looked up afterwards: a node id that no longer exists
    must count as a failure, not stop the session.
    """
    env = repo.test_env(ws, home)
    report = home / "junit.xml"
    cmd = [str(Path(env["VIRTUAL_ENV"]) / "bin" / "python"), "-m", "pytest", "-q"]
    cmd += ["-p", "no:cacheprovider", "-o", "junit_family=xunit1", f"--junitxml={report}"]
    # Otherwise a pyproject.toml above the workspace could become the root of the test ids.
    cmd += [f"--rootdir={ws}", *repo.meta.get("pytest_args", []), *files]
    with log.open("ab") as out:
        start = out.tell()
        needs = [repo.venv(), ROOT / "python"]
        cmd = confined(cmd, [ws, home], needs)
        _, timed_out = supervise(cmd, ws, env, out, out, TEST_TIMEOUT_S)
    if timed_out:
        return "tests timed out"
    if not report.exists():
        return f"no test report: {log.read_bytes()[start:].decode(errors='replace')[-600:]}"
    return read_junit(report)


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


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:10]


def task_digest(repo: Repo, task: dict) -> str:
    """All that a task is made of: its text, answer, tests, records and test environment."""
    meta = {k: v for k, v in repo.meta.items() if k != "license"}
    patches = [repo.dir / "answers" / task["id"] / f"{name}.patch" for name in ("tests", "fix")]
    inputs = [task, repo.answer(task["id"]), meta, repo.corpus_digest, file_digest(patches)]
    return digest([*inputs, repo.env_commit()])


def fingerprint(repo: Repo, task: dict, arm_name: str, opt) -> dict:
    """Everything that can move a result. A run is reused only when all of it is the same."""
    found = {"bench": BENCH_VERSION, "task": task_digest(repo, task)}
    if arm_name in ARMS:
        found |= {"model": opt.model, "claude": opt.claude_version}
        found |= {"arm": ARMS[arm_name].revision(), "run_budget": opt.run_budget}
        found |= {"timeout": opt.timeout, "screening": opt.screening}
    return found


def one_run(repo: Repo, task: dict, arm_name: str, trial: int, opt) -> dict:
    out = opt.out / repo.name / task["id"] / arm_name / str(trial)
    done = out / "result.json"
    print_ = fingerprint(repo, task, arm_name, opt)
    if done.exists():
        record = load_json(done)
        if record.get("fingerprint") != print_:
            raise SystemExit(
                f"{done} was made with other settings:\n  {record.get('fingerprint')}\n  {print_}\n"
                "Use another --out; results of different versions are not mixed."
            )
        return record
    out.mkdir(parents=True, exist_ok=True)
    (ROOT / "work").mkdir(parents=True, exist_ok=True)
    # A neutral name: tool output can print this path.
    box = Path(tempfile.mkdtemp(prefix="w", dir=ROOT / "work"))
    state = box / "s"
    state.mkdir()
    ws = box / repo.name
    record = {"repo": repo.name, "era": repo.meta.get("era"), "task": task["id"]}
    record |= {"class": task["class"], "arm": arm_name, "trial": trial, "model": opt.model}
    record |= {"split": repo.meta.get("split", "tuning"), "fingerprint": print_}
    cleanup = lambda: None  # noqa: E731
    try:
        if arm_name in ("fix", "noop"):  # harness checks; no model is called
            repo.checkout(task["base_sha"], ws, agent_files=True)
            patch = b""
            if arm_name == "fix":
                patch = (repo.dir / "answers" / task["id"] / "fix.patch").read_bytes()
        else:
            arm = ARMS[arm_name]
            start = repo.checkout(task["base_sha"], ws, agent_files=arm.keep_agent_files)
            records = repo.visible(task)
            notes = threads(records)
            wanted = set(repo.answer(task["id"]).get("evidence", []))
            ctx = Context(
                records=notes,
                records_all=repo.notes(),
                evidence=[r for r in records if r["id"] in wanted],
                workspace=ws,
                state=state,
                cache=ROOT / "cache",
                store_key=f"{repo.name}-{task['id']}-{digest([n['id'] for n in notes])}",
            )
            with STORE_LOCK:
                began = time.monotonic()
                cleanup = lambda: arm.cleanup(ctx)  # noqa: E731
                setup = arm.prepare(ctx)
                record["memory"] = setup.info
                record["prepare_s"] = round(time.monotonic() - began, 1)
            record |= run_agent(repo, task, setup, ws, state, opt)
            cleanup()
            patch = source_diff(ws, start)
            shutil.copy2(state / "trace.jsonl", out / "trace.jsonl")
            shutil.copy2(state / "stderr.txt", out / "stderr.txt")
            if why := infrastructure_failure(record):
                raise RuntimeError(f"{why} {(state / 'stderr.txt').read_text()[-500:]}")
            up = {s["name"] for s in record["servers"] if s.get("status") == "connected"}
            if missing := set(setup.mcp) - up:
                raise RuntimeError(f"the arm's server never connected: {sorted(missing)}")
        (out / "agent.patch").write_bytes(patch)
        record["grade"] = grade(repo, task, patch, box)
        log = box / "tests.log"
        if log.exists():
            shutil.copy2(log, out / "tests.log")
        part = done.with_suffix(".partial")
        part.write_text(json.dumps(record, indent=1))
        part.replace(done)  # a killed runner leaves no half-written result
    except Exception as exc:  # an infrastructure failure is retried on the next call, not scored
        record["error"] = f"{type(exc).__name__}: {exc}"
        (out / "error.json").write_text(json.dumps(record, indent=1))
    finally:
        cleanup()
        if not opt.keep:
            shutil.rmtree(box, ignore_errors=True)
    return record


def infrastructure_failure(record: dict) -> str:
    """Why a run says nothing about its arm, or "". The rule is the same for every arm.

    A run that used up its budget or its time is graded on what it left. Anything else that did
    not end well is run again, and so is a session that never began.
    """
    if not record["began"]:
        return "the session never began"
    if record["timed_out"] or record["ended"] == "error_max_budget_usd":
        return ""
    if record["ended"] is None:
        return "no result event"
    if record["is_error"]:
        return f"{record['ended']}: {record['result'][:300]}"
    return ""


STORE_LOCK = threading.Lock()


def lies_in(path: Path, folder: Path) -> bool:
    """By identity, not spelling: on macOS /tmp/MemBench can be /tmp/membench."""
    ups = (up for up in (path, *path.parents) if up.exists())
    return folder.exists() and any(up.samefile(folder) for up in ups)


def cmd_run(opt) -> int:
    # git and the tests run in other folders, where a relative path would point elsewhere.
    opt.data, opt.out = opt.data.resolve(), opt.out.resolve()
    # Below ROOT are folders that a server is shown, and workspaces that hiding would close.
    ROOT.mkdir(parents=True, exist_ok=True)  # only a folder that exists can be compared
    for path in (opt.data, opt.out):
        if lies_in(ROOT, path) or lies_in(path, ROOT):
            raise SystemExit(f"--data and --out cannot hold {ROOT} or lie inside it: {path}")
    names = sorted(p.parent.name for p in opt.data.glob("*/repo.json"))
    if opt.repos:
        names = [n for n in names if n in opt.repos.split(",")]
    repos = {name: Repo(opt.data, name) for name in names}
    if not repos:
        raise SystemExit(f"no repositories under {opt.data}")
    version = subprocess.run([opt.claude, "--version"], capture_output=True, text=True, check=True)
    opt.claude_version = version.stdout.split()[0]
    for spec in opt.variant:
        add_variant(spec)
    arms = opt.arms.split(",")
    unknown = [a for a in arms if a not in ARMS and a not in ("fix", "noop")]
    if unknown:
        raise SystemExit(f"unknown arm {unknown}; known: {sorted(ARMS)} + fix, noop")
    jobs = [
        (repo, task, arm, trial)
        for repo in repos.values()
        for task in repo.tasks
        if not opt.tasks or task["id"] in opt.tasks.split(",")
        if not opt.cls or task["class"] == opt.cls
        for arm in arms
        for trial in range(1, opt.trials + 1)
    ]
    if not jobs:
        raise SystemExit("no task matches")
    cells = {}
    for repo, task, arm, trial in jobs:
        cells[f"{repo.name}/{task['id']}/{arm}/{trial}"] = fingerprint(repo, task, arm, opt)
    if len(cells) != len(jobs):
        raise SystemExit("the same arm is named twice")
    plan.add(opt.out, cells)
    # One task's arms run next to each other, in random order: drift in the service or the machine
    # hits them alike, and an unfinished batch still holds complete comparisons.
    rng = random.Random(opt.seed)
    rng.shuffle(jobs)
    order = sorted({job[1]["id"] for job in jobs})
    rng.shuffle(order)
    jobs.sort(key=lambda job: (job[3], order.index(job[1]["id"])))
    for repo in dict.fromkeys(job[0] for job in jobs):
        repo.venv()
    spent, running = 0.0, 0
    counts = {"passed": 0, "failed": 0, "error": 0, "not run": 0}
    broken: set[str] = set()
    lock = threading.Condition()

    def work(job) -> None:
        nonlocal spent, running
        repo, task, arm, trial = job
        cached = (opt.out / repo.name / task["id"] / arm / str(trial) / "result.json").exists()
        paid = not cached and arm in ARMS
        with lock:
            # A run in flight can still cost up to --run-budget, and usually costs far less: wait
            # for it to end before giving up on this one.
            full = lambda: spent + opt.run_budget * (running + 1) > opt.budget  # noqa: E731
            while paid and running and full():
                lock.wait()
            if paid and full():
                counts["not run"] += 1
                return
            running += paid
        record = {}
        try:
            record = one_run(repo, task, arm, trial, opt)
        finally:
            with lock:
                if paid:
                    running -= 1
                    # An unknown cost is charged in full, so the total cannot pass the budget unseen.
                    cost = record.get("cost_usd")
                    spent += opt.run_budget if cost is None else cost
                lock.notify_all()
        verdict = "error" if "error" in record else "failed"
        if verdict == "failed" and record["grade"]["passed"]:
            verdict = "passed"
        with lock:
            counts[verdict] += 1
            if (arm, verdict) in (("fix", "failed"), ("noop", "passed")):
                broken.add(task["id"])
            cost = record.get("cost_usd") or 0
            note = record.get("error", "")[:200]
            print(f"{verdict:7}{arm:18}{task['id']:28}#{trial} ${cost:.3f} {note}", flush=True)

    with ThreadPoolExecutor(opt.jobs) as pool:
        list(pool.map(work, jobs))
    print(json.dumps({"spent_usd": round(spent, 3), **counts}))
    if broken:
        print("unusable tasks (fix must pass, noop must fail): " + ", ".join(sorted(broken)))
    return 1 if counts["error"] or counts["not run"] or broken else 0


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
    run.add_argument("--class", dest="cls", choices=("decision", "thread", "plain"))
    run.add_argument("--trials", type=int, default=1)
    run.add_argument("--jobs", type=int, default=4)
    run.add_argument("--model", default="claude-haiku-5-5")
    run.add_argument(
        "--budget",
        type=float,
        default=5.0,
        help="stop starting runs at this cost; counts this command only, not finished runs",
    )
    run.add_argument("--run-budget", type=float, default=1.0, help="cost cap of one run")
    run.add_argument("--timeout", type=int, default=TIMEOUT_S)
    run.add_argument("--variant", action="append", default=[], help="label=<memtomem checkout>")
    run.add_argument("--claude", default="claude")
    run.add_argument("--seed", type=int, default=0)
    run.add_argument("--screening", action="store_true", help="runs that only select tasks")
    run.add_argument("--keep", action="store_true", help="keep workspaces for debugging")
    run.set_defaults(func=cmd_run)
    opt = parser.parse_args()
    return opt.func(opt)


if __name__ == "__main__":
    sys.exit(main())
