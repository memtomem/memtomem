#!/usr/bin/env python3
"""Pass rate, tokens, time and cost per arm, with 95% intervals from a bootstrap over tasks.

Trials of one task are not independent, so tasks are resampled, not runs. Differences are
paired: both arms of a difference are read on the same resampled tasks.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

DRAWS = 10_000


def load(root: Path) -> list[dict]:
    return [json.loads(p.read_text()) for p in sorted(root.glob("*/*/*/*/result.json"))]


def total_tokens(row: dict) -> int:
    return sum(row.get("tokens", {}).values())


def problems(rows: list[dict], arms: Iterable[str] = (), trials: int = 0) -> list[str]:
    """What keeps these rows from being one complete experiment.

    ``arms`` and ``trials`` are what was planned; without them an arm or a last trial that is
    missing everywhere cannot be noticed.
    """
    found = []
    seen: dict[tuple, set] = defaultdict(set)
    cells: dict[tuple, list] = defaultdict(list)
    for row in rows:
        task, print_ = f"{row['repo']}/{row['task']}", row.get("fingerprint", {})
        cells[task, row["arm"]].append(row["trial"])
        for key in ("bench", "model", "claude", "run_budget", "timeout", "screening"):
            seen[(key,)].add(json.dumps(print_.get(key)))
        seen["version of arm", row["arm"]].add(print_.get("arm"))
        seen["data of task", task].add(print_.get("task"))
    for key, values in seen.items():
        if len(values) > 1:
            found.append(f"mixed {' '.join(key)}: {sorted(map(str, values))}")
    names = sorted({arm for _, arm in cells} | set(arms))
    want = list(range(1, (trials or max(max(c) for c in cells.values())) + 1))
    for arm in names:
        lost = [t for t in {t for t, _ in cells} if sorted(cells.get((t, arm), [])) != want]
        if lost:
            found.append(f"{arm}: {len(lost)} tasks without exactly {len(want)} trials")
    return found


METRICS = {
    "pass_rate": lambda r: float(r["grade"]["passed"]),
    "tokens": total_tokens,
    "output_tokens": lambda r: r.get("tokens", {}).get("output", 0),
    "cost_usd": lambda r: r.get("cost_usd") or 0.0,
    "wall_s": lambda r: r.get("wall_s", 0.0),
}


def interval(values: list[float]) -> list[float]:
    values = sorted(values)
    return [values[int(0.025 * len(values))], values[int(0.975 * len(values)) - 1]]


def summarize(rows: list[dict], baseline: str, seed: int = 0) -> dict:
    cells: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        cells[row["arm"]][f"{row['repo']}/{row['task']}"].append(row)
    shared = sorted(set.intersection(*(set(c) for c in cells.values()))) if cells else []
    every = {task for by_task in cells.values() for task in by_task}
    missing = {arm: sorted(every - set(c)) for arm, c in cells.items() if every - set(c)}
    summary: dict = {"tasks": len(shared), "baseline": baseline, "arms": {}, "missing": missing}
    if not shared:
        return summary
    rng = random.Random(seed)
    draws = [[rng.randrange(len(shared)) for _ in shared] for _ in range(DRAWS)]
    for arm, by_task in sorted(cells.items()):
        entry: dict = {"runs": sum(len(by_task[t]) for t in shared)}
        for metric, read in METRICS.items():
            means = [sum(map(read, by_task[t])) / len(by_task[t]) for t in shared]
            entry[metric] = sum(means) / len(means)
            entry[metric + "_ci"] = interval([sum(means[i] for i in d) / len(d) for d in draws])
            if arm != baseline and baseline in cells:
                base = cells[baseline]
                diff = [
                    m - sum(map(read, base[t])) / len(base[t])
                    for m, t in zip(means, shared, strict=True)
                ]
                entry[metric + "_diff"] = sum(diff) / len(diff)
                boot = [sum(diff[i] for i in d) / len(d) for d in draws]
                entry[metric + "_diff_ci"] = interval(boot)
        used = [r for t in shared for r in by_task[t]]
        entry["used_mcp"] = sum(
            any(name.startswith("mcp__") for name in r.get("tool_calls", {})) for r in used
        ) / len(used)
        summary["arms"][arm] = entry
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path)
    parser.add_argument("--baseline", nargs="+", default=["none", "claude-md"])
    parser.add_argument("--json", type=Path)
    parser.add_argument("--arms", default="", help="the planned arms: a missing one is an error")
    parser.add_argument("--trials", type=int, default=0, help="the planned trials of a task")
    parser.add_argument("--partial", action="store_true", help="show an unfinished experiment")
    opt = parser.parse_args()
    rows = load(opt.runs)
    if not rows:
        raise SystemExit(f"no results under {opt.runs}")
    if found := problems(rows, [a for a in opt.arms.split(",") if a], opt.trials):
        print("NOT ONE COMPLETE EXPERIMENT:\n  " + "\n  ".join(found), file=sys.stderr)
        if not opt.partial or any(line.startswith("mixed") for line in found):
            return 1
    groups = {"all": rows}
    for split in sorted({r.get("split", "tuning") for r in rows}):
        for cls in ("decision", "thread", "plain"):
            groups[f"{split} {cls}"] = [
                r for r in rows if r["class"] == cls and r.get("split", "tuning") == split
            ]
    for era in sorted({r.get("era") or "unknown" for r in rows}):
        groups[f"era:{era}"] = [r for r in rows if (r.get("era") or "unknown") == era]
    result = {}
    for baseline in opt.baseline:
        for name, part in groups.items():
            if part:
                result[f"{name} vs {baseline}"] = summarize(part, baseline)
    for name, part in result.items():
        print(f"\n{name}: {part['tasks']} tasks that every arm finished")
        for arm, tasks in part["missing"].items():
            print(f"  INCOMPLETE {arm}: {len(tasks)} tasks missing, left out for every arm")
        for arm, e in part["arms"].items():
            low, high = e["pass_rate_ci"]
            text = f"  {arm:18}{e['pass_rate']:6.1%} [{low:.1%}, {high:.1%}]"
            if "pass_rate_diff" in e:
                low, high = e["pass_rate_diff_ci"]
                text += f"  diff {e['pass_rate_diff']:+.1%} [{low:+.1%}, {high:+.1%}]"
            text += f"  {e['tokens'] / 1000:.0f}k tok  {e['wall_s']:.0f}s  ${e['cost_usd']:.3f}"
            print(text + f"  used MCP {e['used_mcp']:.0%}  n={e['runs']}")
    if opt.json:
        opt.json.write_text(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
