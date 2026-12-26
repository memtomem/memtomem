"""Replay real repository history against quiet memory and write totals as JSON. See README.md.

    replay.py SET_DIR LABELS_DIR --out totals.json [--jobs 10]
    replay.py SET_DIR LABELS_DIR --baseline keyword --out keyword.json
    replay.py SET_DIR LABELS_DIR --out totals.json --dump misses.jsonl   # tuning set only

The output holds totals only, never a repository name, prompt or commit.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import dataclasses
import hashlib
import importlib.util
import json
import math
import random
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = ROOT / "packages/memtomem-claude-automation-plugin/bin/quiet_memory.py"
LIMIT = 500  # characters per event, from the contract
BOOT = 2000


def load_product(path: Path):
    spec = importlib.util.spec_from_file_location("quiet_memory", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["quiet_memory"] = module  # dataclasses look their module up here
    sys.path.insert(0, str(path.parent))
    spec.loader.exec_module(module)
    return module


@dataclasses.dataclass
class Hit:
    memory_id: str
    source: str
    text: str
    why: str
    score: float


class Keyword:
    """Stand-in for 0.8.0: FTS5 BM25 top 3 over raw commit messages, no threshold."""

    def open_store(self, path: str) -> sqlite3.Connection:
        db = sqlite3.connect(path)
        db.execute("PRAGMA synchronous=OFF")
        db.execute("CREATE VIRTUAL TABLE m USING fts5(sha UNINDEXED, msg)")
        return db

    def capture_commit(self, db: sqlite3.Connection, commit: dict) -> list[str]:
        msg = commit["subject"] + "\n" + commit["body"]
        db.execute("INSERT INTO m VALUES (?, ?)", (commit["sha"], msg))
        return [commit["sha"]]

    def recall(self, db, *, prompt=None, edit=None, seen=frozenset()) -> list[Hit]:
        text = prompt if edit is None else " ".join([edit["path"], edit["old"], edit["new"]])
        words = list(dict.fromkeys(re.findall(r"\w+", (text or "").lower())))[:200]
        if not words:
            return []
        rows = db.execute(
            "SELECT sha, msg, bm25(m) FROM m WHERE m MATCH ? ORDER BY 3 LIMIT 3",
            (" OR ".join(f'"{w}"' for w in words),),
        ).fetchall()
        return [Hit(s, s, t[:300], "keyword", -b) for s, t, b in rows if s not in seen]


def read_jsonl(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def replay_repo(job: tuple) -> dict:
    """Replay one repository in time order, then ask its full store the unrelated questions."""
    events_path, labels_path, questions_path, product, baseline, limit_q = job
    api = Keyword() if baseline else load_product(Path(product))
    labels = {x["task_id"]: set(x["needed"]) for x in read_jsonl(labels_path)}
    kinds = {}
    for x in read_jsonl(labels_path):
        for e in x.get("evidence", []):
            kinds.setdefault(x["task_id"], set()).update((e["kind"], "in:" + e["where"]))
    tasks, unrelated, committed, captured = [], [], set(), set()
    capture_s = recall_s = 0.0
    recalls = memories = skipped = 0
    with tempfile.TemporaryDirectory(prefix="quiet-replay-") as tmp:
        store = api.open_store(str(Path(tmp) / "store.db"))

        def recall(**kw):
            nonlocal recall_s, recalls
            t0 = time.perf_counter()
            got = list(api.recall(store, **kw))
            recall_s += time.perf_counter() - t0
            recalls += 1
            return got

        with open(events_path, encoding="utf-8") as f:
            for line in f:
                e = json.loads(line)
                kind = e.pop("type")
                if kind == "commit":
                    t0 = time.perf_counter()
                    got = list(api.capture_commit(store, e))
                    capture_s += time.perf_counter() - t0
                    memories += len(got)
                    committed.add(e["sha"])
                    if got:
                        captured.add(e["sha"])
                    continue
                needed = labels.get(e["id"], set()) & committed
                if not needed:
                    skipped += 1
                    continue
                seen: set = set()
                chars, shown, first = [], [], None
                calls = [{"prompt": e["prompt"]}] + [{"edit": x} for x in e["edits"]]
                for i, call in enumerate(calls):
                    got = recall(**call, seen=frozenset(seen))
                    chars.append(sum(len(m.text) for m in got))
                    for m in got:
                        seen.add(m.memory_id)
                        shown.append({"source": m.source, "why": m.why, "score": m.score,
                                      "text": m.text, "event": i})  # fmt: skip
                        if m.source in needed and first is None:
                            first = i
                tasks.append({
                    "id": e["id"], "prompt_hit": first == 0, "hit": first is not None,
                    "captured": bool(needed & captured), "chars": chars,
                    "surfaced": len(shown), "relevant": sum(s["source"] in needed for s in shown),
                    "kinds": sorted(kinds.get(e["id"], [])), "shown": shown,
                    "needed": sorted(needed), "prompt": e["prompt"],
                    "paths": list(dict.fromkeys(x["path"] for x in e["edits"])),
                })  # fmt: skip
        for x in read_jsonl(questions_path)[:limit_q]:
            got = recall(prompt=x["prompt"], seen=frozenset())
            unrelated.append({
                "id": x["id"], "kind": x["kind"], "n": len(got),
                "chars": sum(len(m.text) for m in got),
                "shown": [{"source": m.source, "why": m.why, "score": m.score, "text": m.text}
                          for m in got],
            })  # fmt: skip
        if hasattr(store, "close"):
            store.close()
    return {
        "repo": Path(events_path).parent.name, "tasks": tasks, "unrelated": unrelated,
        "commits": len(committed), "commits_captured": len(captured), "memories": memories,
        "skipped": skipped, "capture_s": capture_s, "recall_s": recall_s, "recalls": recalls,
    }  # fmt: skip


def wilson(k: int, n: int) -> list[float]:
    if not n:
        return [0.0, 1.0]
    z, p = 1.96, k / n
    mid = p + z * z / (2 * n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    d = 1 + z * z / n
    return [round(max(0.0, (mid - half) / d), 4), round(min(1.0, (mid + half) / d), 4)]


def interval(draws: list[float]) -> list[float]:
    draws.sort()
    return [round(draws[int(0.025 * len(draws))], 4), round(draws[int(0.975 * len(draws))], 4)]


def cluster_rate(groups: list[list[tuple[float, float]]]) -> dict:
    """Ratio of sums over (numerator, denominator) pairs, resampling whole repositories."""
    sums = [(sum(a for a, _ in g), sum(b for _, b in g)) for g in groups if g]
    k, n = sum(a for a, _ in sums), sum(b for _, b in sums)
    if not n:
        return {"rate": None, "k": k, "n": n}
    rng = random.Random(0)
    draws = []
    for _ in range(BOOT):
        pick = rng.choices(sums, k=len(sums))
        draws.append(sum(a for a, _ in pick) / max(1e-9, sum(b for _, b in pick)))
    return {"rate": round(k / n, 4), "k": k, "n": n, "ci95_by_repo": interval(draws)}


def unrelated_rate(runs: list[dict], kind: str | None) -> dict:
    """Interruption rate; the bootstrap resamples repositories and questions (crossed)."""
    grid = [[int(u["n"] > 0) for u in r["unrelated"] if kind in (None, u["kind"])] for r in runs]
    nq, nr = len(grid[0]), len(grid)
    k = sum(map(sum, grid))
    if not nq:
        return {"rate": None, "k": 0, "n": 0}
    rng = random.Random(0)
    hot = [[r for r in range(nr) if grid[r][i]] for i in range(nq)]
    draws = []
    for _ in range(BOOT):
        weight = [0] * nr
        for r in rng.choices(range(nr), k=nr):
            weight[r] += 1
        draws.append(sum(weight[r] for i in rng.choices(range(nq), k=nq) for r in hot[i])
                     / (nq * nr))  # fmt: skip
    ever = sum(1 for h in hot if h)
    chars = [u["chars"] for r in runs for u in r["unrelated"] if kind in (None, u["kind"])]
    return {
        "rate": round(k / (nq * nr), 4), "k": k, "n": nq * nr,
        "ci95_by_repo_and_question": interval(draws),
        "ci95_wilson_n_is_questions": wilson(round(k / nr), nq),
        "worst_repo_rate": round(max(sum(g) for g in grid) / nq, 4),
        "questions": nq, "questions_interrupted_in_any_repo": ever,
        "mean_chars_per_question": round(sum(chars) / len(chars), 1),
    }  # fmt: skip


def spread(values: list[float]) -> dict:
    v = sorted(values)
    if not v:
        return {"n": 0}
    return {"n": len(v), "mean": round(sum(v) / len(v), 2), "median": v[len(v) // 2],
            "p95": v[min(len(v) - 1, int(0.95 * len(v)))], "max": v[-1]}  # fmt: skip


def totals(runs: list[dict]) -> dict:
    per = [r["tasks"] for r in runs]
    tasks = [t for ts in per for t in ts]
    events = [c for t in tasks for c in t["chars"]]
    busy = [c for c in events if c]

    def rate(field: str, over=lambda t: True) -> dict:
        return cluster_rate([[(int(t[field]), 1) for t in ts if over(t)] for ts in per])

    kinds = sorted({k for t in tasks for k in t["kinds"]})
    return {
        "repositories": len(runs), "tasks": len(tasks),
        "tasks_skipped_needed_not_before": sum(r["skipped"] for r in runs),
        "commits": sum(r["commits"] for r in runs),
        "needed": {
            "at_prompt": rate("prompt_hit"),
            "whole_task": rate("hit"),
            "whole_task_mean_of_repo_rates": round(
                sum(sum(t["hit"] for t in ts) / len(ts) for ts in per if ts)
                / max(1, sum(1 for ts in per if ts)), 4),
            "tasks_with_no_needed_commit_captured": sum(not t["captured"] for t in tasks),
            "whole_task_when_captured": rate("hit", lambda t: t["captured"]),
            "whole_task_by_evidence": {
                k: {"k": sum(t["hit"] for t in tasks if k in t["kinds"]),
                    "n": sum(k in t["kinds"] for t in tasks)} for k in kinds},
        },
        "unrelated": {
            "general": unrelated_rate(runs, "general"),
            "coding": unrelated_rate(runs, "coding"),
            "all": unrelated_rate(runs, None),
        },
        "text": {
            "chars_per_event": spread(events),
            "chars_per_event_that_shows_something": spread(busy),
            "events_over_limit": sum(c > LIMIT for c in events)
            + sum(u["chars"] > LIMIT for r in runs for u in r["unrelated"]),
            "chars_per_task": spread([sum(t["chars"]) for t in tasks]),
            "surfaced_per_task": spread([t["surfaced"] for t in tasks]),
            "events_per_task": spread([len(t["chars"]) for t in tasks]),
        },
        "surfaced_that_are_labelled_lower_bound_on_precision": cluster_rate(
            [[(t["relevant"], t["surfaced"]) for t in ts] for ts in per]),
        "capture": {
            "commits_captured": sum(r["commits_captured"] for r in runs),
            "share": round(sum(r["commits_captured"] for r in runs)
                           / max(1, sum(r["commits"] for r in runs)), 4),
            "memories": sum(r["memories"] for r in runs),
        },
        "in_process_ms": {
            "capture": round(1000 * sum(r["capture_s"] for r in runs)
                             / max(1, sum(r["commits"] for r in runs)), 3),
            "recall": round(1000 * sum(r["recall_s"] for r in runs)
                            / max(1, sum(r["recalls"] for r in runs)), 3),
        },
    }  # fmt: skip


def dump(runs: list[dict], path: Path) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for r in runs:
            for t in r["tasks"]:
                if not t["hit"]:
                    row = {"type": "miss", "repo": r["repo"], **t}
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            for u in r["unrelated"]:
                if u["n"]:
                    row = {"type": "interruption", "repo": r["repo"], **u}
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("set_dir", type=Path)
    ap.add_argument("labels_dir", type=Path)
    ap.add_argument("--out", type=Path)
    ap.add_argument("--product", type=Path, default=PRODUCT)
    ap.add_argument("--baseline", choices=["keyword"])
    ap.add_argument("--dump", type=Path, help="per-task misses; refused on a sealed set")
    ap.add_argument("--questions", type=int, default=None, help="ask only the first N")
    ap.add_argument("--jobs", type=int, default=10)
    a = ap.parse_args()
    sealed = any("sealed" in p.name or (p / "SEALED").exists()
                 for d in (a.set_dir, a.labels_dir)
                 for p in (d.resolve(), *d.resolve().parents))  # fmt: skip
    if a.dump and sealed:
        ap.error("--dump is for the tuning set only")
    repos = sorted(p.parent for p in a.set_dir.glob("*/events.jsonl"))
    if not repos:
        ap.error(f"no */events.jsonl under {a.set_dir}")
    t0 = time.time()
    jobs = [
        (r / "events.jsonl", a.labels_dir / r.name / "labels.jsonl",
         a.set_dir / "unrelated.jsonl", a.product, a.baseline, a.questions)
        for r in sorted(repos, key=lambda r: -(r / "events.jsonl").stat().st_size)
    ]  # fmt: skip
    try:
        with cf.ProcessPoolExecutor(min(a.jobs, len(jobs))) as ex:
            runs = list(ex.map(replay_repo, jobs))
    except Exception as exc:
        if sealed:  # a traceback could quote sealed content
            sys.exit(f"replay failed on the sealed set: {type(exc).__name__}")
        raise
    out = {
        "system": "keyword baseline (stand-in for 0.8.0, not 0.8.0 itself)"
        if a.baseline
        else "quiet_memory.py sha256 " + hashlib.sha256(a.product.read_bytes()).hexdigest()[:16],
        "seconds": round(time.time() - t0, 1),
        **totals(runs),
    }
    text = json.dumps(out, indent=1)
    if a.out:
        a.out.write_text(text + "\n")
    print(text)
    if a.dump:
        dump(runs, a.dump)


if __name__ == "__main__":
    main()
