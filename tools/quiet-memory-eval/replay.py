"""Replay real repository history against quiet memory and write totals as JSON. See README.md.

    replay.py SET LABELS --out totals.json                       # headline view: old, with work
    replay.py SET LABELS --edit-view all --out totals.json       # every view, one capture
    replay.py SET_A LABELS_A SET_B LABELS_B --edit-view all --out totals.json
    replay.py SET LABELS --baseline keyword --edit-view all --out keyword.json
    replay.py SET LABELS --out totals.json --dump misses.jsonl   # tuning sets only

The output holds totals only, never a repository name, prompt or commit.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import dataclasses
import gc
import hashlib
import importlib.util
import inspect
import json
import math
import random
import re
import resource
import sqlite3
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
PRODUCT = ROOT / "packages/memtomem-claude-automation-plugin/bin/quiet_memory.py"
LIMIT = 500  # rendered characters per event, from the contract
BOOT = 2000
MAX_RATE = 0.02  # unrelated questions that may be interrupted, from the contract
SPLIT = "2026-01-01"  # tasks before and from this day are also reported apart
MAX_STRAY = 3
EDIT_VIEWS = ("path", "old", "work", "full")
HEADLINE = "old"
BESIDE = "work"  # always reported next to the headline, with the stray reads


def task_events(edits: list[dict], view: str) -> list[dict]:
    """What `view` shows the product after the prompt, as keyword arguments of recall().

    path: each edited file once, no text ("the agent opened the right file").
    old:  each edit with the text about to be replaced; the new text is withheld.
    work: a read of each edited file, then its edits as in `old`. A file the fix creates has
          nothing to read, so it gets no read event.
    full: each edit with its new text, which contains the answer.
    """
    if view == "prompt":
        return []
    if view == "full":
        return [{"edit": e} for e in edits]
    by_file: dict[str, list[dict]] = {}
    for e in edits:
        by_file.setdefault(e["path"], []).append(e)
    if view == "path":
        return [{"edit": {"path": p, "old": "", "new": ""}} for p in by_file]
    if view == "old":
        return [{"edit": {**e, "new": ""}} for e in edits]
    out: list[dict] = []
    for path, own in by_file.items():
        if any(e["old"] for e in own):
            out.append({"read": {"path": path}})
        out += [{"edit": {**e, "new": ""}} for e in own]
    return out


def stray_paths(task: dict, folders: dict[str, set[str]]) -> list[str]:
    """Up to MAX_STRAY files beside the edited ones that the fix leaves alone, by a fixed hash."""
    touched = {e["path"] for e in task["edits"]}
    near = {p for t in touched for p in folders.get(str(PurePosixPath(t).parent), ())} - touched
    return sorted(near, key=lambda p: hashlib.sha256(f"stray:{task['id']}:{p}".encode()).digest())[
        :MAX_STRAY
    ]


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
    """Stand-in for 0.8.0: FTS5 BM25 top 3 over raw commit messages, no threshold.

    0.8.0 searches at the prompt only. To give every view a baseline, this also searches at an
    edit, with what the product is given there: the edit's words first, then the prompt's. It
    returns the best three not shown yet in the task. At a read it returns the three newest
    commits that touched the file and are not shown yet.
    """

    def open_store(self, path: str) -> sqlite3.Connection:
        db = sqlite3.connect(path)
        db.execute("PRAGMA synchronous=OFF")
        db.execute("CREATE VIRTUAL TABLE m USING fts5(sha UNINDEXED, msg)")
        db.execute("CREATE TABLE f (path TEXT, id INTEGER)")
        db.execute("CREATE INDEX f_path ON f (path, id)")
        return db

    def capture_commit(self, db: sqlite3.Connection, commit: dict) -> list[str]:
        msg = commit["subject"] + "\n" + commit["body"]
        row = db.execute("INSERT INTO m VALUES (?, ?)", (commit["sha"], msg)).lastrowid
        db.executemany("INSERT INTO f VALUES (?, ?)", [(f["path"], row) for f in commit["files"]])
        return [commit["sha"]]

    def recall(self, db, *, prompt=None, edit=None, read=None, seen=frozenset()) -> list[Hit]:
        if read is not None:
            rows = db.execute(
                "SELECT m.sha, m.msg FROM f JOIN m ON m.rowid = f.id WHERE f.path = ?"
                " ORDER BY f.id DESC LIMIT ?",
                (read["path"], 3 + len(seen)),
            ).fetchall()
            return [Hit(s, s, t[:300], "same file", 0.0) for s, t in rows if s not in seen][:3]
        text = prompt or ""
        if edit is not None:
            text = " ".join([edit["path"], edit["old"], edit["new"], text])
        words = list(dict.fromkeys(re.findall(r"\w+", text.lower())))[:200]
        if not words:
            return []
        rows = db.execute(
            "SELECT sha, msg, bm25(m) FROM m WHERE m MATCH ? ORDER BY 3 LIMIT ?",
            (" OR ".join(f'"{w}"' for w in words), 3 + len(seen)),
        ).fetchall()
        fresh = [Hit(s, s, t[:300], "keyword", -b) for s, t, b in rows if s not in seen]
        return fresh[:3]

    def render(self, got: list[Hit]) -> str:
        """A one-line frame and one bullet per result, the least any system would add."""
        return "memtomem notes from earlier work:" + "".join(f"\n- {m.text}" for m in got)


def read_jsonl(path: Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def rendered(api, got: list) -> int:
    """Characters the model would read for one event, frame and labels included."""
    if not got:
        return 0
    if hasattr(api, "render"):
        return len(api.render(got))
    return sum(len(f"\n- {m.text}") for m in got)


def show(m, event: int) -> dict:
    return {"source": m.source, "why": m.why, "score": m.score, "text": m.text, "event": event}


def run_view(api, recall, task: dict, view: str, at_prompt: list, needed: set) -> dict:
    """Replay one task as `view` sees it. `at_prompt` is the prompt event, the same for all."""
    events = task_events(task["edits"], view)
    seen: set = set()
    chars, shown, first = [], [], None
    for i in range(1 + len(events)):
        if i == 0:
            got = at_prompt
        else:
            got = recall(prompt=task["prompt"], **events[i - 1], seen=frozenset(seen))
        chars.append(rendered(api, got))
        for m in got:
            seen.add(m.memory_id)
            shown.append(show(m, i))
            if m.source in needed and first is None:
                first = i
    return {
        "prompt_hit": first == 0, "hit": first is not None, "chars": chars, "shown": shown,
        "events": ["prompt", *(next(iter(e)) for e in events)], "first": first,
        "surfaced": len(shown), "relevant": sum(s["source"] in needed for s in shown),
    }  # fmt: skip


def run_stray(api, recall, task: dict, paths: list[str], at_prompt: list) -> list[dict]:
    """Reads of files the fix leaves alone, asked after the prompt and apart from every view."""
    seen = {m.memory_id for m in at_prompt}
    out = []
    for path in paths:
        got = recall(prompt=task["prompt"], read={"path": path}, seen=frozenset(seen))
        seen |= {m.memory_id for m in got}
        out.append({"path": path, "n": len(got), "chars": rendered(api, got),
                    "shown": [show(m, 0) for m in got]})  # fmt: skip
    return out


def replay_repo(job: tuple) -> dict:
    """Replay one repository in time order, then ask its full store the unrelated questions.

    The store is captured once. Every view asks it at the same moments, with its own `seen`.
    """
    events_path, labels_path, questions_path, product, baseline, limit_q, views, which = job
    gc.disable()  # millions of short-lived strings and no cycles worth collecting
    api = Keyword() if baseline else load_product(Path(product))
    rows = read_jsonl(labels_path)
    labels = {x["task_id"]: set(x["needed"]) for x in rows}
    kinds = {}
    for x in rows:
        for e in x.get("evidence", []):
            kinds.setdefault(x["task_id"], set()).update((e["kind"], "in:" + e["where"]))
    takes = inspect.signature(api.recall).parameters
    can_read = "read" in takes or any(p.kind is p.VAR_KEYWORD for p in takes.values())
    tasks, unrelated, committed, captured = [], [], set(), set()
    folders: dict[str, set[str]] = {}
    capture_s = recall_s = 0.0
    recalls = memories = skipped = 0
    with tempfile.TemporaryDirectory(prefix="quiet-replay-") as tmp:
        store = api.open_store(str(Path(tmp) / "store.db"))

        def recall(**kw):
            nonlocal recall_s, recalls
            if "read" in kw and not can_read:
                return []  # a product from before the read event stays silent there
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
                    for x in e["files"]:
                        if x["added"] or x["removed"]:  # not a lock file or a binary
                            folder = str(PurePosixPath(x["path"]).parent)
                            folders.setdefault(folder, set()).add(x["path"])
                    if got:
                        captured.add(e["sha"])
                    continue
                needed = labels.get(e["id"], set()) & committed
                if not needed:
                    skipped += 1
                    continue
                at_prompt = recall(prompt=e["prompt"], seen=frozenset())
                tasks.append({
                    "id": e["id"], "time": e["time"], "captured": bool(needed & captured),
                    "kinds": sorted(kinds.get(e["id"], [])),
                    "needed": sorted(needed), "prompt": e["prompt"],
                    "paths": list(dict.fromkeys(x["path"] for x in e["edits"])),
                    "views": {v: run_view(api, recall, e, v, at_prompt, needed) for v in views},
                    "stray": run_stray(api, recall, e, stray_paths(e, folders), at_prompt),
                })  # fmt: skip
        for x in read_jsonl(questions_path)[:limit_q]:
            got = recall(prompt=x["prompt"], seen=frozenset())
            unrelated.append({
                "id": x["id"], "kind": x["kind"], "n": len(got),
                "chars": rendered(api, got),
                "shown": [show(m, 0) for m in got],
            })  # fmt: skip
        if hasattr(store, "close"):
            store.close()
    return {
        "repo": Path(events_path).parent.name, "set": which, "tasks": tasks, "unrelated": unrelated,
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
    """Interruption rate; the bootstrap resamples repositories and questions (crossed).

    Each set has its own questions, so with several sets each is resampled by itself.
    """
    sets: dict[int, list[list[int]]] = {}
    for r in runs:
        row = [int(u["n"] > 0) for u in r["unrelated"] if kind in (None, u["kind"])]
        sets.setdefault(r["set"], []).append(row)
    grids = [g for g in sets.values() if g[0]]
    if not grids:
        return {"rate": None, "k": 0, "n": 0}
    k, n = sum(sum(map(sum, g)) for g in grids), sum(len(g) * len(g[0]) for g in grids)
    blocks, ever = [], 0
    for grid in grids:
        hot = [tuple(r for r, row in enumerate(grid) if row[i]) for i in range(len(grid[0]))]
        patterns = sorted(set(hot))  # few questions differ, so sum each kind once
        blocks.append((len(grid), patterns, [patterns.index(h) for h in hot]))
        ever += sum(1 for h in hot if h)
    rng = random.Random(0)
    draws = []
    for _ in range(BOOT):
        total = 0
        for nr, patterns, which in blocks:
            weight = [0] * nr
            for r in rng.choices(range(nr), k=nr):
                weight[r] += 1
            value = [sum(weight[r] for r in p) for p in patterns]
            total += sum(value[which[i]] for i in rng.choices(range(len(which)), k=len(which)))
        draws.append(total / n)
    rates = [sum(row) / len(row) for g in grids for row in g]
    nq = sum(len(g[0]) for g in grids)
    chars = [u["chars"] for r in runs for u in r["unrelated"] if kind in (None, u["kind"])]
    return {
        "rate": round(k / n, 4), "k": k, "n": n,
        "ci95_by_repo_and_question": interval(draws),
        "worst_repo_rate": round(max(rates), 4),
        "repositories_over_2_percent": sum(x > MAX_RATE for x in rates),
        "repositories": len(rates),
        "questions": nq, "questions_interrupted_in_any_repo": ever,
        "share_of_questions_interrupted_in_any_repo_ci95_wilson": wilson(ever, nq),
        "mean_chars_per_question": round(sum(chars) / len(chars), 1),
    }  # fmt: skip


def spread(values: list[float]) -> dict:
    v = sorted(values)
    if not v:
        return {"n": 0}
    return {"n": len(v), "mean": round(sum(v) / len(v), 2), "median": v[len(v) // 2],
            "p95": v[min(len(v) - 1, int(0.95 * len(v)))], "max": v[-1]}  # fmt: skip


def view_totals(runs: list[dict], view: str) -> dict:
    """What one view of the edits gives: needed memory, text shown, and precision."""
    per = [[{**t, **t["views"][view]} for t in r["tasks"]] for r in runs]
    tasks = [t for ts in per for t in ts]
    events = [c for t in tasks for c in t["chars"]]

    def rate(field: str, over=lambda t: True) -> dict:
        return cluster_rate([[(int(t[field]), 1) for t in ts if over(t)] for ts in per])

    def dated(over) -> dict:
        return {"at_prompt": rate("prompt_hit", over), "whole_task": rate("hit", over)}

    def by_event(name: str) -> dict:
        pairs = [[list(zip(t["events"], t["chars"], strict=True)) for t in ts] for ts in per]
        got = [[c for t in ts for e, c in t if e == name] for ts in pairs]
        return {
            "shows_something": cluster_rate([[(int(c > 0), 1) for c in g] for g in got]),
            "chars_when_shown": spread([c for g in got for c in g if c]),
            "tasks_first_helped_here": sum(
                t["hit"] and t["events"][t["first"]] == name for t in tasks),
        }  # fmt: skip

    kinds = sorted({k for t in tasks for k in t["kinds"]})
    return {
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
            f"tasks_before_{SPLIT}": dated(lambda t: t["time"] < SPLIT),
            f"tasks_from_{SPLIT}": dated(lambda t: t["time"] >= SPLIT),
        },
        "events": {
            name: by_event(name) for name in ("prompt", "read", "edit")
            if any(name in t["events"] for t in tasks)
        },
        "text": {
            "chars_per_event": spread(events),
            "chars_per_event_that_shows_something": spread([c for c in events if c]),
            "events_over_limit": sum(c > LIMIT for c in events),
            "chars_per_task": spread([sum(t["chars"]) for t in tasks]),
            "surfaced_per_task": spread([t["surfaced"] for t in tasks]),
            "events_per_task": spread([len(t["chars"]) for t in tasks]),
        },
        "surfaced_that_are_labelled_lower_bound_on_precision": cluster_rate(
            [[(t["relevant"], t["surfaced"]) for t in ts] for ts in per]),
    }  # fmt: skip


def stray_totals(runs: list[dict]) -> dict:
    """How noisy reads of files the fix leaves alone are."""
    per = [[(x, set(t["needed"])) for t in r["tasks"] for x in t["stray"]] for r in runs]
    reads = [x for g in per for x, _ in g]
    return {
        "reads": len(reads),
        "tasks_with_a_stray_file": sum(bool(t["stray"]) for r in runs for t in r["tasks"]),
        "shows_something": cluster_rate([[(int(x["n"] > 0), 1) for x, _ in g] for g in per]),
        "chars_per_read": spread([x["chars"] for x in reads]),
        "chars_when_shown": spread([x["chars"] for x in reads if x["n"]]),
        "over_limit": sum(x["chars"] > LIMIT for x in reads),
        "shown_that_are_labelled": cluster_rate(
            [[(sum(m["source"] in needed for m in x["shown"]), x["n"]) for x, needed in g]
             for g in per]),
    }  # fmt: skip


def totals(runs: list[dict], views: tuple, headline: str) -> dict:
    """Totals for the headline view, what does not depend on a view, then every view."""
    out = {
        "repositories": len(runs), "tasks": sum(len(r["tasks"]) for r in runs),
        "tasks_skipped_needed_not_before": sum(r["skipped"] for r in runs),
        "commits": sum(r["commits"] for r in runs),
        "view": headline,
        **view_totals(runs, headline),
        "unrelated": {
            "general": unrelated_rate(runs, "general"),
            "coding": unrelated_rate(runs, "coding"),
            "all": unrelated_rate(runs, None),
            "over_limit": sum(u["chars"] > LIMIT for r in runs for u in r["unrelated"]),
        },
        "stray": stray_totals(runs),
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
    if len(views) > 1:
        out["views"] = {v: view_totals(runs, v) for v in views}
    return out


def summary(runs: list[dict], views: tuple) -> str:
    """One line per view for the terminal."""
    lines = [
        f"{'view':8}{'needed memory':>24}{'when captured':>15}{'notes/task':>12}{'labelled':>10}"
    ]
    for v in views:
        t = view_totals(runs, v)
        need, held = t["needed"]["whole_task"], t["needed"]["whole_task_when_captured"]
        low, high = need["ci95_by_repo"]
        share = t["surfaced_that_are_labelled_lower_bound_on_precision"]["rate"] or 0
        lines.append(
            f"{v:8}{need['rate']:>10.1%} [{low:.0%}-{high:.0%}]".ljust(32)
            + f"{held['rate'] or 0:>15.1%}{t['text']['surfaced_per_task']['mean']:>12}{share:>10.1%}"
        )
    for kind in ("general", "coding", None):
        u = unrelated_rate(runs, kind)
        if u["n"]:
            low, high = u["ci95_by_repo_and_question"]
            lines.append(
                f"unrelated {kind or 'all':8}{u['rate']:>7.2%} [{low:.2%}-{high:.2%}]  worst"
                f" {u['worst_repo_rate']:.2%}, over 2%: {u['repositories_over_2_percent']} of"
                f" {u['repositories']} repositories"
            )
    stray = stray_totals(runs)
    if stray["reads"]:
        lines.append(
            f"stray reads that show something {stray['shows_something']['rate']:.1%}"
            f" of {stray['reads']}, {stray['chars_per_read']['mean']} characters per read"
        )
    return "\n".join(lines)


def dump(runs: list[dict], path: Path, view: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for r in runs:
            for t in r["tasks"]:
                if not t["views"][view]["hit"]:
                    row = {"type": "miss", "view": view, "repo": r["repo"], **t, **t["views"][view]}
                    del row["views"]
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            for u in r["unrelated"]:
                if u["n"]:
                    row = {"type": "interruption", "repo": r["repo"], **u}
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("dirs", type=Path, nargs="+", metavar="SET LABELS",
                    help="a set directory and its labels directory; several pairs score together")  # fmt: skip
    ap.add_argument("--out", type=Path)
    ap.add_argument("--product", type=Path, default=PRODUCT)
    ap.add_argument("--baseline", choices=["keyword"])
    ap.add_argument("--edit-view", choices=[*EDIT_VIEWS, "all"], default=HEADLINE,
                    help="what the events after the prompt show the product; all reports every view, "
                    "prompt alone included, from one capture")  # fmt: skip
    ap.add_argument("--dump", type=Path, help="misses of the headline view; not on a sealed set")
    ap.add_argument("--questions", type=int, default=None, help="ask only the first N")
    ap.add_argument("--jobs", type=int, default=6)
    a = ap.parse_args()
    if len(a.dirs) % 2:
        ap.error("give SET LABELS pairs")
    pairs = list(zip(a.dirs[::2], a.dirs[1::2], strict=True))
    sealed = any("sealed" in p.name or (p / "SEALED").exists()
                 for d in a.dirs for p in (d.resolve(), *d.resolve().parents))  # fmt: skip
    if a.dump and sealed:
        ap.error("--dump is for tuning sets only")
    repos = []
    for which, (events, labels) in enumerate(pairs):
        found = sorted(p.parent for p in events.glob("*/events.jsonl"))
        if not found:
            ap.error(f"no */events.jsonl under {events}")
        repos += [(which, r, events, labels) for r in found]
    if a.edit_view == "all":
        views = ("prompt", *EDIT_VIEWS)
    else:
        views = (HEADLINE, BESIDE) if a.edit_view == HEADLINE else (a.edit_view,)
    headline = HEADLINE if a.edit_view == "all" else a.edit_view
    t0 = time.time()
    jobs = [
        (r / "events.jsonl", labels / r.name / "labels.jsonl", events / "unrelated.jsonl",
         a.product, a.baseline, a.questions, views, which)
        for which, r, events, labels in sorted(
            repos, key=lambda x: -(x[1] / "events.jsonl").stat().st_size)
    ]  # fmt: skip
    try:
        with cf.ProcessPoolExecutor(min(a.jobs, len(jobs))) as ex:
            runs = list(ex.map(replay_repo, jobs))
    except Exception as exc:
        if sealed:  # a traceback could quote sealed content
            sys.exit(f"replay failed on the sealed set: {type(exc).__name__}")
        raise
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    out = {
        "system": "keyword baseline (stand-in for 0.8.0, not 0.8.0 itself)"
        if a.baseline
        else "quiet_memory.py sha256 " + hashlib.sha256(a.product.read_bytes()).hexdigest()[:16],
        "seconds": round(time.time() - t0, 1),
        "cpu_seconds": round(used.ru_utime + used.ru_stime, 1),
        **totals(runs, views, headline),
    }
    text = json.dumps(out, indent=1)
    if a.out:
        a.out.write_text(text + "\n")
    print(summary(runs, views) if a.out else text)
    if a.dump:
        dump(runs, a.dump, headline)


if __name__ == "__main__":
    main()
