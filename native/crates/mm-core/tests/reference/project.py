"""A tree of projects, worktrees and broken links under HOME, and what memtomem decides in it.

Usage: project.py HOME. One JSON array per line: [operation, arguments, answer]. The tree stays,
for the reader to ask the same questions of.
"""

import json
import os
import random
import shutil
import sys
from pathlib import Path

home = Path(sys.argv[1])
shutil.rmtree(home, ignore_errors=True)
home.mkdir(parents=True)
os.environ["HOME"] = str(home)

from memtomem.config import classify_scope, resolve_project_memory_dirs  # noqa: E402
from memtomem.runtime.project_context import _resolve_project_context_from_dirs  # noqa: E402

rng = random.Random(20261227)


def emit(op, arguments, answer):
    sys.stdout.write(json.dumps([op, arguments, answer]) + "\n")


def attempt(call):
    try:
        return call()
    except Exception as exc:
        return {"error": str(exc)}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())


def worktree(main, name, top, *, gitdir=None, back=None):
    """What ``git worktree add`` leaves in the main checkout and in the worktree."""
    admin = main / ".git/worktrees" / name
    write(admin / "gitdir", gitdir if gitdir is not None else f"{top}/.git\n")
    write(top / ".git", back if back is not None else f"gitdir: {admin}\n")


projects = ["a", "a/inner", "b", "c", "d", "e", "f", "back\\slash", "caf\u00e9"]
for name in projects:
    (home / name / ".memtomem/memories").mkdir(parents=True)
    (home / name / ".memtomem/memories.local").mkdir()
    (home / name / "src").mkdir()
for name in ("a", "b", "c", "d", "e"):
    (home / name / ".git/worktrees").mkdir(parents=True)
worktree(home / "a", "one", home / "wt/a1")
(home / "wt/a1/src/deep").mkdir(parents=True)
worktree(home / "b", "under", home / "wt/a1/nested")
worktree(home / "a", "relative", home / "wt/a2", gitdir="../../../../wt/a2/.git\n", back="gitdir: ../../a/.git/worktrees/relative")
worktree(home / "a", "stale", home / "wt/stale", back="gitdir: /elsewhere\n")
worktree(home / "a", "two-lines", home / "wt/two", gitdir=f"{home}/wt/two/.git\nx\n")
worktree(home / "a", "not-git", home / "wt/notgit", gitdir=f"{home}/wt/notgit/x\n")
worktree(home / "a", "nul", home / "wt/nul", gitdir=b"/a\x00b/.git")
worktree(home / "a", "big", home / "wt/big", gitdir="/" + "x" * 5000)
worktree(home / "a", "space", home / "wt/sp ", gitdir=f"{home}/wt/sp /.git\r\n")
write(home / "a/.git/worktrees/empty/gitdir", "")
(home / "a/.git/worktrees/bare").mkdir()
(home / "a/.git/worktrees/dir/gitdir").mkdir(parents=True)
(home / "a/.git/worktrees/linked").symlink_to(home / "b/.git/worktrees/under")
write(home / "a/.git/worktrees/gone/gitdir", f"{home}/nowhere/.git\n")
# c lists a worktree whose record cannot be read, d one whose .git file cannot.
worktree(home / "c", "locked", home / "wt/c1")
(home / "c/.git/worktrees/locked/gitdir").chmod(0)
worktree(home / "d", "locked", home / "wt/d1")
(home / "wt/d1/.git").chmod(0)
worktree(home / "d", "open", home / "wt/d1/open")
# e reaches a's repository by a link, which does not count.
shutil.rmtree(home / "e/.git")
(home / "e/.git").symlink_to(home / "a/.git")
write(home / "f/.git", f"gitdir: {home}/a/.git/worktrees/one\n")
(home / "loop").symlink_to(home / "loop")
(home / "alias").symlink_to(home / "a")
(home / "dangling").symlink_to(home / "missing")
(home / "loopdir").mkdir()
(home / "loopdir/.memtomem").symlink_to(home / "loopdir/.memtomem")
(home / "plain").mkdir()

DIRS = [f"~/{p}/.memtomem/{t}" for p in projects for t in ("memories", "memories.local")] + [
    "~/a/.memtomem/memories/.memtomem/memories.local", "~/alias/.memtomem/memories", "~/plain", "~/missing/.memtomem/memories",
    "~/loop", "~/loopdir/.memtomem/memories", "~/loop/../a/.memtomem/memories", "~/dangling/.memtomem/memories",
    "relative/.memtomem/memories", str(home) + "/b//.memtomem/./memories/", "~/a/.memtomem", "/.memtomem/memories",
]
RARE = [d for d in DIRS if "loop" in d]
COMMON = [d for d in DIRS if d not in RARE]
PLACES = [
    "", "a", "a/src", "a/inner", "a/inner/src", "a/missing/x", "b", "alias/src", "wt", "wt/a1", "wt/a1/src/deep", "wt/a1/nested",
    "wt/a1/nested/gone", "wt/a2", "wt/stale", "wt/two", "wt/notgit", "wt/sp ", "wt/c1", "wt/d1", "wt/d1/open", "loop", "loop/x",
    "dangling", "missing", "f", "e/src", "a/src/../../b", "loop/../a", "back\\slash/src", "caf\u00e9", "cafe\u0301",
]
SCOPES = [None, "user", "project_shared", "project_*", "user,project_local", "*", "us*"]
for _ in range(12000):
    dirs = rng.sample(COMMON, rng.choice([0, 1, 1, 2, 3, 5]))
    if rng.random() < 0.05:
        dirs.insert(rng.randrange(len(dirs) + 1), rng.choice(RARE))
    place = str(home / rng.choice(PLACES))
    scope = rng.choice(SCOPES)
    strict = rng.random() < 0.3
    links = rng.random() < 0.9
    answer = attempt(
        lambda: _resolve_project_context_from_dirs(
            dirs, anchor=Path(place), scope=scope, strict_worktrees=strict, link_worktrees=links
        )
    )
    emit("context", [dirs, place, scope, strict, links], str(answer) if isinstance(answer, Path) else answer)

PIECES = ["/.memtomem/memories", "/.memtomem/memories.local", "/.memtomem", "/a", "/b", "/inner", "/x.md", "/memories", "\\",
          "//", "/..", "/.", ".local", "/", "\n", "/Memories", " ", "/alias", "/caf\u00e9", "/cafe\u0301"]
for _ in range(40000):
    start = rng.choice([str(home), str(home) + rng.choice(["/a", "/b", "/alias", "/loop", "/a/inner"]), "~", "", "rel"])
    path = start + "".join(rng.choice(PIECES[: rng.choice([4, len(PIECES)])]) for _ in range(rng.randrange(6)))
    dirs = None if rng.random() < 0.2 else rng.sample(COMMON, rng.choice([0, 1, 2, 4]))
    resolved = rng.random() < 0.3

    def classify():
        roots = None if dirs is None else resolve_project_memory_dirs(dirs)
        scope, root = classify_scope(path, resolved_roots=roots, resolved=resolved)
        return [scope, None if root is None else str(root)]

    emit("classify", [path, dirs, resolved], attempt(classify))
