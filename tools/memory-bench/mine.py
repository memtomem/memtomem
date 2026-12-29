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
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from bench import confined, drop_project

MAINTAINER = {"OWNER", "MEMBER", "COLLABORATOR"}
DOC_SUFFIXES = {".md", ".rst", ".txt"}
MAX_JOBS = 8
RUN_TIMEOUT_S = 900
MAX_CAPTURED_ERROR = 600
ROOT = Path(os.environ.get("MEMBENCH_ROOT", "/tmp/membench")).resolve()  # the same as bench.py's

# Loaded into pytest with ``-p``: one JSON line per finished test phase or collection error.
RECORDER = """
import json, os

# Opened once: a test may have replaced open() while its result is written.
_write_bytes, _file = os.write, os.open(os.environ["MEMBENCH_RECORD"], os.O_WRONLY | os.O_APPEND)

def _write(row):
    _write_bytes(_file, json.dumps(row).encode() + b"\\n")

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
# Few reviews per PR in the bulk query, because its cost grows with PRs x reviews; the rare PR with
# more is asked for again on its own by ``refetch_long``.
PR_FIELDS = f"""{HEAD} mergedAt mergedBy{{login}} closedAt baseRefName mergeCommit{{oid}} {RENAMES} {COMMENTS}
 closingIssuesReferences(first:10){{nodes{{number createdAt repository{{nameWithOwner}}}}}}
 reviews(first:8){{pageInfo{{hasNextPage}} nodes{{{COMMENT}
  comments(first:40){{pageInfo{{hasNextPage}} nodes{{{COMMENT} path}}}}}}}}"""
ISSUE_FIELDS = f"{HEAD} {RENAMES} {COMMENTS}"


def run_bytes(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> bytes:
    done = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, check=False)
    if done.returncode:
        error = done.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"{' '.join(cmd[:6])}: {error[-1500:]}")
    return done.stdout


def run(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> str:
    # For names and messages. File contents and patches stay bytes.
    return run_bytes(cmd, cwd, env).decode("utf-8", "replace")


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
        # Outside HOME, which tested code may not read. Short on purpose: Unix socket paths under
        # TMPDIR are limited to about 100 bytes.
        self.box = ROOT / "mine" / self.name
        self.scratch = self.box / "t"
        self.venv = self.box / "venv"
        self.plugin = self.box / "plugin"
        path = self.dir / "repo.json"
        meta = json.loads(path.read_text("utf-8")) if path.exists() else {}
        # A hand-written repo.json says how to install and run; without one, uv.lock does.
        setup = meta.get("setup")
        by_lock = setup is None or (setup and all(c.startswith("uv sync") for c in setup))
        self.meta = {} if by_lock else meta
        # How the tests run, whichever way the environment is built. bench.py reads the same keys.
        self.env, self.pytest_args = meta.get("env", {}), meta.get("pytest_args", [])
        self.packages = [] if self.meta else args.packages
        self.work.mkdir(parents=True, exist_ok=True)

    def git_bytes(self, *args: str, cwd: Path | None = None) -> bytes:
        env = os.environ | {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        return run_bytes(["git", *args], cwd or self.clone, env)

    def git(self, *args: str, cwd: Path | None = None) -> str:
        return self.git_bytes(*args, cwd=cwd).decode("utf-8", "replace")

    def paths(self, *args: str, cwd: Path | None = None) -> list[str]:
        """Paths printed by a git command that takes -z: no quoting, any character."""
        return [p for p in self.git(*args, cwd=cwd).split("\0") if p]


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


def refetch_long(repo: Repo, prs: list[dict]) -> None:
    fields = PR_FIELDS.replace("reviews(first:8)", "reviews(first:60)")
    long = [i for i, p in enumerate(prs) if p["reviews"]["pageInfo"]["hasNextPage"]]
    for start in range(0, len(long), 5):
        part = long[start : start + 5]
        asked = " ".join(f"p{i}:pullRequest(number:{prs[i]['number']}){{{fields}}}" for i in part)
        query = f'{{repository(owner:"{repo.owner}",name:"{repo.name}"){{{asked}}}}}'
        got = json.loads(run(["gh", "api", "graphql", "-f", f"query={query}"]))
        for i in part:
            prs[i] = got["data"]["repository"][f"p{i}"]


def is_bot(node: dict) -> bool:
    author = node.get("author") or {}
    return author.get("__typename") == "Bot" or author.get("login", "").endswith("[bot]")


def final_date(node: dict) -> str:
    """When the text was final. A title edit is a separate event, not part of lastEditedAt."""
    dates = [node["createdAt"], node.get("lastEditedAt"), node.get("closedAt")]
    dates += [n["createdAt"] for n in node.get("timelineItems", {}).get("nodes", [])]
    return max(d for d in dates if d)


def corpus_records(prs: list[dict], issues: list[dict]) -> list[dict]:
    rows: list[dict] = []
    # A private organization membership shows up as CONTRIBUTOR; who merges PRs is a maintainer too.
    mergers = {(pr.get("mergedBy") or {}).get("login") for pr in prs} - {None}

    def maintains(node: dict) -> bool:
        login = (node.get("author") or {}).get("login")
        return node["authorAssociation"] in MAINTAINER or login in mergers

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
                if maintains(node):
                    rid = f"{kind}-{parent['number']}-{sub[0]}{node['databaseId']}"
                    add(rid, sub, parent, node, max([final_date(node), *renamed]))
    return sorted(rows, key=lambda r: (r["date"], r["id"]))


def cmd_corpus(repo: Repo, args: argparse.Namespace) -> None:
    prs = fetch_all(repo, "pullRequests", PR_FIELDS, ",states:MERGED", 20)
    if args.closed_prs:  # rejected attempts, and the reviews that say why
        closed = fetch_all(repo, "pullRequests", PR_FIELDS, ",states:CLOSED", 20)
    else:
        closed = []
    refetch_long(repo, prs)
    refetch_long(repo, closed)
    if closed:
        write_jsonl(repo.work / "closed.jsonl", closed)
    issues = fetch_all(repo, "issues", ISSUE_FIELDS, "", 50)
    write_jsonl(repo.work / "prs.jsonl", prs)
    write_jsonl(repo.work / "issues.jsonl", issues)
    cut = [p["number"] for p in prs + issues if p["comments"]["pageInfo"]["hasNextPage"]]
    for pr in prs:
        pages = [pr["reviews"]["pageInfo"]]
        pages += [r["comments"]["pageInfo"] for r in pr["reviews"]["nodes"]]
        cut += [pr["number"]] if any(p["hasNextPage"] for p in pages) else []
    for pr in closed:
        pr["body"] = f"(Closed without a merge.)\n{pr['body']}"
    rows = corpus_records(prs + closed, issues)
    write_jsonl(repo.dir / "corpus.jsonl", rows)
    kinds = {k: sum(r["kind"] == k for r in rows) for k in ("pr", "issue", "review")}
    print(f"corpus: {len(rows)} records {kinds}; threads cut at the page limit: {cut}")


# --- candidates -------------------------------------------------------------------------------


def is_test(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    in_dir = any(
        p.lower() in {"test", "tests", "testing", "tests-js", "__tests__"} for p in parts[:-1]
    )
    return in_dir or name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"


def is_test_module(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return is_test(path) and re.fullmatch(r"test_.*\.py|.*_test\.py|tests\.py", name) is not None


def same(slug: str, other: str) -> bool:
    return slug.lower() == other.lower()  # GitHub takes either spelling and answers with its own


def candidate(repo: Repo, pr: dict, issues: dict[int, dict], args: argparse.Namespace) -> dict:
    row = {"pr": pr["number"], "title": pr["title"], "fix_date": pr["mergedAt"]}
    if is_bot(pr) or not pr["mergeCommit"] or pr["baseRefName"] != args.branch:
        return row | {"skip": "bot, no merge commit or other base branch"}
    fix = pr["mergeCommit"]["oid"]
    parents = repo.git("rev-list", "--parents", "-n1", fix).split()[1:]
    if len(parents) > 2:
        return row | {"skip": "octopus merge"}
    # For a two-parent merge the diff against the first parent is the whole PR, as for a squash.
    tests, sources, size = [], [], 0
    for line in repo.paths("diff", "--no-renames", "--numstat", "-z", parents[0], fix):
        added, deleted, path = line.split("\t", 2)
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
    numbers = [n["number"] for n in linked if same(n["repository"]["nameWithOwner"], repo.slug)]
    named = re.findall(r"#(\d+)", pr["title"])
    named += re.findall(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?) #(\d+)", pr["body"])
    numbers += [int(n) for n in named if int(n) in issues]
    numbers = list(dict.fromkeys(numbers))
    if not (args.any_pr or numbers or pr["title"].lower().startswith("fix")):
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


def managed_python() -> dict[str, str]:
    """An interpreter outside HOME, shared with bench.py; tested code may not read HOME."""
    ours = {"UV_PYTHON_INSTALL_DIR": str(ROOT / "python"), "UV_PYTHON_PREFERENCE": "only-managed"}
    return os.environ | ours


def make_venv(repo: Repo, args: argparse.Namespace) -> None:
    """Third-party packages only, from the lock file; the project itself comes via PYTHONPATH."""
    if (repo.venv / ".ready").exists():
        return
    if repo.meta:
        return make_venv_from_setup(repo, args)
    project = repo.work / "lock"
    shutil.rmtree(project, ignore_errors=True)
    project.mkdir()
    ref = f"origin/{args.branch}"
    names = repo.paths("ls-tree", "-r", "-z", "--name-only", ref)
    for name in names:
        if name.rsplit("/", 1)[-1] in {"pyproject.toml", "uv.lock"}:
            (project / name).parent.mkdir(parents=True, exist_ok=True)
            (project / name).write_bytes(repo.git_bytes("show", f"{ref}:{name}"))
    env = managed_python() | {"UV_PROJECT_ENVIRONMENT": str(repo.venv)}
    env.pop("VIRTUAL_ENV", None)
    cmd = ["uv", "sync", "--frozen", "--no-install-workspace", "--python", args.python]
    subprocess.run(cmd, cwd=project, env=env, check=True)
    (repo.venv / ".ready").touch()


def make_venv_from_setup(repo: Repo, args: argparse.Namespace) -> None:
    """Run repo.json ``setup`` the way bench.py does, so both use the same environment."""
    shutil.rmtree(repo.venv, ignore_errors=True)
    env = managed_python()
    run(["uv", "venv", "-q", "-p", repo.meta["python"], str(repo.venv)], env=env)
    source = repo.venv / "src"
    run(["git", "clone", "--quiet", "--shared", "--no-checkout", str(repo.clone), str(source)])
    repo.git("checkout", "--quiet", "--detach", f"origin/{args.branch}", cwd=source)
    env |= {"VIRTUAL_ENV": str(repo.venv), "UV_PROJECT_ENVIRONMENT": str(repo.venv)}
    env["PATH"] = f"{repo.venv}/bin:{env['PATH']}"
    for command in repo.meta["setup"]:
        subprocess.run(command, shell=True, check=True, cwd=source, env=env)
    drop_project(repo.venv, source)
    (repo.venv / ".ready").touch()


def test_env(repo: Repo, tree: Path, box: Path) -> dict[str, str]:
    keep = {k: os.environ[k] for k in ("LANG", "LC_ALL", "USER", "LOGNAME") if k in os.environ}
    (box / "h").mkdir(exist_ok=True)
    (box / "t").mkdir(exist_ok=True)
    roots = [tree / p for p in repo.packages]
    sources = [str(p / "src" if (p / "src").is_dir() else p) for p in roots if p.is_dir()]
    path = f"{repo.venv / 'bin'}:{box / 'site/bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    given = {
        k: v.replace("{ws}", str(tree)).replace("{home}", str(box / "h"))
        for k, v in repo.env.items()
    }
    sources += [given.pop("PYTHONPATH")] if "PYTHONPATH" in given else []
    return (
        keep
        | given
        | {
            "HOME": str(box / "h"),
            "TMPDIR": str(box / "t"),
            "TMP": str(box / "t"),
            "TEMP": str(box / "t"),
            "PATH": path,
            "PYTHONPATH": os.pathsep.join([*sources, str(box / "site"), str(repo.plugin)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HF_HUB_OFFLINE": "1",
            "MEMBENCH_RECORD": str(box / "record.jsonl"),
        }
    )


def install_metadata(repo: Repo, tree: Path, box: Path) -> None:
    """Give the project its own version and entry points; its code still comes from the tree."""
    if not repo.packages:  # repo.json's setup installed the metadata into the venv
        return
    cmd = ["uv", "pip", "install", "--quiet", "--no-deps", "--target", str(box / "site")]
    cmd += ["--python", str(repo.venv / "bin/python")]
    for package in repo.packages:
        if (tree / package / "pyproject.toml").exists():
            cmd += ["-e", str(tree / package)]
    run(cmd, tree)


def run_tests(repo: Repo, tree: Path, box: Path, files: list[str]) -> dict[str, dict]:
    """The recorded outcome per node id: passed, failed, skipped or collect-error."""
    for name in ("h", "t"):
        shutil.rmtree(box / name, ignore_errors=True)
    record = box / "record.jsonl"
    record.write_text("")
    # --continue-on-collection-errors: one unimportable file must not hide the others.
    cmd = [str(repo.venv / "bin/python"), "-m", "pytest", "-q", "-p", "membench_recorder"]
    cmd += ["-p", "no:cacheprovider", "--continue-on-collection-errors"]
    cmd += [f"--rootdir={tree}", *repo.pytest_args, *files]
    with (box / "log.txt").open("w") as log:
        proc = subprocess.Popen(
            confined(cmd, [box, tree], [repo.box, ROOT / "python"]),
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
        # A node reports once per phase; an error in its teardown outweighs a pass.
        old = result.get(row["id"], {}).get("outcome")
        if old not in {"failed", "collect-error"}:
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
        # Self-contained, because the tests cannot read the clone, which is under HOME.
        tree.mkdir()
        repo.git("init", "--quiet", cwd=tree)
        wanted = [cand["base_sha"], fix]
        repo.git("fetch", "--quiet", "--no-tags", str(repo.clone), *wanted, cwd=tree)
        repo.git("checkout", "--quiet", "--detach", cand["base_sha"], cwd=tree)

        def take(paths: list[str]) -> None:
            keep = [p for p in paths if p in at_fix]
            if keep:
                literal = [f":(literal){p}" for p in keep]
                repo.git("checkout", "--quiet", fix, "--", *literal, cwd=tree)
            for path in set(paths) - set(keep):
                (tree / path).unlink(missing_ok=True)

        at_fix = set(repo.paths("ls-tree", "-r", "-z", "--name-only", fix, cwd=tree))
        take(cand["tests"])
        files = [p for p in cand["tests"] if is_test_module(p) and (tree / p).exists()]
        if not files:
            return row | {"status": "rejected", "reason": "only deletes tests"}
        install_metadata(repo, tree, box)
        before = [run_tests(repo, tree, box, files) for _ in range(2)]
        take(repo.paths("diff", "--no-renames", "--name-only", "-z", cand["base_sha"], fix))
        after = [run_tests(repo, tree, box, files) for _ in range(2)]
    except (RuntimeError, TimeoutError) as exc:
        reason = "timeout" if isinstance(exc, TimeoutError) else "tests could not run"
        return row | {"status": "rejected", "reason": reason, "detail": str(exc)[-600:]}
    finally:
        shutil.rmtree(box, ignore_errors=True)

    def passed(runs: list[dict[str, dict]], node: str) -> list[bool]:
        return [r.get(node, {}).get("outcome") == "passed" for r in runs]

    def failed(result: dict[str, dict], node: str) -> bool:
        """The node was seen to fail, or its file could not be collected."""
        if node in result:
            return result[node]["outcome"] == "failed"
        file = result.get(node.split("::")[0], {})
        return file.get("outcome") == "collect-error"

    ran = [{n for n, row in r.items() if row["outcome"] != "skipped"} for r in after]
    nodes = sorted(ran[0] | ran[1])
    good = [n for n in nodes if all(passed(after, n))]
    f2p = [n for n in good if all(failed(r, n) for r in before)]
    # Skipped or missing without the fix: no evidence that the fix is what makes it pass.
    unexplained = [n for n in good if n not in f2p and not any(passed(before, n))]
    row |= {
        "fail_to_pass": f2p,
        "pass_to_pass": [n for n in good if all(passed(before, n))],
        "unexplained_before": unexplained,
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
    repo.plugin.mkdir(parents=True, exist_ok=True)
    (repo.plugin / "membench_recorder.py").write_text(RECORDER)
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
    at_fix = set(repo.paths("ls-tree", "-r", "-z", "--name-only", cand["fix_sha"]))
    modules = [p for p in label["test_files"] if p.endswith(".py") and p in at_fix]
    fix_tree = "\n".join(repo.git("show", f"{cand['fix_sha']}:{p}") for p in modules)
    prompt = label["prompt"]
    if label["class"] in ("decision", "thread") and not label.get("evidence"):
        bad.append(f"{label['class']} without evidence")
    if label["class"] == "plain" and label.get("evidence"):
        bad.append("plain with evidence")
    if label["class"] == "thread":
        issues = [corpus.get(f"issue-{n}") for n in cand["linked"]]
        if any(i is not None and i["date"] >= cand["cutoff"] for i in issues):
            bad.append("the issue text was changed after the cutoff")
        if not any(
            item["id"].startswith(f"issue-{n}-")
            for item in label.get("evidence", [])
            for n in cand["linked"]
        ):
            bad.append("no evidence from the task's own issue")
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
    if label["class"] in ("decision", "thread"):
        parts.append(f"In git history before the base commit: {label['in_git_history']}")
        parts.append(f"In the repo's docs or code at the base commit: {label['in_docs']}")
    return "\n".join(parts)


def cmd_export(repo: Repo, args: argparse.Namespace) -> None:
    corpus = {r["id"]: r for r in read_jsonl(repo.dir / "corpus.jsonl")}
    cands = {c["pr"]: c for c in read_jsonl(repo.work / "candidates.jsonl")}
    valid = {v["pr"]: v for v in read_jsonl(repo.work / "validated.jsonl")}
    opened = {p["number"]: p["createdAt"] for p in read_jsonl(repo.work / "prs.jsonl")}
    problems = 0
    built = []
    for label in read_jsonl(repo.dir / "labels.jsonl"):
        cand, val = cands[label["pr"]], valid[label["pr"]]
        if val["status"] == "rejected":
            print(f"PR {label['pr']}: not validated")
            problems += 1
            continue
        tid = f"{repo.name}-{cand['issue'] or cand['pr']}"
        if args.add and (repo.dir / "tasks" / f"{tid}.json").exists():
            continue
        own = {cand["pr"], *cand["linked"], *label.get("also_exclude", [])}
        if label["class"] == "thread":  # the issue's discussion is one of the records
            cand = cand | {"cutoff": opened[cand["pr"]]}
            own = {cand["pr"], *label.get("also_exclude", [])}
        exclude = sorted(i for i, r in corpus.items() if r["number"] in own)
        dropped = set(label.get("drop_tests", []))  # test function names
        kept = {k: [n for n in val[k] if function_name(n) not in dropped] for k in GRADED}
        label["fail_to_pass"] = kept["fail_to_pass"]
        errors = [val["errors"].get(n, "") for n in kept["fail_to_pass"]]
        label["missing_symbols"] = {s for s in map(missing_symbol, errors) if s}
        # Test data, conftest.py and deleted files too: the whole test side of the change.
        label["test_files"] = cand["tests"]
        bad = check_label(repo, label, cand, set(exclude), corpus)
        known = {function_name(n) for k in GRADED for n in val[k]}
        bad += [f"unknown drop_tests {n}" for n in dropped - known]
        bad += [] if label["fail_to_pass"] else ["no fail_to_pass left"]
        if bad:
            print(f"PR {label['pr']}: {'; '.join(bad)}")
            problems += 1
            continue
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
        if not args.add:
            shutil.rmtree(repo.dir / name, ignore_errors=True)
        (repo.dir / name).mkdir(exist_ok=True)
    for cand, task, answer in built:
        out = repo.dir / "answers" / task["id"]
        out.mkdir()
        diff = ["diff", "--binary", "--no-renames", "--no-ext-diff", "--no-textconv"]
        diff += [cand["base_sha"], cand["fix_sha"], "--"]
        tests = [f":(literal){p}" for p in cand["tests"]]
        not_tests = [f":(exclude,literal){p}" for p in cand["tests"]]
        (out / "tests.patch").write_bytes(repo.git_bytes(*diff, *tests))
        (out / "fix.patch").write_bytes(repo.git_bytes(*diff, ".", *not_tests))
        dump = {"ensure_ascii": False, "indent": 2}
        (out / "answer.json").write_text(json.dumps(answer, **dump) + "\n", "utf-8")
        target = repo.dir / "tasks" / f"{task['id']}.json"
        target.write_text(json.dumps(task, **dump) + "\n", "utf-8")
    write_repo_json(repo, args)
    classes = [t["class"] for _, t, _ in built]
    counts = ", ".join(f"{classes.count(c)} {c}" for c in ("decision", "thread", "plain"))
    print(f"wrote {len(built)} tasks: {counts}")


def import_path(repo: Repo, ref: str) -> str:
    """PYTHONPATH of the project's packages in a workspace: bench.py leaves none installed."""
    roots = []
    for package in repo.packages:
        has_src = repo.paths("ls-tree", "-d", "-z", "--name-only", ref, f"{package}/src")
        if has_src or repo.paths("ls-tree", "-d", "-z", "--name-only", ref, package):
            roots.append(f"{{ws}}/{package}/src" if has_src else f"{{ws}}/{package}")
    return os.pathsep.join(roots)


def write_repo_json(repo: Repo, args: argparse.Namespace) -> None:
    if repo.meta:
        return
    lic = json.loads(run(["gh", "api", f"repos/{repo.slug}"])).get("license") or {}
    lock = repo.work / "lock/uv.lock"
    info = {
        "name": repo.name,
        "url": f"https://github.com/{repo.slug}",
        "license": lic.get("spdx_id"),
        "python": args.python,
        "setup": [f"uv sync --frozen --python {args.python}"],
        "env": {"PYTHONPATH": import_path(repo, f"origin/{args.branch}")},
        "era": args.era,
        "validated_with_lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest(),
    }
    path = repo.dir / "repo.json"
    if path.exists():  # keep keys that were added by hand
        old = json.loads(path.read_text("utf-8"))
        info = old | info | {"env": info["env"] | old.get("env", {})}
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
    help_text = "corpus: also take pull requests closed without a merge, marked so in the text"
    parser.add_argument("--closed-prs", action="store_true", help=help_text)
    help_text = "candidates: also take PRs that are neither named a fix nor linked to an issue"
    parser.add_argument("--any-pr", action="store_true", help=help_text)
    help_text = "export: only add tasks that do not exist yet; leave the others as they are"
    parser.add_argument("--add", action="store_true", help=help_text)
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
