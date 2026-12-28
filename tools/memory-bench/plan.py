"""What a run directory is meant to hold: written before the first run, checked before any use.

``plan.json`` maps every cell, "repo/task/arm/trial", to the fingerprint its result must carry. A
task or an arm whose runs are all missing leaves no trace among the results, only here.
"""

from __future__ import annotations

import json
from pathlib import Path

NAME = "plan.json"


def mixed(cells: dict[str, dict]) -> list[str]:
    """What differs between cells of one directory although it must not."""
    seen: dict[str, set[str]] = {}
    for cell, print_ in cells.items():
        repo, task, arm, _ = cell.split("/")
        for key, value in print_.items():
            what = {"arm": f"version of {arm}", "task": f"data of {repo}/{task}"}.get(key, key)
            seen.setdefault(what, set()).add(json.dumps(value))
    return [f"mixed {what}: {sorted(found)}" for what, found in seen.items() if len(found) > 1]


def unplanned(root: Path, cells: dict[str, dict]) -> list[str]:
    there = {str(p.parent.relative_to(root)) for p in root.glob("*/*/*/*/result.json")}
    return sorted(there - set(cells))


def add(root: Path, cells: dict[str, dict]) -> None:
    """Plan these cells beside those that the directory has already."""
    path = root / NAME
    old = json.loads(path.read_text("utf-8")) if path.exists() else {}
    if extra := unplanned(root, old):
        raise SystemExit(f"{root} holds {len(extra)} unplanned results. Use another --out.")
    changed = [c for c in cells if old.get(c, cells[c]) != cells[c]]
    if found := mixed(old | cells) or [f"changed: {c}" for c in changed]:
        raise SystemExit(f"{root} was planned with other settings. Use another --out.\n{found}")
    root.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".partial")
    part.write_text(json.dumps(old | cells, indent=0, sort_keys=True), "utf-8")
    part.replace(path)


def load(root: Path) -> tuple[list[dict], list[str]]:
    """The planned results that exist, and the cells that have none.

    Anything that is there but was not planned this way is refused, not skipped.
    """
    path = root / NAME
    if not path.exists():
        raise SystemExit(f"{path} is missing; results of bench version 4 need that version's code")
    cells = json.loads(path.read_text("utf-8"))
    if found := mixed(cells):
        raise SystemExit(f"{path}: {found}")
    rows: list[dict] = []
    missing: list[str] = []
    for cell, print_ in cells.items():
        file = root / cell / "result.json"
        if not file.exists():
            missing.append(cell)
            continue
        row = json.loads(file.read_text("utf-8"))
        own = f"{row['repo']}/{row['task']}/{row['arm']}/{row['trial']}"
        if own != cell or row["fingerprint"] != print_:
            raise SystemExit(f"{file} is not the planned run")
        rows.append(row)
    if extra := unplanned(root, cells):
        raise SystemExit(f"{root} holds {len(extra)} results that were not planned: {extra[:5]}")
    return rows, missing
