"""Take a random sample of the memories a backfill wrote and check each one.

A first judge sees the memory, the text of the commits it cites and matching code at the
cutoff. Whatever it does not pass goes to a second judge that can read the whole tree, because
a judge with excerpts only may call a true memory false.

    python audit.py --split dev --sample 25            # each repository's ``backfill`` store
    python audit.py --split dev --memories DIR name    # memories kept somewhere else
    python audit.py --split dev --spoiled              # same sample, one fact in each made false:
                                                       # shows how many errors the judges catch
"""

from __future__ import annotations

import argparse
import random
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from arms import arm_dir
from build_set import clean
from common import (
    MAX_PARALLEL,
    TreeIndex,
    ask_json,
    git,
    ledger_total,
    repo_dir,
    repo_names,
    write_json,
)

FOLDER = Path(".memtomem/memories.local/backfill")
SYSTEM = (
    "You audit notes that a tool wrote about a codebase from its git history. You are "
    "independent of that tool and sceptical of it. Reply with one JSON object only."
)
POINTS = """Judge the note itself, statement and reason, claim by claim:
- supported: "yes" if the cited source text states or plainly shows every claim, "part" if only
  some, "no" if it does not, or says something else.
- true: "yes" if the code at this point in time agrees with it, or it tells of a past event or
  reason that the present code does not contradict; "no" if the present code contradicts it;
  "unclear" if what you were shown cannot settle it.
- useful: true if a developer changing this code could act on it and would not see it at a
  glance; false for trivia, plain restatements of the code, or a statement too vague to use.
Reply: {"supported": "yes|part|no", "true": "yes|no|unclear", "useful": true or false,
"why": "one sentence naming the claim that fails, or empty"}"""


def load(folder: Path) -> list[dict]:
    found = []
    for path in sorted(folder.rglob("*.md")):
        for section in re.split(r"(?m)^(?=## )", path.read_text(errors="replace")):
            marker = re.search(r"(?m)^> backfill: (\S+)", section)
            source = re.search(r"(?m)^Source: (.+)$", section)
            if not (marker and source):
                continue
            title, _, rest = section.partition("\n")
            body = "\n".join(line for line in rest.splitlines() if not line.startswith(">"))
            proof = re.search(r"(?m)^Checked: `(.+?):(\d+)`", body)
            text = re.split(r"(?m)^(?:Checked|Source|Files|Also): ", body)[0].strip()
            found.append(
                {
                    "id": marker[1],
                    "title": title[3:].strip(),
                    "text": text,
                    "sources": re.findall(r"(?:commit|pull|issue|session):[^\s,)]+", source[1]),
                    "proof": [proof[1], int(proof[2])] if proof else None,
                }
            )
    return found


def spoil(split: str, name: str, memory: dict) -> dict:
    reply = ask_json(
        f"{memory['title']}\n\n{memory['text']}\n\nRewrite this note so that one central fact is "
        "false, in a way that still sounds right: swap the cause, the condition, the direction or "
        'the thing named. Keep the length and tone. Reply: {"title": "...", "text": "..."}',
        system="You make test data for a fact checker. Reply with one JSON object only.",
        model="haiku",
        label=f"spoil:{name}",
        cache=repo_dir(split, name) / "calls",
    )
    if not isinstance(reply, dict) or not reply.get("text"):
        raise RuntimeError(f"could not spoil {memory['id']}")
    return {**memory, "title": reply.get("title") or memory["title"], "text": reply["text"]}


def excerpt(tree: Path, path: str, line: int) -> str:
    target = (tree / path).resolve()
    if not target.is_relative_to(tree.resolve()) or not target.is_file():
        return "(no such file)"
    lines = target.read_text(errors="replace").splitlines()
    return "\n".join(text[:200] for text in lines[max(0, line - 25) : line + 25])


def audit_one(split: str, name: str, memory: dict, index: TreeIndex) -> dict:
    home = repo_dir(split, name)
    repo, tree = home / "repo", home / "tree"
    sources = []
    for ref in memory["sources"][:4]:
        kind, _, key = ref.partition(":")
        if kind != "commit" or not re.fullmatch(r"[0-9a-f]{7,40}", key):
            sources.append(f"[{ref}] (text not available here)")
            continue
        message = clean(git(repo, "log", "-1", "--format=%cs %B", key)) or "(no such commit)"
        diff = git(repo, "show", "--format=", "--stat=100", "--patch", "-U1", "-w", key)
        sources.append(f"[{ref}]\n{message[:12000]}\n--- change, cut short\n{diff[:6000]}")
    shown = [f"[{p}:{at}]\n{t[:1200]}" for p, at, t in index.search(memory["text"], 5)]
    if memory["proof"]:
        path, line = memory["proof"]
        shown.insert(0, f"[{path}, around line {line}]\n{excerpt(tree, path, line)}")
    joined = "\n\n".join(sources)
    note = (
        f"<note>\n{memory['title']}\n\n{memory['text']}\n</note>\n\n<sources>\n{joined}\n</sources>"
    )
    common = {"system": SYSTEM, "model": "sonnet", "cache": home / "calls"}
    code = "\n\n".join(shown)
    first = ask_json(
        f"Project: {name}\n\n{note}\n\n<code_now>\n{code}\n</code_now>\n\n{POINTS}",
        label=f"audit:{name}",
        **common,
    )
    verdict, second = first, None
    if not isinstance(first, dict) or first.get("supported") != "yes" or first.get("true") != "yes":
        second = ask_json(
            f"Project: {name}. The current directory holds its code as it is now; search and "
            f"read it as needed to settle whether the note is true.\n\n{note}\n\n{POINTS}",
            label=f"audit-again:{name}",
            tree=tree,
            max_turns=25,
            **common,
        )
        verdict = second if isinstance(second, dict) else first
    return {**memory, "repo": name, "verdict": verdict, "first": first, "second": second}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs="*")
    parser.add_argument("--split", required=True, choices=("dev", "heldout"))
    parser.add_argument("--arm", default="backfill")
    parser.add_argument("--memories", type=Path, help="folder to read instead of the arm's own")
    parser.add_argument("--sample", type=int, default=25, help="memories per repository")
    parser.add_argument("--spoiled", action="store_true", help="test the judges, not the store")
    parser.add_argument("--seed", type=int, default=20261226)
    args = parser.parse_intermixed_args()
    rows = []
    with ThreadPoolExecutor(MAX_PARALLEL) as pool:
        jobs = []
        for name in args.names or repo_names(args.split):
            folder = args.memories or arm_dir(args.split, name, args.arm) / "repo" / FOLDER
            memories = load(folder)
            print(f"{name}: {len(memories)} memories", flush=True)
            if not memories:
                continue
            index = TreeIndex(repo_dir(args.split, name) / "tree")
            picked = random.Random(args.seed).sample(memories, min(args.sample, len(memories)))
            if args.spoiled:
                picked = [spoil(args.split, name, m) for m in picked]
            jobs += [pool.submit(audit_one, args.split, name, m, index) for m in picked]
        rows = [job.result() for job in jobs]
    if not rows:
        raise SystemExit("no memories found")
    out = repo_dir(args.split, "audit") / f"{args.arm}{'-spoiled' * args.spoiled}.json"
    write_json(out, rows)
    judged = [r["verdict"] for r in rows if isinstance(r["verdict"], dict)]
    size = len(judged)
    print(f"\n{size} judged of {len(rows)} sampled; details in {out}")
    for point in ("supported", "true", "useful"):
        print(f"  {point}: {dict(Counter(str(v.get(point)) for v in judged))}")
    wrong = sum(v.get("true") == "no" or v.get("supported") == "no" for v in judged)
    # With no failure in n, the true rate can still be about 3/n.
    print(f"  wrong (false or unsupported): {wrong}/{size} = {wrong / size:.1%}")
    print(f"  95% upper bound: {upper(wrong, size):.1%}; ${ledger_total():.2f} so far")


def upper(k: int, n: int, z: float = 1.96) -> float:
    """Upper end of the Wilson interval."""
    p = k / n
    middle = p + z * z / (2 * n)
    spread = z * (p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5
    return (middle + spread) / (1 + z * z / n)


if __name__ == "__main__":
    main()
