"""Run ``mm`` command lines through the Python program and the native one and compare all output.

Usage: cli.py NATIVE SCRATCH COUNT. Exit status 1 when any stdout, stderr or exit code differs.
The native program marks what Python logs with ``warning: ``; those lines are compared as messages.
"""

import asyncio
import json
import logging
import os
import random
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

native, scratch, count = sys.argv[1], Path(sys.argv[2]).resolve(), int(sys.argv[3])
shutil.rmtree(scratch, ignore_errors=True)
home = scratch / "home"
home.mkdir(parents=True)
for name in list(os.environ):
    if name.startswith("MEMTOMEM_") or name in ("COLUMNS", "LINES"):
        del os.environ[name]
os.environ["HOME"] = str(home)
# A search the native program declines must be seen, not answered by whatever mm is installed.
os.environ["PATH"] = "/usr/bin:/bin"

import click.formatting  # noqa: E402
from click.testing import CliRunner  # noqa: E402

from memtomem.cli import _bootstrap, cli  # noqa: E402

logged = []


class Collect(logging.Handler):
    def emit(self, record):
        logged.append(f"warning: {record.getMessage()}\n".encode())


# Something the commands import would otherwise install a handler of its own on the first run.
logging.getLogger().handlers[:] = [Collect(logging.WARNING)]
runner = CliRunner()
formatter_init = click.formatting.HelpFormatter.__init__


def real_width(self, indent_increment=2, width=None, max_width=None):
    """``CliRunner`` forces a width no terminal gives; this is the computation it replaces."""
    width = width or max(min(shutil.get_terminal_size().columns, max_width or 80) - 2, 50)
    formatter_init(self, indent_increment, width, max_width)


click.formatting.HelpFormatter.__init__ = real_width
rng = random.Random(20261227)
seen = Counter()
wrong = []


def compare(kind, args, *, env=None, cwd=None):
    env = env or {}
    before = os.getcwd()
    os.chdir(cwd or scratch)
    logged.clear()
    # A search counts what it returned, and the counts can rank the next one.
    state, saved = Path(os.environ["HOME"]) / ".memtomem", scratch / "saved"
    if state.is_dir():
        shutil.copytree(state, saved)
    try:
        expected = runner.invoke(cli, args, prog_name="mm", env=env)
    finally:
        os.chdir(before)
    if saved.is_dir():
        shutil.rmtree(state)
        saved.rename(state)
    got = subprocess.run(
        [native, *args], capture_output=True, env={**os.environ, **env}, cwd=cwd or scratch, check=False
    )
    python = (expected.exit_code, expected.stdout_bytes, expected.stderr_bytes)
    lines = got.stderr.splitlines(keepends=True)
    ours = (got.returncode, got.stdout, b"".join(line for line in lines if not line.startswith(b"warning: ")))
    if [line for line in lines if line.startswith(b"warning: ")] != logged:
        python += (list(logged),)
    seen[f"{kind}: exit {expected.exit_code}"] += 1
    if python != ours:
        wrong.append((kind, args, env, python, ours))


def use(root):
    """Make *root* the home of both programs."""
    os.environ["HOME"] = str(root)
    _bootstrap._CONFIG_PATH = root / ".memtomem/config.json"


WORDS = ["--top-k", "-k", "-k5", "--top-k=7", "5", "x", "--format", "json", "table", "bad", "--json", "--json=1", "--no-rerank",
         "-n", "-t", "a", "--tag", "--name", "--namespaces", "--", "-", "", "--translate", "en", "--as-of", "2025-Q1", "nope", "-z",
         "-h", "--help", "--help=1", "-hz", "-h=", "--hel", "--scope", "user", "User", "project_*,user", "a*,b", "-s", "--frmat=json", "--no-reran", "--scop", "--=x",
         "--sco pe", "-nk", "1_0", "\u0663", "--\u00e9", "--as_of", "--topk", "--source", "--tag-filters", "-k=5", "it's", "--it's",
         "!system", "!system,a", "\u200b", "--rerank", "--format=smart"]
for _ in range(count):
    compare("command line", ["search", *rng.choices(WORDS, k=rng.randrange(6))])
GROUPS = [[], [], ["config"], ["agent"], ["context", "projects"], ["search"], ["recall"], ["index"], ["status"], ["config", "show"]]
MORE = ["--help", "-h", "--help=1", "-hz", "-zh", "-h=", "--zzz", "-z", "--hel", "--version", "--versio", "--version=1", "--=", "--", "-", "x"]
for _ in range(count // 4):
    line = [*rng.choice(GROUPS), rng.choice(["--help", "-h"]), *rng.choices(MORE, k=rng.randrange(4))]
    # Only what ends before a command would run.
    if (at := line.index(rng.choice([a for a in line if a in ("--help", "-h")]))) and rng.random() < 0.5:
        line.insert(at, rng.choice(["--zzz", "-z", "--hel"]))
    compare("help line", line)
for columns in [*range(1, 100, 3), 0, -5, "x", ""]:
    compare("help", ["search", "--help"], env={"COLUMNS": str(columns)})
for args in (["--version"], ["version"], ["--version", "search"]):
    compare("version", args)

NOTES = {
    "plain.md": "# Alpha\n\nThe payment timeout is thirty seconds.\n\n## Beta > Gamma\n\nRetry the payment twice.\n",
    "color.md": "# Colour \x1b[31mred\x1b[0m\n\npayment \x1b[1;4mbold\x1b[0m text \x07 bell\ttab\n",
    "korean.md": "# 캐시\n\n캐시 무효화는 결제 이후에 한다. payment 완료.\n" + "가나다라 " * 80 + "\n",
    "quotes.md": "# \"Quoted\" \\ back\n\npayment \"quote\" \\ slash \u2028 sep \u00a0 nbsp \x7f del\n",
    "long.md": "# Long\n\n" + "payment word " * 60 + "\n\n" + "\n".join(f"line {i} payment" for i in range(30)) + "\n",
    "tags.md": "---\ntags: [ops, billing]\n---\n# Tagged\n\nincident payment runbook\n",
    "emoji.md": "# \U0001f600 Smile\n\npayment \U0001f680 launch\n",
}
CONFIGS = [
    {},
    {"search": {"rrf_k": 10, "enable_dense": False}},
    {"decay": {"enabled": True, "half_life_days": 5}, "mmr": {"enabled": True}},
    {"context_window": {"enabled": True}, "importance": {"enabled": True}, "access": {"enabled": True}},
    {"search": {"system_namespace_prefixes": ["work", "a%"], "default_top_k": 0}, "typo": {"a": 1}},
    {"query_expansion": {"enabled": True}, "entity_boost": {"enabled": True}},
]


async def fill(root, config):
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        for name in NOTES:
            namespace = rng.choice([None, "work", "archive:old", "agent-runtime:x", "a_b", "7"])
            await comp.index_engine.index_file(root / "notes" / name, namespace=namespace)
        project = root / "proj/.memtomem/memories/shared.md"
        await comp.index_engine.index_file(project)
        if config.get("hold"):
            for name in ("plain.md", "long.md"):
                (root / "notes" / name).unlink()
            db = comp.storage._get_db()
            db.execute(
                "INSERT OR REPLACE INTO held_sources (source_file, reason, first_seen_at, last_checked_at) "
                "SELECT DISTINCT source_file, 'missing', '2026-01-01', '2026-01-01' FROM chunks WHERE source_file LIKE '%long.md'"
            )
            db.commit()


roots = []
for number, config in enumerate(CONFIGS):
    root = scratch / f"store{number}"
    for name, content in NOTES.items():
        path = root / "notes" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    shared = root / "proj/.memtomem/memories/shared.md"
    shared.parent.mkdir(parents=True)
    shared.write_text("# Shared\n\nproject payment policy\n")
    (root / "proj/src").mkdir()
    (root / ".memtomem").mkdir()
    settings = {
        **config,
        "indexing": {
            "auto_discover": False,
            "memory_dirs": [str(root / "notes")],
            "project_memory_dirs": [str(shared.parent)],
        },
    }
    (root / ".memtomem/config.json").write_text(json.dumps(settings))
    use(root)
    asyncio.run(fill(root, {"hold": number == 1}))
    roots.append(root)
empty = scratch / "empty"
(empty / ".memtomem").mkdir(parents=True)
(empty / ".memtomem/config.json").write_text('{"indexing": {"auto_discover": false}}')
roots.append(empty)
for name, text in {
    "malformed": "{",
    "rejected": '{"rerank": {"min_pool": 300, "max_pool": 10}, "indexing": {"auto_discover": false}}',
    "protected": '{"indexing": {"read_only_memory_dirs": null, "auto_discover": false}}',
    "uri": '{"storage": {"sqlite_path": "file:x.db"}, "indexing": {"auto_discover": false}}',
    "directory": '{"storage": {"sqlite_path": "~"}, "indexing": {"auto_discover": false}}',
    "bytes": "\udcff",
}.items():
    root = scratch / name
    (root / ".memtomem").mkdir(parents=True)
    (root / ".memtomem/config.json").write_bytes(text.encode("utf-8", "surrogateescape"))
    roots.append(root)

QUERIES = ["payment", "캐시 무효화", "incident", "payment timeout", "zzz", "", " ", "Beta", "it's \"q\"", "launch \U0001f680", "\x1b[31mpayment"]
OPTIONS = {
    "--top-k": ["1", "3", "0", "-1", "50"],
    "--source-filter": ["plain", "*.md", "notes", "nope"],
    "--tag-filter": ["ops", "ops,nope", ",", "nope"],
    "--namespace": ["work", "work,default", "a*", "3", "007", "nope", "!system", "", "archive:old", "\x1b[1m"],
    "--scope": ["user", "project_*", "project_shared", "", " user "],
    "--as-of": ["2025-01-01", "2030-Q4"],
}
for _ in range(count):
    root = rng.choice(roots)
    use(root)
    args = ["search", rng.choice(QUERIES)]
    for option in rng.sample(list(OPTIONS), rng.choice([0, 0, 1, 1, 2, 3])):
        args += [option, rng.choice(OPTIONS[option])]
    args += rng.choice([[], ["--json"], ["--format", rng.choice(["table", "json", "plain", "context", "smart"])]])
    if rng.random() < 0.1:
        args.append("--no-rerank")
    if rng.random() < 0.05:
        args += ["--translate", "en"]
    if "--" not in args and args[1].startswith("-"):
        continue
    place = rng.choice([scratch, root / "proj/src"])
    compare("search", args, cwd=place if place.exists() else scratch)

for kind, args, env, python, ours in wrong[:8]:
    print(f"{kind}: mm {args} {env}")
    for part, theirs, mine in zip(("exit", "stdout", "stderr", "log"), python, (*ours, None)):
        if theirs != mine:
            print(f"  {part}\n    python {str(theirs)[:1500]}\n    native {str(mine)[:1500]}")
print(dict(sorted(seen.items())))
print(f"{sum(seen.values())} command lines, {len(wrong)} differ")
sys.exit(1 if wrong else 0)
