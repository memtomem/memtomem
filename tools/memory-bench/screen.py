"""Find, by running them, the tasks whose outcome depends on the project's past discussion.

screen.py prepare|build|pick --repo OWNER/NAME --data DIR [options]

``prepare`` keeps mined candidates whose issue has a maintainer's comment older than the fix PR,
for ``mine.py validate``. ``build`` turns the validated ones into ``thread`` tasks by rule, with no
judgement: the prompt is the issue as reported, the evidence is those comments. ``bench.py`` then
runs ``none`` and ``oracle`` on them, and ``pick`` copies the tasks that pass the rule in README.md,
"Amendment 2". Screening runs are never part of a result.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from collections import Counter
from pathlib import Path

import mine

MAX_PROMPT = 6000
MIN_COMMENT = 80


def discussion(repo: mine.Repo) -> tuple[dict, dict, dict]:
    prs = {p["number"]: p for p in mine.read_jsonl(repo.work / "prs.jsonl")}
    issues = {i["number"]: i for i in mine.read_jsonl(repo.work / "issues.jsonl")}
    by_issue: dict[int, list[dict]] = {}
    for record in mine.read_jsonl(repo.dir / "corpus.jsonl"):
        if re.fullmatch(r"issue-\d+-i\d+", record["id"]):
            by_issue.setdefault(record["number"], []).append(record)
    return prs, issues, by_issue


def screenable(cand: dict, prs: dict, issues: dict, by_issue: dict) -> tuple[str, list[dict]]:
    """Why a candidate is out, or "" and its evidence."""
    if cand.get("skip"):
        return cand["skip"], []
    linked = [n for n in cand["linked"] if n in issues]
    if len(linked) != 1:
        return "not exactly one linked issue", []
    issue, opened = issues[linked[0]], prs[cand["pr"]]["createdAt"]
    if issue["createdAt"] >= opened:
        return "issue opened after the PR", []
    said = [r for r in by_issue.get(linked[0], []) if r["date"] < opened]
    reporter = (issue.get("author") or {}).get("login")
    nodes = {n["databaseId"]: n for n in issue["comments"]["nodes"]}

    def by_reporter(record: dict) -> bool:
        node = nodes.get(int(record["id"].rsplit("-i", 1)[1]), {})
        return (node.get("author") or {}).get("login") == reporter

    told = [r for r in said if len(r["text"]) >= MIN_COMMENT and not by_reporter(r)]
    if not told:
        return "no maintainer comment before the PR", []
    first = min(r["date"] for r in told)
    renamed = [n["createdAt"] for n in issue["timelineItems"]["nodes"]]
    edits = [d for d in (issue.get("lastEditedAt"), *renamed) if d]
    if any(d >= first for d in edits):
        return "issue text changed after the discussion began", []
    if len(issue["body"] or "") > MAX_PROMPT:
        return "issue too long", []
    return "", said


def cmd_prepare(repo: mine.Repo, args: argparse.Namespace) -> None:
    prs, issues, by_issue = discussion(repo)
    path = repo.work / "candidates.jsonl"
    kept, reasons = [], Counter()
    for cand in mine.read_jsonl(path):
        why, _ = screenable(cand, prs, issues, by_issue)
        reasons[why or "kept"] += 1
        if not why:
            kept.append(cand)
    mine.write_jsonl(path, kept)
    print(dict(reasons))


def cmd_build(repo: mine.Repo, args: argparse.Namespace) -> None:
    prs, issues, by_issue = discussion(repo)
    corpus = mine.read_jsonl(repo.dir / "corpus.jsonl")
    cands = {c["pr"]: c for c in mine.read_jsonl(repo.work / "candidates.jsonl")}
    reasons: Counter = Counter()
    for name in ("tasks", "answers"):
        shutil.rmtree(repo.dir / name, ignore_errors=True)
        (repo.dir / name).mkdir()
    for val in sorted(mine.read_jsonl(repo.work / "validated.jsonl"), key=lambda v: v["pr"]):
        if val["pr"] not in cands:
            continue
        cand = cands[val["pr"]]
        why, evidence = screenable(cand, prs, issues, by_issue)
        why = why or (val["reason"] if val["status"] == "rejected" else "")
        number = next(n for n in cand["linked"] if n in issues)
        issue, tid = issues[number], f"{repo.name}-{number}"
        prompt = f"Please fix this issue in the repository.\n\n{issue['title']}\n\n{issue['body']}"
        # A name that neither the prompt nor the discussion gives cannot be guessed.
        shown = prompt + " ".join(r["text"] for r in evidence)
        if not why and any(s.split(".")[-1] not in shown for s in val["missing_symbols"]):
            why = "tests need a name that no text gives"
        if not why and (repo.dir / "tasks" / f"{tid}.json").exists():
            why = "another fix of the same issue"
        reasons[why or "task"] += 1
        if why:
            continue
        task = {"id": tid, "repo": repo.name, "base_sha": cand["base_sha"], "class": "thread"}
        task |= {"cutoff": prs[cand["pr"]]["createdAt"], "prompt": prompt.strip()}
        task["exclude"] = sorted(r["id"] for r in corpus if r["number"] == cand["pr"])
        answer = {"id": tid, "fix_sha": cand["fix_sha"], "fix_date": cand["fix_date"]}
        answer |= {"issue": number, "pr": cand["pr"], "test_files": cand["tests"]}
        answer |= {key: val[key] for key in mine.GRADED}
        answer |= {"evidence": [r["id"] for r in evidence], "why": "screened, see README.md"}
        out = repo.dir / "answers" / tid
        out.mkdir()
        diff = ["diff", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv"]
        diff += [cand["base_sha"], cand["fix_sha"], "--"]
        tests = [f":(literal){p}" for p in cand["tests"]]
        others = [f":(exclude,literal){p}" for p in cand["tests"]]
        (out / "tests.patch").write_bytes(repo.git_bytes(*diff, *tests))
        (out / "fix.patch").write_bytes(repo.git_bytes(*diff, ".", *others))
        for path, data in ((out / "answer.json", answer), (repo.dir / f"tasks/{tid}.json", task)):
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", "utf-8")
    print(dict(reasons))


def verdicts(runs: Path, repo: str) -> dict[str, dict[str, list[bool]]]:
    found: dict[str, dict[str, list[bool]]] = {}
    for path in sorted((runs / repo).glob("*/*/*/result.json")):
        row = json.loads(path.read_text("utf-8"))
        cell = found.setdefault(row["task"], {}).setdefault(row["arm"], [])
        cell.append(row["grade"]["passed"])
    return found


def first_round(cell: dict[str, list[bool]]) -> bool:
    return cell.get("oracle", [False])[0] and not cell.get("none", [True])[0]


def selected(cell: dict[str, list[bool]]) -> bool:
    none, oracle = cell.get("none", []), cell.get("oracle", [])
    if len(none) < 3 or len(oracle) < 3:
        return False
    return first_round(cell) and sum(oracle[:3]) >= 2 and sum(none[:3]) <= 1


def cmd_pick(repo: mine.Repo, args: argparse.Namespace) -> None:
    cells = verdicts(args.runs, repo.name)
    again = [t for t, c in cells.items() if first_round(c)]
    waiting = [t for t in again if min(len(cells[t][a]) for a in ("none", "oracle")) < 3]
    if waiting:
        print("second round needed:", ",".join(waiting))
        return
    keep = [t for t in again if selected(cells[t])]
    print(f"{len(cells)} screened, {len(again)} in round two, {len(keep)} selected: {keep}")
    if args.into and keep:
        target = args.into / repo.name
        (target / "tasks").mkdir(parents=True)
        (target / "answers").mkdir()
        for name in ("repo.json", "corpus.jsonl"):
            shutil.copy2(repo.dir / name, target / name)
        for tid in keep:
            shutil.copy2(repo.dir / "tasks" / f"{tid}.json", target / "tasks")
            shutil.copytree(repo.dir / "answers" / tid, target / "answers" / tid)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = {"prepare": cmd_prepare, "build": cmd_build, "pick": cmd_pick}
    parser.add_argument("command", choices=commands)
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME")
    parser.add_argument("--data", required=True)
    parser.add_argument("--runs", type=Path, help="pick: the screening run directory")
    parser.add_argument("--into", type=Path, help="pick: data root for the selected tasks")
    parser.set_defaults(packages=[])
    args = parser.parse_args()
    commands[args.command](mine.Repo(args), args)


if __name__ == "__main__":
    main()
