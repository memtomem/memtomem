"""Memory arms: each turns the same past records into one agent setup.

An arm's ``prepare`` gets the records a task may see and returns what to add to ``claude -p``.
Every arm starts from the same workspace, model, tools, limits and prompt. To plug in another
tool, subclass ``Arm``, load ``ctx.records`` by the tool's own import path, and add it to ``ARMS``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
# What signs the agent in. No memory tool gets it.
SECRETS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
AGENT_FILES = ("CLAUDE.md", "AGENTS.md", "GEMINI.md", ".claude", ".cursor", ".mcp.json")


def managed_python(cache: Path) -> dict[str, str]:
    """uv's environment for an arm's venv: the interpreters under the bench root, never a system one.

    A server is shown the folder of its interpreter. For /usr/bin/python3 that would be the disk.
    """
    ours = {"UV_PYTHON_INSTALL_DIR": str(cache.parent / "python")}
    return os.environ | ours | {"UV_PYTHON_PREFERENCE": "only-managed"}


@dataclass
class Context:
    """What one run hands to its arm. ``state`` is outside the workspace."""

    records: list[dict]  # what this task may see
    records_all: list[dict]  # for building a store once; prune it to ``records`` before use
    evidence: list[dict]
    workspace: Path
    state: Path
    cache: Path
    store_key: str


@dataclass
class Setup:
    mcp: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    plugin_dirs: list[Path] = field(default_factory=list)
    allowed: list[str] = field(default_factory=list)
    readable: list[Path] = field(default_factory=list)
    prompt_prefix: str = ""
    system_append: str = ""
    server_reads: list[Path] = field(default_factory=list)  # what the server needs under HOME
    info: dict = field(default_factory=dict)


def doc_name(record: dict) -> str:
    return f"{record['date'][:10]}-{record['id']}.md"


def doc_text(record: dict) -> str:
    head = f"# {record['title']}\n\n{record['kind']} {record['number']}, {record['date'][:10]}"
    return f"{head}, {record.get('url', '')}\n\n{record['text'].strip()}\n"


def store_digest(records: list[dict], *more: str) -> str:
    """Names a store by all that goes into it, so that changed notes are never served from it."""
    text = "\n".join([*more, *(f"{r['date']} {doc_name(r)}\n{doc_text(r)}" for r in records)])
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def write_docs(records: list[dict], target: Path) -> None:
    target.mkdir(parents=True)
    for record in records:
        (target / doc_name(record)).write_text(doc_text(record), encoding="utf-8")


class Arm:
    """No memory at all: the repository's own agent instruction files are removed too."""

    name = "none"
    keep_agent_files = False

    def prepare(self, ctx: Context) -> Setup:
        return Setup()

    def revision(self) -> str:
        """Identifies the version under test, so that runs of two versions are never mixed."""
        return self.name

    def cleanup(self, ctx: Context) -> None:
        """Stop what ``prepare`` started. Called after the agent, and again if anything raised."""


class RepoInstructions(Arm):
    """The repository's own CLAUDE.md / AGENTS.md as committed at the base commit."""

    name = "claude-md"
    keep_agent_files = True


class Oracle(RepoInstructions):
    """Upper bound: the records a grader marked as deciding the task are put in the prompt."""

    name = "oracle"

    def prepare(self, ctx: Context) -> Setup:
        if not ctx.evidence:
            return Setup()
        notes = "\n\n---\n\n".join(doc_text(r) for r in ctx.evidence)
        return Setup(prompt_prefix=f"<project-notes>\n{notes}\n</project-notes>\n\n")


class AutoMemory(RepoInstructions):
    """Claude Code's own auto memory: one topic file per record and a MEMORY.md index.

    Claude Code has no importer, so this layout is ours: newest first, one line per record, cut at
    the documented load limit (200 lines or 25 KB). Every topic file stays readable on demand.
    """

    name = "auto-memory"

    def prepare(self, ctx: Context) -> Setup:
        memory = ctx.state / "memory"
        write_docs(ctx.records, memory)
        lines, size = [], 0
        for record in reversed(ctx.records):
            line = f"- [{record['title'][:110]}]({doc_name(record)})"
            size += len(line.encode()) + 1
            if len(lines) == 200 or size > 25_000:
                break
            lines.append(line)
        (memory / "MEMORY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return Setup(
            settings={"autoMemoryEnabled": True, "autoMemoryDirectory": str(memory)},
            readable=[memory],
            allowed=[f"Read(/{memory}/**)"],
            info={"index_lines": len(lines)},
        )


class NotesFolder(RepoInstructions):
    """No product: the same records as Markdown files the agent can grep, and one line saying so."""

    name = "notes-folder"

    def prepare(self, ctx: Context) -> Setup:
        notes = ctx.state / "notes"
        write_docs(ctx.records, notes)
        line = f"Past project records are Markdown files in {notes}."
        return Setup(system_append=line, readable=[notes], allowed=[f"Read(/{notes}/**)"])


def refused_notes(log: str) -> set[str]:
    """The notes that ``mm index`` lists as blocked by the redaction guard."""
    found: set[str] = set()
    for block in re.split(r"(?m)^  \d+ file\(s\) blocked by redaction guard:\n", log)[1:]:
        for line in block.split("\n"):
            if not (path := re.fullmatch(r"    (\S.*\.md)", line)):
                break
            found.add(path[1].rsplit("/", 1)[-1])
    return found


class Memtomem(RepoInstructions):
    """memtomem's Claude Code plugin with this checkout's server, over the past records."""

    name = "memtomem"
    dense = True

    def __init__(self, checkout: Path = REPO, label: str = "") -> None:
        self.checkout = checkout
        if label:
            self.name = f"{self.name}@{label}"

    def revision(self) -> str:
        paths = ["packages/memtomem/src", "packages/memtomem-claude-plugin"]
        git = ["git", "-C", str(self.checkout)]
        trees = [f"HEAD:{path}" for path in paths]
        head = subprocess.run(
            [*git, "rev-parse", *trees], check=True, capture_output=True, text=True
        ).stdout.split()
        dirty = subprocess.run(
            [*git, "diff", "HEAD", "--", *paths], check=True, capture_output=True
        )
        # New files count too: the plugin folder is copied whole and the source is used in place.
        new = subprocess.run(
            [*git, "ls-files", "--others", "--exclude-standard", "-z", "--full-name", "--", *paths],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split("\0")
        found = dirty.stdout
        for name in filter(None, new):
            found += name.encode() + b"\0" + (self.checkout / name).read_bytes()
        edits = hashlib.sha256(found).hexdigest()[:8] if found else "clean"
        return "-".join([*(tree[:10] for tree in head), edits])

    def python(self, ctx: Context) -> Path:
        tag = hashlib.sha256(str(self.checkout).encode()).hexdigest()[:8]
        venv = ctx.cache / "tools" / f"memtomem-{tag}"
        python = venv / "bin" / "python"
        if not (venv / ".ready").exists():
            create = ["uv", "venv", "-q", "--clear", "-p", "3.12", str(venv)]
            subprocess.run(create, check=True, env=managed_python(ctx.cache))
            target = f"{self.checkout / 'packages' / 'memtomem'}[onnx]"
            cmd = ["uv", "pip", "install", "-q", "--python", str(python), "-e", target]
            subprocess.run(cmd, check=True)
            (venv / ".ready").touch()
        return python

    def env(self, home: Path) -> dict[str, str]:
        runtime = home / "runtime"
        return {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "LANG": "en_US.UTF-8",
            "PYTHON_DOTENV_DISABLED": "1",
            "ORT_DISABLE_TELEMETRY": "1",
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HOME": os.environ.get("HF_HOME", str(Path.home() / ".cache" / "huggingface")),
            # The override is honoured only beside PYTEST_CURRENT_TEST.
            "_MEMTOMEM_TEST_RUNTIME_DIR": str(runtime),
            "PYTEST_CURRENT_TEST": "memory-bench",
            "MEMTOMEM_TOOL_MODE": "core",
            "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage",
        }

    def config(self, home: Path, notes: Path) -> str:
        config: dict = {
            "storage": {"sqlite_path": str(home / "memtomem.db")},
            "indexing": {"memory_dirs": [str(notes)]},
        }
        if self.dense:
            model = {"provider": "onnx", "model": "multilingual-e5-small", "dimension": 384}
            config["embedding"] = {**model, "threads": 8}
        else:
            config["embedding"] = {"provider": "none", "dimension": 384}
            config["search"] = {"enable_dense": False}
        return json.dumps(config)

    def run(self, ctx: Context, home: Path, *args: str) -> str:
        cmd = [str(self.python(ctx)), "-P", *args]
        done = subprocess.run(
            cmd, env=self.env(home), cwd=home, capture_output=True, text=True, check=False
        )
        log = done.stdout + done.stderr
        # ``mm index`` also exits 1 when the redaction guard refuses some notes; those stay out,
        # and task_store() fails on any other note that is missing. Any other code, such as that
        # of a signal, is a failure even after the refusals were printed.
        refused = done.returncode == 1 and "index" in args and refused_notes(log)
        if done.returncode and not refused:
            raise RuntimeError(f"{args[-3:]}: {done.stdout[-800:]}{done.stderr[-800:]}")
        return log

    def full_store(self, ctx: Context) -> Path:
        """Every record of the repository, indexed once; a task's store is pruned from it."""
        kind = "dense" if self.dense else "bm25"
        records = ctx.records_all
        key = store_digest(records, self.revision())
        store = ctx.cache / "stores" / f"{kind}-{key}"
        if not (store / ".ready").exists():
            shutil.rmtree(store, ignore_errors=True)
            write_docs(records, store / "notes")
            (store / ".memtomem").mkdir()
            (store / "runtime").mkdir(mode=0o700)
            (store / ".memtomem" / "config.json").write_text(self.config(store, store / "notes"))
            code = "from memtomem.cli import cli; cli(prog_name='mm')"
            log = self.run(ctx, store, "-c", code, "index", str(store / "notes"))
            (store / "index.log").write_text(log)
            (store / ".ready").touch()
        return store

    def task_store(self, ctx: Context) -> Path:
        full = self.full_store(ctx)
        store = full.with_name(f"{full.name}-{ctx.store_key}")
        if not (store / ".ready").exists():
            shutil.rmtree(store, ignore_errors=True)
            self.copy_store(full, store)
            records = ctx.records
            keep = store / "keep.json"
            wanted = {doc_name(r) for r in records}
            keep.write_text(json.dumps(sorted(wanted)))
            kept = self.run(ctx, store, str(HERE / "memtomem_prune.py"), str(keep))
            # The model loader may print a warning around this line.
            line = next(x for x in kept.splitlines() if x.startswith("KEPT "))
            have = set(json.loads(line.removeprefix("KEPT ")))
            # The redaction guard refuses some notes, as it would for a user. Any other note
            # that is missing is a failed import.
            lost = wanted - have - refused_notes((full / "index.log").read_text())
            if lost:
                (full / ".ready").unlink()  # the next call indexes again
                raise RuntimeError(f"{len(lost)} of {len(wanted)} records were not indexed")
            (store / "kept.txt").write_text(f"{len(have)}/{len(wanted)}")
            (store / ".ready").touch()
        return store

    def copy_store(self, source: Path, home: Path) -> None:
        for name in (".memtomem", "notes"):
            (home / name).mkdir(parents=True)
        (home / "runtime").mkdir(mode=0o700)
        with (
            closing(sqlite3.connect(f"file:{source / 'memtomem.db'}?mode=ro", uri=True)) as old,
            closing(sqlite3.connect(home / "memtomem.db")) as new,
        ):
            old.backup(new)
        (home / ".memtomem" / "config.json").write_text(self.config(home, home / "notes"))

    def prepare(self, ctx: Context) -> Setup:
        python = self.python(ctx)
        store = self.task_store(ctx)
        home = ctx.state / "mm"
        self.copy_store(store, home)

        plugin = ctx.state / "memtomem"
        shutil.copytree(self.checkout / "packages" / "memtomem-claude-plugin", plugin)
        code = "from memtomem._server_entry import main; main([])"
        server = {"command": str(python), "args": ["-P", "-c", code], "env": self.env(home)}
        # --strict-mcp-config keeps the user's own connectors out, and drops plugin servers with
        # them. So the server is passed directly, under the name the plugin would give it.
        (plugin / ".mcp.json").unlink()
        name = "plugin_memtomem_memtomem"
        hub = Path(self.env(home)["HF_HOME"])
        return Setup(
            mcp={name: server},
            plugin_dirs=[plugin],
            allowed=[f"mcp__{name}__*", "Skill"],
            server_reads=[python.resolve().parents[2], self.checkout / "packages", hub],
            info={"records": (store / "kept.txt").read_text()},
        )


class MemtomemBm25(Memtomem):
    """The same without an embedding model: keyword search only."""

    name = "memtomem-bm25"
    dense = False


ARMS: dict[str, Arm] = {
    arm.name: arm
    for arm in (
        Arm(),
        RepoInstructions(),
        Oracle(),
        AutoMemory(),
        NotesFolder(),
        Memtomem(),
        MemtomemBm25(),
    )
}


def add_variant(spec: str) -> None:
    """``label=<checkout>``: memtomem from another checkout, as arms ``memtomem@label`` etc.

    A store is named by the version that built it, so two versions never share one.
    """
    label, _, path = spec.partition("=")
    checkout = Path(path).resolve()
    if not label or not (checkout / "packages" / "memtomem" / "pyproject.toml").exists():
        raise SystemExit(f"--variant wants label=<memtomem checkout>, got {spec!r}")
    for kind in (Memtomem, MemtomemBm25):
        arm = kind(checkout, label)
        ARMS[arm.name] = arm
