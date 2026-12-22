"""Memory and search latency of plugin-launched servers, standalone and with ``--shared`` (#4307).

Launches N MCP stdio sessions with the command and environment of the Claude Code plugin
(``packages/memtomem-claude-plugin/.mcp.json``), as shipped (``standalone``) and with
``--shared NAME`` added (``shared``). Every session runs under a scratch ``HOME`` with the
ONNX E5-small embedder configured and the reranker off, so the store, the configuration and
the daemon are this run's own. Per run it records:

* whether each session joined the daemon (``mem_status`` → ``Shared daemon:``);
* RSS and ``phys_footprint`` of every process of the run, after every session has loaded
  the embedder (a dense-only search that must find its expected hit);
* the latency of one session's searches with another session idle, and while that other
  session force re-indexes a corpus, paired query by query.

Nothing is downloaded: uv and the Hugging Face hub run offline against the existing caches,
and a missing interpreter, package or model stops the run. The harness itself needs the
``mcp`` client SDK and ``memtomem.privacy`` (to pre-filter the re-index corpus), so run it
with the project's environment::

    .venv/bin/python tools/shared-daemon-memory/measure.py --output results.json

macOS only: it reads ``phys_footprint`` with ``footprint(1)``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mcp import ClientSession, MCPError, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parents[2]
PLUGIN_MCP_JSON = REPO / "packages" / "memtomem-claude-plugin" / ".mcp.json"
SEARCH_CORPUS = REPO / "examples" / "onboarding" / "slateharbor" / "project"
REINDEX_CORPUS = REPO / "docs"

EMBEDDING = {"provider": "onnx", "model": "multilingual-e5-small", "dimension": 384}

# Dense-only warm-up: no word in common with the hit it must return.
WARMUP_QUERY = "money back window shortened after the books were closed"
WARMUP_EXPECTED = "/billing/"
WARMUP_EXPECTED_TEXT = "refund"

QUERIES = (
    "refund eligibility after settlement closed",
    "환불 가능 기간 조정",
    "recovery codes reissue",
    "로그인 시도 제한 정책",
    "notification retry backoff",
    "작업 큐 재시도 한도",
    "file upload size limit",
    "결제 장애 회고",
    "session timeout policy",
    "운영 설정과 staging 값 비교",
    "rate limit for password reset",
    "배운 점과 채택 결정",
)
ROUNDS = 3
SEARCH_TIMEOUT_S = 120.0
MIN_CONTENDED_PAIRS = 10
SETTLE_SNAPSHOTS = 3
SETTLE_INTERVAL_S = 5.0
DAEMON_APPEAR_WAIT_S = 15.0

SHARED_LINE = re.compile(r"^Shared daemon:\s+(\S+) \(pid (\d+), (\d+) connection\(s\)\)$", re.M)
NOT_JOINED_LINE = re.compile(r"^Shared daemon:\s+(\S+) not joined \((.*)\)$", re.M)
DENSE_COUNT = re.compile(r"(?:^| )Dense:(\d+)")
# The source field runs to the next `` | `` (a path may contain spaces).
RESULT_PATH = re.compile(r"^\*\*\[\d+\]\*\* score=[^|]+\| id=[^|]+\| (.+?)(?: \| |$)", re.M)


class RunFailed(Exception):
    """A precondition of the measurement did not hold; the run is not reported."""


@dataclass
class Machine:
    real_home: Path
    model_cache: Path
    uv_cache: Path
    uv_python: Path


@dataclass
class Scratch:
    root: Path
    home: Path
    memories: Path
    store: Path
    search_corpus: Path
    reindex_corpus: Path
    search_files: int = 0
    reindex_manifest: list[dict[str, Any]] = field(default_factory=list)


def _redact(text: str, scratch: Scratch | None, machine: Machine) -> str:
    if scratch is not None:
        text = text.replace(str(scratch.root), "<scratch>")
    return text.replace(str(machine.real_home), "~")


def _run(
    argv: list[str], env: dict[str, str], cwd: Path, timeout: float = 120.0
) -> tuple[int, str]:
    done = subprocess.run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return done.returncode, done.stdout + done.stderr


def _uv(argv: list[str]) -> str:
    done = subprocess.run(["uv", *argv], capture_output=True, text=True, check=True, timeout=60)
    return done.stdout.strip()


def discover_machine() -> Machine:
    """The real caches, resolved before any child gets a scratch ``HOME``."""
    real_home = Path.home()
    cache_env = os.environ.get("MEMTOMEM_FASTEMBED_CACHE") or os.environ.get("FASTEMBED_CACHE_PATH")
    model_cache = Path(cache_env or real_home / ".memtomem" / "cache" / "fastembed")
    return Machine(
        real_home=real_home,
        model_cache=model_cache.expanduser().resolve(),
        uv_cache=Path(_uv(["cache", "dir"])).resolve(),
        uv_python=Path(_uv(["python", "dir"])).resolve(),
    )


def plugin_entry() -> dict[str, Any]:
    entry = json.loads(PLUGIN_MCP_JSON.read_text(encoding="utf-8"))["mcpServers"]["memtomem"]
    assert entry["args"][-1] == "memtomem-server", entry["args"]
    return entry


def child_env(entry: dict[str, Any], machine: Machine, home: Path) -> dict[str, str]:
    """The environment every child is given.

    The CLI probes get exactly this. The MCP SDK's ``stdio_client`` merges it over its
    own POSIX defaults (``HOME``, ``LOGNAME``, ``PATH``, ``SHELL``, ``TERM``, ``USER``),
    so a server also sees ``LOGNAME``, ``SHELL``, ``TERM`` and ``USER``; ``HOME`` and
    ``PATH`` are the values set here. The isolation keys are set after the plugin's own
    variables, so a future plugin entry cannot override them.
    """
    env = dict(entry.get("env", {}))
    env.update(
        {
            "HOME": str(home),
            "PATH": os.environ["PATH"],
            "PYTHON_DOTENV_DISABLED": "1",
            "FASTEMBED_CACHE_PATH": str(machine.model_cache),
            "UV_CACHE_DIR": str(machine.uv_cache),
            "UV_PYTHON_INSTALL_DIR": str(machine.uv_python),
            "UV_OFFLINE": "1",
            "HF_HUB_OFFLINE": "1",
        }
    )
    return env


def mm_argv(entry: dict[str, Any], *args: str) -> list[str]:
    """``mm`` from the same uvx environment the plugin's server runs in."""
    return [entry["command"], *entry["args"][:-1], "mm", *args]


def make_scratch(base: Path) -> Scratch:
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="m4307-", dir=base)))
    scratch = Scratch(
        root=root,
        home=root / "home",
        memories=root / "memories",
        store=root / "store" / "memtomem.db",
        search_corpus=root / "corpus" / "search",
        reindex_corpus=root / "corpus" / "reindex",
    )
    try:
        (scratch.home / ".memtomem").mkdir(parents=True)
        scratch.memories.mkdir()
        scratch.store.parent.mkdir()
        scratch.search_files = stage_search_corpus(scratch.search_corpus)
        scratch.reindex_manifest = stage_reindex_corpus(scratch.reindex_corpus)
        config = {
            "embedding": EMBEDDING,
            "rerank": {"enabled": False},
            "search": {"cache_ttl": 0},
            "storage": {"backend": "sqlite", "sqlite_path": str(scratch.store)},
            # The corpora sit outside the memory directory and are indexed by path, so no
            # server's watcher indexes anything by itself during a trial.
            "indexing": {"memory_dirs": [str(scratch.memories)]},
        }
        (scratch.home / ".memtomem" / "config.json").write_text(json.dumps(config, indent=2))
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return scratch


def tracked_files(directory: Path) -> list[Path]:
    """The files git tracks under ``directory``, sorted.

    A checkout also holds files nobody committed (``.DS_Store``, ``__pycache__``); the
    indexer skips some of them, so copying them would break the file-count check.
    """
    out = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "-z", "--", str(directory.relative_to(REPO))],
        capture_output=True,
        check=True,
        timeout=60,
    ).stdout
    files = sorted(REPO / name for name in out.decode("utf-8").split("\0") if name)
    if not files:
        raise RunFailed(f"git tracks no file under {directory.relative_to(REPO)}")
    return files


def stage_search_corpus(target: Path) -> int:
    """Copy the tracked files of the Slateharbor sample project; return how many."""
    files = tracked_files(SEARCH_CORPUS)
    for source in files:
        destination = target / source.relative_to(SEARCH_CORPUS)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    return len(files)


def stage_reindex_corpus(target: Path) -> list[dict[str, Any]]:
    """Copy the repo's tracked ``docs/**/*.md`` that the redaction guard would not block."""
    from memtomem.privacy import scan_with_escape_views

    manifest = []
    for source in (f for f in tracked_files(REINDEX_CORPUS) if f.suffix == ".md"):
        data = source.read_bytes()
        if scan_with_escape_views(data.decode("utf-8")):
            continue
        relative = source.relative_to(REPO)
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        manifest.append(
            {
                "path": relative.as_posix(),
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    if not manifest:
        raise RunFailed("no re-index corpus file passed the redaction pre-filter")
    return manifest


# ── processes ────────────────────────────────────────────────────────────────


def _process_table() -> dict[int, tuple[int, int, str]]:
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,rss=,comm="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    table = {}
    for line in out.splitlines():
        pid, ppid, rss, comm = line.split(None, 3)
        table[int(pid)] = (int(ppid), int(rss), comm.strip())
    return table


def _descendants(table: dict[int, tuple[int, int, str]], root: int) -> list[int]:
    found, frontier = [], [root]
    while frontier:
        parent = frontier.pop()
        for pid, (ppid, _, _) in table.items():
            if ppid == parent and pid not in found:
                found.append(pid)
                frontier.append(pid)
    return found


def _phys_footprint(pid: int) -> int:
    out = subprocess.run(
        ["footprint", "-f", "bytes", "--noCategories", "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    match = re.search(r"phys_footprint: (\d+) B", out)
    if match is None:
        raise RunFailed(f"footprint gave no phys_footprint for pid {pid}")
    return int(match.group(1))


def snapshot(phase: str, sessions: int, daemon_pid: int | None) -> dict[str, Any]:
    """Every process of the run; a missing process rejects the sample.

    RSS comes from one ``ps`` table; ``phys_footprint`` is read right after it, one
    process at a time.
    """
    table = _process_table()
    pids = _descendants(table, os.getpid())
    if daemon_pid is not None:
        if daemon_pid not in table:
            raise RunFailed(f"daemon pid {daemon_pid} is gone at {phase}")
        pids += [daemon_pid, *_descendants(table, daemon_pid)]
    processes = []
    for pid in dict.fromkeys(pids):
        ppid, rss_kib, comm = table[pid]
        name = Path(comm).name
        if name in ("ps", "footprint"):
            continue
        if pid == daemon_pid:
            role = "daemon"
        elif name in ("uv", "uvx"):
            role = "launcher"
        else:
            role = "server"
        processes.append(
            {
                "role": role,
                "pid": pid,
                "ppid": ppid,
                "exe": name,
                "rss_bytes": rss_kib * 1024,
                "phys_footprint_bytes": _phys_footprint(pid),
            }
        )
    servers = [p for p in processes if p["role"] == "server"]
    if len(servers) != sessions:
        raise RunFailed(f"{phase}: expected {sessions} server processes, found {len(servers)}")

    def total(key: str, roles: tuple[str, ...]) -> int:
        return sum(p[key] for p in processes if p["role"] in roles)

    without_launchers = ("server", "daemon")
    everything = ("server", "daemon", "launcher")
    return {
        "phase": phase,
        "taken_at_monotonic_s": time.monotonic(),
        "processes": processes,
        "summed_rss_bytes": total("rss_bytes", without_launchers),
        "summed_phys_footprint_bytes": total("phys_footprint_bytes", without_launchers),
        "summed_rss_bytes_with_launchers": total("rss_bytes", everything),
        "summed_phys_footprint_bytes_with_launchers": total("phys_footprint_bytes", everything),
    }


# ── sessions ─────────────────────────────────────────────────────────────────


async def call(session: ClientSession, tool: str, args: dict[str, Any]) -> str:
    try:
        result = await session.call_tool(tool, args)
    except MCPError as exc:
        # A JSON-RPC error or a closed connection (a server or daemon that died).
        raise RunFailed(f"{tool}: {type(exc).__name__}: {exc}") from None
    text = "\n".join(c.text for c in result.content if hasattr(c, "text"))
    if result.is_error:
        raise RunFailed(f"{tool} failed: {text[:500]}")
    return text


def _status_path(value: str, scratch: Scratch) -> Path:
    """A path ``mem_status`` printed, with ``~`` read as the child's own ``HOME``."""
    if value == "~" or value.startswith("~/"):
        value = str(scratch.home) + value[1:]
    return Path(os.path.realpath(value))


def check_isolation(status: str, scratch: Scratch) -> None:
    db = re.search(r"^DB path:\s+(.+)$", status, re.M)
    if db is None or _status_path(db.group(1).strip(), scratch) != scratch.store:
        raise RunFailed("mem_status does not name the scratch store")
    sources = re.search(r"^User sources:\s+(\d+)\n((?:  - .+\n?)*)", status, re.M)
    listed = [] if sources is None else re.findall(r"^  - (.+)$", sources.group(2), re.M)
    if [_status_path(s.strip(), scratch) for s in listed] != [scratch.memories]:
        raise RunFailed("mem_status does not name exactly the scratch memory directory")


def check_runtime_profile(version_json: str) -> dict[str, Any]:
    payload = json.loads(version_json)
    profile = payload["runtime_profile"]
    if profile["embedding"] != EMBEDDING:
        raise RunFailed(f"unexpected embedding profile {profile['embedding']}")
    if profile["rerank"]["enabled"] is not False:
        raise RunFailed("the reranker is enabled")
    return {
        "version": str(payload["version"]),
        "embedding": profile["embedding"],
        "rerank_enabled": profile["rerank"]["enabled"],
    }


def dense_coverage(status: str) -> tuple[int, int]:
    """``(vectors, chunks)`` from ``mem_status``'s ``Dense vectors: X/Y`` line."""
    match = re.search(r"^Dense vectors:\s+(\d+)/(\d+)", status, re.M)
    if match is None:
        raise RunFailed("mem_status has no Dense vectors line")
    return int(match.group(1)), int(match.group(2))


def join_state(status: str) -> dict[str, Any]:
    """The ``Shared daemon:`` line: joined, refused, absent, or a line not understood."""
    joined = SHARED_LINE.search(status)
    if joined:
        return {
            "state": "joined",
            "name": joined.group(1),
            "daemon_pid": int(joined.group(2)),
            "connections": int(joined.group(3)),
        }
    refused = NOT_JOINED_LINE.search(status)
    if refused:
        return {"state": "not_joined", "name": refused.group(1), "reason": refused.group(2)}
    if re.search(r"^Shared daemon:", status, re.M):
        return {"state": "malformed"}
    return {"state": "absent"}


def check_joins(joins: list[dict[str, Any]], name: str | None, sessions: int) -> int | None:
    """The daemon pid every session joined, or ``None`` standalone; raises otherwise."""
    if name is None:
        if any(j["state"] != "absent" for j in joins):
            raise RunFailed(f"a standalone session reports a shared daemon: {joins}")
        return None
    pids = {j.get("daemon_pid") for j in joins}
    expected = {"state": "joined", "name": name, "connections": sessions}
    if len(pids) != 1 or any({k: j.get(k) for k in expected} != expected for j in joins):
        raise RunFailed(f"not every session joined daemon {name} with {sessions}: {joins}")
    return pids.pop()


def _pipeline_summary(output: str) -> str | None:
    """The server's own summary line, which ends a verbose result after ``---``."""
    marker = "\n---\npipeline: "
    at = output.rfind(marker)
    if at < 0:
        return None
    return output[at + len(marker) :].split("\n", 1)[0]


def dense_check(output: str) -> tuple[bool, int, list[str]]:
    """``(valid, dense candidates, result blocks)`` of a verbose ``mem_search``."""
    pipeline = _pipeline_summary(output)
    if pipeline is None:
        return False, 0, []
    dense = DENSE_COUNT.search(pipeline)
    count = int(dense.group(1)) if dense else 0
    valid = count > 0 and "-err:" not in pipeline
    body = output[: output.rfind("\n---\npipeline: ")]
    blocks = re.split(r"(?m)^(?=\*\*\[\d+\]\*\* )", body)[1:]
    return valid, count, blocks


def search_args(query: str, **extra: Any) -> dict[str, Any]:
    return {"query": query, "output_format": "verbose", "top_k": 5, **extra}


async def warm_up(session: ClientSession) -> dict[str, Any]:
    started = time.monotonic()
    output = await call(session, "mem_search", search_args(WARMUP_QUERY, bm25_weight=0))
    elapsed = time.monotonic() - started
    valid, dense, blocks = dense_check(output)
    hit = None
    for block in blocks:
        path = RESULT_PATH.match(block)
        if path and WARMUP_EXPECTED in path.group(1) and WARMUP_EXPECTED_TEXT in block:
            hit = path.group(1)
            break
    if not (valid and hit):
        top = [m.group(1) for b in blocks[:3] if (m := RESULT_PATH.match(b))]
        raise RunFailed(f"dense-only warm-up failed (dense={dense}, hit={hit}, top={top})")
    return {
        "elapsed_s": elapsed,
        "dense_candidates": dense,
        "expected_hit": hit[hit.find(WARMUP_EXPECTED) :],
    }


def index_acceptance(output: str, files: int | None = None) -> dict[str, Any]:
    """Counters of a ``mem_index`` result; accepted when every chunk of every file embedded.

    ``files`` is how many files the corpus holds, when the caller knows it.
    """

    def count(label: str) -> int:
        match = re.search(rf"^- {re.escape(label)}: (\d+)", output, re.M)
        return int(match.group(1)) if match else -1

    duration = re.search(r"^- Duration: (\d+)ms", output, re.M)
    stats = {
        "files": count("Files scanned"),
        "chunks": count("Total chunks"),
        "indexed": count("Indexed"),
        "blocked": count("Blocked (redaction)"),
        "server_duration_ms": int(duration.group(1)) if duration else -1,
        "errors": "\n- Errors" in output,
        "missing_vectors": "\n- No embedding:" in output,
    }
    stats["accepted"] = (
        output.startswith("Indexing complete:")
        and stats["files"] > 0
        and (files is None or stats["files"] == files)
        and stats["chunks"] > 0
        and stats["indexed"] == stats["chunks"]
        and stats["blocked"] == 0
        and not stats["errors"]
        and not stats["missing_vectors"]
    )
    return stats


async def timed_search(session: ClientSession, query: str) -> dict[str, Any]:
    started = time.monotonic()
    try:
        output = await asyncio.wait_for(
            call(session, "mem_search", search_args(query)), SEARCH_TIMEOUT_S
        )
    except TimeoutError:
        return {"query": query, "start": started, "end": None, "timed_out": True}
    except RunFailed as exc:
        return {"query": query, "start": started, "end": time.monotonic(), "failed": str(exc)}
    ended = time.monotonic()
    valid, dense, _ = dense_check(output)
    return {
        "query": query,
        "start": started,
        "end": ended,
        "elapsed_s": ended - started,
        "valid": valid,
        "dense_candidates": dense,
    }


async def search_rounds(session: ClientSession) -> list[dict[str, Any]]:
    samples = []
    for round_no in range(ROUNDS):
        for index, query in enumerate(QUERIES):
            sample = await timed_search(session, query)
            sample["occurrence"] = [round_no, index]
            samples.append(sample)
    return samples


def _nearest_rank(values: list[float], fraction: float) -> float:
    """The nearest-rank percentile: the ``ceil(fraction * n)``-th smallest value."""
    ordered = sorted(values)
    return ordered[max(1, math.ceil(fraction * len(ordered))) - 1]


def summarize(values: list[float]) -> dict[str, float | int]:
    if not values:
        return {"count": 0}
    return {
        "count": len(values),
        "p50_s": _nearest_rank(values, 0.5),
        "p95_s": _nearest_rank(values, 0.95),
        "max_s": max(values),
    }


def _outcomes(samples: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"attempted": len(samples), "valid": 0, "invalid": 0, "failed": 0, "timed_out": 0}
    for sample in samples:
        if sample.get("timed_out"):
            counts["timed_out"] += 1
        elif "failed" in sample:
            counts["failed"] += 1
        elif sample.get("valid"):
            counts["valid"] += 1
        else:
            counts["invalid"] += 1
    return counts


async def contention(
    a: ClientSession, b: ClientSession, scratch: Scratch, files: int
) -> dict[str, Any]:
    idle = await search_rounds(b)

    async def timed_index() -> tuple[float, float, str]:
        # Taken around the call itself: the window is when A's request was in flight.
        started = time.monotonic()
        output = await call(a, "mem_index", {"path": str(scratch.reindex_corpus), "force": True})
        return started, time.monotonic(), output

    index_task = asyncio.create_task(timed_index())
    await asyncio.sleep(0)  # let the index request go out before the first search
    contended = await search_rounds(b)
    index_start, index_end, index_output = await index_task

    def offset(moment: float | None) -> float | None:
        return None if moment is None else moment - index_start

    pairs, excluded = [], {"not_contended": 0, "invalid": 0}
    timeline = []
    for quiet, busy in zip(idle, contended, strict=True):
        timeline.append(
            {
                "occurrence": busy["occurrence"],
                "start_offset_s": offset(busy["start"]),
                "end_offset_s": offset(busy["end"]),
            }
        )
        if not index_start <= busy["start"] <= index_end:
            excluded["not_contended"] += 1
            continue
        if not (quiet.get("valid") and busy.get("valid")):
            excluded["invalid"] += 1
            continue
        pairs.append(
            {
                "occurrence": busy["occurrence"],
                "query": busy["query"],
                "idle_s": quiet["elapsed_s"],
                "contended_s": busy["elapsed_s"],
                "crossed_index_end": busy["end"] > index_end,
            }
        )
    index_stats = index_acceptance(index_output, files)
    measured = index_stats["accepted"] and len(pairs) >= MIN_CONTENDED_PAIRS
    return {
        "measured": measured,
        "index": {**index_stats, "elapsed_s": index_end - index_start},
        "search_timeout_s": SEARCH_TIMEOUT_S,
        "idle_outcomes": _outcomes(idle),
        "contended_outcomes": _outcomes(contended),
        "excluded_pairs": excluded,
        "pairs": pairs,
        "contended_timeline": timeline,
        "idle": summarize([p["idle_s"] for p in pairs]),
        "contended": summarize([p["contended_s"] for p in pairs]),
    }


# ── daemon ownership ─────────────────────────────────────────────────────────


def daemon_status(
    entry: dict[str, Any], env: dict[str, str], cwd: Path, name: str
) -> tuple[int, str]:
    return _run(mm_argv(entry, "daemon", "status", name, "--json"), env, cwd)


def stop_own_daemon(
    entry: dict[str, Any], env: dict[str, str], cwd: Path, name: str
) -> dict[str, Any]:
    """Stop the daemon of this run's name; the name was free before launch, so it is ours.

    Fails closed: ``mm daemon stop`` runs only when ``status`` reported the daemon (exit
    0), never when it could not tell (any exit but 0 and 3). ``confirmed`` is true only
    when no daemon of the name is left.
    """
    step = "status"
    try:
        deadline = time.monotonic() + DAEMON_APPEAR_WAIT_S
        code, out = daemon_status(entry, env, cwd, name)
        while code == 3 and time.monotonic() < deadline:
            time.sleep(1.0)
            code, out = daemon_status(entry, env, cwd, name)
        if code == 3:
            result: dict[str, Any] = {"present": False, "confirmed": True}
        elif code != 0:
            result = {"present": None, "confirmed": False, "status_exit": code, "status": out}
        else:
            step = "stop"
            stop_code, stop_out = _run(mm_argv(entry, "daemon", "stop", name), env, cwd)
            step = "status after stop"
            after, after_out = daemon_status(entry, env, cwd, name)
            result = {
                "present": True,
                "stop_exit": stop_code,
                "stop_output": stop_out.strip(),
                "status_exit_after": after,
                "confirmed": after == 3,
                "survivor": None if after == 3 else after_out.strip(),
            }
    except (subprocess.TimeoutExpired, OSError) as exc:
        # An inconclusive probe: nothing further is stopped, and the run is not confirmed.
        result = {"present": None, "confirmed": False, "error": f"{type(exc).__name__} in {step}"}
    # Printed as well as recorded: a run that raises discards its record.
    state = "stopped" if result["confirmed"] else "NOT CONFIRMED STOPPED"
    print(f"daemon {name}: {state} {json.dumps(result)}", file=sys.stderr)
    return result


# ── one run ──────────────────────────────────────────────────────────────────


async def run_once(
    mode: str, sessions: int, machine: Machine, base: Path, keep: bool
) -> dict[str, Any]:
    entry = plugin_entry()
    scratch = make_scratch(base)
    env = child_env(entry, machine, scratch.home)
    name = "m4307-" + secrets.token_hex(8) if mode == "shared" else None
    launched = False
    record: dict[str, Any] = {
        "mode": mode,
        "sessions": sessions,
        "daemon_name": name,
        # Other work on the machine shares the CPU with the trials.
        "load_average_at_start": list(os.getloadavg()),
    }
    print(f"[{mode} x{sessions}] scratch {scratch.root}", file=sys.stderr)
    try:
        args = list(entry["args"])
        if name is not None:
            code, out = daemon_status(entry, env, scratch.root, name)
            if code != 3:
                raise RunFailed(f"daemon name {name} is not free (exit {code}): {out[:200]}")
            args += ["--shared", name]
        launched = True
        async with contextlib.AsyncExitStack() as stack:
            clients = []
            for i in range(sessions):
                errlog = stack.enter_context(
                    open(scratch.root / f"session-{i}.stderr.log", "w", encoding="utf-8")
                )
                params = StdioServerParameters(
                    command=entry["command"], args=args, env=env, cwd=scratch.root
                )
                read, write = await stack.enter_async_context(stdio_client(params, errlog))
                client = await stack.enter_async_context(ClientSession(read, write))
                await client.initialize()
                clients.append(client)
            record.update(await measure(name, clients, scratch))
    except MCPError as exc:
        # Starting a session failed: its server exited or answered with an error.
        raise RunFailed(f"session start: {type(exc).__name__}: {exc}") from None
    except BaseExceptionGroup as group:
        # The client's task groups wrap what ``measure`` raised.
        failed = group.subgroup((RunFailed, MCPError))
        if failed is None:
            raise
        leaf: BaseException = failed
        while isinstance(leaf, BaseExceptionGroup):
            leaf = leaf.exceptions[0]
        raise RunFailed(str(leaf)) from None
    finally:
        # The daemon is ours only once its name was found free; never stop it before.
        if name is not None and launched:
            record["daemon_stop"] = stop_own_daemon(entry, env, scratch.root, name)
        if not keep:
            shutil.rmtree(scratch.root, ignore_errors=True)
    record["reindex_corpus"] = {
        "files": len(scratch.reindex_manifest),
        "bytes": sum(f["bytes"] for f in scratch.reindex_manifest),
        "manifest_sha256": hashlib.sha256(
            json.dumps(scratch.reindex_manifest, sort_keys=True).encode()
        ).hexdigest(),
    }
    return json.loads(_redact(json.dumps(record), scratch, machine))


async def measure(
    name: str | None, clients: list[ClientSession], scratch: Scratch
) -> dict[str, Any]:
    statuses = [await call(c, "mem_status", {}) for c in clients]
    for status in statuses:
        check_isolation(status, scratch)
    joins = [join_state(s) for s in statuses]
    daemon_pid = check_joins(joins, name, len(clients))
    profiles = [
        check_runtime_profile(await call(c, "mem_do", {"action": "version"})) for c in clients
    ]
    if len({p["version"] for p in profiles}) != 1:
        raise RunFailed(f"sessions run different versions: {profiles}")
    record: dict[str, Any] = {
        "version": profiles[0]["version"],
        "runtime_profiles": profiles,
        "joins": joins,
        "snapshots": [],
    }

    def take(phase: str) -> dict[str, Any]:
        return snapshot(phase, len(clients), daemon_pid)

    record["snapshots"].append(take("after_connect"))

    async def index(corpus: Path, files: int) -> dict[str, Any]:
        output = await call(clients[0], "mem_index", {"path": str(corpus)})
        stats = index_acceptance(output, files)
        if not stats["accepted"]:
            raise RunFailed(f"setup index of {corpus.name} not accepted: {stats}")
        return {"corpus": corpus.name, **stats}

    search_files = scratch.search_files
    reindex_files = len(scratch.reindex_manifest)
    # The warm-up's expected hit is in the search corpus; it runs before the re-index
    # corpus joins the store, so that corpus cannot outrank it.
    record["setup_index"] = [await index(scratch.search_corpus, search_files)]
    record["snapshots"].append(take("after_index"))
    record["warmups"] = [await warm_up(c) for c in clients]
    record["snapshots"].append(take("after_warmup"))
    record["setup_index"].append(await index(scratch.reindex_corpus, reindex_files))
    expected_chunks = sum(s["chunks"] for s in record["setup_index"])
    coverage = [dense_coverage(await call(c, "mem_status", {})) for c in clients]
    record["dense_coverage"] = [{"vectors": v, "chunks": n} for v, n in coverage]
    if any(v != n or n != expected_chunks for v, n in coverage):
        raise RunFailed(f"dense coverage is not {expected_chunks}/{expected_chunks}: {coverage}")
    for _ in range(SETTLE_SNAPSHOTS):
        await asyncio.sleep(SETTLE_INTERVAL_S)
        record["snapshots"].append(take("warm"))
    record["headline"] = record["snapshots"][-1]

    record["contention"] = await contention(clients[0], clients[1], scratch, reindex_files)
    record["joins_after"] = [join_state(await call(c, "mem_status", {})) for c in clients]
    if check_joins(record["joins_after"], name, len(clients)) != daemon_pid:
        raise RunFailed("the sessions are no longer on the daemon they joined")
    return record


def machine_info(entry: dict[str, Any], machine: Machine) -> dict[str, Any]:
    def text(argv: list[str]) -> str:
        return subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout.strip()

    return {
        "os": f"macOS {platform.mac_ver()[0]}",
        "arch": platform.machine(),
        "cpu": text(["sysctl", "-n", "machdep.cpu.brand_string"]),
        "memory_bytes": int(text(["sysctl", "-n", "hw.memsize"])),
        "uv": text(["uv", "--version"]),
        "uvx": text(["uvx", "--version"]),
        "harness_python": platform.python_version(),
        "plugin_command": [entry["command"], *entry["args"]],
        "plugin_env": entry.get("env", {}),
        "model_cache_is_default": machine.model_cache
        == (machine.real_home / ".memtomem" / "cache" / "fastembed").resolve(),
    }


E5_CACHE_DIR = "models--intfloat--multilingual-e5-small"


def check_model_cache(cache: Path) -> None:
    """Refuse to run unless the E5 model is already in ``cache``.

    Every child gets ``FASTEMBED_CACHE_PATH``, and a server creates a missing directory
    named that way with the umask default, where memtomem creates its own default cache
    owner-only. Checking first means the harness never creates the user's cache.
    """
    snapshots = cache / E5_CACHE_DIR / "snapshots"
    if not cache.is_dir() or not any(snapshots.glob("*/onnx/model.onnx")):
        raise RunFailed(
            f"the E5 model is not in the model cache ({E5_CACHE_DIR} under it); run "
            "memtomem once with the onnx embedder to download it, then rerun"
        )


def preflight(entry: dict[str, Any], machine: Machine, base: Path) -> None:
    check_model_cache(machine.model_cache)
    probe_home = Path(tempfile.mkdtemp(prefix="m4307-preflight-", dir=base))
    try:
        env = child_env(entry, machine, probe_home)
        python = entry["args"][entry["args"].index("--python") + 1]
        code, out = _run(["uv", "python", "find", python], env, probe_home)
        if code != 0:
            raise RunFailed(f"uv python find {python} failed offline: {out.strip()[:300]}")
        code, out = _run(mm_argv(entry, "--version"), env, probe_home, timeout=300)
        if code != 0:
            raise RunFailed(f"the plugin's uvx environment is not usable offline: {out[:300]}")
    finally:
        shutil.rmtree(probe_home, ignore_errors=True)


async def main_async(options: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        print("macOS only (phys_footprint comes from footprint(1))", file=sys.stderr)
        return 2
    started = time.monotonic()
    machine = discover_machine()
    entry = plugin_entry()
    base = Path(os.path.realpath(tempfile.gettempdir()))
    preflight(entry, machine, base)
    results: dict[str, Any] = {"machine": machine_info(entry, machine), "runs": []}
    problems = []
    for n in options.sessions:
        for mode in options.modes:
            try:
                run = await run_once(mode, n, machine, base, options.keep)
            except RunFailed as exc:
                message = _redact(str(exc), None, machine)
                results["runs"].append({"mode": mode, "sessions": n, "failed": message})
                problems.append(f"{mode} x{n}: {message}")
                continue
            results["runs"].append(run)
            contention = run["contention"]
            if not contention["measured"]:
                problems.append(f"{mode} x{n}: contention not measured")
            # Enough valid pairs can still hide searches that never returned a result.
            for trial in ("idle_outcomes", "contended_outcomes"):
                outcome = contention[trial]
                lost = outcome["invalid"] + outcome["failed"] + outcome["timed_out"]
                if lost:
                    problems.append(
                        f"{mode} x{n}: {lost} of {outcome['attempted']} {trial} searches "
                        f"were invalid, failed or timed out: {outcome}"
                    )
            if not run.get("daemon_stop", {"confirmed": True})["confirmed"]:
                problems.append(f"{mode} x{n}: daemon {run['daemon_name']} not confirmed stopped")
    digests = {r["reindex_corpus"]["manifest_sha256"] for r in results["runs"] if "failed" not in r}
    results["reindex_corpus_identical_across_runs"] = len(digests) <= 1
    if len(digests) > 1:
        problems.append("the re-index corpus differs between runs")
    results["wall_time_s"] = time.monotonic() - started
    results["problems"] = problems
    text = json.dumps(results, indent=2, ensure_ascii=False) + "\n"
    if options.output:
        Path(options.output).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    for problem in problems:
        print(f"problem: {problem}", file=sys.stderr)
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sessions", type=int, nargs="+", default=[2, 4])
    parser.add_argument(
        "--modes", nargs="+", choices=("standalone", "shared"), default=["standalone", "shared"]
    )
    parser.add_argument("--output", help="write the JSON here instead of stdout")
    parser.add_argument("--keep", action="store_true", help="keep each run's scratch directory")
    options = parser.parse_args()
    if min(options.sessions) < 2:
        parser.error("contention needs at least two sessions")
    return asyncio.run(main_async(options))


if __name__ == "__main__":
    sys.exit(main())
