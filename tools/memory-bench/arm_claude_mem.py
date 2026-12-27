"""claude-mem's own Claude Code plugin (hooks, skills, MCP server, worker) over the past records.

``prepare`` starts one worker per run on its own port; it is detached, so the runner must call
``cleanup(ctx)`` when the agent is done, also after an error.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import time
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime
from pathlib import Path

from arms import Context, RepoInstructions, Setup, doc_text

VERSION = "17.20.8"
SECRETS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def wrap_hooks(plugin: Path, env: dict[str, str]) -> None:
    """Run every hook of a plugin copy under ``env``, which the agent process does not have.

    Hooks inherit the user's real HOME and login. Both are taken away here.
    """
    file = plugin / "hooks" / "hooks.json"
    hooks = json.loads(file.read_text(encoding="utf-8"))
    prefix = [arg for key in SECRETS for arg in ("-u", key)]
    prefix += [f"{key}={value}" for key, value in env.items()]
    for groups in hooks["hooks"].values():
        for hook in (hook for group in groups for hook in group["hooks"]):
            if "args" in hook:
                hook["args"] = [*prefix, hook["command"], *hook["args"]]
                hook["command"] = "/usr/bin/env"
            else:
                hook["command"] = f"/usr/bin/env {shlex.join(prefix)} {hook['command']}"
    file.write_text(json.dumps(hooks, indent=1), encoding="utf-8")


def kill_under(path: Path) -> None:
    """Kill this run's leftovers: processes of a benched tool whose command line names ``path``.

    ``path`` is a directory only this run uses. The program itself must also live there or in the
    cache of benched tools, so that somebody's ``tail`` or editor on the directory survives.
    """
    tools = str(path.parents[2] / "cache" / "tools")
    for _ in range(20):
        rows = subprocess.run(
            ["ps", "-Awwo", "pid=,command="], capture_output=True, text=True, check=True
        )
        found = []
        for row in rows.stdout.splitlines():
            pid, _, command = row.strip().partition(" ")
            if f"{path}/" in command and command.lstrip().startswith((tools, str(path))):
                found.append(int(pid))
        if not found:
            return
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(0.1)


class Worker:
    """One claude-mem home: ``root/home`` is HOME and ``root/data`` holds the database."""

    def __init__(self, tool: Path, root: Path, plugin: Path) -> None:
        self.root, self.data, self.plugin = root, root / "data", plugin
        self.home = root / "home"
        (root / "tmp").mkdir(parents=True, exist_ok=True)
        port = root / "port"
        if not port.exists():
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port.write_text(str(probe.getsockname()[1]))
        self.port = port.read_text()
        node = (tool / "node.txt").read_text()
        home = tool / "home"
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{home}/.local/bin:{home}/.bun/bin:{Path(node).parent}:/usr/bin:/bin",
            "TMPDIR": str(root / "tmp"),
            "LANG": "en_US.UTF-8",
            "CLAUDE_MEM_DATA_DIR": str(self.data),
            "CLAUDE_MEM_WORKER_PORT": self.port,
            # No model calls of its own: capture, conversation signals, the "My Work" summaries.
            "CLAUDE_MEM_OBSERVER_ENABLED": "false",
            "CLAUDE_MEM_CONVERSATION_OBSERVER_ENABLED": "false",
            "CLAUDE_MEM_WORK_VIEW_AUTO_REFRESH": "false",
            "CLAUDE_MEM_WORK_VIEW_AGENT": "off",
            "CLAUDE_MEM_WORK_VIEW_COPY_PROVIDER": "off",
            "CLAUDE_MEM_TELEMETRY": "0",
            "DO_NOT_TRACK": "1",
            "CLAUDE_MEM_AUTO_UPDATE": "false",
            "CLAUDE_MEM_ONLINE_OPTIN": "false",
            "CLAUDE_MEM_SKIP_SHELL_RC": "1",
        }
        if not self.home.exists():
            (self.home / ".claude").mkdir(parents=True)
            for name in (".local", ".bun"):
                (self.home / name).symlink_to(home / name)

    def cli(self, *args: str, **env: str) -> str:
        """The launcher the vendor's installer puts on PATH; the hooks call the same one."""
        command = shutil.which("claude-mem", path=self.env["PATH"])
        done = subprocess.run(
            [str(command), *args],
            env={**self.env, "CLAUDE_PLUGIN_ROOT": str(self.plugin), **env},
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if done.returncode:
            raise RuntimeError(f"claude-mem {args}: {done.stdout[-500:]}{done.stderr[-500:]}")
        return done.stdout

    def api(self, method: str, path: str, body: dict | None = None) -> dict:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=600) as reply:
            return json.load(reply)

    def start(self, **env: str) -> None:
        self.cli("start", **env)
        for _ in range(240):
            try:
                health = self.api("GET", "/api/health")
                if health.get("initialized"):
                    if health["version"] != VERSION:
                        raise RuntimeError(f"claude-mem {health['version']}, expected {VERSION}")
                    return
            except OSError:
                pass
            time.sleep(0.25)
        raise RuntimeError("claude-mem's worker did not become ready")

    def wait_index(self, limit: float) -> None:
        """The embedding model loads on the first search and then indexes what is missing."""
        deadline = time.monotonic() + limit
        while True:
            self.api("GET", "/api/search?query=start&limit=1")
            state = self.api("GET", "/api/search/status")
            if state["state"] == "ready" and state["indexed"] >= state["total"]:
                return
            if time.monotonic() > deadline:
                raise RuntimeError(f"claude-mem's index is not ready: {state}")
            time.sleep(0.5)

    def stop(self) -> None:
        """Ask it to stop, then make sure: it leads a process group with its embedding host."""
        try:
            pid = json.loads((self.data / "worker.pid").read_text())["pid"]
        except (OSError, ValueError, KeyError):
            return
        try:
            self.cli("stop")
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        for _ in range(50):
            row = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True)
            if b"worker-service.cjs" not in row.stdout:
                return
            time.sleep(0.1)
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


class ClaudeMem(RepoInstructions):
    name = "claude-mem"

    # ── install ──────────────────────────────────────────────────────

    def tool(self, ctx: Context) -> Path:
        """The vendor's installer, run once with HOME inside the cache, plus its search model."""
        tool = ctx.cache / "tools" / f"claude-mem-{VERSION}"
        if (tool / ".ready").exists():
            return tool
        shutil.rmtree(tool, ignore_errors=True)
        (tool / "home").mkdir(parents=True)
        (tool / "tmp").mkdir()
        # A version manager's shim stops working once HOME moves, so take the real node.
        node = subprocess.run(
            ["node", "-p", "process.execPath"], check=True, capture_output=True, text=True
        ).stdout.strip()
        (tool / "node.txt").write_text(node)
        env = {
            "HOME": str(tool / "home"),
            "PATH": f"{Path(node).parent}:/usr/bin:/bin:/usr/sbin:/sbin",
            "TMPDIR": str(tool / "tmp"),
            "LANG": "en_US.UTF-8",
            "npm_config_cache": str(tool / "npm-cache"),
            "CI": "1",
            "DO_NOT_TRACK": "1",
            "CLAUDE_MEM_TELEMETRY": "0",
            "CLAUDE_MEM_ONLINE_OPTIN": "false",
            "CLAUDE_MEM_AUTO_UPDATE": "false",
            "CLAUDE_MEM_SKIP_SHELL_RC": "1",
        }
        cmd = ["npx", "--yes", f"claude-mem@{VERSION}", "install", "--ide", "claude-code"]
        cmd += ["--provider", "claude", "--no-auto-start"]
        done = subprocess.run(
            cmd,
            env=env,
            cwd=tool / "tmp",
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1800,
        )
        (tool / "install.log").write_text(done.stdout + done.stderr)
        if done.returncode or not self.plugin(tool).exists():
            raise RuntimeError(f"claude-mem install failed, see {tool / 'install.log'}")
        # One search downloads the embedding model and its runtime into the data directory.
        warm = Worker(tool, tool / "warm", self.plugin(tool))
        shutil.copytree(tool / "home" / ".claude-mem", warm.data)
        try:
            warm.start()
            self.load(warm, [{"id": "x", "date": "2026-01-01T00:00:00Z", "text": "x"}], "x")
            warm.wait_index(1800)
        finally:
            warm.stop()
        for name in ("models", "runtime"):
            (warm.data / name).rename(tool / name)
        (tool / ".ready").touch()
        return tool

    def plugin(self, tool: Path) -> Path:
        return tool / "home/.claude/plugins/cache/thedotmack/claude-mem" / VERSION

    # ── stores ───────────────────────────────────────────────────────

    def load(self, worker: Worker, records: list[dict], project: str) -> None:
        """The documented export/import path (POST /api/import): stored as is, no model call.

        ``claude-mem memory ingest`` would also take these notes, but tags them with a concept
        that the SessionStart hook leaves out, so nothing would ever be shown by itself.
        """
        batch: dict[str, list[dict]] = {"sessions": [], "observations": []}
        size = 0

        def send() -> None:
            reply = worker.api("POST", "/api/import", batch)
            if any(reply.get("rejected", {}).values()):
                raise RuntimeError(f"claude-mem refused records: {str(reply['rejected'])[:500]}")

        for record in records:
            stamp = datetime.fromisoformat(record["date"].replace("Z", "+00:00"))
            when = {"at": record["date"], "at_epoch": int(stamp.timestamp() * 1000)}
            session = {
                "content_session_id": record["id"],
                "memory_session_id": f"m-{record['id']}",
                "project": project,
                "platform_source": "claude",
                "user_prompt": None,
                "status": "completed",
            }
            for key, value in when.items():
                session[f"started_{key}"] = session[f"completed_{key}"] = value
            observation = {
                "memory_session_id": f"m-{record['id']}",
                "project": project,
                "text": None,
                "type": "discovery",
                "title": record.get("title", record["id"]),
                "subtitle": None,
                "facts": "[]",
                "narrative": doc_text(record) if "title" in record else record["text"],
                "concepts": '["what-changed"]',
                "files_read": "[]",
                "files_modified": "[]",
                "prompt_number": None,
                "discovery_tokens": 0,
                "created_at": when["at"],
                "created_at_epoch": when["at_epoch"],
            }
            grown = len(json.dumps([session, observation]).encode())
            # The worker takes at most 5 MiB a request.
            if batch["sessions"] and (size + grown > 4_000_000 or len(batch["sessions"]) == 500):
                send()
                batch, size = {"sessions": [], "observations": []}, 0
            batch["sessions"].append(session)
            batch["observations"].append(observation)
            size += grown
        send()

    def copy_data(self, tool: Path, source: Path, target: Path) -> None:
        """A stopped worker's data directory, with the large model files shared by link."""
        skip = ("models", "runtime", "logs", "backups", "run", "*.pid", "*.lock", "supervisor.json")
        skip += ("worker-heartbeat.json", "claude-mem.db*", "RULES-AND-TOOLS.md")
        shutil.copytree(source, target, ignore=shutil.ignore_patterns(*skip))
        for name in ("models", "runtime"):
            (target / name).symlink_to(tool / name)
        if (source / "claude-mem.db").exists():
            with (
                closing(sqlite3.connect(source / "claude-mem.db")) as old,
                closing(sqlite3.connect(target / "claude-mem.db")) as new,
            ):
                old.backup(new)

    def full_store(self, ctx: Context, tool: Path) -> Path:
        """Every record of the repository, embedded once; a task's store is cut down from it."""
        project = ctx.workspace.name
        names = "\n".join([project, *(f"{r['id']} {r['date']}" for r in ctx.records_all)])
        key = hashlib.sha256(names.encode()).hexdigest()[:10]
        store = ctx.cache / "stores" / f"claude-mem-{key}"
        if not (store / ".ready").exists():
            shutil.rmtree(store, ignore_errors=True)
            worker = Worker(tool, store, self.plugin(tool))
            self.copy_data(tool, tool / "home" / ".claude-mem", worker.data)
            began = time.monotonic()
            try:
                # The pauses only keep a desktop responsive while it indexes.
                worker.start(CLAUDE_MEM_EMBEDDING_BACKFILL_PAUSE_RATIO="0")
                self.load(worker, ctx.records_all, project)
                worker.wait_index(6 * 3600)
            finally:
                worker.stop()
            self.check(worker.data, {r["id"] for r in ctx.records_all})
            (store / "import_s.txt").write_text(f"{time.monotonic() - began:.0f}")
            (store / ".ready").touch()
        return store

    def task_store(self, ctx: Context, tool: Path) -> Path:
        full = self.full_store(ctx, tool)
        store = full.with_name(f"{full.name}-{ctx.store_key}")
        if not (store / ".ready").exists():
            shutil.rmtree(store, ignore_errors=True)
            worker = Worker(tool, store, self.plugin(tool))
            self.copy_data(tool, full / "data", worker.data)
            keep = {r["id"] for r in ctx.records}
            try:
                worker.start()
                for record in ctx.records_all:
                    if record["id"] not in keep:
                        name = urllib.parse.quote(record["id"], safe="")
                        worker.api("DELETE", f"/api/sessions/claude/{name}")
            finally:
                worker.stop()
            self.check(worker.data, keep)
            (store / ".ready").touch()
        return store

    def check(self, data: Path, wanted: set[str]) -> None:
        """Exactly the wanted records are stored, and nothing else has an embedding."""
        with closing(sqlite3.connect(data / "claude-mem.db")) as db:
            rows = db.execute("SELECT id, memory_session_id FROM observations").fetchall()
            vectors = db.execute("SELECT DISTINCT doc_id FROM search_vectors").fetchall()
        have = {name.removeprefix("m-") for _, name in rows}
        if have != wanted or {i for (i,) in vectors} != {i for i, _ in rows}:
            text = f"{len(have)} records and {len(vectors)} embedded, {len(wanted)} wanted"
            raise RuntimeError(f"claude-mem's store is not what the task may see: {text}")

    # ── one run ──────────────────────────────────────────────────────

    def worker(self, ctx: Context, tool: Path) -> Worker:
        return Worker(tool, ctx.state / "cm", ctx.state / "claude-mem")

    def prepare(self, ctx: Context) -> Setup:
        tool = self.tool(ctx)
        store = self.task_store(ctx, tool)
        plugin = ctx.state / "claude-mem"
        source = self.plugin(tool)
        shutil.copytree(source, plugin, ignore=shutil.ignore_patterns("node_modules"))
        (plugin / "node_modules").symlink_to(source / "node_modules")
        worker = self.worker(ctx, tool)
        self.copy_data(tool, store / "data", worker.data)
        # A user's worker is already up when a session starts. The hooks find this one.
        worker.start()
        worker.wait_index(300)

        wrap_hooks(plugin, worker.env)
        # Passed directly because --strict-mcp-config drops servers that come from a plugin.
        server = json.loads((plugin / ".mcp.json").read_text())["mcpServers"]["mcp-search"]
        (plugin / ".mcp.json").unlink()
        server["command"] = (tool / "node.txt").read_text()
        server["env"] = {**worker.env, "CLAUDE_PLUGIN_ROOT": str(plugin)}
        server["env"] |= dict.fromkeys(SECRETS, "")
        name = "plugin_claude-mem_mcp-search"
        rules = worker.data / "RULES-AND-TOOLS.md"  # the SessionStart text points the agent here
        return Setup(
            mcp={name: server},
            plugin_dirs=[plugin],
            allowed=[f"mcp__{name}__*", "Skill", f"Read(/{rules})"],
            readable=[rules],
            server_reads=[Path(server["command"]).resolve().parents[1]],  # Node, often under HOME
            info={"records": f"{len(ctx.records)}/{len(ctx.records)}", "port": worker.port},
        )

    def cleanup(self, ctx: Context) -> None:
        """Stop this run's worker. Call after the agent's process group is gone."""
        if (ctx.state / "cm" / "port").exists():
            self.worker(ctx, self.tool(ctx)).stop()
        kill_under(ctx.state)
