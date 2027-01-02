"""Check the code a memory cites against the live Git worktree (ADR-0049).

A memory that says "the retry lives in ``src/net/client.py``" was true when it
was written. This module answers whether the file it names is still there, and
if not, what happened to it. It is deterministic and read-only: it parses
citations out of the text, asks ``git`` about them, and never judges the prose.

Git is only ever asked about commits and the index. A Git command that compares
the worktree may run a ``clean`` or ``process`` filter from the repository's
configuration, so worktree files are compared here, by hashing them.

The answer is relative to a *baseline*, the commit the memory was written
against. Without one, "missing" cannot be told apart from "was never here": a
note may cite another repository, propose a file, or record a deletion. Those
are ``unverifiable``, never ``gone``.
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import io
import os
import re
import shutil
import stat
import subprocess  # nosec B404
import sys
import threading
import time
import tokenize
import warnings
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property
from pathlib import Path
from typing import Literal

Status = Literal["ok", "changed", "moved", "gone", "symbol_gone", "unverifiable"]

#: Worst first: a memory's status is the first of these any citation has.
STATUS_ORDER: tuple[Status, ...] = (
    "gone",
    "moved",
    "symbol_gone",
    "changed",
    "ok",
    "unverifiable",
)
#: The citation no longer leads to what the memory describes.
STALE: frozenset[str] = frozenset({"gone", "moved", "symbol_gone"})

#: Limits on one run: all Git calls together, one call, one call's output, and
#: how many citations are looked at.
MAX_SECONDS = 60.0
MAX_CITATIONS = 1000
_MAX_CALL_SECONDS = 30.0
_MAX_GIT_OUTPUT_BYTES = 64 * 1024 * 1024
_MAX_RENAME_HOPS = 10
_MAX_FILE_BYTES = 8 * 1024 * 1024
#: Above this many changed lines, lines inside the changed part are not matched up.
_MAX_DIFF_LINES = 2000

# Variables that point Git at another repository or change how a pathspec is
# read. The question is about the worktree at ``root``.
_DROPPED_GIT_VARIABLES = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_PREFIX",
        "GIT_NAMESPACE",
        "GIT_EXTERNAL_DIFF",
        "GIT_DIFF_OPTS",
        "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
    }
)

# ── Citations ─────────────────────────────────────────────────────────

# A bare name in backticks is only a file when its extension says so:
# ``app.config`` and ``0.8.0`` have the same shape as ``config.py``.
_FILE_EXTENSIONS = frozenset(
    "astro bash bat c cc cfg cjs clj cmake conf cpp cs css csv cts cxx dart ex exs fish go "
    "gradle graphql h hpp hs html hxx ini ipynb java jl js json jsonc jsx kt kts less lock lua "
    "m md mdx mjs ml mm mts nix php pl proto ps1 py pyi r rb rs rst sass scala scss sh sql "
    "svelte svg swift tf toml ts tsx txt vue xml yaml yml zig zsh".split()
)

# ``[id]`` and ``(group)`` are whole path segments in some web frameworks. They
# are matched only as whole segments, so a Markdown link's brackets are not.
_SEGMENT = r"(?:[\w.@+-]{1,255}|\[{1,2}[\w.-]{1,255}\]{1,2}|\([\w.-]{1,255}\))"
_CITATION_RE = re.compile(
    rf"""
    (?<![\w/\\.:@~$}}%>*-])
    (?P<path>(?:(?:[A-Za-z]:)?/)?(?:{_SEGMENT}/){{0,64}}[\w.@+-]{{1,255}}?\.(?P<ext>[A-Za-z][A-Za-z0-9]{{0,9}}))
    (?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9])
    (?:
        ::(?P<symbol>[A-Za-z_]\w*(?:(?:::|\.)[A-Za-z_]\w*)*)
      | :(?P<line>[1-9]\d{{0,6}})(?:-(?P<end>[1-9]\d{{0,6}}))?(?!\d)
      | \#L(?P<hline>[1-9]\d{{0,6}})(?:-L?(?P<hend>[1-9]\d{{0,6}}))?(?!\d)
    )?
    """,
    re.VERBOSE,
)
_URL_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{1,20}://[^\s<>\"'`]+")
_GIT_HEAD_TAG_RE = re.compile(r"git-head-([0-9a-f]{40})")


@dataclass(frozen=True)
class Citation:
    path: str
    line: int | None = None
    end_line: int | None = None
    symbol: str | None = None

    def __str__(self) -> str:
        if self.symbol:
            return f"{self.path}::{self.symbol}"
        if self.line is None:
            return self.path
        tail = f"-{self.end_line}" if self.end_line not in (None, self.line) else ""
        return f"{self.path}:{self.line}{tail}"


def extract_citations(text: str) -> list[Citation]:
    """The file citations in ``text``, in order, without repeats.

    A path with a directory counts anywhere. A bare file name counts only in
    backticks and with a known extension. URLs, ``~`` paths and paths that
    climb with ``..`` are not citations of this worktree.
    """
    text = _URL_RE.sub(lambda m: " " * len(m[0]), text)
    found: dict[Citation, None] = {}
    for m in _CITATION_RE.finditer(text):
        path = m["path"]
        while path.startswith("./"):
            path = path[2:]
        if ".." in path.split("/"):
            continue
        if "/" not in path and not (
            m["ext"].lower() in _FILE_EXTENSIONS and _in_backticks(text, m.start(), m.end())
        ):
            continue
        line = m["line"] or m["hline"]
        end = m["end"] or m["hend"]
        start_n = int(line) if line else None
        end_n = int(end) if end else start_n
        if start_n is not None and end_n is not None and end_n < start_n:
            end_n = start_n
        found[Citation(path, start_n, end_n, m["symbol"])] = None
    return list(found)


def _in_backticks(text: str, start: int, end: int) -> bool:
    """Whether the span sits inside a one-line inline code span."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    closing = text.find("`", end, line_end if line_end != -1 else len(text))
    return text.count("`", line_start, start) % 2 == 1 and closing != -1


# ── Git ───────────────────────────────────────────────────────────────


class GitCheckError(RuntimeError):
    """Git could not answer, so nothing was verified."""


class _LimitReached(GitCheckError):
    """A time or size limit stopped Git. What it would have said is unknown."""


class _BaselineUnread(GitCheckError):
    """Git failed on the baseline commit, so nothing can be compared with it."""


class _LinesUnknown(Exception):
    """Whether particular lines were edited cannot be told."""


@dataclass(frozen=True)
class CheckedCitation:
    citation: Citation
    status: Status
    detail: str
    #: Where the cited file is now, relative to the worktree's top.
    current_path: str | None = None
    commit: str | None = None


@dataclass(frozen=True)
class MemoryText:
    """What the check needs of a memory."""

    text: str
    written_at: datetime
    tags: Sequence[str] = ()


@dataclass(frozen=True)
class MemoryCheck:
    status: Status
    baseline: str | None
    citations: tuple[CheckedCitation, ...]


@dataclass(frozen=True)
class _Commit:
    sha: str
    when: datetime


@dataclass
class _History:
    """What one walk of the branch says. Children come before their parents."""

    commits: list[_Commit] = field(default_factory=list)
    #: Every commit to add and to delete each path, and the last to touch it.
    additions: dict[str, list[_Commit]] = field(default_factory=dict)
    deletions: dict[str, list[_Commit]] = field(default_factory=dict)
    touched: dict[str, _Commit] = field(default_factory=dict)
    deleted_by_name: dict[str, list[str]] = field(default_factory=dict)

    def when(self, sha: str) -> datetime | None:
        return next((c.when for c in self.commits if c.sha == sha), None)

    def newest_until(self, moment: datetime) -> str | None:
        """The newest commit no later than ``moment``."""
        eligible = (c for c in self.commits if c.when <= moment)
        newest = max(eligible, key=lambda c: c.when, default=None)
        return newest.sha if newest else None


@dataclass
class _Index:
    """The index: what the worktree is supposed to hold."""

    #: Path to blob id, without submodules.
    blobs: dict[str, str] = field(default_factory=dict)
    links: set[str] = field(default_factory=set)
    submodules: tuple[str, ...] = ()
    #: Left out of the worktree on purpose, by a sparse checkout.
    skipped: set[str] = field(default_factory=set)
    by_name: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class _Baseline:
    """The difference between one commit and the index."""

    commit: str
    when: datetime | None = None
    added: set[str] = field(default_factory=set)
    modified: set[str] = field(default_factory=set)
    deleted: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _Trace:
    """What became of a missing file."""

    status: Literal["moved", "gone", "unknown"]
    path: str | None = None
    commit: str | None = None


@dataclass(frozen=True)
class _Copy:
    """The worktree copy of a tracked file, next to what the index holds."""

    #: ``None`` when Git converts the file, so the two cannot be compared here.
    edited: bool | None
    #: With line endings as in the index. ``None`` if the file cannot be read.
    data: bytes | None = None


class CodeVerifier:
    """Checks citations against one worktree. Build one per run: it caches Git's answers.

    ``root`` is any directory in the worktree. Cited paths are relative to
    ``project_root``, or to the worktree's top when there is no project.
    """

    def __init__(
        self,
        root: Path,
        *,
        project_root: Path | None = None,
        max_seconds: float = MAX_SECONDS,
    ) -> None:
        git = shutil.which("git")
        if git is None:
            raise GitCheckError("git was not found on PATH")
        self._git_path = git
        self._cwd = root
        self._deadline = time.monotonic() + max_seconds
        self._env = {k: v for k, v in os.environ.items() if k not in _DROPPED_GIT_VARIABLES}
        self._env.update(
            LC_ALL="C",
            GIT_OPTIONAL_LOCKS="0",
            GIT_NO_LAZY_FETCH="1",  # a partial clone must not reach the network
            GIT_TERMINAL_PROMPT="0",
        )
        self.top = Path(self._must("rev-parse", "--show-toplevel").removesuffix("\n"))
        self._real_top = self.top.resolve()
        self._cwd = self.top
        head = self._git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        if not head:
            raise GitCheckError("the repository has no commit yet")
        self.head = head.strip()
        self.shallow = self._must("rev-parse", "--is-shallow-repository").strip() == "true"
        self._root = root
        self._prefix = self._project_prefix(project_root) if project_root else ""
        #: False when the branch was too long to walk within the limits.
        self.history_read = True
        #: True when a limit left some citations unchecked.
        self.incomplete = False

        self._baselines: dict[str, _Baseline | None] = {}
        self._commits: dict[str, bool] = {}
        self._later: dict[str, frozenset[str] | None] = {}
        self._renames: dict[str, dict[str, str] | None] = {}
        self._hunks: dict[tuple[str, str], list[tuple[int, int, int]] | None] = {}
        self._line_counts: dict[tuple[str, str], int | None] = {}
        self._sources: dict[str, frozenset[str] | None] = {}
        #: The last file read. Only one, so that a run does not hold every file.
        self._last_copy: tuple[str, _Copy] | None = None
        #: Size-bounded LRU of parsed Python symbol indexes (no raw blob or string literals retained).
        self._py_symbol_cache: OrderedDict[bytes, _PythonSymbolIndex | None] = OrderedDict()
        self._py_symbol_cache_bytes = 0

    def main_worktree_dir(self) -> Path | None:
        """The counterpart of ``root`` in the main worktree, if this is a linked one.

        Where the main worktree has no such directory, the nearest one above that
        it has. A symlink there is not followed: what it points to is not the same
        place in this repository.

        The repository has to list a worktree here. Git also answers in a
        directory that holds a copy of, or a link to, a worktree's ``.git`` file,
        and that must not reach a project (ADR-0050 D2).
        """
        main = self._main_top()
        if main is None or not self._is_listed():
            return None
        main = main.resolve()
        place = main / (_below(self._root, self._real_top) or "")
        while place != main and not _is_own_directory(place):
            place = place.parent
        return place

    def seconds_left(self) -> float:
        """What is left of the time limit, for a second verifier in the same run."""
        return self._deadline - time.monotonic()

    def _main_top(self) -> Path | None:
        """The top of the main worktree, if this is a linked one and git tells.

        A submodule's common directory is inside its superproject's, and names
        the checkout in ``core.worktree``. That is a setting, so the ``.git`` file
        there has to name the common directory. A bare repository has none,
        whatever its directory is called: with a bare ``repo/.git`` the worktrees
        are beside each other in ``repo``, which is no checkout.
        """
        from memtomem.indexing.dir_stats import _worktree_names_admin

        common = self._must("rev-parse", "--path-format=absolute", "--git-common-dir")
        git_dir = Path(common.removesuffix("\n"))
        if git_dir.name == ".git":
            main = git_dir.parent
            if main.resolve() == self._real_top:
                return None
            bare = self._must(
                f"--git-dir={git_dir}",
                "config",
                "--type=bool",
                "--default=false",
                "--get",
                "core.bare",
            )
            if bare.strip() == "true":
                return None
        else:
            setting = self._must(
                f"--git-dir={git_dir}", "config", "--default", "", "--get", "core.worktree"
            ).removesuffix("\n")
            if not setting:
                return None
            main = git_dir / setting
            if not _worktree_names_admin(main, git_dir):
                return None
        return None if main.resolve() == self._real_top else main

    def _is_listed(self) -> bool:
        """Whether the repository lists a worktree at this place."""
        listed = self._must("worktree", "list", "--porcelain").split("\n")
        prefix = "worktree "
        return any(
            _below(self._real_top, Path(line[len(prefix) :])) == ""
            for line in listed
            if line.startswith(prefix)
        )

    def _project_prefix(self, project_root: Path) -> str:
        """Where the project is below the worktree's top, ``""`` or ending in a slash.

        A linked worktree has the project of its main worktree, at the same place
        in the tree. A project around the whole repository adds nothing.
        """
        below = _below(project_root, self._real_top)
        if below is None:
            main = self._main_top()
            below = None if main is None else _below(project_root, main)
        return f"{below}/" if below else ""

    # -- running git --

    def _git(self, *args: str) -> str | None:
        """Git's stdout, or ``None`` when it fails. Raises when a limit stops it."""
        timeout = min(_MAX_CALL_SECONDS, self._deadline - time.monotonic())
        if timeout <= 0:
            raise _LimitReached("the check ran out of time")
        command = [
            self._git_path,
            # ``-C`` rather than ``cwd=``: ``which`` may return a relative path.
            "-C",
            str(self._cwd),
            "-c",
            "core.fsmonitor=false",
            "-c",
            "log.showSignature=false",
            *args,
        ]
        try:
            # stdin is closed because a stdio MCP server's own stdin is its transport.
            process = subprocess.Popen(  # nosec B603
                command,
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise GitCheckError(f"git could not be run ({type(exc).__name__})") from exc
        expired = threading.Event()

        def stop() -> None:
            expired.set()
            process.kill()

        timer = threading.Timer(timeout, stop)
        timer.start()
        try:
            with process:
                assert process.stdout is not None  # nosec B101
                out = process.stdout.read(_MAX_GIT_OUTPUT_BYTES + 1)
                if len(out) > _MAX_GIT_OUTPUT_BYTES:
                    process.kill()
        finally:
            timer.cancel()
        if expired.is_set():
            raise _LimitReached(f"git {_subcommand(args)} took too long")
        if len(out) > _MAX_GIT_OUTPUT_BYTES:
            raise _LimitReached(f"git {_subcommand(args)} returned too much")
        return os.fsdecode(out) if process.returncode == 0 else None

    def _must(self, *args: str) -> str:
        out = self._git(*args)
        if out is None:
            raise GitCheckError(
                f"git {_subcommand(args)} failed; is {self._cwd} inside a Git worktree?"
            )
        return out

    # -- what is here now --

    @cached_property
    def _index(self) -> _Index:
        index = _Index()
        submodules = []
        for entry in _fields(self._must("ls-files", "-t", "-s", "-z")):
            info, _, path = entry.partition("\t")
            tag, mode, oid, _stage = info.split(" ")
            if mode == "160000":
                submodules.append(path)
                continue
            if path not in index.blobs:
                index.by_name.setdefault(_name(path), []).append(path)
            index.blobs[path] = oid
            if mode == "120000":
                index.links.add(path)
            if tag == "S":
                index.skipped.add(path)
        index.submodules = tuple(submodules)
        return index

    @cached_property
    def _staged(self) -> tuple[dict[str, str], set[str], set[str]]:
        """Changes in the index and not in a commit: moves, deletions, everything touched."""
        moves: dict[str, str] = {}
        deletes: set[str] = set()
        touched: set[str] = set()
        out = self._must(
            "diff-index", *_DIFF_FLAGS, "--cached", "-M", "--name-status", "-z", "HEAD", "--"
        )
        for status, old, new in _name_status(out):
            touched.update((old, new))
            if status == "R":
                moves[old] = new
            elif status == "D":
                deletes.add(old)
        return moves, deletes, touched

    def _place(self, path: str) -> Literal["here", "missing", "outside"]:
        """Whether the path exists, without following a directory link out of the worktree."""
        target = self.top / path
        if not os.path.lexists(target):
            return "missing"
        try:
            target.parent.resolve(strict=True).relative_to(self._real_top)
        except (OSError, RuntimeError, ValueError):
            return "outside"
        return "here"

    def _present(self, path: str) -> bool:
        return self._place(path) == "here" or path in self._index.skipped

    def _in_submodule(self, cited: str, absolute: bool) -> bool:
        paths = self._exact(cited, absolute)
        return any(p.startswith(f"{sub}/") for sub in self._index.submodules for p in paths)

    def _read(self, path: str) -> bytes | None:
        """A worktree file's bytes, or ``None`` if it is not a readable file in here."""
        try:
            real = (self.top / path).resolve(strict=True)
            real.relative_to(self._real_top)
            # Judged on the open file, which cannot turn into a pipe or outgrow the limit.
            with open(os.open(real, _READ_FLAGS), "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    return None
                data = file.read(_MAX_FILE_BYTES + 1)
            return data if len(data) <= _MAX_FILE_BYTES else None
        except (OSError, RuntimeError, ValueError):
            return None

    def _copy(self, path: str) -> _Copy:
        """Compare the worktree copy of ``path`` with the index.

        Hashed here instead of asking Git, which would run the path's filter.
        """
        if self._last_copy is None or self._last_copy[0] != path:
            self._last_copy = (path, self._compare_with_index(path))
        return self._last_copy[1]

    def _compare_with_index(self, path: str) -> _Copy:
        oid = self._index.blobs[path]
        data = self._read(path)
        if data is None:
            return _Copy(None)
        if _blob_id(data, oid) == oid:
            return _Copy(False, data)
        # Reads .gitattributes only.
        names = ("filter", "ident", "working-tree-encoding", "crlf", "text", "eol")
        out = self._git("check-attr", "-z", *names, "--", path)
        values = (out or "").split("\0")[2::3]
        if len(values) != len(names):
            return _Copy(None, data)
        *converters, text, eol = values
        if any(v not in ("unspecified", "unset") for v in converters):
            return _Copy(None, data)
        if self._converts_crlf(text, eol, data):
            data = data.replace(b"\r\n", b"\n")
        return _Copy(_blob_id(data, oid) != oid, data)

    def _converts_crlf(self, text: str, eol: str, data: bytes) -> bool:
        """Whether Git would store CRLF in ``data`` as LF."""
        if text == "unset":
            return False
        if text == "set" or (text == "unspecified" and eol in ("lf", "crlf")):
            return True
        if text != "auto" and not self._autocrlf:
            return False
        # Git guesses here, and leaves what looks binary alone.
        return b"\0" not in data and b"\r" not in data.replace(b"\r\n", b"")

    @cached_property
    def _autocrlf(self) -> bool:
        value = self._git("config", "--get", "core.autocrlf")
        # A key without a value reads as empty and means true.
        return value is not None and value.strip().lower() in (
            "",
            "true",
            "input",
            "yes",
            "on",
            "1",
        )

    # -- baselines --

    def _baseline_for(self, memory: MemoryText) -> _Baseline | None:
        """The commit the memory was written against, with its diff to the index.

        A ``git-head-<sha>`` tag names it. Without one it is the newest commit on
        this branch no later than the memory. A tag naming a commit that is not
        here is not replaced by a guess from the date.
        """
        tagged = [m[1] for m in map(_GIT_HEAD_TAG_RE.fullmatch, memory.tags) if m]
        for sha in tagged:
            if self._is_commit(sha):
                return self._load_baseline(sha)
        if tagged:
            raise _BaselineUnread("the tagged commit is not in this repository")
        written = _utc(memory.written_at)
        if self._history is not None:
            commit = self._history.newest_until(written)
        else:
            out = self._git("rev-list", "-1", f"--before={int(written.timestamp())}", "HEAD")
            if out is None:
                raise _BaselineUnread("git rev-list failed")
            commit = out.strip() or None
        return self._load_baseline(commit) if commit else None

    def _is_commit(self, sha: str) -> bool:
        if sha not in self._commits:
            found = self._git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
            self._commits[sha] = found is not None
        return self._commits[sha]

    def _load_baseline(self, commit: str) -> _Baseline:
        if commit not in self._baselines:
            out = self._git(
                "diff-index",
                *_DIFF_FLAGS,
                "--cached",
                "--no-renames",
                "--name-status",
                "-z",
                commit,
                "--",
            )
            if out is None:
                self._baselines[commit] = None
            else:
                base = _Baseline(commit, self._history.when(commit) if self._history else None)
                for status, path, _ in _name_status(out):
                    kind = {"A": base.added, "D": base.deleted}.get(status, base.modified)
                    kind.add(path)
                self._baselines[commit] = base
        found = self._baselines[commit]
        if found is None:
            raise _BaselineUnread("git diff-index failed")
        return found

    # -- resolving a cited path --

    def _resolve(self, cited: str, base: _Baseline | None, absolute: bool) -> list[str]:
        """The files ``cited`` named at the baseline, or names now without one.

        An exact path wins, first under the project root and then under the
        worktree's top. Otherwise a citation may drop leading directories, as
        notes in a monorepo do, so it matches any path that ends with it. An
        absolute path names one file only.
        """
        index = self._index
        added = base.added if base else set()
        deleted = base.deleted if base else set()
        for exact in self._exact(cited, absolute):
            if exact in deleted or (exact in index.blobs and exact not in added):
                return [exact]
        if absolute:
            return []
        name, tail = _name(cited), f"/{cited}"
        pool = {p for p in index.by_name.get(name, ()) if p not in added}
        pool.update(p for p in deleted if _name(p) == name)
        return sorted(p for p in pool if p.endswith(tail))

    def _exact(self, cited: str, absolute: bool) -> list[str]:
        return [cited] if absolute else list(dict.fromkeys((self._prefix + cited, cited)))

    def _relative(self, cited: str) -> str | None:
        """``cited`` relative to the worktree, or ``None`` for a path outside it."""
        if not _is_absolute(cited):
            return cited
        for top in dict.fromkeys((self.top, self._real_top)):
            try:
                return Path(cited).relative_to(top).as_posix()
            except ValueError:
                continue
        return None

    def _candidates(self, path: str, base: _Baseline | None, absolute: bool) -> list[str]:
        found = self._resolve(path, base, absolute)
        if not found and base is not None:
            # Not in the baseline commit: a file the memory's own session had
            # written and not yet committed.
            found = self._resolve(path, None, absolute)
        if not found:
            found = [p for p in self._exact(path, absolute) if self._place(p) != "missing"][:1]
        return found

    # -- history --

    @cached_property
    def _history(self) -> _History | None:
        """Every commit on this branch with the paths it touched.

        One walk without a pathspec: Git answers that several times faster than
        a walk filtered by many patterns, and it serves every question below.
        Merge commits list no paths, so a change made only in a merge is not here.
        """
        try:
            out = self._git(
                "log",
                *_DIFF_FLAGS,
                "--topo-order",
                "--no-renames",
                "--name-status",
                "-z",
                "--format=%x01%H %ct",
                "HEAD",
                "--",
            )
        except _LimitReached:
            out = None
        if out is None:
            self.history_read = False
            return None
        history = _History()
        parts = iter(_fields(out))
        for part in parts:
            part = part.lstrip("\n")
            if part.startswith("\x01"):
                sha, _, seconds = part[1:].partition(" ")
                commit = _Commit(sha, datetime.fromtimestamp(int(seconds), timezone.utc))
                history.commits.append(commit)
            elif part:
                path = next(parts, "")
                history.touched.setdefault(path, commit)
                if part == "A":
                    history.additions.setdefault(path, []).append(commit)
                elif part == "D":
                    history.deletions.setdefault(path, []).append(commit)
        for path in history.deletions:
            history.deleted_by_name.setdefault(_name(path), []).append(path)
        return history

    def _only_deletion(self, path: str, after: str) -> tuple[bool, _Commit | None]:
        """Whether the fate of ``path`` after ``after`` is clear, and what deleted it.

        It is not clear once the name came back or was deleted twice, by a
        revert, on another branch or for an unrelated file, or once a commit
        copied the file while changing it, which is also how a rename looks
        when the same commit gives the old name to a new file.
        """
        if self._history is None or self._copied is None:
            return False, None
        additions = self._history.additions.get(path, [])
        deletions = self._history.deletions.get(path, [])
        copies = self._copied.get(path, frozenset())
        if not additions and not deletions and not copies:
            return True, None
        if after not in self._later:
            out = self._git("rev-list", f"{after}..HEAD")
            self._later[after] = None if out is None else frozenset(out.split())
        later = self._later[after]
        if later is None or any(c.sha in later for c in additions) or copies & later:
            return False, None
        deleted = [c for c in deletions if c.sha in later]
        return len(deleted) <= 1, deleted[0] if deleted else None

    @cached_property
    def _copied(self) -> dict[str, frozenset[str]] | None:
        """The commits in which each path was changed and also copied to a new one.

        A second walk, because ``_history`` needs renames as deletions. A path
        that the same commit also renamed is gone from there, not used again.
        Merges are left out: next to its other parent, a merge repeats copies
        made long before it.
        """
        try:
            out = self._git(
                "log",
                *_DIFF_FLAGS,
                "-C",
                "--diff-filter=CR",
                "--name-status",
                "-z",
                "--format=%x01%H",
                "HEAD",
                "--",
            )
        except _LimitReached:
            out = None
        if out is None:
            self.history_read = False
            return None
        copied: dict[str, set[str]] = {}
        renamed: set[tuple[str, str]] = set()
        sha = ""
        parts = iter(_fields(out))
        for part in parts:
            part = part.lstrip("\n")
            if part.startswith("\x01"):
                sha = part[1:]
            elif part:
                old = next(parts, "")
                if part[0] in "RC":
                    next(parts, "")
                if part[0] == "C":
                    copied.setdefault(old, set()).add(sha)
                elif part[0] == "R":
                    renamed.add((old, sha))
        return {
            path: frozenset(sha for sha in commits if (path, sha) not in renamed)
            for path, commits in copied.items()
        }

    def _renames_in(self, commit: str) -> dict[str, str] | None:
        if commit not in self._renames:
            out = self._git(
                "diff-tree",
                *_DIFF_FLAGS,
                "-r",
                "-M",
                "--name-status",
                "-z",
                "--no-commit-id",
                commit,
                "--",
            )
            self._renames[commit] = (
                None
                if out is None
                else {old: new for status, old, new in _name_status(out) if status == "R"}
            )
        return self._renames[commit]

    def _copied_since(self, base: str) -> frozenset[str] | None:
        """Files whose contents are now in another file as well or instead.

        One commit can rename a file and give its old name to a new one. The
        history then shows only an edit.
        """
        if base not in self._sources:
            out = self._git(
                "diff-index", *_DIFF_FLAGS, "--cached", "-C", "--name-status", "-z", base, "--"
            )
            self._sources[base] = (
                None
                if out is None
                else frozenset(old for status, old, _ in _name_status(out) if status in "RC")
            )
        return self._sources[base]

    def _trace(self, path: str, base: _Baseline) -> _Trace:
        """Follow a file that was in ``base`` and is missing now, rename by rename.

        Anything ambiguous on the way is unknown rather than guessed at.
        """
        moves, staged_deletes, _ = self._staged
        after = base.commit
        last: str | None = None
        for _ in range(_MAX_RENAME_HOPS):
            clear, deletion = self._only_deletion(path, after)
            if not clear:
                return _Trace("unknown")
            left_index = path in moves or path in staged_deletes
            if last and deletion is None and self._present(path):
                # Present, but no longer the file Git knew: the name was used again.
                return _Trace("unknown") if left_index else _Trace("moved", path, last)
            if deletion is not None:
                renames = self._renames_in(deletion.sha)
                if renames is None:
                    return _Trace("unknown")
                if path not in renames:
                    return _Trace("gone", path, deletion.sha)
                path, after, last = renames[path], deletion.sha, deletion.sha
            elif path in moves:
                new = moves[path]
                return _Trace("moved", new) if self._present(new) else _Trace("unknown")
            elif path in staged_deletes or path in self._index.blobs:
                return _Trace("gone", path)
            else:
                # Nothing on the branch says it: removed while resolving a merge.
                return _Trace("unknown")
        return _Trace("unknown")

    # -- contents --

    def _hunks_since(self, base: str, path: str) -> list[tuple[int, int, int]] | None:
        """``(old start, old count, new count)`` per hunk, or ``None`` if Git cannot say."""
        key = (base, path)
        if key not in self._hunks:
            out = self._git(
                "diff-index",
                *_DIFF_FLAGS,
                "--cached",
                "--no-renames",
                "--no-color",
                "-p",
                "-U0",
                "--inter-hunk-context=0",
                base,
                "--",
                f":(top,literal){path}",
            )
            hunks = [
                (int(m[1]), int(m[2] or 1), int(m[3] or 1)) for m in _HUNK_RE.finditer(out or "")
            ]
            # No hunk for a modified file: it is binary, or only its mode changed.
            self._hunks[key] = hunks or None
        return self._hunks[key]

    def _lines_in_worktree(self, path: str, start: int, end: int) -> tuple[int, int] | None:
        """Where lines of the index's copy are in an edited worktree copy.

        ``None`` if they were edited too. Raises ``_LinesUnknown`` if that cannot be told.
        """
        data = self._copy(path).data
        stored = self._git("cat-file", "blob", self._index.blobs[path])
        if data is None or stored is None:
            raise _LinesUnknown
        hunks, exact = _diff_hunks(os.fsencode(stored), data)
        lines = _lines_after(start, end, hunks)
        if lines is None and not exact:
            raise _LinesUnknown
        return lines

    def _lines_at(self, base: str, path: str) -> int | None:
        """How many lines ``path`` had in ``base``."""
        key = (base, path)
        if key not in self._line_counts:
            stored = self._git("cat-file", "blob", f"{base}:{path}")
            self._line_counts[key] = None if stored is None else _count_lines(os.fsencode(stored))
        return self._line_counts[key]

    def _last_commit_since(self, base: _Baseline, path: str) -> str | None:
        """The latest commit to touch ``path`` after ``base``, if one is known."""
        last = self._history.touched.get(path) if self._history else None
        if last is None or (base.when is not None and last.when <= base.when):
            return None
        return last.sha

    # -- verdicts --

    def check(self, memories: Sequence[MemoryText]) -> list[MemoryCheck | None]:
        """One result per memory, ``None`` for a memory that cites no file."""
        results: list[MemoryCheck | None] = []
        budget = MAX_CITATIONS
        for memory in memories:
            citations = extract_citations(memory.text)
            if not citations:
                results.append(None)
                continue
            base: _Baseline | None = None
            checked: list[CheckedCitation] = []
            try:
                if budget > 0:
                    base = self._baseline_for(memory)
                for citation in citations[:budget]:
                    checked.append(self._check_one(citation, memory, base))
            except _LimitReached:
                pass
            except _BaselineUnread:
                checked = [
                    CheckedCitation(c, "unverifiable", "the baseline commit could not be read")
                    for c in citations[:budget]
                ]
            budget -= len(checked)
            if len(checked) < len(citations):
                self.incomplete = True
                checked.extend(
                    CheckedCitation(c, "unverifiable", "not checked: the run reached its limit")
                    for c in citations[len(checked) :]
                )
            worst = min((c.status for c in checked), key=STATUS_ORDER.index)
            results.append(MemoryCheck(worst, base.commit if base else None, tuple(checked)))
        return results

    def _check_one(
        self, citation: Citation, memory: MemoryText, base: _Baseline | None
    ) -> CheckedCitation:
        def verdict(
            status: Status, detail: str, path: str | None = None, commit: str | None = None
        ) -> CheckedCitation:
            return CheckedCitation(citation, status, detail, path, commit)

        absolute = _is_absolute(citation.path)
        cited = self._relative(citation.path)
        if cited is None:
            return verdict("unverifiable", "outside this worktree")
        if self._in_submodule(cited, absolute):
            return verdict("unverifiable", "inside a submodule")
        candidates = self._candidates(cited, base, absolute)
        if len(candidates) > 1:
            return verdict("unverifiable", f"matches {len(candidates)} files; cite a longer path")
        if not candidates:
            return self._check_absent(citation, cited, absolute, memory)

        path = candidates[0]
        place = self._place(path)
        if place == "outside":
            return verdict("unverifiable", "outside this worktree")
        if path in self._index.links or (self.top / path).is_symlink():
            return verdict("unverifiable", "a symbolic link", path)
        if place == "missing":
            if path in self._index.skipped:
                return verdict("unverifiable", "not checked out (sparse checkout)", path)
            if base is None or path in base.added:
                return verdict("unverifiable", _NOT_AT_BASELINE)
            never = self._never_there(citation, path, base)
            if never is not None:
                return verdict("unverifiable", never)
            return self._traced(citation, self._trace(path, base))
        if path not in self._index.blobs:
            if base is not None and path in base.deleted:
                return verdict("unverifiable", "exists, no longer tracked by Git", path)
            unseen = self._not_in_untracked(citation, path)
            if unseen is not None:
                return verdict("unverifiable", unseen, path)
            return verdict("ok", "exists, not tracked by Git", path)

        if base is not None and path in base.modified:
            clear, deletion = self._only_deletion(path, base.commit)
            if not clear or deletion is not None:
                return verdict("unverifiable", "edited, and maybe not the same file any more", path)

        if citation.symbol:
            missing = self._check_symbol(citation, path, base)
            if missing is not None:
                return missing

        return self._check_contents(citation, path, base)

    def _python_mentions(self, data: bytes, symbol: str) -> bool | None:
        """Cached Python token/AST symbol check scoped to this verifier run."""
        if len(data) > _MAX_PYTHON_ANALYSIS_BYTES:
            return None
        if (
            not symbol
            or len(symbol) > _MAX_PY_SYMBOL_WORD_LEN
            or not _PY_WORD_RE.fullmatch(symbol)
            or symbol[0].isdigit()
        ):
            return None
        digest = hashlib.sha1(data, usedforsecurity=False).digest()
        if digest in self._py_symbol_cache:
            self._py_symbol_cache.move_to_end(digest)
            index = self._py_symbol_cache[digest]
            return None if index is None else index.mentions(symbol)

        digest_bytes = sys.getsizeof(digest)
        sentinel_total_bytes = _SINGLE_CACHE_ENTRY_DICT_BYTES + digest_bytes
        if sentinel_total_bytes > _MAX_PY_SYMBOL_CACHE_BYTES:
            return None

        max_index_bytes = _MAX_PY_SYMBOL_CACHE_BYTES - sentinel_total_bytes
        index = _build_python_symbol_index(data)
        if index is not None and index.retained_bytes > max_index_bytes:
            index = None
        entry_bytes = digest_bytes + (0 if index is None else index.retained_bytes)
        self._py_symbol_cache[digest] = index
        self._py_symbol_cache_bytes += entry_bytes
        while len(self._py_symbol_cache) > 1 and (
            len(self._py_symbol_cache) > _MAX_PY_SYMBOL_CACHE
            or sys.getsizeof(self._py_symbol_cache) + self._py_symbol_cache_bytes
            > _MAX_PY_SYMBOL_CACHE_BYTES
        ):
            evicted_key, evicted = self._py_symbol_cache.popitem(last=False)
            evicted_bytes = sys.getsizeof(evicted_key) + (
                0 if evicted is None else evicted.retained_bytes
            )
            self._py_symbol_cache_bytes = max(0, self._py_symbol_cache_bytes - evicted_bytes)
        if (
            sys.getsizeof(self._py_symbol_cache) + self._py_symbol_cache_bytes
            > _MAX_PY_SYMBOL_CACHE_BYTES
        ):
            # ``OrderedDict`` does not shrink its internal hash table on ``popitem``;
            # rebuild a compact 1-entry table so the new index or ``None`` sentinel
            # stays cached within ``_MAX_PY_SYMBOL_CACHE_BYTES``.
            self._py_symbol_cache = OrderedDict(((digest, index),))
            self._py_symbol_cache_bytes = entry_bytes
        return None if index is None else index.mentions(symbol)

    def _never_there(self, citation: Citation, path: str, base: _Baseline) -> str | None:
        """Why the baseline's ``path`` did not hold what is cited, or ``None`` if it did."""
        if citation.line is not None:
            count = self._lines_at(base.commit, path)
            if count is None:
                return "the cited lines could not be compared"
            if not _within(citation, count):
                return f"the file had {count} lines at the baseline"
        if citation.symbol:
            before = self._git("cat-file", "blob", f"{base.commit}:{path}")
            if before is None:
                return "its baseline could not be read"
            name = _last_name(citation.symbol)
            before_bytes = os.fsencode(before)
            py_verdict = (
                self._python_mentions(before_bytes, name) if _is_python_path(path) else None
            )
            mentioned = _regex_mentions(before_bytes, name) if py_verdict is None else py_verdict
            if not mentioned:
                return f"{path} never mentioned {name}"
        return None

    def _not_in_untracked(self, citation: Citation, path: str) -> str | None:
        """Why a file Git does not track does not hold what is cited, or ``None``."""
        if citation.line is None and not citation.symbol:
            return None
        data = self._read(path)
        if data is None or (citation.symbol and b"\0" in data):
            return "not tracked by Git, and it cannot be read as text"
        if citation.line is not None and not _within(citation, _count_lines(data)):
            return f"not tracked by Git; the file has {_count_lines(data)} lines"
        if citation.symbol:
            name = _last_name(citation.symbol)
            py_verdict = self._python_mentions(data, name) if _is_python_path(path) else None
            mentioned = _regex_mentions(data, name) if py_verdict is None else py_verdict
            if not mentioned:
                return f"not tracked by Git; {path} does not mention {name}"
        return None

    def _check_contents(
        self, citation: Citation, path: str, base: _Baseline | None
    ) -> CheckedCitation:
        """The verdict on a tracked file that is here: edited since the baseline or not."""

        def verdict(status: Status, detail: str, commit: str | None = None) -> CheckedCitation:
            return CheckedCitation(citation, status, detail, path, commit)

        copy = self._copy(path)
        edited = copy.edited
        known = base is not None and path not in base.added
        committed = base is not None and path in base.modified
        if not known or citation.line is None:
            if citation.line is not None and copy.data is not None:
                count = _count_lines(copy.data)
                if not _within(citation, count):
                    return verdict("unverifiable", f"the file has {count} lines")
            if edited:
                return verdict("changed", "edited in the worktree (not committed)")
            if base is not None and committed:
                return self._edited_since(citation, path, base, "edited since")
            if edited is None:
                return verdict("unverifiable", _NOT_COMPARED)
            if base is None:
                return verdict("ok", "exists; no baseline commit to compare with")
            return verdict("ok", "exists; added after the baseline" if not known else "unchanged")

        assert base is not None  # nosec B101
        start, end = citation.line, citation.end_line or citation.line
        lines = (start, end)
        baseline_count = self._lines_at(base.commit, path)
        if baseline_count is None:
            return verdict("unverifiable", "the cited lines could not be compared")
        if not _within(citation, baseline_count):
            return verdict("unverifiable", f"the file had {baseline_count} lines at the baseline")
        if committed:
            hunks = self._hunks_since(base.commit, path)
            if hunks is None:
                return verdict(
                    "unverifiable", "edited since; the cited lines could not be compared"
                )
            committed_lines = _lines_after(start, end, hunks)
            if committed_lines is None:
                return self._edited_since(citation, path, base, "the cited lines were edited")
            lines = committed_lines
        if edited is None:
            return verdict("unverifiable", _NOT_COMPARED)
        if edited:
            try:
                worktree_lines = self._lines_in_worktree(path, *lines)
            except _LinesUnknown:
                what = "edited in the worktree; the cited lines could not be compared"
                return verdict("unverifiable", what)
            if worktree_lines is None:
                return verdict("changed", "the cited lines were edited in the worktree")
            lines = worktree_lines
        if not committed and not edited:
            return verdict("ok", "unchanged")
        if lines == (start, end):
            return verdict("ok", "the file changed, the cited lines did not")
        at = str(lines[0]) + (f"-{lines[1]}" if end != start else "")
        return verdict("ok", f"the cited lines are unchanged, now at {path}:{at}")

    def _edited_since(
        self, citation: Citation, path: str, base: _Baseline, what: str
    ) -> CheckedCitation:
        commit = self._last_commit_since(base, path)
        if commit is None and path in self._staged[2]:
            what += " (not committed)"
        return CheckedCitation(citation, "changed", what, path, commit)

    def _traced(self, citation: Citation, trace: _Trace) -> CheckedCitation:
        if trace.status == "moved":
            return CheckedCitation(citation, "moved", f"now {trace.path}", trace.path, trace.commit)
        if trace.status == "gone":
            when = "was deleted" if trace.commit else "is missing (not committed)"
            return CheckedCitation(citation, "gone", f"{trace.path} {when}", None, trace.commit)
        return CheckedCitation(
            citation, "unverifiable", "no longer here; what removed it is unknown"
        )

    def _check_symbol(
        self, citation: Citation, path: str, base: _Baseline | None
    ) -> CheckedCitation | None:
        """The verdict when the file does not mention the cited name, else ``None``."""

        def unknown(detail: str) -> CheckedCitation:
            return CheckedCitation(citation, "unverifiable", detail, path)

        name = _last_name(citation.symbol or "")
        copy = self._copy(path)
        if copy.data is None or b"\0" in copy.data:
            return unknown("the file cannot be read as text")
        is_py = _is_python_path(path)
        live_regex = _regex_mentions(copy.data, name)
        live_py = self._python_mentions(copy.data, name) if is_py else None
        if not is_py:
            if live_regex:
                return None
        elif live_py is True or (live_py is None and live_regex):
            return None
        if copy.edited is None:
            return unknown(_NOT_COMPARED)
        if base is None or path in base.added:
            return unknown(f"{path} does not mention {name}; no baseline to compare with")
        before = self._git("cat-file", "blob", f"{base.commit}:{path}")
        if before is None:
            return unknown(f"{path} does not mention {name}; its baseline could not be read")
        before_bytes = os.fsencode(before)
        if is_py:
            base_py = self._python_mentions(before_bytes, name) if live_py is not None else None
            if live_py is not None and base_py is not None:
                # Both blobs fit the Python analysis budget and parsed cleanly;
                # live_py is False here.
                mentioned_before = base_py
            else:
                # Either side exceeded the Python analysis size budget or failed
                # parsing — compare BOTH blobs symmetrically with word-boundary regex.
                if live_regex:
                    return None
                mentioned_before = _regex_mentions(before_bytes, name)
        else:
            mentioned_before = _regex_mentions(before_bytes, name)
        if not mentioned_before:
            return unknown(f"{path} never mentioned {name}")
        sources = self._copied_since(base.commit)
        if sources is None or path in sources:
            return unknown(f"{path} no longer mentions {name}; its contents may have moved")
        commit = None if copy.edited else self._last_commit_since(base, path)
        return CheckedCitation(
            citation, "symbol_gone", f"{path} no longer mentions {name}", path, commit
        )

    def _check_absent(
        self, citation: Citation, cited: str, absolute: bool, memory: MemoryText
    ) -> CheckedCitation:
        """A path that is neither here now nor at the baseline. Never stale, only explained."""

        def unknown(detail: str, commit: str | None = None) -> CheckedCitation:
            return CheckedCitation(citation, "unverifiable", detail, None, commit)

        history = self._history
        if history is None:
            return unknown("not here; history was not read")
        deletions = [
            deletion
            for path in history.deleted_by_name.get(_name(cited), ())
            if path == cited or (not absolute and path.endswith(f"/{cited}"))
            for deletion in history.deletions[path]
        ]
        if not deletions:
            known = "in the history this shallow clone has" if self.shallow else "in this branch"
            return unknown(f"never {known}")
        last = max(deletions, key=lambda c: c.when)
        if last.when <= _utc(memory.written_at):
            return unknown("already gone when the memory was written", last.sha)
        return unknown(_NOT_AT_BASELINE)


_NOT_AT_BASELINE = "not in Git yet when the memory was written, and not here now"
_NOT_COMPARED = "the worktree copy could not be compared; Git converts it or it cannot be read"
#: Without waiting for a writer when the path is a pipe.
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", re.MULTILINE)


def _lines_after(start: int, end: int, hunks: list[tuple[int, int, int]]) -> tuple[int, int] | None:
    """Where lines ``start`` to ``end`` are after the edits, ``None`` if they were edited."""
    shift = 0
    for old_start, old_count, new_count in hunks:
        if old_count == 0:
            # Inserted after ``old_start``: inside the range only if both sides are cited.
            if start <= old_start < end:
                return None
        elif old_start <= end and start <= old_start + old_count - 1:
            return None
        if old_start < start:
            shift += new_count - old_count
    return start + shift, end + shift


def _count_lines(data: bytes) -> int:
    return data.count(b"\n") + (0 if not data or data.endswith(b"\n") else 1)


def _within(citation: Citation, count: int) -> bool:
    first = citation.line or 0
    return 1 <= first and (citation.end_line or first) <= count


def _diff_hunks(before: bytes, after: bytes) -> tuple[list[tuple[int, int, int]], bool]:
    """Hunks as ``git diff -U0`` numbers them, and whether they are exact.

    A large edit comes back as one hunk around everything from the first to the
    last changed line, so lines inside it may be unchanged.
    """
    if b"\0" in before or b"\0" in after:
        raise _LinesUnknown
    old, new = before.split(b"\n"), after.split(b"\n")
    head = 0
    while head < min(len(old), len(new)) and old[head] == new[head]:
        head += 1
    tail = 0
    while tail < min(len(old), len(new)) - head and old[-1 - tail] == new[-1 - tail]:
        tail += 1
    old, new = old[head : len(old) - tail], new[head : len(new) - tail]
    if len(old) + len(new) > _MAX_DIFF_LINES:
        return [(head + (1 if old else 0), len(old), len(new))], False
    blocks = difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
    hunks = [
        # An insertion is numbered by the line before it.
        (head + i1 + (1 if i2 > i1 else 0), i2 - i1, j2 - j1)
        for tag, i1, i2, j1, j2 in blocks
        if tag != "equal"
    ]
    return hunks, True


def _fields(out: str) -> list[str]:
    return [part for part in out.split("\0") if part]


def _name_status(out: str) -> list[tuple[str, str, str]]:
    """``(status letter, path, new path)`` from ``--name-status -z``."""
    parts = iter(_fields(out))
    rows = []
    for status in parts:
        old = next(parts, "")
        new = next(parts, "") if status[0] in "RC" else old
        rows.append((status[0], old, new))
    return rows


def _is_absolute(cited: str) -> bool:
    return re.match(r"/|[A-Za-z]:/", cited) is not None


def _is_own_directory(path: Path) -> bool:
    """Whether ``path`` is a directory with no symlink on the way to it."""
    try:
        return path.is_dir() and path.resolve() == path
    except (OSError, RuntimeError):
        return False


def _subcommand(args: tuple[str, ...]) -> str:
    """What an error calls the command: not an option before it, which can hold a path."""
    return next((arg for arg in args if not arg.startswith("-")), "")


def _below(path: Path, top: Path) -> str | None:
    """``path`` relative to ``top``: ``""`` for ``top`` itself, ``None`` outside it."""
    try:
        below = path.resolve().relative_to(top.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return None
    return "" if below == "." else below


def _last_name(symbol: str) -> str:
    return re.split(r"::|\.", symbol)[-1]


def _name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _blob_id(data: bytes, like: str) -> str:
    """Git's id for a blob, in the hash the repository uses."""
    content = b"blob %d\0" % len(data) + data
    if len(like) == 64:
        return hashlib.sha256(content).hexdigest()
    return hashlib.sha1(content, usedforsecurity=False).hexdigest()


_PYTHON_SOURCE_SUFFIXES = (".py", ".pyi")
_MAX_PYTHON_ANALYSIS_BYTES = 1 * 1024 * 1024
_MAX_PY_SYMBOL_CACHE = 256
_MAX_PY_SYMBOL_CACHE_BYTES = 2 * 1024 * 1024
_SAMPLE_SHA1_DIGEST = b"\x00" * 20
_SINGLE_CACHE_ENTRY_DICT_BYTES = sys.getsizeof(OrderedDict(((_SAMPLE_SHA1_DIGEST, None),)))
_SINGLE_CACHE_SENTINEL_BYTES = _SINGLE_CACHE_ENTRY_DICT_BYTES + sys.getsizeof(_SAMPLE_SHA1_DIGEST)
_MAX_PY_SYMBOL_WORD_LEN = 256
_PY_WORD_RE = re.compile(r"\w+")
_INTERPOLATED_STRING_MIDDLES: frozenset[int] = frozenset(
    tok_type
    for name in ("FSTRING_MIDDLE", "TSTRING_MIDDLE")
    if (tok_type := getattr(tokenize, name, None)) is not None
)


@dataclass(frozen=True, slots=True)
class _PythonSymbolIndex:
    """Compact per-blob index of Python ``NAME`` tokens and non-docstring word tokens."""

    words: frozenset[str]
    retained_bytes: int

    def mentions(self, symbol: str) -> bool:
        return bool(symbol) and symbol in self.words


def _is_python_path(path: str) -> bool:
    return path.lower().endswith(_PYTHON_SOURCE_SUFFIXES)


def _regex_mentions(data: bytes, symbol: str) -> bool:
    text = data.decode("utf-8-sig", errors="replace")
    return re.search(rf"(?<!\w){re.escape(symbol)}(?!\w)", text) is not None


def _utf8_col_to_char_col(line: str, byte_col: int) -> int:
    """Convert an ``ast`` UTF-8 byte column on *line* to a ``tokenize`` char column."""
    if byte_col <= 0 or line.isascii():
        return byte_col
    raw = line.encode("utf-8")
    if byte_col >= len(raw):
        return len(line)
    return len(raw[:byte_col].decode("utf-8", errors="replace"))


def _python_docstring_spans(
    tree: ast.AST, lines: list[str]
) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """Return ``(start_pos, end_pos)`` char-column spans of AST docstring literals."""
    spans: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.body or not isinstance(node.body[0], ast.Expr):
            continue
        val = node.body[0].value
        if (
            isinstance(val, ast.Constant)
            and isinstance(val.value, str)
            and val.lineno is not None
            and val.col_offset is not None
            and val.end_lineno is not None
            and val.end_col_offset is not None
            and 1 <= val.lineno <= len(lines)
            and 1 <= val.end_lineno <= len(lines)
        ):
            start_pos = (
                val.lineno,
                _utf8_col_to_char_col(lines[val.lineno - 1], val.col_offset),
            )
            end_pos = (
                val.end_lineno,
                _utf8_col_to_char_col(lines[val.end_lineno - 1], val.end_col_offset),
            )
            spans.append((start_pos, end_pos))
    spans.sort()
    return spans


def _strip_python_string_quotes(raw_token: str) -> str:
    """Strip string prefixes (``r``, ``b``, ``u``) and quotes from a ``STRING`` token."""
    quote_positions = [idx for ch in ("'", '"') if (idx := raw_token.find(ch)) != -1]
    if not quote_positions:
        return raw_token
    q_idx = min(quote_positions)
    q_char = raw_token[q_idx]
    quote = q_char * 3 if raw_token.startswith(q_char * 3, q_idx) else q_char
    if len(raw_token) >= q_idx + 2 * len(quote) and raw_token.endswith(quote):
        return raw_token[q_idx + len(quote) : len(raw_token) - len(quote)]
    return raw_token[q_idx:]


def _build_python_symbol_index(data: bytes) -> _PythonSymbolIndex | None:
    """Stream-tokenize and AST-scan *data* into a compact :class:`_PythonSymbolIndex`.

    Returns ``None`` when *data* exceeds ``_MAX_PYTHON_ANALYSIS_BYTES``, when the
    resulting index would exceed ``_MAX_PY_SYMBOL_CACHE_BYTES``, or when parsing
    or tokenization fails so callers fall back symmetrically to word-boundary regex.
    """
    if len(data) > _MAX_PYTHON_ANALYSIS_BYTES:
        return None
    max_retained_bytes = _MAX_PY_SYMBOL_CACHE_BYTES - _SINGLE_CACHE_SENTINEL_BYTES
    if max_retained_bytes <= 0:
        return None
    normalized = (
        data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    )

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(normalized)
    except (
        SyntaxError,
        IndentationError,
        ValueError,
        RecursionError,
        MemoryError,
    ):
        return None

    # Split on ``\n`` only (newlines were normalized above): ``str.splitlines``
    # also breaks on ``\f``, ``\v`` and Unicode line separators that ``ast``
    # keeps on the same line, which would shift docstring column lookups.
    lines = normalized.split("\n")
    doc_spans = _python_docstring_spans(tree, lines)
    del tree, lines

    words: set[str] = set()
    words_str_bytes = 0
    doc_idx = 0
    num_docs = len(doc_spans)

    def _add_word(word: str) -> bool:
        nonlocal words_str_bytes
        if word not in words:
            words.add(word)
            words_str_bytes += sys.getsizeof(word)
            if words_str_bytes > max_retained_bytes:
                return False
        return True

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            token_stream = tokenize.generate_tokens(io.StringIO(normalized).readline)
            for tok in token_stream:
                ttype = tok.type
                if ttype == tokenize.COMMENT:
                    continue
                if ttype == tokenize.NAME:
                    if len(tok.string) <= _MAX_PY_SYMBOL_WORD_LEN and not _add_word(tok.string):
                        return None
                    continue
                if ttype == tokenize.STRING:
                    while doc_idx < num_docs and doc_spans[doc_idx][1] < tok.end:
                        doc_idx += 1
                    if (
                        doc_idx < num_docs
                        and doc_spans[doc_idx][0] <= tok.start
                        and tok.end <= doc_spans[doc_idx][1]
                    ):
                        continue
                    stripped = _strip_python_string_quotes(tok.string)
                    if stripped:
                        for match in _PY_WORD_RE.finditer(stripped):
                            word = match.group(0)
                            if (
                                len(word) <= _MAX_PY_SYMBOL_WORD_LEN
                                and not word[0].isdigit()
                                and not _add_word(word)
                            ):
                                return None
                    continue
                if ttype in _INTERPOLATED_STRING_MIDDLES and tok.string:
                    for match in _PY_WORD_RE.finditer(tok.string):
                        word = match.group(0)
                        if (
                            len(word) <= _MAX_PY_SYMBOL_WORD_LEN
                            and not word[0].isdigit()
                            and not _add_word(word)
                        ):
                            return None
    except (
        SyntaxError,
        IndentationError,
        tokenize.TokenError,
        ValueError,
        RecursionError,
        MemoryError,
    ):
        return None

    frozen_words = frozenset(words)
    words_bytes = sys.getsizeof(frozen_words) + words_str_bytes
    probe = _PythonSymbolIndex(frozen_words, 0)
    retained_bytes = sys.getsizeof(probe) + words_bytes
    if retained_bytes > max_retained_bytes:
        return None
    return _PythonSymbolIndex(frozen_words, retained_bytes)


def _try_python_mentions(data: bytes, symbol: str) -> bool | None:
    """Check whether *data* mentions *symbol* outside ``#`` comments and AST docstrings."""
    if (
        not symbol
        or len(symbol) > _MAX_PY_SYMBOL_WORD_LEN
        or not _PY_WORD_RE.fullmatch(symbol)
        or symbol[0].isdigit()
    ):
        return None
    index = _build_python_symbol_index(data)
    return None if index is None else index.mentions(symbol)


def _mentions(data: bytes, symbol: str, *, path: str = "") -> bool:
    if path and _is_python_path(path):
        py_verdict = _try_python_mentions(data, symbol)
        if py_verdict is not None:
            return py_verdict
    return _regex_mentions(data, symbol)


def _utc(when: datetime) -> datetime:
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
