"""MemPalace's own Claude Code plugin (hooks, commands, skills, MCP server) over the past records.

Nothing of it runs by itself at session start: the agent has to choose a memory tool. The runner
should call ``cleanup(ctx)`` when the agent is done; it is a safety net, the server is a child of
the agent process.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tarfile
import time
import urllib.request
from pathlib import Path

from arm_claude_mem import kill_under, wrap_hooks
from arms import (
    SECRETS,
    Context,
    RepoInstructions,
    Setup,
    doc_name,
    managed_python,
    store_digest,
    write_docs,
)

VERSION = "3.12.1"
SDIST = (
    "https://files.pythonhosted.org/packages/14/fd/"
    "09bd757a75a421295ed715dd1df79b80c4243722ef6e39bcfd6528a52e98/mempalace-3.12.1.tar.gz"
)
SDIST_SHA256 = "b268c0d17e0540ae81b5437f055c9f964cab0a62fb42395c434efc34d524104a"
# The plugin's own delete tool, then the entity links ``mine`` would derive from what is left.
PRUNE = """
import json, sys
from mempalace.hallways import compute_hallways_for_wing
from mempalace import mcp_server
for source in json.load(open(sys.argv[1])):
    done = mcp_server.tool_delete_by_source(source, dry_run=False)
    if not done.get("success"):
        raise SystemExit(f"{source}: {done}")
compute_hallways_for_wing(sys.argv[2], col=mcp_server._get_collection())
"""
SOURCES = """
import json, sys
from mempalace import mcp_server
rows = mcp_server._fetch_all_metadata(mcp_server._get_collection())
print(json.dumps(sorted({row["source_file"] for row in rows})), file=open(sys.argv[1], "w"))
"""


class MemPalace(RepoInstructions):
    name = "mempalace"

    def revision(self) -> str:
        return f"{self.name} {VERSION}"

    def tool(self, ctx: Context) -> Path:
        tool = ctx.cache / "tools" / f"mempalace-{VERSION}"
        if (tool / ".ready").exists():
            return tool
        shutil.rmtree(tool, ignore_errors=True)
        tool.mkdir(parents=True)
        create = ["uv", "venv", "-q", "-p", "3.12", str(tool / "venv")]
        subprocess.run(create, check=True, env=managed_python(ctx.cache))
        cmd = ["uv", "pip", "install", "-q", "--cache-dir", str(tool / "uv-cache")]
        cmd += ["--python", str(tool / "venv" / "bin" / "python"), f"mempalace=={VERSION}"]
        subprocess.run(cmd, check=True)
        # The wheel has no plugin; the source archive of the same release does.
        archive = tool / "sdist.tar.gz"
        with urllib.request.urlopen(SDIST, timeout=120) as reply:
            archive.write_bytes(reply.read())
        if hashlib.sha256(archive.read_bytes()).hexdigest() != SDIST_SHA256:
            raise RuntimeError("the MemPalace source archive is not the pinned one")
        with tarfile.open(archive) as tar:
            prefix = f"mempalace-{VERSION}/.claude-plugin/"
            members = [m for m in tar.getmembers() if m.name.startswith(prefix)]
            tar.extractall(tool / "src", members=members, filter="data")
        # One small import downloads the embedding model.
        note = {"id": "x", "kind": "pr", "number": 1, "date": "2026-01-01", "title": "x"}
        write_docs([note | {"text": "The embedding model loads for this note. " * 5}], tool / "n")
        self.mine(tool, tool / "home", tool / "n", "x")
        (tool / ".ready").touch()
        return tool

    def env(self, tool: Path, home: Path) -> dict[str, str]:
        (home / ".mempalace").mkdir(parents=True, exist_ok=True)
        (home / "tmp").mkdir(exist_ok=True)
        models = tool / "chroma"
        models.mkdir(exist_ok=True)
        if not (home / ".cache").exists():
            (home / ".cache").mkdir()
            (home / ".cache" / "chroma").symlink_to(models)
        return {
            "HOME": str(home),
            "PATH": f"{tool / 'venv' / 'bin'}:/usr/bin:/bin",
            "TMPDIR": str(home / "tmp"),
            "LANG": "en_US.UTF-8",
            "MEMPALACE_PALACE_PATH": str(home / ".mempalace" / "palace"),
            "MEMPALACE_HOOKS_AUTO_SAVE": "false",
            "MEMPALACE_EMBEDDING_THREADS": "6",
        }

    def call(self, tool: Path, home: Path, *args: str) -> str:
        done = subprocess.run(
            [str(tool / "venv" / "bin" / args[0]), *args[1:]],
            env=self.env(tool, home),
            cwd=home,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if done.returncode:
            raise RuntimeError(f"{args[:2]}: {done.stdout[-600:]}{done.stderr[-600:]}")
        return done.stdout

    def mine(self, tool: Path, home: Path, notes: Path, wing: str) -> None:
        log = self.call(
            tool, home, "mempalace", "mine", str(notes), "--wing", wing, "--no-gitignore"
        )
        (home / "mine.log").write_text(log)

    def stored(self, tool: Path, home: Path) -> set[str]:
        self.call(tool, home, "python", "-P", "-c", SOURCES, str(home / "sources.json"))
        return set(json.loads((home / "sources.json").read_text()))

    def full_store(self, ctx: Context, tool: Path) -> Path:
        """Every record of the repository, embedded once; a task's store is cut down from it."""
        wing = ctx.workspace.name
        key = store_digest(ctx.records_all, wing, VERSION)
        store = ctx.cache / "stores" / f"mempalace-{key}"
        if not (store / ".ready").exists():
            shutil.rmtree(store, ignore_errors=True)
            write_docs(ctx.records_all, store / "notes")
            began = time.monotonic()
            self.mine(tool, store / "home", store / "notes", wing)
            (store / "import_s.txt").write_text(f"{time.monotonic() - began:.0f}")
            (store / ".ready").touch()
        return store

    def copy_home(self, source: Path, target: Path) -> None:
        (target / ".mempalace").mkdir(parents=True)
        shutil.copytree(source / ".mempalace" / "palace", target / ".mempalace" / "palace")
        for file in (source / ".mempalace").glob("hallways.sqlite3*"):
            shutil.copy2(file, target / ".mempalace" / file.name)

    def task_store(self, ctx: Context, tool: Path) -> Path:
        full = self.full_store(ctx, tool)
        store = full.with_name(f"{full.name}-{ctx.store_key}")
        if not (store / ".ready").exists():
            shutil.rmtree(store, ignore_errors=True)
            home = store / "home"
            self.copy_home(full / "home", home)
            keep = {str(full / "notes" / doc_name(r)) for r in ctx.records}
            drop = store / "drop.json"
            drop.write_text(json.dumps(sorted(self.stored(tool, home) - keep)))
            self.call(tool, home, "python", "-P", "-c", PRUNE, str(drop), ctx.workspace.name)
            have = self.stored(tool, home)
            if have != keep:
                text = f"{len(have - keep)} later notes, {len(keep - have)} missing"
                raise RuntimeError(f"the palace is not what the task may see: {text}")
            (store / "kept.txt").write_text(f"{len(have)}/{len(keep)}")
            (store / ".ready").touch()
        return store

    def prepare(self, ctx: Context) -> Setup:
        tool = self.tool(ctx)
        store = self.task_store(ctx, tool)
        home = ctx.state / "mp"
        self.copy_home(store / "home", home)
        env = self.env(tool, home)

        # The marketplace installs this folder as the plugin's root and names it in
        # marketplace.json. --plugin-dir reads a manifest instead, so the same name goes there.
        plugin = ctx.state / "mempalace"
        shutil.copytree(tool / "src" / f"mempalace-{VERSION}" / ".claude-plugin", plugin)
        (plugin / ".claude-plugin").mkdir()
        manifest = json.loads((plugin / "plugin.json").read_text())
        manifest = {key: manifest[key] for key in ("name", "version", "description", "author")}
        (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest))
        for name in ("plugin.json", "marketplace.json", ".mcp.json"):
            (plugin / name).unlink()
        wrap_hooks(plugin, env)
        name = "plugin_mempalace_mempalace"
        command = str(tool / "venv" / "bin" / "mempalace-mcp")
        return Setup(
            mcp={name: {"command": command, "args": [], "env": env | dict.fromkeys(SECRETS, "")}},
            plugin_dirs=[plugin],
            allowed=[f"mcp__{name}__*", "Skill"],
            # The interpreter is a link under HOME, through a second link beside it.
            server_reads=[(tool / "venv" / "bin" / "python").resolve().parents[2]],
            info={"records": (store / "kept.txt").read_text()},
        )

    def cleanup(self, ctx: Context) -> None:
        kill_under(ctx.state)
