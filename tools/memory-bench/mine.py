"""Mine benchmark tasks from a public GitHub repository. Formats and rules: FORMAT.md.

mine.py clone|corpus|candidates|validate|export --repo OWNER/NAME --data DIR [options]

``clone`` to ``validate`` need no judgement and call no model. ``export`` turns hand-written labels
(``labels.jsonl``) into task and answer files, and refuses a label whose quotes do not check out.
Working files (clone, venv, validation results) live in ``<data>/<repo>/.work``; an agent under
test must never see that directory, ``answers/`` or ``labels.jsonl``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}
DOC_SUFFIXES = {".md", ".rst", ".txt"}
MAX_JOBS = 8
RUN_TIMEOUT_S = 900
MAX_CAPTURED_ERROR = 600

# Loaded into pytest with ``-p``: one JSON line per finished test phase or collection error.
RECORDER = """
import json, os

def _write(row):
    with open(os.environ["MEMBENCH_RECORD"], "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\\n")

def _error(report):
    crash = getattr(report.longrepr, "reprcrash", None)
    return (crash.message if crash else str(report.longrepr or ""))[-4000:]

def pytest_runtest_logreport(report):
    if report.when == "call" or report.outcome != "passed":
        _write({"id": report.nodeid, "outcome": report.outcome, "error": _error(report)})

def pytest_collectreport(report):
    if report.failed:
        _write({"id": report.nodeid, "outcome": "collect-error", "error": _error(report)})
"""

COMMENT = "databaseId url body createdAt lastEditedAt authorAssociation author{login __typename}"
RENAMES = (
    "timelineItems(last:1,itemTypes:[RENAMED_TITLE_EVENT])"
    "{nodes{... on RenamedTitleEvent{createdAt}}}"
)
COMMENTS = f"comments(first:100){{pageInfo{{hasNextPage}} nodes{{{COMMENT}}}}}"
HEAD = "number title url body createdAt lastEditedAt author{login __typename}"
PR_FIELDS = f"""{HEAD} mergedAt baseRefName mergeCommit{{oid}} {RENAMES} {COMMENTS}
 closingIssuesReferences(first:10){{nodes{{number createdAt repository{{nameWithOwner}}}}}}
 reviews(first:40){{pageInfo{{hasNextPage}} nodes{{{COMMENT}
  comments(first:40){{pageInfo{{hasNextPage}} nodes{{{COMMENT} path}}}}}}}}"""
ISSUE_FIELDS = f"{HEAD} {RENAMES} {COMMENTS}"


def run(cmd: list[str], cwd: Path | None = None, stdin: str | None = None) -> str:
    done = subprocess.run(cmd, cwd=cwd, input=stdin, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"{' '.join(cmd[:6])}: {done.stderr.strip()[-1500:]}")
    return done.stdout


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")


def read_jsonl(path: Path) -> list[dict]:
    # Not splitlines(): bodies hold U+2028 and friends, which ensure_ascii=False leaves raw.
    return [json.loads(x) for x in path.read_text("utf-8").split("\n") if x.strip()]


class Repo:
    def __init__(self, args: argparse.Namespace) -> None:
        self.slug = args.repo
        self.owner, self.name = args.repo.split("/")
        self.dir = Path(args.data).expanduser().resolve() / self.name
        self.work = self.dir / ".work"
        self.clone = self.work / "clone"
        # Short on purpose: Unix socket paths under TMPDIR are limited to about 100 bytes.
        self.scratch = self.dir.parent / ".t"
        self.venv = self.work / "venv"
        self.packages = args.packages
        self.work.mkdir(parents=True, exist_ok=True)

    def git(self, *args: str, cwd: Path | None = None, stdin: str | None = None) -> str:
        return run(["git", *args], cwd or self.clone, stdin)


# --- clone and corpus -------------------------------------------------------------------------


def cmd_clone(repo: Repo, args: argparse.Namespace) -> None:
    if not repo.clone.exists():
        url = f"https://github.com/{repo.slug}.git"
        run(["git", "clone", "--quiet", "--no-checkout", url, str(repo.clone)])
    repo.git("fetch", "--quiet", "origin")
    print(repo.git("log", "-1", "--format=%H %cI", f"origin/{args.branch}").strip())


def fetch_all(repo: Repo, field: str, fields: str, extra: str, page: int) -> list[dict]:
    out: list[dict] = []
    cursor = None
    while True:
        after = f',after:"{cursor}"' if cursor else ""
        query = (
            f'{{repository(owner:"{repo.owner}",name:"{repo.name}"){{{field}(first:{page}{after}'
            f"{extra},orderBy:{{field:CREATED_AT,direction:ASC}})"
            f"{{pageInfo{{hasNextPage endCursor}} nodes{{{fields}}}}}}}}}"
        )
        for attempt in range(6):
            try:
                data = json.loads(run(["gh", "api", "graphql", "-f", f"query={query}"]))
                break
            except RuntimeError as exc:
                if attempt == 5:
                    raise
                print(f"  retry after: {str(exc)[-200:]}", file=sys.stderr)
                time.sleep(5 * 2**attempt)
        got = data["data"]["repository"][field]
        out += got["nodes"]
        print(f"  {field}: {len(out)}", file=sys.stderr)
        if not got["pageInfo"]["hasNextPage"]:
            return out
        cursor = got["pageInfo"]["endCursor"]


def is_bot(node: dict) -> bool:
    author = node.get("author") or {}
    return author.get("__typename") == "Bot" or author.get("login", "").endswith("[bot]")


def final_date(node: dict) -> str:
    """When the text last changed. A title edit is a separate event, not part of lastEditedAt."""
    dates = [node["createdAt"], node.get("lastEditedAt"), node.get("mergedAt")]
    dates += [n["createdAt"] for n in node.get("timelineItems", {}).get("nodes", [])]
    return max(d for d in dates if d)


def corpus_records(prs: list[dict], issues: list[dict]) -> list[dict]:
    rows: list[dict] = []

    def add(rid: str, kind: str, parent: dict, node: dict, date: str) -> None:
        text = (node.get("body") or "").strip()
        if node.get("path"):
            text = f"[{node['path']}] {text}"
        if not text or is_bot(node):
            return
        row = {"id": rid, "kind": kind, "number": parent["number"], "date": date}
        rows.append(row | {"title": parent["title"], "text": text, "url": node["url"]})

    for kind, parents in (("pr", prs), ("issue", issues)):
        for parent in parents:
            add(f"{kind}-{parent['number']}", kind, parent, parent, final_date(parent))
            # A comment record also shows its parent's title, so a later rename dates it too.
            renamed = [n["createdAt"] for n in parent["timelineItems"]["nodes"]]
            replies = [(kind, c) for c in parent["comments"]["nodes"]]
            for review in parent.get("reviews", {}).get("nodes", []):
                replies.append(("review", review))
                replies += [("review", c) for c in review["comments"]["nodes"]]
            for sub, node in replies:
                if node["authorAssociation"] in MAINTAINER:
                    rid = f"{kind}-{parent['number']}-{sub[0]}{node['databaseId']}"
                    add(rid, sub, parent, node, max([final_date(node), *renamed]))
    return sorted(rows, key=lambda r: (r["date"], r["id"]))


def cmd_corpus(repo: Repo, args: argparse.Namespace) -> None:
    prs = fetch_all(repo, "pullRequests", PR_FIELDS, ",states:MERGED", 20)
    issues = fetch_all(repo, "issues", ISSUE_FIELDS, "", 50)
    write_jsonl(repo.work / "prs.jsonl", prs)
    write_jsonl(repo.work / "issues.jsonl", issues)
    cut = [p["number"] for p in prs + issues if p["comments"]["pageInfo"]["hasNextPage"]]
    for pr in prs:
        pages = [pr["reviews"]["pageInfo"]]
        pages += [r["comments"]["pageInfo"] for r in pr["reviews"]["nodes"]]
        cut += [pr["number"]] if any(p["hasNextPage"] for p in pages) else []
    rows = corpus_records(prs, issues)
    write_jsonl(repo.dir / "corpus.jsonl", rows)
    kinds = {k: sum(r["kind"] == k for r in rows) for k in ("pr", "issue", "review")}
    print(f"corpus: {len(rows)} records {kinds}; threads cut at the page limit: {cut}")


# --- candidates -------------------------------------------------------------------------------


def is_test(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    in_dir = any(p in {"test", "tests", "testing", "tests-js", "__tests__"} for p in parts[:-1])
    return in_dir or name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


def is_test_module(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return is_test(path) and re.fullmatch(r"test_.*\.py|.*_test\.py", name) is not None


def candidate(repo: Repo, pr: dict, issues: dict[int, dict], args: argparse.Namespace) -> dict:
    row = {"pr": pr["number"], "title": pr["title"], "fix_date": pr["mergedAt"]}
    if is_bot(pr) or not pr["mergeCommit"] or pr["baseRefName"] != args.branch:
        return row | {"skip": "bot, no merge commit or other base branch"}
    fix = pr["mergeCommit"]["oid"]
    parents = repo.git("rev-list", "--parents", "-n1", fix).split()[1:]
    if len(parents) != 1:
        return row | {"skip": "not a squash commit"}
    tests, sources, size = [], [], 0
    for line in repo.git("diff", "--no-renames", "--numstat", parents[0], fix).splitlines():
        added, deleted, path = line.split("\t")
        if is_test(path):
            tests.append(path)
        elif Path(path).suffix not in DOC_SUFFIXES and added != "-":
            sources.append(path)
            size += int(added) + int(deleted)
    if not any(p.endswith(".py") for p in sources) or not any(map(is_test_module, tests)):
        return row | {"skip": "does not change both source and tests"}
    if not args.min_lines <= size <= args.max_lines:
        return row | {"skip": "diff size out of range"}
    linked = pr["closingIssuesReferences"]["nodes"]
    numbers = [n["number"] for n in linked if n["repository"]["nameWithOwner"] == repo.slug]
    named = re.findall(r"#(\d+)", pr["title"])
    named += re.findall(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?) #(\d+)", pr["body"])
    numbers += [int(n) for n in named if int(n) in issues]
    numbers = list(dict.fromkeys(numbers))
    if not pr["title"].lower().startswith("fix") and not numbers:
        return row | {"skip": "neither a fix nor linked to an issue"}
    issue = numbers[0] if numbers else None
    cutoff = min([pr["createdAt"], *(issues[n]["createdAt"] for n in numbers if n in issues)])
    row |= {"fix_sha": fix, "base_sha": parents[0], "issue": issue, "linked": numbers}
    return row | {"cutoff": cutoff, "size": size, "sources": sources, "tests": tests}


def cmd_candidates(repo: Repo, args: argparse.Namespace) -> None:
    issues = {i["number"]: i for i in read_jsonl(repo.work / "issues.jsonl")}
    prs = [p for p in read_jsonl(repo.work / "prs.jsonl") if p["mergedAt"] >= args.since]
    prs = [p for p in prs if p["mergedAt"] < args.until]
    rows = [candidate(repo, p, issues, args) for p in prs]
    kept = [r for r in rows if "skip" not in r]
    write_jsonl(repo.work / "candidates.jsonl", kept)
    reasons: dict[str, int] = {}
    for row in rows:
        if "skip" in row:
            reasons[row["skip"]] = reasons.get(row["skip"], 0) + 1
    print(f"{len(prs)} merged PRs in the window, {len(kept)} candidates; skipped: {reasons}")


# --- validation -------------------------------------------------------------------------------


def make_venv(repo: Repo, args: argparse.Namespace) -> None:
    """Third-party packages only, from the lock file; the project itself comes via PYTHONPATH."""
    if (repo.venv / ".ready").exists():
        return
    project = repo.work / "lock"
    shutil.rmtree(project, ignore_errors=True)
    project.mkdir()
    ref = f"origin/{args.branch}"
    names = repo.git("ls-tree", "-r", "--name-only", ref).splitlines()
    for name in names:
        if name.rsplit("/", 1)[-1] in {"pyproject.toml", "uv.lock"}:
            (project / name).parent.mkdir(parents=True, exist_ok=True)
            (project / name).write_text(repo.git("show", f"{ref}:{name}"), "utf-8")
    env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(repo.venv)}
    env.pop("VIRTUAL_ENV", None)
    cmd = ["uv", "sync", "--frozen", "--no-install-workspace", "--python", args.python]
    subprocess.run(cmd, cwd=project, env=env, check=True)
    (repo.venv / ".ready").touch()


def sandboxed(repo: Repo, cmd: list[str], writable: list[Path]) -> list[str]:
    """No network except loopback, and (macOS) no writing outside the given directories."""
    if platform.system() == "Darwin":
        home = Path.home()
        allow = " ".join(f'(subpath "{p}")' for p in writable)
        hidden = [".claude", ".claude.json", ".memtomem", ".ssh", ".config", ".codex"]
        deny_read = " ".join(f'(subpath "{home / p}")' for p in hidden)
        profile = (
            '(version 1)(allow default)(deny network-outbound (remote ip "*:*"))'
            '(allow network-outbound (remote ip "localhost:*"))'
            f'(deny file-write* (subpath "{home}"))(allow file-write* {allow})'
            f"(deny file-read* {deny_read})"
        )
        return ["sandbox-exec", "-p", profile, *cmd]
    if shutil.which("unshare"):
        inner = 'ip link set lo up 2>/dev/null; exec "$@"'
        return ["unshare", "-rn", "sh", "-c", inner, "sh", *cmd]
    raise SystemExit("need sandbox-exec (macOS) or unshare (Linux) to block the network")


def test_env(repo: Repo, tree: Path, box: Path) -> dict[str, str]:
    keep = {k: os.environ[k] for k in ("LANG", "LC_ALL", "USER", "LOGNAME") if k in os.environ}
    (box / "h").mkdir(exist_ok=True)
    (box / "t").mkdir(exist_ok=True)
    roots = [tree / p for p in repo.packages]
    sources = [str(p / "src" if (p / "src").is_dir() else p) for p in roots if p.is_dir()]
    path = f"{repo.venv / 'bin'}:{box / 'site/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    return keep | {
        "HOME": str(box / "h"),
        "TMPDIR": str(box / "t"),
        "TMP": str(box / "t"),
        "TEMP": str(box / "t"),
        "PATH": path,
        "PYTHONPATH": os.pathsep.join([*sources, str(box / "site"), str(repo.work / "plugin")]),
        "PYTHONDONTWRITEBYTECODE": "1",
        "HF_HUB_OFFLINE": "1",
        "MEMBENCH_RECORD": str(box / "record.jsonl"),
    }


def install_metadata(repo: Repo, tree: Path, box: Path) -> None:
    """Give the project its own version and entry points; its code still comes from the tree."""
    cmd = ["uv", "pip", "install", "--quiet", "--no-deps", "--target", str(box / "site")]
    cmd += ["--python", str(repo.venv / "bin/python")]
    for package in repo.packages:
        if (tree / package / "pyproject.toml").exists():
            cmd += ["-e", str(tree / package)]
    run(cmd, tree)


def run_tests(repo: Repo, tree: Path, box: Path, files: list[str]) -> dict[str, dict]:
    """Outcome per node id; a skipped test is neither a pass nor a failure and is left out."""
    for name in ("h", "t"):
        shutil.rmtree(box / name, ignore_errors=True)
    record = box / "record.jsonl"
    record.write_text("")
    # --continue-on-collection-errors: one unimportable file must not hide the others.
    cmd = [str(repo.venv / "bin/python"), "-m", "pytest", "-q", "-p", "membench_recorder"]
    cmd += ["-p", "no:cacheprovider", "--continue-on-collection-errors", *files]
    with (box / "log.txt").open("w") as log:
        proc = subprocess.Popen(
            sandboxed(repo, cmd, [box, tree]),
            cwd=tree,
            env=test_env(repo, tree, box),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            proc.wait(RUN_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise TimeoutError("test run timed out") from None
        finally:
            try:  # also reaps servers a test left behind; the group holds only our children
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
    if proc.returncode not in (0, 1, 2):
        raise RuntimeError(f"pytest exit {proc.returncode}: {(box / 'log.txt').read_text()[-500:]}")
    result: dict[str, dict] = {}
    for row in read_jsonl(record):
        worse = result.get(row["id"], {}).get("outcome") in {"failed", "collect-error"}
        if not worse and row["outcome"] != "skipped":
            result[row["id"]] = row
    return result


def missing_symbol(error: str) -> str | None:
    found = re.search(
        r"cannot import name '(\w+)'|No module named '([\w.]+)'|has no attribute '(\w+)'"
        r"|unexpected keyword argument '(\w+)'|name '(\w+)' is not defined",
        error,
    )
    return next((g for g in found.groups() if g), None) if found else None


def validate(repo: Repo, cand: dict) -> dict:
    row = {k: cand[k] for k in ("pr", "fix_sha", "base_sha")}
    box = repo.scratch / str(cand["pr"])
    tree = box / "w"
    shutil.rmtree(box, ignore_errors=True)
    box.mkdir(parents=True)
    started = time.monotonic()
    fix = cand["fix_sha"]
    try:
        # A plain clone, not `git worktree`: parallel worktree commands contend for one lock.
        flags = ["--quiet", "--shared", "--no-checkout"]
        run(["git", "clone", *flags, str(repo.clone), str(tree)])
        repo.git("checkout", "--quiet", "--detach", cand["base_sha"], cwd=tree)

        def take(paths: list[str]) -> None:
            present = repo.git("ls-tree", "-r", "--name-only", fix, "--", *paths, cwd=tree)
            keep = present.splitlines()
            if keep:
                repo.git("checkout", "--quiet", fix, "--", *keep, cwd=tree)
            for path in set(paths) - set(keep):
                (tree / path).unlink(missing_ok=True)

        take(cand["tests"])
        files = [p for p in cand["tests"] if is_test_module(p) and (tree / p).exists()]
        if not files:
            return row | {"status": "rejected", "reason": "only deletes tests"}
        install_metadata(repo, tree, box)
        before = [run_tests(repo, tree, box, files) for _ in range(2)]
        take(repo.git("diff", "--no-renames", "--name-only", cand["base_sha"], fix).splitlines())
        after = [run_tests(repo, tree, box, files) for _ in range(2)]
    except (RuntimeError, TimeoutError) as exc:
        reason = "timeout" if isinstance(exc, TimeoutError) else "tests could not run"
        return row | {"status": "rejected", "reason": reason, "detail": str(exc)[-600:]}
    finally:
        shutil.rmtree(box, ignore_errors=True)

    def passed(runs: list[dict[str, dict]], node: str) -> list[bool]:
        return [r.get(node, {}).get("outcome") == "passed" for r in runs]

    nodes = sorted(set(after[0]) | set(after[1]))
    good = [n for n in nodes if all(passed(after, n))]
    f2p = [n for n in good if not any(passed(before, n))]
    row |= {
        "fail_to_pass": f2p,
        "pass_to_pass": [n for n in good if all(passed(before, n))],
        "flaky": [n for n in nodes if any(passed(after, n)) and n not in good]
        + [n for n in good if len(set(passed(before, n))) == 2],
        "fail_with_fix": [n for n in nodes if not any(passed(after, n))][:20],
        "seconds": round(time.monotonic() - started),
    }
    if not f2p:
        return row | {"status": "rejected", "reason": "no test goes from fail to pass"}
    if any(set(passed(after, n)) == {True, False} for n in nodes):
        return row | {"status": "rejected", "reason": "flaky with the fix applied"}
    broken = {n: r["error"] for n, r in before[0].items() if r["outcome"] == "collect-error"}
    errors, symbols = {}, {}
    for node in f2p:
        error = before[0].get(node, {}).get("error") or broken.get(node.split("::")[0], "")
        errors[node] = error[-MAX_CAPTURED_ERROR:]
        symbols[node] = missing_symbol(error)
    row |= {"errors": errors, "missing_symbols": sorted({s for s in symbols.values() if s})}
    # Such a task is fair only if its prompt gives the names; ``export`` checks that it does.
    if all(symbols.values()):
        reason = "every failing test only misses a new symbol"
        return row | {"status": "names-only", "reason": reason}
    return row | {"status": "validated"}


def cmd_validate(repo: Repo, args: argparse.Namespace) -> None:
    make_venv(repo, args)
    (repo.work / "plugin").mkdir(exist_ok=True)
    (repo.work / "plugin/membench_recorder.py").write_text(RECORDER)
    path = repo.work / "validated.jsonl"
    rows = read_jsonl(path) if path.exists() else []
    if args.prs:
        rows = [r for r in rows if r["pr"] not in args.prs]
        write_jsonl(path, rows)
    seen = {r["pr"] for r in rows}
    todo = [c for c in read_jsonl(repo.work / "candidates.jsonl") if c["pr"] not in seen]
    todo = [c for c in todo if not args.prs or c["pr"] in args.prs]
    with ThreadPoolExecutor(min(args.jobs, MAX_JOBS)) as pool:
        # Newest first: more past records exist for those, so they are the likelier picks.
        futures = [pool.submit(validate, repo, c) for c in reversed(todo)]
        for future in as_completed(futures):
            row = future.result()
            rows.append(row)
            with path.open("a", encoding="utf-8") as out:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(row["pr"], row["status"], row.get("reason", ""), flush=True)
    reasons: dict[str, int] = {}
    for row in rows:
        key = row.get("reason", "validated")
        reasons[key] = reasons.get(key, 0) + 1
    print(f"{len(rows)} candidates checked: {reasons}")


# --- export -----------------------------------------------------------------------------------


GRADED = ("fail_to_pass", "pass_to_pass")


def function_name(node: str) -> str:
    # Parameter ids may hold "::", so cut them off first.
    return node.split("[")[0].split("::")[-1]


def squash(text: str) -> str:
    return " ".join(text.split())


def check_label(repo: Repo, label: dict, cand: dict, exclude: set[str], corpus: dict) -> list[str]:
    """Problems with one hand-written label; empty when every quote and rule holds."""
    bad = []
    fix_tree = "\n".join(repo.git("show", f"{cand['fix_sha']}:{p}") for p in label["test_files"])
    prompt = label["prompt"]
    if label["class"] == "decision" and not label.get("evidence"):
        bad.append("decision without evidence")
    if label["class"] == "plain" and label.get("evidence"):
        bad.append("plain with evidence")
    for item in label.get("evidence", []):
        record = corpus.get(item["id"])
        if record is None:
            bad.append(f"{item['id']} is not in the corpus")
        elif record["date"] >= cand["cutoff"] or item["id"] in exclude:
            bad.append(f"{item['id']} is not visible before the cutoff")
        elif squash(item["quote"]) not in squash(record["text"]):
            bad.append(f"quote not found in {item['id']}")
        if squash(item["test_line"]) not in squash(fix_tree):
            bad.append(f"test line not found: {item['test_line'][:60]}")
        if squash(item["quote"]) in squash(prompt):
            bad.append("prompt repeats the evidence")
    for name in map(function_name, set(label["fail_to_pass"])):
        if name in prompt:
            bad.append(f"prompt names hidden test {name}")
    for name in label["missing_symbols"]:
        if name not in prompt:
            bad.append(f"prompt does not give the new name {name}")
    if f"#{cand['pr']}" in prompt:
        bad.append("prompt names the fix PR")
    return bad


def why_text(label: dict) -> str:
    parts = [label["why"]]
    if label.get("drop_tests"):
        parts.append(f"Not graded: {', '.join(sorted(label['drop_tests']))} ({label['drop_why']})")
    for item in label.get("evidence", []):
        parts.append(
            f'Record {item["id"]}: "{item["quote"]}" decides test line: {item["test_line"]}'
        )
    if label["class"] == "decision":
        parts.append(f"In git history before the base commit: {label['in_git_history']}")
        parts.append(f"In the repo's docs or code at the base commit: {label['in_docs']}")
    return "\n".join(parts)


def cmd_export(repo: Repo, args: argparse.Namespace) -> None:
    corpus = {r["id"]: r for r in read_jsonl(repo.dir / "corpus.jsonl")}
    cands = {c["pr"]: c for c in read_jsonl(repo.work / "candidates.jsonl")}
    valid = {v["pr"]: v for v in read_jsonl(repo.work / "validated.jsonl")}
    problems = 0
    built = []
    for label in read_jsonl(repo.dir / "labels.jsonl"):
        cand, val = cands[label["pr"]], valid[label["pr"]]
        if val["status"] == "rejected":
            print(f"PR {label['pr']}: not validated")
            problems += 1
            continue
        own = {cand["pr"], *cand["linked"], *label.get("also_exclude", [])}
        exclude = sorted(i for i, r in corpus.items() if r["number"] in own)
        dropped = set(label.get("drop_tests", []))  # test function names
        kept = {k: [n for n in val[k] if function_name(n) not in dropped] for k in GRADED}
        label["fail_to_pass"] = kept["fail_to_pass"]
        errors = [val["errors"].get(n, "") for n in kept["fail_to_pass"]]
        label["missing_symbols"] = {s for s in map(missing_symbol, errors) if s}
        label["test_files"] = [p for p in cand["tests"] if is_test_module(p)]
        bad = check_label(repo, label, cand, set(exclude), corpus)
        known = {function_name(n) for k in GRADED for n in val[k]}
        bad += [f"unknown drop_tests {n}" for n in dropped - known]
        bad += [] if label["fail_to_pass"] else ["no fail_to_pass left"]
        if bad:
            print(f"PR {label['pr']}: {'; '.join(bad)}")
            problems += 1
            continue
        tid = f"{repo.name}-{cand['issue'] or cand['pr']}"
        task = {"id": tid, "repo": repo.name, "base_sha": cand["base_sha"]}
        task |= {"cutoff": cand["cutoff"], "prompt": label["prompt"], "class": label["class"]}
        answer = {"id": tid, "fix_sha": cand["fix_sha"], "fix_date": cand["fix_date"]}
        answer |= {"issue": cand["issue"], "pr": cand["pr"], "test_files": label["test_files"]}
        answer |= {"fail_to_pass": label["fail_to_pass"], "pass_to_pass": kept["pass_to_pass"]}
        answer |= {"evidence": [e["id"] for e in label.get("evidence", [])]}
        built.append((cand, task | {"exclude": exclude}, answer | {"why": why_text(label)}))
    if problems:
        raise SystemExit(f"{problems} labels rejected, nothing written")
    if len({t["id"] for _, t, _ in built}) != len(built):
        raise SystemExit("two labels share an issue, nothing written")
    for name in ("tasks", "answers"):
        shutil.rmtree(repo.dir / name, ignore_errors=True)
        (repo.dir / name).mkdir()
    for cand, task, answer in built:
        out = repo.dir / "answers" / task["id"]
        out.mkdir()
        diff = ["diff", "--binary", "--no-renames", cand["base_sha"], cand["fix_sha"], "--"]
        not_tests = [f":(exclude){p}" for p in cand["tests"]]
        (out / "tests.patch").write_text(repo.git(*diff, *cand["tests"]), "utf-8")
        (out / "fix.patch").write_text(repo.git(*diff, ".", *not_tests), "utf-8")
        dump = {"ensure_ascii": False, "indent": 2}
        (out / "answer.json").write_text(json.dumps(answer, **dump) + "\n", "utf-8")
        target = repo.dir / "tasks" / f"{task['id']}.json"
        target.write_text(json.dumps(task, **dump) + "\n", "utf-8")
    write_repo_json(repo, args)
    count = sum(t["class"] == "decision" for _, t, _ in built)
    print(f"wrote {len(built)} tasks: {count} decision, {len(built) - count} plain")


def write_repo_json(repo: Repo, args: argparse.Namespace) -> None:
    lic = json.loads(run(["gh", "api", f"repos/{repo.slug}"])).get("license") or {}
    lock = repo.work / "lock/uv.lock"
    info = {
        "name": repo.name,
        "url": f"https://github.com/{repo.slug}",
        "license": lic.get("spdx_id"),
        "python": args.python,
        "setup": [f"uv sync --frozen --python {args.python}"],
        "test_cmd": ".venv/bin/python -m pytest -q -p no:cacheprovider",
        "era": args.era,
        "validated_with_lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest(),
    }
    path = repo.dir / "repo.json"
    if path.exists():  # keep keys that were added by hand
        info = json.loads(path.read_text("utf-8")) | info
    path.write_text(json.dumps(info, indent=2) + "\n", "utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    commands = {
        "clone": cmd_clone,
        "corpus": cmd_corpus,
        "candidates": cmd_candidates,
        "validate": cmd_validate,
        "export": cmd_export,
    }
    parser.add_argument("command", choices=commands)
    parser.add_argument("--repo", required=True, metavar="OWNER/NAME")
    parser.add_argument("--data", required=True, help="data root")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--since", default="2026-11-01", help="first merge date (UTC)")
    parser.add_argument("--until", default="9999", help="merge date to stop before (UTC)")
    default = ["packages/memtomem", "packages/langchain-memtomem"]
    help_text = "directories with a pyproject.toml that make up the project under test"
    parser.add_argument("--packages", nargs="+", default=default, help=help_text)
    parser.add_argument("--min-lines", type=int, default=10)
    parser.add_argument("--max-lines", type=int, default=250)
    parser.add_argument("--python", default="3.12")
    parser.add_argument("--era", choices=("recent", "old"), default="recent")
    parser.add_argument("--jobs", type=int, default=6, help=f"at most {MAX_JOBS}")
    parser.add_argument("--prs", type=int, nargs="*", help="validate only these, again")
    args = parser.parse_args()
    commands[args.command](Repo(args), args)


if __name__ == "__main__":
    main()
