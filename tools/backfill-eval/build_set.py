"""Write evaluation questions from changes made after a cutoff.

For each later change, blame finds the earlier commit behind the lines it replaced. That
commit's message is where the reason was written down, so a question about it is one a
developer making the later change had cause to ask. Nothing here reads backfill's output.

    python build_set.py prepare --split dev --clones DIR name [name ...]
    python build_set.py mine --split dev
    python build_set.py write --split dev
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from common import (
    MAX_PARALLEL,
    OverBudget,
    TreeIndex,
    ask_json,
    data_dir,
    git,
    ledger_total,
    read_json,
    repo_dir,
    repo_names,
    squash,
    write_json,
)

CODE = re.compile(
    r"\.(py|pyi|js|mjs|cjs|jsx|ts|tsx|go|rs|java|kt|cs|c|h|cc|cpp|hpp|rb|swift|php|scala"
    r"|toml|ya?ml|cmake|gradle|sh)$"
)
SKIP = re.compile(
    r"(^|/)(vendor|third_party|node_modules|dist|testdata)/|lock|\.min\.|CHANGELOG", re.IGNORECASE
)
REASON = re.compile(
    r"\b(because|otherwise|so that|since|avoid\w*|instead|prevent\w*|regress\w*|breaks?|broke"
    r"|caus\w+|deadlock\w*|races?|racy|workaround|must|cannot|can't|leak\w*|slow\w*|unsafe"
    r"|incorrect\w*|wrong\w*|due to|rather than|in order to|assum\w+)\b",
    re.IGNORECASE,
)
TRAILER = re.compile(r"(?mi)^(signed-off-by|co-authored-by|reviewed-by|change-id|cc|acked-by): .*$")
BOT = re.compile(r"dependabot|renovate|\[bot\]|github-actions|pre-commit-ci", re.IGNORECASE)


def clean(message: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", TRAILER.sub("", message)).strip()


# --- prepare ---------------------------------------------------------------------------


def prepare(split: str, clones: Path, names: list[str], days: int) -> None:
    """Fix the cutoff, then make a clone and a plain tree that end there."""
    listing = data_dir() / split / "repos.json"
    rows = {row["name"]: row for row in read_json(listing, [])}
    for name in names:
        home = repo_dir(split, name)
        full = home / "full.git"
        if not full.exists():
            home.mkdir(parents=True, exist_ok=True)
            shutil.copytree(clones / f"{name}.git", full)
        newest = git(full, "rev-parse", "HEAD").strip()
        newest_time = int(git(full, "log", "-1", "--format=%ct"))
        before = newest_time - days * 86400
        cutoff = git(full, "rev-list", "-1", "--first-parent", f"--before={before}", "HEAD").strip()
        cut_time = int(git(full, "log", "-1", "--format=%ct", cutoff))
        # A fresh fetch of one commit: no later objects, tags or branches come along.
        repo = home / "repo"
        if not repo.exists():
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            subprocess.run(
                ["git", "-C", str(full), "config", "uploadpack.allowAnySHA1InWant", "true"],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(repo), "fetch", "-q", "--no-tags", str(full), cutoff], check=True
            )
            subprocess.run(["git", "-C", str(repo), "reset", "-q", "--hard", cutoff], check=True)
            (repo / ".git" / "FETCH_HEAD").unlink(missing_ok=True)
        tree = home / "tree"
        if not tree.exists():
            shutil.copytree(repo, tree, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        rows[name] = {
            "name": name,
            "url": git(full, "remote", "get-url", "origin").strip(),
            "newest": newest,
            "newest_date": time.strftime("%Y-%m-%d", time.gmtime(newest_time)),
            "cutoff": cutoff,
            "cutoff_date": time.strftime("%Y-%m-%d", time.gmtime(cut_time)),
            "commits_at_cutoff": int(git(full, "rev-list", "--count", cutoff)),
            "commits_after": int(git(full, "rev-list", "--count", f"{cutoff}..{newest}")),
        }
        write_json(listing, list(rows.values()))
        print(rows[name], flush=True)


# --- mine ------------------------------------------------------------------------------


def old_ranges(diff: str) -> dict[str, list[tuple[int, int]]]:
    """Old-side line ranges that a ``-U0`` diff removed or replaced, by path."""
    found: dict[str, list[tuple[int, int]]] = {}
    path = ""
    for line in diff.splitlines():
        if line.startswith("--- "):
            path = line[6:] if line.startswith("--- a/") else ""
        elif line.startswith("@@") and path:
            match = re.match(r"@@ -(\d+)(?:,(\d+))? ", line)
            count = int(match[2] or 1) if match else 0
            if match and count:
                found.setdefault(path, []).append((int(match[1]), int(match[1]) + count - 1))
    return found


def mine(split: str, name: str) -> str:
    home = repo_dir(split, name)
    if (home / "candidates.json").exists():
        return f"{name}: mined before"
    full = home / "full.git"
    row = next(r for r in read_json(data_dir() / split / "repos.json") if r["name"] == name)
    cutoff = row["cutoff"]
    log = git(full, "log", "--no-merges", "--format=%H%x1f%an%x1f%ct%x1f%B%x1e", row["newest"])
    commits = {}
    for entry in log.split("\x1e"):
        parts = entry.strip("\n").split("\x1f")
        if len(parts) == 4:
            commits[parts[0]] = (parts[1], int(parts[2]), clean(parts[3]))
    after = git(full, "rev-list", "--no-merges", f"{cutoff}..{row['newest']}").split()
    later = [sha for sha in after if sha in commits and not BOT.search(commits[sha][0])]
    later = later[:: max(1, len(later) // 160)]
    after_set = set(git(full, "rev-list", f"{cutoff}..{row['newest']}").split())
    sizes: dict[str, int] = {}
    pairs: dict[str, dict] = {}
    for sha in later:
        diff = git(full, "show", "--format=", "-U0", "-w", "-M", "--no-ext-diff", sha)
        ranges = {
            p: r for p, r in old_ranges(diff).items() if CODE.search(p) and not SKIP.search(p)
        }
        if len(ranges) > 40:
            continue
        for path, spans in list(ranges.items())[:6]:
            args = [arg for a, b in spans[:12] for arg in ("-L", f"{a},{min(b, a + 60)}")]
            blame = git(full, "blame", "-s", "-l", "-w", *args, f"{sha}^", "--", path)
            hits = Counter(line.split(" ", 1)[0].lstrip("^") for line in blame.splitlines())
            for origin, lines in hits.items():
                if origin in after_set or origin not in commits:
                    continue
                message = commits[origin][2]
                body = message.partition("\n")[2]
                if len(body.split()) < 25 or not REASON.search(body):
                    continue
                if origin not in sizes:
                    sizes[origin] = len(
                        git(full, "show", "--format=", "--name-only", origin).split("\n")
                    )
                if sizes[origin] > 60:
                    continue
                reasons = len(REASON.findall(body[:4000]))
                recent = max(0.0, 1 - (row_time(row) - commits[origin][1]) / (3 * 365 * 86400))
                score = min(reasons, 6) + min(lines, 10) / 5 + 2 * recent
                best = pairs.get(origin)
                if best is None or score > best["score"]:
                    pairs[origin] = {
                        "origin": origin,
                        "origin_date": time.strftime("%Y-%m-%d", time.gmtime(commits[origin][1])),
                        "later": sha,
                        "path": path,
                        "score": round(score, 2),
                    }
    # One later change asks at most two questions, so no single rewrite fills the set.
    taken: Counter[str] = Counter()
    chosen = []
    for pair in sorted(pairs.values(), key=lambda p: -p["score"]):
        if taken[pair["later"]] < 2 and (spot := locate(full, cutoff, pair)):
            taken[pair["later"]] += 1
            chosen.append({**pair, "message": commits[pair["origin"]][2], **spot})
        if len(chosen) == 48:
            break
    write_json(home / "candidates.json", chosen)
    return f"{name}: {len(later)} later changes, {len(pairs)} earlier commits, {len(chosen)} kept"


def row_time(row: dict) -> float:
    return time.mktime(time.strptime(row["cutoff_date"], "%Y-%m-%d"))


def locate(full: Path, cutoff: str, pair: dict) -> dict | None:
    """The origin's own lines as they stand at the cutoff, with some context."""
    blame = git(full, "blame", "-s", "-l", "-w", cutoff, "--", pair["path"]).splitlines()
    mine_ = [n for n, line in enumerate(blame) if line.lstrip("^").startswith(pair["origin"][:39])]
    if not mine_:
        return None
    text = git(full, "show", f"{cutoff}:{pair['path']}").splitlines()
    densest = max(mine_, key=lambda n: sum(n <= m < n + 40 for m in mine_))
    start = max(0, densest - 12)
    code = "\n".join(line[:200] for line in text[start : start + 60])
    later = git(full, "show", "-w", "--format=%B", "-U2", pair["later"], "--", pair["path"])
    return {"line": start + 1, "code": code, "later_change": later[:3000]}


# --- write -----------------------------------------------------------------------------

SCREEN = (
    "You screen git commits as raw material for an exam on why a codebase is the way it is. "
    "Reply with JSON only."
)
WRITER = (
    "You write exam questions about why a codebase is the way it is, for developers who are "
    "about to change it. Reply with one JSON object only."
)
CHECKER = (
    "You check exam questions about a codebase, sceptically and independently. When unsure, "
    "answer no. Reply with one JSON object only."
)


def screen(name: str, candidates: list[dict], cache: Path) -> list[dict]:
    """Order candidates by how much their message explains that the code does not."""
    scored = []
    for at in range(0, len(candidates), 8):
        batch = candidates[at : at + 8]
        blocks = "\n\n".join(
            f"<commit n={n}>\n{c['message'][:1800]}\n--- a later change touches {c['path']}:\n"
            f"{c['later_change'][:500]}\n</commit>"
            for n, c in enumerate(batch)
        )
        prompt = (
            "Each block is an older commit message, then the start of a later change to lines "
            "that commit wrote. Score 0-10: does the older message state a specific reason, "
            "constraint, failure or rejected option behind this code that a person making the "
            "later change would need, and that the code alone would not tell? Release notes, "
            "dependency bumps, plain feature lists and pure refactors score 0-2.\n\n"
            f"{blocks}\n\n"
            'Reply: {"scores": [one integer per block, in order]}'
        )
        reply = ask_json(prompt, system=SCREEN, model="haiku", label=f"screen:{name}", cache=cache)
        scores = (reply or {}).get("scores") or []
        for candidate, score in zip(batch, scores, strict=False):
            if isinstance(score, int | float):
                scored.append({**candidate, "screen": score})
    return sorted((c for c in scored if c["screen"] >= 5), key=lambda c: -c["screen"])


def write_one(name: str, c: dict, cache: Path) -> dict | None:
    prompt = f"""Project: {name}

<older_commit_message>
{c["message"][:4000]}
</older_commit_message>

<code_today file="{c["path"]}" from_line="{c["line"]}">
{c["code"][:4000]}
</code_today>

<change_a_developer_is_about_to_make>
{c["later_change"]}
</change_a_developer_is_about_to_make>

A developer has <code_today> and is about to make that change (or decide whether to). They
cannot see the older message. Write the ONE question they would most need answered first: why
the code is this way, what goes wrong if it changes, or what was tried before. The answer must
be stated in <older_commit_message>, not merely implied, and must be about code still present
in <code_today>.

Rules for the question:
- One or two sentences, in a developer's plain words. Name the file, function or setting so it
  stands alone. Do not mention commits, messages, history tools or the coming change's outcome.
- Do not hint at the answer or include its key words where that would give it away.
- It must not be answerable by reading the code or from general programming knowledge.
Skip (say so) when the message holds no such reason, or it only restates the code.

Reply: {{"skip": true, "why": "..."}} or
{{"skip": false, "question": "...", "answer": "one to three sentences",
 "key_facts": ["the one or two facts an answer must contain to be right"],
 "quote": "the exact words of the older message that state it, copied"}}"""
    reply = ask_json(prompt, system=WRITER, model="sonnet", label=f"write:{name}", cache=cache)
    if not isinstance(reply, dict) or reply.get("skip") or not reply.get("question"):
        return None
    quote = squash(str(reply.get("quote") or ""))
    if len(quote) < 20 or quote not in squash(c["message"]):
        return None
    return reply


def check_one(name: str, c: dict, q: dict, index: TreeIndex, cache: Path) -> dict | None:
    """A second reader, who sees neither the writer's quote nor the later change."""
    facts = " / ".join(q["key_facts"])
    passages = index.search(f"{q['question']} {q['answer']} {facts}", 8)
    shown = "\n\n".join(f"[{p}:{line}]\n{text[:1300]}" for p, line, text in passages)
    prompt = f"""Project: {name}
Question: {q["question"]}
Reference answer: {q["answer"]}
Key facts: {facts}

<commit_message date="{c["origin_date"]}">
{c["message"][:4000]}
</commit_message>

<code_today file="{c["path"]}" from_line="{c["line"]}">
{c["code"][:4000]}
</code_today>

<other_passages_from_the_tree_today>
{shown}
</other_passages_from_the_tree_today>

Check each point:
- supported: the commit message itself states every key fact (not just something near it).
- still_true: the code today is consistent with the answer; the behaviour it explains remains.
- clear: someone with the code but not the message knows exactly what is asked, and there is one
  right answer.
- leaks: the question gives the answer away.
- guessable: a good developer would get the key facts right without looking anything up.
- stated_in_tree: a comment, doc or test in the code or passages above states the key REASON (not
  only the behaviour). If so copy the exact words into tree_quote.

Reply: {{"supported": bool, "still_true": bool, "clear": bool, "leaks": bool, "guessable": bool,
"stated_in_tree": bool, "tree_quote": "" , "doubt": "short note or empty"}}"""
    reply = ask_json(prompt, system=CHECKER, model="sonnet", label=f"check:{name}", cache=cache)
    if not isinstance(reply, dict):
        return None
    quote = squash(str(reply.get("tree_quote") or ""))
    where = None
    if reply.get("stated_in_tree") and len(quote) >= 15:
        if quote in squash(c["code"]):
            where = c["path"]
        else:
            where = next((p for p, _, text in passages if quote in squash(text)), None)
    reply["tree_path"] = where
    reply["beside_code"] = bool(where and quote in squash(c["code"]))
    good = reply.get("supported") and reply.get("still_true") and reply.get("clear")
    reply["pass"] = bool(good and not reply.get("leaks") and not reply.get("guessable"))
    return reply


def write(split: str, name: str, per_repo: int) -> str:
    home = repo_dir(split, name)
    done = read_json(home / "questions.json")
    if done is not None and len(done) >= per_repo:
        return f"{name}: {len(done)} questions before"
    cache = home / "calls"
    ranked = screen(name, read_json(home / "candidates.json"), cache)
    index = TreeIndex(home / "tree")
    kept: list[dict] = []
    tally: Counter[str] = Counter()
    for c in ranked:
        if len(kept) == per_repo:
            break
        q = write_one(name, c, cache)
        if q is None:
            tally["writer skipped"] += 1
            continue
        verdict = check_one(name, c, q, index, cache)
        if not verdict or not verdict["pass"]:
            tally["checker refused"] += 1
            continue
        if verdict["beside_code"]:
            # A comment next to the line answers it; nobody needs a memory for that.
            tally["comment beside the code"] += 1
            continue
        kept.append(
            {
                "id": f"{name}-{len(kept) + 1:02d}",
                "question": q["question"],
                "answer": q["answer"],
                "key_facts": q["key_facts"],
                "quote": q["quote"],
                "commit": c["origin"],
                "commit_date": c["origin_date"],
                "asked_by": c["later"],
                "path": c["path"],
                "in_tree": bool(verdict["tree_path"]),
                "tree_path": verdict["tree_path"],
            }
        )
    write_json(home / "questions.json", kept)
    inside = sum(q["in_tree"] for q in kept)
    return (
        f"{name}: {len(kept)} questions ({inside} in tree), {len(ranked)} screened in, "
        f"{dict(tally)}, ${ledger_total():.2f} so far"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("prepare", "mine", "write"))
    parser.add_argument("names", nargs="*")
    parser.add_argument("--split", required=True, choices=("dev", "heldout"))
    parser.add_argument("--clones", type=Path)
    parser.add_argument("--days", type=int, default=90, help="days hidden before the newest commit")
    parser.add_argument("--per-repo", type=int, default=10, help="questions to stop at")
    args = parser.parse_intermixed_args()
    if args.step == "prepare":
        prepare(args.split, args.clones, args.names, args.days)
        return

    def step(split: str, name: str) -> str:
        return mine(split, name) if args.step == "mine" else write(split, name, args.per_repo)

    with ThreadPoolExecutor(MAX_PARALLEL if args.step == "write" else 2) as pool:
        jobs = [pool.submit(step, args.split, n) for n in args.names or repo_names(args.split)]
        for job in jobs:
            try:
                print(job.result(), flush=True)
            except OverBudget as error:
                print(f"stopped: {error}", flush=True)


if __name__ == "__main__":
    main()
