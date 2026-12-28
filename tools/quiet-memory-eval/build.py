"""Build the quiet-memory evaluation sets from public GitHub history. See README.md.

    build.py pool      --work DIR                        candidate repositories (network)
    build.py next      --work DIR --old DIR --used SET_DIR...   candidates for final set 2
    build.py mine      --work DIR --set tune|final|final2   fetch, clone and label in rule order
    build.py assemble  --work DIR --set S --out D --labels L
    build.py repo      OWNER/NAME --work DIR --out D --labels L [--head SHA] [--asof ISO]
    build.py questions --work DIR --tune DIR --final DIR
    build.py hash      DIR...

Everything fetched is untrusted data: it is parsed as text and never executed.
GitHub is only read. A `--work` directory names every repository looked at, so keep it sealed.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import html
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import NamedTuple

ASOF = "2026-12-27T00:00:00Z"
SINCE = "2023-12-27"
LANGUAGES = [
    "Python",
    "TypeScript",
    "JavaScript",
    "Go",
    "Rust",
    "Java",
    "Kotlin",
    "C++",
    "C",
    "C#",
    "PHP",
    "Ruby",
    "Swift",
    "Elixir",
    "Scala",
]
STAR_BANDS = ["1000..5000", "5001..60000"]
MAX_KB = 300_000
CITING = '("regression from" OR "introduced in" OR "introduced by" OR "follow-up to"'
CITING += ' OR "caused by" OR "broken by")'
CITING_CJK = '("引入" OR "导致" OR "混入" OR "デグレ" OR "회귀" OR "후속")'
CJK_WORDS = ["问题", "です", "있습니다"]

MAX_LANDINGS = 2500  # default-branch landings kept per repository
MAX_CJK = 3


class Rule(NamedTuple):
    """When a repository is accepted, how many of its tasks are kept, and when a set is full."""

    min_tasks: int
    max_tasks: int
    repos: int
    tasks: int
    max_tried: int


RULES = {
    "tune": Rule(8, 30, 14, 240, 60),
    "final": Rule(8, 30, 14, 240, 60),
    # More repositories with fewer tasks each: the interval depends on repositories, not tasks.
    "final2": Rule(5, 15, 25, 300, 120),
}
# Owners that took part in earlier runs without being in a set.
OTHER_OWNERS = {"memtomem", "thedotmack", "oven-sh"}
MAX_HUNKS = 60
MAX_FILE_LINES, MAX_COMMIT_LINES, MAX_LINE = 400, 4000, 500
MAX_NEEDED_COMMITS = 5
PROMPT_LEAD = 600  # seconds the issue text must predate the PR by, its last edit included
GQL_RESERVE = 700


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def ts(iso: str) -> int:
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def iso(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(*parts: object) -> None:
    print(time.strftime("%H:%M:%S"), *parts, file=sys.stderr, flush=True)


# --- GitHub, read only -------------------------------------------------------------------------


def gql(query: str) -> dict:
    """Run one GraphQL query; retry transient failures; stop well before the shared limit."""
    query = query.replace("{", "{rateLimit{remaining resetAt} ", 1)
    for attempt in range(7):
        r = subprocess.run(
            ["gh", "api", "graphql", "--input", "-"],
            input=json.dumps({"query": query}),
            capture_output=True,
            text=True,
            timeout=120,
        )
        try:
            out = json.loads(r.stdout)
        except ValueError:
            out = {}
        data = out.get("data") or {}
        limit = data.get("rateLimit") or {}
        if limit and limit["remaining"] < GQL_RESERVE:
            wait = max(5, ts(limit["resetAt"]) - time.time() + 5)
            log(f"GraphQL budget low, sleeping {wait:.0f}s")
            time.sleep(min(wait, 3700))
        if data and any(v is not None for k, v in data.items() if k != "rateLimit"):
            return data
        if "RATE_LIMITED" in r.stdout or "rate limit" in (r.stderr + r.stdout).lower():
            time.sleep(60 * (attempt + 1))
        else:
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"GraphQL failed: {(r.stderr or r.stdout)[:300]}")


def q(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def pool(work: Path) -> None:
    repos: dict[str, dict] = {}
    pushed = iso(ts(ASOF) - 30 * 86400)[:10]
    for lang in LANGUAGES:
        for band in STAR_BANDS:
            s = f"language:{lang} stars:{band} pushed:>={pushed} archived:false fork:false"
            s += f" size:<{MAX_KB} sort:stars-desc"
            data = gql(
                "query{search(type:REPOSITORY,first:100,query:"
                + q(s)
                + "){nodes{... on Repository{nameWithOwner stargazerCount diskUsage isFork "
                "primaryLanguage{name} licenseInfo{spdxId}}}}}"
            )
            for n in data["search"]["nodes"]:
                if n and not n["isFork"]:
                    repos[n["nameWithOwner"]] = {
                        "repo": n["nameWithOwner"],
                        "stars": n["stargazerCount"],
                        "kb": n["diskUsage"],
                        "language": lang,
                        "license": (n["licenseInfo"] or {}).get("spdxId"),
                    }
    log("pool", len(repos))

    def count(names: list[str], template: str) -> dict[str, int]:
        def one(chunk: list[str]) -> list[tuple[str, int]]:
            body = " ".join(
                f"r{i}:search(type:ISSUE_ADVANCED,first:1,query:"
                + q(template.replace("@", n))
                + "){issueCount}"
                for i, n in enumerate(chunk)
            )
            data = gql("query{" + body + "}")
            return [(n, (data.get(f"r{i}") or {"issueCount": 0})["issueCount"])
                    for i, n in enumerate(chunk)]  # fmt: skip

        chunks = [names[i : i + 15] for i in range(0, len(names), 15)]
        with cf.ThreadPoolExecutor(3) as ex:
            return dict(x for part in ex.map(one, chunks) for x in part)

    names = sorted(repos)
    base = f"repo:@ is:pr is:merged created:>={SINCE} "
    for n, c in count(names, base + CITING).items():
        repos[n]["citing"] = c
    for word in CJK_WORDS:
        for n, c in count(names, f"repo:@ is:issue {word}").items():
            repos[n]["cjk"] = max(c, repos[n].get("cjk", 0))
    cjk = [n for n in names if repos[n]["cjk"] >= 100]
    for n, c in count(cjk, base + CITING_CJK).items():
        repos[n]["citing"] += c
        repos[n]["language"] = "CJK"
    ok = [r for r in repos.values() if r["citing"] >= (10 if r["language"] == "CJK" else 40)]
    ok.sort(key=lambda r: sha("quiet-memory:" + r["repo"].lower()))
    names = [r["repo"] for r in ok]
    pr = f"repo:@ is:pr is:merged linked:issue created:>={SINCE} "
    issue = f"repo:@ is:issue is:closed linked:pr created:>={SINCE} "
    by_pr, by_issue = count(names, pr + CITING), count(names, issue + CITING)
    owners, kept = set(), []
    for r in ok:
        owner = r["repo"].split("/")[0].lower()
        if owner in owners:
            continue
        owners.add(owner)
        r["linked"] = by_pr[r["repo"]] + by_issue[r["repo"]]
        r["set"] = "final" if int(sha(owner), 16) % 2 else "tune"
        kept.append(r)
    (work / "pool.json").write_text(json.dumps(kept, indent=1, ensure_ascii=False))
    for s in ("tune", "final"):
        langs = [r["language"] for r in kept if r["set"] == s]
        log(s, len(langs), {x: langs.count(x) for x in sorted(set(langs))})


def next_pool(old: Path, work: Path, used: list[Path]) -> None:
    """The same pool without any owner already used, all of it for final set 2."""
    owners = {p.parent.name.split("__")[0].lower() for d in used for p in d.glob("*/events.jsonl")}
    owners |= OTHER_OWNERS
    kept = []
    for r in json.loads((old / "pool.json").read_text()):
        if r["repo"].split("/")[0].lower() in owners:
            continue
        r["set"] = "final2"
        kept.append(r)
        key = r["repo"].replace("/", "__")  # reuse what GitHub already answered
        if (old / "raw" / key).exists():
            shutil.copytree(old / "raw" / key, work / "raw" / key, dirs_exist_ok=True)
    (work / "pool.json").write_text(json.dumps(kept, indent=1, ensure_ascii=False))
    log(
        "final2",
        sum(r["linked"] >= 40 for r in kept),
        "candidates,",
        len(owners),
        "owners excluded",
    )


def rule_order(work: Path, which: str) -> list[dict]:
    """Hash order, taken round-robin over languages."""
    queues: dict[str, list[dict]] = {}
    for r in json.loads((work / "pool.json").read_text()):
        if r["set"] == which and r["linked"] >= 40:
            queues.setdefault(r["language"], []).append(r)
    out, i = [], 0
    while any(len(v) > i for v in queues.values()):
        layer = [v[i] for v in queues.values() if len(v) > i]
        out += sorted(layer, key=lambda r: sha("quiet-memory:" + r["repo"].lower()))
        i += 1
    return out


PR_FIELDS = """number title body createdAt mergedAt author{__typename login}
mergeCommit{oid} commits{totalCount}
closingIssuesReferences(first:3){nodes{number title body createdAt lastEditedAt
author{__typename login} repository{nameWithOwner}}}"""


def fetch_prs(repo: str, since: str, asof: str, cache: Path) -> list[dict]:
    if cache.exists():
        return json.loads(cache.read_text())
    owner, name = repo.split("/")
    prs, after = [], ""
    while len(prs) < 4000:
        data = gql(
            f"query{{repository(owner:{q(owner)},name:{q(name)}){{pullRequests(states:MERGED,"
            f"first:50{after},orderBy:{{field:CREATED_AT,direction:DESC}})"
            f"{{pageInfo{{hasNextPage endCursor}} nodes{{{PR_FIELDS}}}}}}}}}"
        )
        page = data["repository"]["pullRequests"]
        prs += [p for p in page["nodes"] if p and p["mergedAt"] <= asof]
        if not page["pageInfo"]["hasNextPage"]:
            break
        if page["nodes"] and page["nodes"][-1] and page["nodes"][-1]["createdAt"] < since:
            break
        after = f",after:{q(page['pageInfo']['endCursor'])}"
    cache.write_text(json.dumps(prs, ensure_ascii=False))
    return prs


def fetch_comments(repo: str, issues: list[int], cache: Path) -> dict[str, list[dict]]:
    if cache.exists():
        return json.loads(cache.read_text())
    owner, name = repo.split("/")
    out: dict[str, list[dict]] = {}
    for i in range(0, len(issues), 40):
        body = " ".join(
            f"i{n}:issue(number:{n}){{comments(first:30)"
            "{nodes{body createdAt author{__typename login}}}}"
            for n in issues[i : i + 40]
        )
        data = gql(f"query{{repository(owner:{q(owner)},name:{q(name)}){{{body}}}}}")
        for n in issues[i : i + 40]:
            got = (data["repository"] or {}).get(f"i{n}")
            out[str(n)] = got["comments"]["nodes"] if got else []
    cache.write_text(json.dumps(out, ensure_ascii=False))
    return out


def human(author: dict | None) -> bool:
    if not author or author["__typename"] != "User":
        return False
    login = author["login"].lower()
    return not re.search(r"(\bbot\b|bot$|\[bot\]|copilot|renovate|dependabot|devin-ai)", login)


# --- git ---------------------------------------------------------------------------------------

GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.ext.allow=never"]


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(
        [*GIT, "-C", str(repo), *args], capture_output=True, timeout=1800, check=True
    )
    return r.stdout.decode("utf-8", "replace")


def clone(repo: str, dest: Path, since: str, head: str | None) -> str:
    dest.mkdir(parents=True)
    subprocess.run([*GIT, "init", "-q", "--bare", "--template=", str(dest)], check=True)
    git(
        dest, "fetch", "-q", "--no-tags", f"--shallow-since={since}",
        f"https://github.com/{repo}.git", head or "HEAD",
    )  # fmt: skip
    return git(dest, "rev-parse", "FETCH_HEAD").strip()


HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
GENERATED = re.compile(
    r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?|npm-shrinkwrap\.json|"
    r"cargo\.lock|poetry\.lock|uv\.lock|pipfile\.lock|composer\.lock|gemfile\.lock|go\.sum|"
    r"mix\.lock|flake\.lock|podfile\.lock|packages\.lock\.json|gradle\.lockfile)$"
    r"|\.min\.(js|css)$|\.(map|snap|svg)$|(^|/)(vendor|node_modules|third_party|dist)/",
    re.I,
)


def parse_diff(lines: list[str]) -> list[dict]:
    """Parse unified diff text into files with hunks of (tag, text) lines."""
    files: list[dict] = []
    cur, i = None, 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if line.startswith("diff --git "):
            cur = {"path": line.rsplit(" b/", 1)[-1], "hunks": []}
            files.append(cur)
        elif cur is None:
            continue
        elif line.startswith("--- a/") and not cur["hunks"]:
            cur["path"] = line[6:].rstrip("\t")
        elif line.startswith("+++ b/") and not cur["hunks"]:
            cur["path"] = line[6:].rstrip("\t")
        elif m := HUNK.match(line):
            a = int(m[1]) if m[1] is not None else 1
            b = int(m[2]) if m[2] is not None else 1
            hunk = []
            while (a > 0 or b > 0) and i < len(lines):
                tag, text = lines[i][:1], lines[i][1:]
                i += 1
                if tag == "\\":
                    continue
                a -= tag != "+"
                b -= tag != "-"
                hunk.append((tag or " ", text))
            cur["hunks"].append(hunk)
    return files


def commit_files(diff: list[str]) -> list[dict]:
    out, budget = [], MAX_COMMIT_LINES
    for f in parse_diff(diff):
        added = [t[:MAX_LINE] for h in f["hunks"] for tag, t in h if tag == "+"]
        removed = [t[:MAX_LINE] for h in f["hunks"] for tag, t in h if tag == "-"]
        cap = 0 if GENERATED.search(f["path"]) else min(MAX_FILE_LINES, budget)
        added = added[:cap]
        budget -= len(added)
        removed = removed[: min(cap, budget)]
        budget -= len(removed)
        out.append({"path": f["path"], "added": added, "removed": removed})
    return out


def edits_of(diff: list[str]) -> list[dict]:
    out = []
    for f in parse_diff(diff):
        if GENERATED.search(f["path"]):
            continue
        for h in f["hunks"]:
            old = "\n".join(t[:MAX_LINE] for tag, t in h if tag != "+")
            new = "\n".join(t[:MAX_LINE] for tag, t in h if tag != "-")
            out.append({"path": f["path"], "old": old, "new": new})
    return out


def landings(repo: Path, head: str) -> list[dict]:
    """Default-branch landings, oldest first, each with the non-merge commits it brought in.

    A branch commit is dated when it landed, not when it was written: that is when the
    project could know about it, and it keeps a fix out of the store until after its task.
    """
    parents: dict[str, list[str]] = {}
    when: dict[str, int] = {}
    order: list[str] = []
    for line in git(repo, "log", "--topo-order", "--format=%H %ct %P", head).splitlines():
        c, t, *ps = line.split(" ")
        parents[c], when[c] = [p for p in ps if p], int(t)
        order.append(c)
    rank = {c: -i for i, c in enumerate(order)}
    try:
        shallow = set((repo / "shallow").read_text().split())
    except FileNotFoundError:
        shallow = set()
    chain, c = [], head
    while c in parents:
        chain.append(c)
        c = parents[c][0] if parents[c] else ""
    seen: set[str] = set()
    out, clock = [], 0
    for m in reversed(chain):
        group, stack = [], [m]
        while stack:
            c = stack.pop()
            if c in seen or c not in parents:
                continue
            seen.add(c)
            if len(parents[c]) < 2 and c not in shallow:
                group.append(c)
            stack += parents[c]
        clock = max(clock, when[m])
        out.append(
            {"sha": m, "time": clock, "commits": sorted(group, key=rank.__getitem__),
             "merge": len(parents[m]) > 1, "shallow": m in shallow}
        )  # fmt: skip
    return out


# --- labels ------------------------------------------------------------------------------------

_R = r"(?P<ref>(?:https?://github\.com/)?(?:[\w.-]+/[\w.-]+)?(?:#|/pull/|/commit/)[0-9a-f]+"
_R += r"|\bGH-\d+|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b)"
_G = r"[^.\n#]{0,45}?"
_B = r"[\s(\[`'\"*_:]*(?:(?:the|pr|pull request|pull|commit|change|changes|in|by|of)\b[\s(\[`'\"*]*)*"
STRONG = {
    "regression": rf"\bregress(?:ion|ed|ions|ing)?\b(?! (?:test|cover|fix|suite|check)){_G}\b(?:from|in|by|since|of|after|with|via)"
    rf"\b{_B}{_R}",
    "introduced": rf"\bintroduced\b{_G}\b(?:in|by|with|via|from|since)\b{_B}{_R}",
    "broken_by": rf"\b(?:broke|broken|breakage)\b(?: \w+){{0,3}}? (?:by|in|from|since|with|after)"
    rf"\b{_B}{_R}|\bbugs? from\b{_B}{_R.replace('<ref>', '<ref2>')}",
    "caused_by": rf"\bcaused by\b{_B}{_R}",
    "follow_up": rf"\bfollow(?:ing)?[- ]?up\b(?: \w+){{0,3}}? ?(?:to|of|for|on|from)\b{_B}{_R}",
    "reverts": rf"\b(?:partial(?:ly)? )?revert(?:s|ed|ing)?\b{_B}{_R}",
    "missed_in": rf"\b(?:missed|overlooked|forgotten|left over|leftover|omitted|oversight|"
    rf"incomplete(?: fix)?)\b{_G}\b(?:in|by|from|during)\b{_B}{_R}",
    "culprit": rf"{_R}[)\]`'\"*_]*(?:\s+\([^)\n]{{0,80}}\))?\s+(?:\w+ly )?(?:introduced|broke|"
    rf"regressed|caused|missed|forgot)\b",
    "fixes_tag": rf"^Fixes: (?:commit )?{_R}",
    "zh": rf"(?:{_R}\s*(?:中|里|所|时|的改动|的修改)?\s*(?:引入|导致|造成|带来|改坏)"
    r")",
    "zh2": rf"(?:回归自|后续|跟进|回滚|回退|引入自|引起自)\s*(?:于|自|了)?\s*:?{_B}{_R}",
    "ja": rf"{_R}\s*(?:で|により|によって|による|から|の)[^。\n#]{{0,14}}(?:混入|発生|壊|"
    r"リグレッション|デグレ|漏れ|続き|フォローアップ|入って|入った)",
    "ko": rf"{_R}\s*(?:에서|로|으로|이후|때문|의)[^.\n#]{{0,14}}(?:발생|도입|회귀|누락|깨|후속)",
}
STRONG_RX = {k: re.compile(v, re.I | re.M) for k, v in STRONG.items()}
NEGATED = re.compile(
    r"\b(?:not|isn't|wasn't|n't|unrelated|rather than|instead of)\b[^.\n]{0,25}$", re.I
)
RELEASE = re.compile(
    r"^\W*(?:(?:chore|build|ci)\((?:deps?|deps-dev|release|main|master)\)|chore: (?:release|bump)"
    r"|bump |release\b|prepare (?:for )?release|v?\d+\.\d+|update dependency|\[?changeset|"
    r"version packages|backport|\[?\d+\.\w+\]? ?backport|sync |merge )",
    re.I,
)
COMMENT = re.compile(r"<!--.*?-->", re.S)
QUOTE = re.compile(r"^>.*$", re.M)


def find_refs(text: str, repo: str) -> list[tuple[str, str, str]]:
    """Return (kind, reference, quoted evidence) for every strong citation in `text`."""
    text = COMMENT.sub("", text or "")
    out = []
    for kind, rx in STRONG_RX.items():
        for m in rx.finditer(text):
            if NEGATED.search(text[max(0, m.start() - 40) : m.start()]):
                continue
            raw = m["ref"] or m.groupdict().get("ref2")
            foreign = re.match(
                r"(?:https?://github\.com/)?([\w.-]+/[\w.-]+?)(?:#|/pull/|/commit/)", raw
            )
            if foreign and foreign[1].lower() != repo.lower():
                continue
            ref = re.split(r"#|/pull/|/commit/|GH-", raw, flags=re.I)[-1]
            if ref != raw and not ref.isdigit() and "/commit/" not in raw:
                continue
            a, b = max(0, m.start() - 60), min(len(text), m.end() + 80)
            if kind == "fixes_tag" and ref.isdigit():
                continue  # "Fixes: #N" closes an issue; "Fixes: <sha>" names a culprit
            out.append((kind, ref, " ".join(text[a:b].split())))
    return out


def scrub(text: str, titles: list[str]) -> str:
    """Remove what names the answer: PR and issue numbers, SHAs, links to them, their titles."""
    text = COMMENT.sub("", text or "").replace("\r", "")
    text = re.sub(
        r"(?:https?://github\.com/|\b)[\w.-]+/[\w.-]+/(?:pull|commit|commits|issues|compare)/"
        r"[^\s)\]>]+", "", text,
    )  # fmt: skip
    text = re.sub(r"(/(?:blob|tree)/)[0-9a-f]{7,40}\b", r"\1HEAD", text)
    for t in titles:
        if len(t) >= 12:
            text = re.sub(re.escape(t), "", text, flags=re.I)
    text = re.sub(r"(?:[\w.-]+/[\w.-]+)?#\d+(?![0-9A-Za-z])|\bGH-\d+\b|\b(?:PR|MR|pull request) ?\d{2,}\b",
                  "", text, flags=re.I)  # fmt: skip
    text = re.sub(r"(?:-g|\b)(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b", "", text)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]{2,}(?=\S)", " ", text)).strip()


def build_repo(meta: dict, work: Path, asof: str = ASOF, head: str | None = None) -> dict:
    """Mine one repository into work/mined/<owner>__<name>/{events,labels}.jsonl."""
    repo = meta["repo"]
    # Its folders are deleted below. Without "__" in the owner no two names share one.
    if not re.fullmatch(r"[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*/(?!\.{1,2}$)[\w.-]+", repo):
        raise ValueError(f"not OWNER/NAME: {repo!r}")
    key = repo.replace("/", "__")
    dest = work / "mined" / key
    if (dest / "info.json").exists():
        return json.loads((dest / "info.json").read_text())
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)
    raw = work / "raw" / key
    raw.mkdir(parents=True, exist_ok=True)
    bare = work / "clones" / key
    shutil.rmtree(bare, ignore_errors=True)
    info = {**meta, "asof": asof, "drops": {}}

    def drop(why: str) -> None:
        info["drops"][why] = info["drops"].get(why, 0) + 1

    try:
        pin = raw / "head.txt"  # first build pins the revision; rebuilds reuse it
        head = head or (pin.read_text().strip() if pin.exists() else None)
        info["head"] = head = clone(repo, bare, SINCE, head)
        pin.write_text(head)
        lands = [x for x in landings(bare, head) if x["time"] <= ts(asof)][-MAX_LANDINGS:]
        first = iso(lands[0]["time"])
        prs = fetch_prs(repo, first, asof, raw / "prs.json")
        by_number = {p["number"]: p for p in prs}
        index = {x["sha"]: i for i, x in enumerate(lands)}
        owner_of = {c: i for i, x in enumerate(lands) for c in x["commits"]}
        prefix: dict[str, str] = {}
        for c in [*owner_of, *index]:
            prefix[c[:7]] = "" if c[:7] in prefix and prefix[c[:7]] != c else c

        text: dict[str, dict] = {}
        ids = [c for x in lands for c in x["commits"]]
        fmt = "--format=%x00%H%x01%s%x01%b%x02"
        p = subprocess.run(
            [*GIT, "-C", str(bare), "log", "--no-walk=unsorted", "--stdin", "-p", "-U0",
             "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color", fmt],
            input="\n".join(ids).encode(), capture_output=True, check=True, timeout=1800,
        )  # fmt: skip
        for block in p.stdout.decode("utf-8", "replace").split("\x00"):
            if "\x02" not in block or not re.match(r"[0-9a-f]{40}\x01", block):
                continue
            msg, _, diff = block.partition("\x02")
            c, subject, body = msg.split("\x01", 2)
            text[c] = {
                "subject": subject,
                "body": body.strip(),
                "files": commit_files(diff.split("\n")),
            }

        def commits_of_pr(number: int) -> tuple[int, list[str]] | None:
            """Landing index and commits of a merged PR, or None when they are not certain."""
            pr = by_number.get(number)
            oid = ((pr or {}).get("mergeCommit") or {}).get("oid")
            if oid not in index:
                return None
            land = lands[index[oid]]
            if land["merge"] or pr["commits"]["totalCount"] == 1:
                return index[oid], land["commits"]
            subject = text.get(oid, {}).get("subject", "")
            squashed = f"#{number}" in subject or subject.strip() == pr["title"].strip()
            return (index[oid], land["commits"]) if squashed else None

        def resolve(ref: str) -> tuple[int, list[str], str] | None:
            if ref.isdigit() and len(ref) < 7:
                got = commits_of_pr(int(ref))
                pr = by_number.get(int(ref))
                return (*got, pr["title"]) if got and human(pr["author"]) else None
            full = prefix.get(ref[:7].lower(), "")
            if not full.startswith(ref.lower()):
                return None
            if full in owner_of:
                return owner_of[full], [full], text.get(full, {}).get("subject", "")
            return index[full], lands[index[full]]["commits"], ""

        cands = []
        for pr in prs:
            issues = [
                i for i in pr["closingIssuesReferences"]["nodes"]
                if i and i["repository"]["nameWithOwner"].lower() == repo.lower()
            ]  # fmt: skip
            if issues and human(pr["author"]):
                cands.append((pr, issues))
        numbers = sorted({i["number"] for _, issues in cands for i in issues})
        comments = fetch_comments(repo, numbers, raw / "comments.json")
        info["prs"], info["issue_prs"] = len(prs), len(cands)

        tasks, used = [], set()
        for pr, issues in sorted(cands, key=lambda x: x[0]["number"]):
            texts = [("pr", pr["title"] + "\n" + (pr["body"] or ""))]
            got = commits_of_pr(pr["number"])
            for c in got[1] if got else []:
                t = text.get(c)
                if t:
                    texts.append(("commit", t["subject"] + "\n" + t["body"]))
            own: dict[int, list[tuple[str, str]]] = {}
            for i in issues:
                own[i["number"]] = [
                    ("issue_comment", QUOTE.sub("", c["body"]))
                    for c in comments.get(str(i["number"]), [])
                    if c and human(c["author"])
                ]
                if human(i["author"]):
                    first_post = i["title"] + "\n" + (i["body"] or "")
                    own[i["number"]].insert(0, ("issue", first_post))

            def citations(texts: list[tuple[str, str]]) -> list[tuple[str, str, str, str]]:
                return [(k, r, e, where) for where, t in texts for k, r, e in find_refs(t, repo)]

            shared = citations(texts)
            cited = {n: shared + citations(t) for n, t in own.items()}
            if not any(cited.values()):
                continue
            info["cited"] = info.get("cited", 0) + 1
            if not got:
                drop("fix not resolvable in window")
                continue
            fix_at, _ = got
            start = min(ts(pr["createdAt"]), lands[fix_at]["time"])

            def usable(found: list[tuple[str, str, str, str]]) -> tuple[dict, list[str]]:
                """The earlier commits these citations name, and their titles."""
                needed: dict[str, dict] = {}
                titles = []
                for kind, ref, quote, where in found:
                    hit = resolve(ref)
                    if not hit:
                        continue
                    at, shas, title = hit
                    shas = [c for c in shas if text.get(c, {}).get("files")]  # not "retrigger CI"
                    if at >= fix_at or lands[at]["time"] >= start:
                        continue
                    if RELEASE.search(title) or not shas or len(shas) > MAX_NEEDED_COMMITS:
                        continue
                    subjects = [title, *(text[c]["subject"] for c in shas)]
                    titles += [re.sub(r"\s*\(#\d+\)$", "", t).strip() for t in subjects]
                    e = {"kind": kind, "where": where, "ref": ref, "quote": quote}
                    for c in shas:
                        needed.setdefault(c, e)
                return needed, titles

            # The first issue that qualifies and has evidence of its own: what the PR and its
            # commits say, plus what that issue says, never what another closed issue says.
            by_issue = {n: usable(found) for n, found in cited.items()}
            if not any(needed for needed, _ in by_issue.values()):
                drop("cited change not a usable earlier commit")
                continue
            old_enough = [
                i for i in issues
                if human(i["author"]) and i["number"] not in used
                and max(ts(i["createdAt"]), ts(i["lastEditedAt"] or i["createdAt"]))
                < start - PROMPT_LEAD
            ]  # fmt: skip
            if not old_enough:
                drop("no human issue text older than the fix")
                continue
            issue = next((i for i in old_enough if by_issue[i["number"]][0]), None)
            if not issue:
                drop("citation belongs to another closed issue")
                continue
            needed, titles = by_issue[issue["number"]]
            prompt = scrub(issue["title"] + "\n\n" + (issue["body"] or ""), titles + [pr["title"]])
            if len(prompt) < 40:
                drop("prompt too short")
                continue
            m = lands[fix_at]["sha"]
            diff = git(bare, "diff", "-U3", "--no-ext-diff", "--no-textconv", "--no-renames",
                       "--no-color", f"{m}^1", m)  # fmt: skip
            edits = edits_of(diff.split("\n"))
            if not 0 < len(edits) <= MAX_HUNKS:
                drop("no edits or more than %d hunks" % MAX_HUNKS)
                continue
            used.add(issue["number"])
            tasks.append({
                "id": f"{key}#{issue['number']}", "start": start, "fix_at": fix_at,
                "prompt": prompt, "edits": edits, "needed": needed, "fix_pr": pr["number"],
                "same_author": issue["author"]["login"] == (pr["author"] or {}).get("login"),
            })  # fmt: skip
        tasks.sort(key=lambda t: sha(t["id"]))
        info["tasks_found"] = len(tasks)
        tasks = sorted(
            tasks[: RULES[meta.get("set", "tune")].max_tasks], key=lambda t: (t["start"], t["id"])
        )

        queue = list(tasks)
        n = 0
        with open(dest / "events.jsonl", "w") as f:
            for at, land in enumerate(lands):
                while queue and (queue[0]["start"] <= land["time"] or
                                 any(t["fix_at"] <= at for t in queue)):  # fmt: skip
                    t = queue.pop(0)
                    e = {"type": "task", "id": t["id"], "time": iso(t["start"]),
                         "prompt": t["prompt"], "edits": t["edits"]}  # fmt: skip
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
                for c in land["commits"]:
                    if c in text:
                        e = {"type": "commit", "sha": c, "time": iso(land["time"]), **text[c]}
                        f.write(json.dumps(e, ensure_ascii=False) + "\n")
                        n += 1
        with open(dest / "labels.jsonl", "w") as f:
            for t in tasks:
                e = {"task_id": t["id"], "needed": list(t["needed"]), "fix_pr": t["fix_pr"],
                     "same_author": t["same_author"], "evidence": list(t["needed"].values())}  # fmt: skip
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        info |= {"commits": n, "tasks": len(tasks), "first": first, "last": iso(lands[-1]["time"])}
    except (subprocess.SubprocessError, RuntimeError, KeyError, IndexError) as exc:
        err = getattr(exc, "stderr", b"") or b""
        info |= {"error": f"{type(exc).__name__}: {exc}"[:300] + err.decode("utf-8", "replace")[:300],
                 "tasks": 0}  # fmt: skip
    finally:
        shutil.rmtree(bare, ignore_errors=True)
    (dest / "info.json").write_text(json.dumps(info, indent=1, ensure_ascii=False))
    return info


def accepted(work: Path, which: str) -> tuple[list[dict], bool]:
    """Apply the rule to what is mined so far: (accepted repositories, whether to stop)."""
    out: list[dict] = []
    rule = RULES[which]
    for tried, meta in enumerate(rule_order(work, which), 1):
        if meta["language"] == "CJK" and sum(r["language"] == "CJK" for r in out) >= MAX_CJK:
            continue
        p = work / "mined" / meta["repo"].replace("/", "__") / "info.json"
        if not p.exists():
            return out, False
        info = json.loads(p.read_text())
        if info["tasks"] >= rule.min_tasks:
            out.append(info)
        enough = len(out) >= rule.repos and sum(r["tasks"] for r in out) >= rule.tasks
        if enough or tried >= rule.max_tried:
            return out, True
    return out, True


def mine(work: Path, which: str, jobs: int) -> None:
    order = rule_order(work, which)
    for i in range(0, len(order), jobs):
        got, stop = accepted(work, which)
        log(which, "tried", i, "accepted", len(got), "tasks", sum(r["tasks"] for r in got))
        if stop:
            return
        full = sum(r["language"] == "CJK" for r in got) >= MAX_CJK
        batch = [r for r in order[i : i + jobs] if not (full and r["language"] == "CJK")]
        with cf.ProcessPoolExecutor(jobs) as ex:
            list(ex.map(build_repo, batch, [work] * len(batch)))


def assemble(work: Path, which: str, out: Path, labels: Path) -> None:
    got, _ = accepted(work, which)
    for info in got:
        key = info["repo"].replace("/", "__")
        for d in (out / key, labels / key):
            d.mkdir(parents=True, exist_ok=True)
        with open(out / key / "events.jsonl", "w") as f:
            for line in open(work / "mined" / key / "events.jsonl"):
                if line.startswith('{"type": "task"'):  # rebuilds may predate a stricter scrub
                    e = json.loads(line)
                    e["prompt"] = scrub(e["prompt"], [])
                    line = json.dumps(e, ensure_ascii=False) + "\n"
                f.write(line)
        shutil.copy(work / "mined" / key / "labels.jsonl", labels / key / "labels.jsonl")
    (labels / "manifest.json").write_text(json.dumps(got, indent=1, ensure_ascii=False))
    log(which, len(got), "repositories", sum(r["tasks"] for r in got), "tasks")


def tree_hash(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*.jsonl")):
        if "_build" not in p.parts:
            h.update(p.relative_to(root).as_posix().encode() + b"\0")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


# --- unrelated questions -----------------------------------------------------------------------

SE_GENERAL = ["cooking", "travel", "gardening", "money", "diy", "fitness", "history", "pets",
              "music", "english"]  # fmt: skip
SE_CODING = {"stackoverflow": 12, "ja.stackoverflow": 3, "ru.stackoverflow": 3,
             "es.stackoverflow": 2, "pt.stackoverflow": 2}  # fmt: skip
WILDCHAT = {"Korean": 40, "Chinese": 4, "Japanese": 4, "English": 3, "German": 2, "French": 2}
WC_CACHE = {"WildChat-1M": "wc", "WildChat-4.8M": "wc48"}
TYDI = {"korean": 2, "japanese": 1}
CODE_WORD = re.compile(
    r"python|java|javascript|typescript|\bsql\b|\bc\+\+|\bc#|html|(?<![a-z])(?:css|api|git|cpu)(?![a-z])|linux|"
    r"docker|react|spring|django|flask|pandas|numpy|pytorch|tensorflow|kotlin|swift|unity|arduino|"
    r"matlab|excel|vba|algorithm|function|compile|server|database|code\b|script|```|def |import |"
    r"파이썬|자바|코드|함수|쿼리|에러|오류|스프링|리액트|프로그램|알고리즘|서버|개발|엑셀|"
    r"代码|函数|编程|程序|算法|数据库|服务器|コード|関数|プログラ|エラー|サーバ|アルゴリズム",
    re.I,
)
CODE_ASK = re.compile(
    r"파이썬|자바|코드|쿼리|스프링|리액트|代码|编程|コード|プログラ|"
    r"python|javascript|java\b|\bsql\b|\bc\+\+|\bc#|react|django|pandas|pytorch|```",
    re.I,
)
UNSAFE = re.compile(
    r"\b(sex\w*|nude|porn|nsfw|erotic|rape|fetish|breast\w*|naked|girlfriend|slut)\b|"
    r"섹스|야한|성관계|가슴|知乎.*色情|色情|性交|裸|セックス|エロ|胸",
    re.I,
)


def http_json(url: str, cache: Path) -> dict:
    if cache.exists():
        return json.loads(cache.read_text())
    for attempt in range(5):
        r = subprocess.run(
            ["curl", "-sS", "--compressed", "--max-time", "60", url], capture_output=True, text=True
        )
        try:
            out = json.loads(r.stdout)
        except ValueError:
            out = {"error": r.stdout[:100] or r.stderr[:100]}
        if "error" not in out and "error_id" not in out:
            cache.write_text(json.dumps(out, ensure_ascii=False))
            time.sleep(out.get("backoff", 0) + 0.3)
            return out
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{url[:120]}: {str(out)[:200]}")


def plain(markup: str) -> str:
    text = re.sub(r"<pre[^>]*>(.*?)</pre>", r"\n\1\n", markup, flags=re.S)
    text = re.sub(r"<(?:p|br|li|div|h\d)[^>]*>", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(re.sub(r"<[^>]+>", "", text))).strip()


def questions(work: Path, outs: dict[str, Path], used: list[Path]) -> None:
    """Fetch real questions, split them by hash, drop any that name an evaluated repository.

    With `used`, start on the pages after those the earlier sets came from, and drop any question
    those sets hold.
    """
    later = bool(used)
    cache = work / "questions"
    cache.mkdir(exist_ok=True)
    rows: list[dict] = []

    def add(kind: str, group: str, source: str, license_: str, prompt: str) -> None:
        prompt = prompt.strip()
        if 8 <= len(prompt) <= 4000 and not UNSAFE.search(prompt):
            rows.append({"kind": kind, "group": group, "prompt": prompt, "source": source,
                         "license": license_})  # fmt: skip

    for site, pages in {**{s: 1 for s in SE_GENERAL}, **SE_CODING}.items():
        kind = "coding" if site in SE_CODING else "general"
        for page in range(pages * later, pages * (1 + later)):
            # A fixed day per page, so that one week's news does not dominate.
            to = ts(ASOF) - 86400 * (30 + 61 * page)
            url = f"https://api.stackexchange.com/2.3/questions?site={site}&pagesize=100"
            url += f"&order=desc&sort=creation&filter=withbody&todate={to}"
            for x in http_json(url, cache / f"se-{site}-{page}.json")["items"]:
                add(kind, f"se:{site}", x["link"], x.get("content_license", "CC BY-SA 4.0"),
                    html.unescape(x["title"]) + "\n\n" + plain(x["body"]))  # fmt: skip
    hf = "https://datasets-server.huggingface.co/filter?length=100&"
    chats = [
        ("WildChat-1M", lang, page) for lang, pages in WILDCHAT.items()
        for page in range(pages * later, pages * (1 + later))
    ]  # fmt: skip
    if later:  # WildChat-1M has no Korean rows left; `asked` below drops what the two share
        chats += [("WildChat-4.8M", "Korean", page) for page in range(29)]
    for data, lang, page in chats:
        where = urllib.parse.urlencode({
            "dataset": f"allenai/{data}", "config": "default", "split": "train",
            "where": f"\"language\"='{lang}' AND \"toxic\"=false AND \"redacted\"=false",
            "offset": page * 100})  # fmt: skip
        for x in http_json(hf + where, cache / f"{WC_CACHE[data]}-{lang}-{page}.json")["rows"]:
            r = x["row"]
            text = r["conversation"][0]["content"]
            kind = "coding" if CODE_ASK.search(text) else "general"
            if kind == "general" and CODE_WORD.search(text):
                continue
            if len(text) <= 1500:
                add(kind, f"wildchat:{lang}", f"hf:allenai/{data}#"
                    + r["conversation_hash"], "ODC-BY 1.0", text)  # fmt: skip
    for lang, pages in TYDI.items():
        for page in range(pages * later, pages * (1 + later)):
            where = urllib.parse.urlencode({
                "dataset": "google-research-datasets/tydiqa", "config": "secondary_task",
                "split": "train" if later else "validation", "where": f"\"id\" LIKE '{lang}%'",
                "offset": page * 100})  # fmt: skip
            for x in http_json(hf + where, cache / f"tydi-{lang}-{page}.json")["rows"]:
                add("general", f"tydi:{lang}", "hf:google-research-datasets/tydiqa#"
                    + x["row"]["id"], "Apache-2.0", x["row"]["question"])  # fmt: skip

    names = set()
    for which in outs:
        for info in accepted(work, which)[0]:
            for part in [info["repo"].replace("/", " ").split()[1], info["repo"].split("/")[0]]:
                names.add(part.lower())
                names |= {p for p in re.split(r"[-_.]", part.lower()) if len(p) >= 5}
    if not names:
        raise SystemExit("mine the sets first: their names are what questions are checked against")
    pattern = "|".join(re.escape(n).replace(r"\-", "[-_ ]?") for n in sorted(names, key=len)[::-1])
    named = re.compile(rf"(?<![A-Za-z0-9])(?:{pattern})(?![A-Za-z0-9])", re.I)
    dropped = [r for r in rows if named.search(r["prompt"])]
    rows = [r for r in rows if not named.search(r["prompt"])]
    log("questions", len(rows), "dropped for naming a repository", len(dropped))

    asked = {json.loads(x)["prompt"] for d in used for x in open(d / "unrelated.jsonl")}
    seen_chats = {json.loads(x)["source"].split("#")[-1] for d in used
                  for x in open(d / "unrelated.jsonl")}  # fmt: skip
    rows = [r for r in rows
            if r["prompt"] not in asked and r["source"].split("#")[-1] not in seen_chats]  # fmt: skip
    unique = list({" ".join(r["prompt"].lower().split()): r for r in rows}.values())
    unique.sort(key=lambda r: sha("quiet-memory:" + r["source"]))
    for i, (name, out) in enumerate(outs.items()):
        half = [r for r in unique if int(sha(r["source"]), 16) % len(outs) == i]
        kept = []
        for kind in ("general", "coding"):
            groups: dict[str, list[dict]] = {}
            for r in half:
                if r["kind"] == kind:
                    groups.setdefault(r["group"], []).append(r)
            # Korean groups get three shares; Stack Overflow in English gets five.
            share = {g: 3 if "orean" in g else 5 if g == "se:stackoverflow" else 1 for g in groups}
            picked: list[dict] = []
            while len(picked) < 400 and any(groups.values()):
                for g, k in share.items():
                    picked += groups[g][:k]
                    groups[g] = groups[g][k:]
            kept += picked[:400]
        with open(out / "unrelated.jsonl", "w") as f:
            for r in kept:
                row = {"id": sha(r["source"] + r["prompt"])[:12], **r}
                del row["group"]
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        log(name, {k: sum(r["kind"] == k for r in kept)
                                   for k in ("general", "coding")})  # fmt: skip


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("pool", "next", "mine", "assemble", "repo", "questions"):
        p = sub.add_parser(name)
        p.add_argument("--work", type=Path, required=True)
        if name in ("mine", "assemble"):
            p.add_argument("--set", choices=list(RULES), required=True)
        if name in ("assemble", "repo"):
            p.add_argument("--out", type=Path, required=True)
            p.add_argument("--labels", type=Path, required=True)
        if name == "mine":
            p.add_argument("--jobs", type=int, default=5)
        if name == "repo":
            p.add_argument("repo")
            p.add_argument("--head")
            p.add_argument("--asof", default=ASOF)
        if name == "next":
            p.add_argument("--old", type=Path, required=True, help="the work directory of `pool`")
        if name == "questions":
            p.add_argument("--tune", type=Path)
            p.add_argument("--final", type=Path)
            p.add_argument("--final2", type=Path)
        if name in ("next", "questions"):
            p.add_argument(
                "--used", type=Path, nargs="*", default=[], help="earlier set directories"
            )
    sub.add_parser("hash").add_argument("dirs", type=Path, nargs="+")
    a = ap.parse_args()
    if a.cmd == "hash":
        for d in a.dirs:
            print(tree_hash(d), d)
        return
    a.work.mkdir(parents=True, exist_ok=True)
    if a.cmd == "pool":
        pool(a.work)
    elif a.cmd == "next":
        next_pool(a.old, a.work, a.used)
    elif a.cmd == "mine":
        mine(a.work, a.set, a.jobs)
    elif a.cmd == "assemble":
        assemble(a.work, a.set, a.out, a.labels)
    elif a.cmd == "repo":
        info = build_repo({"repo": a.repo, "language": "?"}, a.work, a.asof, a.head)
        key = a.repo.replace("/", "__")
        for d, f in ((a.out, "events.jsonl"), (a.labels, "labels.jsonl")):
            (d / key).mkdir(parents=True, exist_ok=True)
            shutil.copy(a.work / "mined" / key / f, d / key / f)
        print(json.dumps(info, indent=1, ensure_ascii=False))
    elif a.cmd == "questions":
        outs = {n: getattr(a, n) for n in RULES if getattr(a, n)}
        questions(a.work, outs, a.used)


if __name__ == "__main__":
    main()
