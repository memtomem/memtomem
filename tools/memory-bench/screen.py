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
import hashlib
import json
import re
import shutil
from collections import Counter
from pathlib import Path

import bench
import mine
import plan

MAX_PROMPT = 6000
MIN_COMMENT = 80
CAP = 40


def discussion(repo: mine.Repo) -> tuple[dict, dict, dict]:
    prs = {p["number"]: p for p in mine.read_jsonl(repo.work / "prs.jsonl")}
    issues = {i["number"]: i for i in mine.read_jsonl(repo.work / "issues.jsonl")}
    by_issue: dict[int, list[dict]] = {}
    for record in mine.read_jsonl(repo.dir / "corpus.jsonl"):
        if re.fullmatch(r"issue-\d+-i\d+", record["id"]):
            by_issue.setdefault(record["number"], []).append(record)
    return prs, issues, by_issue


def screenable(cand: dict, prs: dict, issues: dict, by_issue: dict) -> tuple[str, list[dict]]:
    """Why a candidate is out, or "" and its evidence: all the maintainers said before the PR."""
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

    def node_of(record: dict) -> dict:
        return nodes.get(int(record["id"].rsplit("-i", 1)[1]), {})

    def by_reporter(record: dict) -> bool:
        return (node_of(record).get("author") or {}).get("login") == reporter

    told = [r for r in said if len(r["text"]) >= MIN_COMMENT and not by_reporter(r)]
    if not told:
        return "no maintainer comment before the PR", []
    # A record's date is that of its last edit. The discussion began when the comment was written.
    first = min(node_of(r).get("createdAt") or r["date"] for r in told)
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


def capped(ids: list[str], cap: int = CAP) -> list[str]:
    """The first ``cap`` by the SHA-256 of the id, so that no repository decides the result."""
    return sorted(ids, key=lambda i: hashlib.sha256(i.encode()).hexdigest())[:cap]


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
        if why:
            reasons[why] += 1
            continue
        number = next(n for n in cand["linked"] if n in issues)
        issue, tid = issues[number], f"{repo.name}-{number}"
        prompt = (
            f"Please fix this issue in the repository.\n\n{issue['title']}\n\n{issue['body'] or ''}"
        )
        # A name that neither the prompt nor the discussion gives cannot be guessed.
        shown = prompt + " ".join(r["text"] for r in evidence)
        if any(s.split(".")[-1] not in shown for s in val["missing_symbols"]):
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
    built = [p.stem for p in (repo.dir / "tasks").glob("*.json")]
    for tid in set(built) - set(capped(built)):
        (repo.dir / "tasks" / f"{tid}.json").unlink()
        shutil.rmtree(repo.dir / "answers" / tid)
        reasons["task"] -= 1
        reasons[f"over the cap of {CAP}"] += 1
    print(dict(reasons))


Verdicts = dict[str, dict[str, dict[int, bool]]]  # task -> arm -> trial -> passed


def verdicts(runs: Path, repo: mine.Repo) -> Verdicts:
    """The verdicts on this repository's tasks, if they are the tasks that were screened."""
    now = bench.Repo(repo.dir.parent, repo.name)
    data = {f"{repo.name}/{t['id']}": bench.task_digest(now, t) for t in now.tasks}
    found: Verdicts = {}
    rows, missing = plan.load(runs)
    planned = [c.split("/") for c in missing if c.startswith(f"{repo.name}/")]
    screened = {f"{name}/{task}" for name, task, *_ in planned}
    for row in rows:
        if not row["fingerprint"].get("screening"):
            raise SystemExit(f"{runs} was not made with --screening")
        if row["repo"] != repo.name:
            continue
        task = f"{row['repo']}/{row['task']}"
        screened.add(task)
        if data.get(task) != row["fingerprint"]["task"]:
            raise SystemExit(f"{task} is not the task that was screened")
        cell = found.setdefault(row["task"], {}).setdefault(row["arm"], {})
        cell[row["trial"]] = row["grade"]["passed"]
    if screened != set(data):
        raise SystemExit(f"{len(screened ^ set(data))} tasks differ between {runs} and the data")
    return found


def lacking(cells: Verdicts, tasks: list[str], trials: int) -> list[str]:
    """Tasks without all of their runs. An error is not a verdict: the task has to be run again."""
    want = range(1, trials + 1)
    done = lambda t, arm: all(n in cells.get(t, {}).get(arm, {}) for n in want)  # noqa: E731
    return [t for t in tasks if not (done(t, "none") and done(t, "oracle"))]


def first_round(cell: dict[str, dict[int, bool]]) -> bool:
    return cell["oracle"][1] and not cell["none"][1]


def selected(cell: dict[str, dict[int, bool]]) -> bool:
    passes = {arm: sum(cell[arm][n] for n in (1, 2, 3)) for arm in ("none", "oracle")}
    return first_round(cell) and passes["oracle"] >= 2 and passes["none"] <= 1


def cmd_pick(repo: mine.Repo, args: argparse.Namespace) -> None:
    cells = verdicts(args.runs, repo)
    tasks = sorted(p.stem for p in (repo.dir / "tasks").glob("*.json"))
    if missing := lacking(cells, tasks, 1):
        raise SystemExit(f"round one is not complete, {len(missing)} tasks: {','.join(missing)}")
    again = [t for t in tasks if first_round(cells[t])]
    if waiting := lacking(cells, again, 3):
        print("second round needed:", ",".join(waiting))
        if args.into:
            raise SystemExit("nothing is selected before round two is complete")
        return
    keep = [t for t in again if selected(cells[t])]
    print(f"{len(tasks)} screened, {len(again)} in round two, {len(keep)} selected: {keep}")
    if args.into and keep:
        target = args.into / repo.name
        (target / "tasks").mkdir(parents=True)
        (target / "answers").mkdir()
        shutil.copy2(repo.dir / "corpus.jsonl", target / "corpus.jsonl")
        whole = bench.Repo(repo.dir.parent, repo.name)
        meta = whole.meta | {"env_commit": whole.env_commit()}
        (target / "repo.json").write_text(json.dumps(meta, indent=2) + "\n", "utf-8")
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
