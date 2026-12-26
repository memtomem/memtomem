"""Answer the evaluation questions from different evidence, and grade the answers.

Arms:
  closed    nothing at all; shows what the model already remembers about the project
  code      an empty store: an agent with read-only file tools in the tree at the cutoff
  commits   every commit message indexed as it is; top 5 of ``mm search``
  git       the same agent, which may also run read-only git in a clone that ends at the cutoff
  agent:X   the ``git`` agent, with the top 5 search results of store X in its prompt
  why@X     ``mm why`` over store X; with ``agent:why@X`` the agent gets that
  <other>   any store made in ``arms/<arm>/home`` (``backfill`` for ``mm backfill``)

    python arms.py room --split dev --arm backfill      # clean home + clone for a store
    python arms.py commits --split dev                  # build the ``commits`` stores
    python arms.py run --split dev --arm code           # answer and grade
    python arms.py run --split dev --arm git --repeat 2 # the same again, asked afresh
    python arms.py flips --split dev --arm git          # how often the verdict changed
    python arms.py report --split dev
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from build_set import clean
from common import (
    MAX_PARALLEL,
    OverBudget,
    ask,
    ask_json,
    git,
    ledger_total,
    read_json,
    repo_dir,
    repo_names,
    write_json,
)

MM = os.environ.get("BACKFILL_EVAL_MM", "mm")
TOP_K = 5

FORMAT = (
    'Reply with one JSON object only: {"known": true or false, "answer": "one to three '
    'sentences"}. Use known=false, and an empty answer, when %s does not say. A guess that '
    "sounds likely counts as wrong; saying you do not know does not."
)
ANSWER_FROM_NOTES = (
    "You answer a developer's question about a codebase using only the evidence given. "
    + FORMAT % "the evidence"
)
ANSWER_FROM_CODE = (
    "You answer a developer's question about the codebase in the current directory. Search and "
    "read its files (code, comments, tests, docs, changelogs) and answer from what they say. "
    + FORMAT
    % "the tree"
)
ANSWER_WITH_GIT = (
    "You answer a developer's question about the codebase in the current directory. Search and "
    "read its files and its git history (git log, show, blame, grep and diff) and answer from "
    "what they say. " + FORMAT % "the repository"
)
ANSWER_CLOSED = (
    "You answer a developer's question about an open source project from memory. "
    + FORMAT % "your knowledge of the project"
)
JUDGE = (
    "You grade answers to questions about why a codebase is the way it is. You are strict and "
    "go by meaning, not wording. Reply with one JSON object only."
)


# --- stores ----------------------------------------------------------------------------


def arm_dir(split: str, name: str, arm: str) -> Path:
    return repo_dir(split, name) / "arms" / arm


def mm(home: Path, cwd: Path, *args: str, timeout: int = 1800) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MEMTOMEM_")}
    env["HOME"] = str(home)
    return subprocess.run(
        [MM, *args],
        capture_output=True,
        text=True,
        cwd=str(cwd),
        env=env,
        timeout=timeout,
        check=False,
    )


def room(split: str, name: str, arm: str) -> Path:
    """A clean home and a clone ending at the cutoff, both empty of anything of ours."""
    base = arm_dir(split, name, arm)
    (base / "home").mkdir(parents=True, exist_ok=True)
    if not (base / "repo").exists():
        source = repo_dir(split, name) / "repo"
        subprocess.run(
            ["git", "clone", "-q", "--local", str(source), str(base / "repo")], check=True
        )
        # The clone must not point back at the evaluation folder.
        subprocess.run(["git", "-C", str(base / "repo"), "remote", "remove", "origin"], check=True)
    return base


def build_commits(split: str, name: str) -> str:
    base = arm_dir(split, name, "commits")
    if (base / "built.json").exists():
        return f"{name}: built before"
    notes, home = base / "notes", base / "home"
    home.mkdir(parents=True, exist_ok=True)
    log = git(repo_dir(split, name) / "repo", "log", "--format=%H%x1f%cs%x1f%s%x1f%b%x1e", "HEAD")
    count = 0
    for entry in log.split("\x1e"):
        parts = entry.strip("\n").split("\x1f")
        if len(parts) != 4:
            continue
        sha, date, subject, body = parts
        path = notes / date[:4] / f"{sha[:12]}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {subject}\n\ncommit:{sha[:12]} {date}\n\n{subject}\n\n{clean(body)}\n")
        count += 1
    started = time.time()
    mm(home, home, "init", "--non-interactive", "--preset", "minimal", "--mcp", "skip",
       "--memory-dir", str(notes))  # fmt: skip
    run = mm(home, home, "index", str(notes), "--recursive")
    (base / "index.log").write_text(run.stdout + run.stderr)
    seconds = round(time.time() - started, 1)
    # Commits that trip the secret guard stay out, as they would for anyone, and make the
    # exit code non-zero.
    last = [
        line.strip()
        for line in run.stdout.splitlines()
        if line.startswith("Indexed") or "blocked by redaction" in line
    ]
    if not last:
        return f"{name}: index failed, see {base / 'index.log'}"
    write_json(base / "built.json", {"commits": count, "seconds": seconds, "mm": last})
    return f"{name}: {count} commits in {seconds}s; {last}"


def why(split: str, name: str, arm: str, question: str) -> str:
    base = arm_dir(split, name, arm)
    run = mm(base / "home", base / "repo", "why", question, "--format", "context", timeout=180)
    if run.returncode not in (0, 1) or not run.stdout.strip():
        raise RuntimeError(f"mm why failed for {name}: {run.stderr[-400:]}")
    return re.sub(r"(?m)^(Source|File): .*/", r"\1: ", run.stdout).strip()


def search(split: str, name: str, arm: str, question: str) -> str:
    """What the product returns to an agent: ``mm search`` or, for ``why@STORE``, ``mm why``."""
    if arm.startswith("why@"):
        return why(split, name, arm.removeprefix("why@"), question)
    base = arm_dir(split, name, arm)
    cwd = base / "repo" if (base / "repo").exists() else base / "home"
    run = mm(
        base / "home", cwd, "search", question, "--top-k", str(TOP_K), "--format", "context",
        timeout=120,
    )  # fmt: skip
    if run.returncode:
        raise RuntimeError(f"mm search failed for {name}: {run.stderr[-400:]}")
    # Folder names would tell the answering model which arm this is.
    return re.sub(r"(?m)^Source: .*/", "Source: ", run.stdout).strip()


# --- answer and grade ------------------------------------------------------------------


def answer_one(split: str, name: str, arm: str, q: dict, model: str, repeat: int) -> dict:
    cache = repo_dir(split, name) / "calls"
    common = {"model": model, "label": f"answer-{arm}:{name}", "cache": cache, "repeat": repeat}
    row = {"id": q["id"], "in_tree": q["in_tree"], "arm": arm, "model": model}
    head = f"Project: {name}\nQuestion: {q['question']}"
    if arm == "code":
        reply = ask(
            # Searching takes more thought than reading; low effort gives up after two looks.
            head, system=ANSWER_FROM_CODE, tree=repo_dir(split, name) / "tree", max_turns=20,
            effort="medium", **common,
        )  # fmt: skip
    elif arm == "git" or arm.startswith("agent:"):
        prompt = head
        if store := arm.partition(":")[2]:
            notes = search(split, name, store, q["question"])
            row["reference_found"] = q["commit"][:12] in notes
            prompt += (
                "\n\n# Notes from the project's memory (each names its source commit)\n\n" + notes
            )
        reply = ask(
            prompt, system=ANSWER_WITH_GIT, clone=repo_dir(split, name) / "repo", max_turns=20,
            effort="medium", **common,
        )  # fmt: skip
    elif arm == "closed":
        reply = ask(head, system=ANSWER_CLOSED, **common)
    else:
        evidence = search(split, name, arm, q["question"])
        row["reference_found"] = q["commit"][:12] in evidence
        row["evidence_chars"] = len(evidence)
        reply = ask(
            f"{head}\n\n<evidence>\n{evidence}\n</evidence>", system=ANSWER_FROM_NOTES, **common
        )
    text = reply["text"]
    found = re.search(r'"known"\s*:\s*(true|false)', text)
    said = re.search(r'"answer"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
    row["answer"] = said[1] if said else text.strip()
    known = bool(row["answer"]) and not (found and found[1] == "false")
    row |= {k: reply[k] for k in ("usd", "tokens_in", "tokens_out", "seconds", "turns")}
    row["end"] = reply["end"]
    if not known:
        return row | {"verdict": "unknown"}
    prompt = f"""Question: {q["question"]}

Reference answer: {q["answer"]}
Key facts: {" / ".join(q["key_facts"])}

Answer to grade: {row["answer"]}

Verdicts:
- right: conveys every key fact; extra detail is fine unless it contradicts the reference.
- partial: conveys some of the key facts and nothing contrary.
- wrong: gives a different reason, or contradicts the reference.
- unknown: gives no reason, or says it does not know.
Reply: {{"verdict": "right|partial|wrong|unknown", "why": "a few words"}}"""
    grade = ask_json(prompt, system=JUDGE, model="sonnet", label=f"judge:{name}", cache=cache)
    verdict = grade.get("verdict") if isinstance(grade, dict) else None
    if verdict not in ("right", "partial", "wrong", "unknown"):
        raise RuntimeError(f"no verdict for {q['id']}")
    return row | {"verdict": verdict, "judge_note": grade.get("why", "")}


def result_file(split: str, name: str, arm: str, model: str, repeat: int) -> Path:
    again = f"-again{repeat}" if repeat > 1 else ""
    return repo_dir(split, name) / "results" / f"{arm.replace(':', '-')}-{model}{again}.json"


def run(split: str, names: list[str], arm: str, model: str, repeat: int) -> None:
    jobs = []
    with ThreadPoolExecutor(MAX_PARALLEL) as pool:
        for name in names:
            for q in read_json(repo_dir(split, name) / "questions.json", []):
                jobs.append((name, pool.submit(answer_one, split, name, arm, q, model, repeat)))
        rows: dict[str, list[dict]] = {}
        for name, job in jobs:
            try:
                rows.setdefault(name, []).append(job.result())
            except (OverBudget, RuntimeError) as error:
                print(f"{name}: {error}", flush=True)
    for name, found in rows.items():
        write_json(result_file(split, name, arm, model, repeat), found)
    print(f"{arm}: {sum(map(len, rows.values()))} answered, ${ledger_total():.2f} so far")


def flips(split: str, names: list[str], arm: str, model: str) -> None:
    pairs: Counter[tuple[str, str]] = Counter()
    for name in names:
        first, second = (
            {r["id"]: r["verdict"] for r in read_json(result_file(split, name, arm, model, n), [])}
            for n in (1, 2)
        )
        pairs.update((first[key], second[key]) for key in first.keys() & second.keys())
    size = sum(pairs.values())
    changed = sum(n for (a, b), n in pairs.items() if a != b)
    right = sum(n for (a, b), n in pairs.items() if (a == "right") != (b == "right"))
    print(f"{arm}: {changed}/{size} verdicts changed; {right}/{size} between right and not right")
    for (a, b), n in pairs.most_common():
        print(f"  {a} -> {b}: {n}")


def report(split: str) -> None:
    results: dict[str, list[dict]] = {}
    for name in repo_names(split):
        for path in sorted((repo_dir(split, name) / "results").glob("*.json")):
            results.setdefault(path.stem, []).extend(read_json(path))
    for key, rows in results.items():
        print(f"\n{key}")
        for label, group in (
            ("all", rows),
            ("history only", [r for r in rows if not r["in_tree"]]),
            ("also in tree", [r for r in rows if r["in_tree"]]),
        ):
            if not group:
                continue
            tally = Counter(r["verdict"] for r in group)
            shares = "  ".join(
                f"{v} {tally[v]:3d} ({tally[v] / len(group):4.0%})"
                for v in ("right", "partial", "wrong", "unknown")
            )
            found = [r["reference_found"] for r in group if "reference_found" in r]
            hit = f"  source in top {TOP_K}: {sum(found)}/{len(found)}" if found else ""
            print(f"  {label:13s} n={len(group):3d}  {shares}{hit}")
        size = len(rows)
        print(
            f"  per question: {sum(r['tokens_in'] for r in rows) // size} tokens in, "
            f"{sum(r['tokens_out'] for r in rows) // size} out, "
            f"{sum(r['turns'] for r in rows) / size:.1f} turns, "
            f"{sum(r['seconds'] for r in rows) / size:.1f}s, "
            f"${sum(r['usd'] for r in rows) / size:.4f}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("room", "commits", "run", "flips", "report"))
    parser.add_argument("names", nargs="*")
    parser.add_argument("--split", required=True, choices=("dev", "heldout"))
    parser.add_argument("--arm", default="backfill")
    parser.add_argument("--model", default="haiku", help="answering model, same for every arm")
    parser.add_argument("--repeat", type=int, default=1, help="2 or more: ask afresh")
    args = parser.parse_intermixed_args()
    names = args.names or repo_names(args.split)
    if args.step == "room":
        for name in names:
            base = room(args.split, name, args.arm)
            print(f"HOME={base / 'home'}  cd {base / 'repo'}")
    elif args.step == "commits":
        for name in names:
            print(build_commits(args.split, name), flush=True)
    elif args.step == "run":
        run(args.split, names, args.arm, args.model, args.repeat)
    elif args.step == "flips":
        flips(args.split, names, args.arm, args.model)
    else:
        report(args.split)


if __name__ == "__main__":
    main()
