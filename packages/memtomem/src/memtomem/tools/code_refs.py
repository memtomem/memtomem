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

import hashlib
import os
import re
import shutil
import subprocess  # nosec B404
import threading
import time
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
    #: Every commit to delete each path, and the last to touch it.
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


class CodeVerifier:
    """Checks citations against one worktree. Build one per run: it caches Git's answers."""

    def __init__(self, root: Path, *, max_seconds: float = MAX_SECONDS) -> None:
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
        try:
            prefix = root.resolve().relative_to(self._real_top).as_posix()
        except ValueError:
            prefix = "."
        self._prefix = "" if prefix == "." else f"{prefix}/"
        #: False when the branch was too long to walk within the limits.
        self.history_read = True
        #: True when a limit left some citations unchecked.
        self.incomplete = False

        self._baselines: dict[str, _Baseline | None] = {}
        self._commits: dict[str, bool] = {}
        self._later: dict[str, frozenset[str] | None] = {}
        self._renames: dict[str, dict[str, str] | None] = {}
        self._hunks: dict[tuple[str, str], list[tuple[int, int, int]] | None] = {}
        self._edited: dict[str, bool | None] = {}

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
            raise _LimitReached(f"git {args[0]} took too long")
        if len(out) > _MAX_GIT_OUTPUT_BYTES:
            raise _LimitReached(f"git {args[0]} returned too much")
        return os.fsdecode(out) if process.returncode == 0 else None

    def _must(self, *args: str) -> str:
        out = self._git(*args)
        if out is None:
            raise GitCheckError(f"git {args[0]} failed; is {self._cwd} inside a Git worktree?")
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

    def _in_submodule(self, cited: str) -> bool:
        paths = (self._prefix + cited, cited)
        return any(p.startswith(f"{sub}/") for sub in self._index.submodules for p in paths)

    def _read(self, path: str) -> bytes | None:
        """A worktree file's bytes, or ``None`` if it is not a readable file in here."""
        try:
            real = (self.top / path).resolve(strict=True)
            real.relative_to(self._real_top)
            if not real.is_file() or real.stat().st_size > _MAX_FILE_BYTES:
                return None
            return real.read_bytes()
        except (OSError, RuntimeError, ValueError):
            return None

    def _is_edited(self, path: str) -> bool | None:
        """Whether the worktree copy differs from the index, ``None`` if that is not known.

        Hashed here instead of asking Git, which would run the path's filter.
        """
        if path not in self._edited:
            self._edited[path] = self._compare_with_index(path)
        return self._edited[path]

    def _compare_with_index(self, path: str) -> bool | None:
        oid = self._index.blobs.get(path)
        if oid is None or path in self._index.links:
            return None
        data = self._read(path)
        if data is None:
            return None
        if oid in (_blob_id(data, oid), _blob_id(data.replace(b"\r\n", b"\n"), oid)):
            return False
        # Reads .gitattributes only. A converted file never matches its blob.
        attributes = self._git(
            "check-attr", "-z", "filter", "ident", "working-tree-encoding", "--", path
        )
        values = (attributes or "").split("\0")[2::3]
        if len(values) != 3 or any(v not in ("unspecified", "unset") for v in values):
            return None
        return True

    # -- baselines --

    def _baseline_for(self, memory: MemoryText) -> _Baseline | None:
        """The commit the memory was written against, with its diff to the index.

        A ``git-head-<sha>`` tag names it. Otherwise it is the newest commit on
        this branch no later than the memory.
        """
        for tag in memory.tags:
            m = _GIT_HEAD_TAG_RE.fullmatch(tag)
            if m and self._is_commit(m[1]):
                return self._load_baseline(m[1])
        written = _utc(memory.written_at)
        if self._history is not None:
            commit = self._history.newest_until(written)
        else:
            out = self._git("rev-list", "-1", f"--before={int(written.timestamp())}", "HEAD")
            commit = (out or "").strip() or None
        return self._load_baseline(commit) if commit else None

    def _is_commit(self, sha: str) -> bool:
        if sha not in self._commits:
            found = self._git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
            self._commits[sha] = found is not None
        return self._commits[sha]

    def _load_baseline(self, commit: str) -> _Baseline | None:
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
        return self._baselines[commit]

    # -- resolving a cited path --

    def _resolve(self, cited: str, base: _Baseline | None) -> list[str]:
        """The files ``cited`` named at the baseline, or names now without one.

        An exact path wins, first under the project root and then under the
        worktree's top. Otherwise a citation may drop leading directories, as
        notes in a monorepo do, so it matches any path that ends with it.
        """
        index = self._index
        added = base.added if base else set()
        deleted = base.deleted if base else set()
        for exact in dict.fromkeys((self._prefix + cited, cited)):
            if exact in deleted or (exact in index.blobs and exact not in added):
                return [exact]
        name, tail = _name(cited), f"/{cited}"
        pool = {p for p in index.by_name.get(name, ()) if p not in added}
        pool.update(p for p in deleted if _name(p) == name)
        return sorted(p for p in pool if p.endswith(tail))

    def _relative(self, cited: str) -> str | None:
        """``cited`` relative to the worktree, or ``None`` for a path outside it."""
        if not re.match(r"/|[A-Za-z]:/", cited):
            return cited
        for top in dict.fromkeys((self.top, self._real_top)):
            try:
                return Path(cited).relative_to(top).as_posix()
            except ValueError:
                continue
        return None

    def _candidates(self, path: str, base: _Baseline | None) -> list[str]:
        found = self._resolve(path, base)
        if not found and base is not None:
            # Not in the baseline commit: a file the memory's own session had
            # written and not yet committed.
            found = self._resolve(path, None)
        if not found:
            exact = dict.fromkeys((self._prefix + path, path))
            found = [p for p in exact if self._place(p) != "missing"][:1]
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
                if part == "D":
                    history.deletions.setdefault(path, []).append(commit)
        for path in history.deletions:
            history.deleted_by_name.setdefault(_name(path), []).append(path)
        return history

    def _first_deletion(self, path: str, after: str) -> _Commit | None:
        """The first commit after ``after`` to delete ``path``.

        The first, not the last: a later file may have reused the name.
        """
        deletions = self._history.deletions.get(path) if self._history else None
        if not deletions:
            return None
        if after not in self._later:
            out = self._git("rev-list", f"{after}..HEAD")
            self._later[after] = None if out is None else frozenset(out.split())
        later = self._later[after]
        return next((c for c in reversed(deletions) if c.sha in later), None) if later else None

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

    def _trace(self, path: str, deletion: _Commit | None) -> _Trace:
        """Follow a missing file from the commit that removed it, rename by rename."""
        moves, staged_deletes, _ = self._staged
        last: str | None = None
        for _ in range(_MAX_RENAME_HOPS):
            if deletion is not None:
                renames = self._renames_in(deletion.sha)
                if renames is None:
                    return _Trace("unknown")
                last = deletion.sha
                new = renames.get(path)
                if new is None:
                    return _Trace("gone", path, last)
            elif path in moves:
                last, new = None, moves[path]
            elif path in staged_deletes or path in self._index.blobs:
                return _Trace("gone", path)
            else:
                # Nothing on the branch says it: removed while resolving a merge.
                return _Trace("unknown")
            if self._present(new):
                return _Trace("moved", new, last)
            path = new
            deletion = self._first_deletion(path, last) if last else None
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

        cited = self._relative(citation.path)
        if cited is None:
            return verdict("unverifiable", "outside this worktree")
        if self._in_submodule(cited):
            return verdict("unverifiable", "inside a submodule")
        candidates = self._candidates(cited, base)
        if len(candidates) > 1:
            return verdict("unverifiable", f"matches {len(candidates)} files; cite a longer path")
        if not candidates:
            return self._check_absent(citation, cited, memory)

        path = candidates[0]
        place = self._place(path)
        if place == "outside":
            return verdict("unverifiable", "outside this worktree")
        if place == "missing":
            if path in self._index.skipped:
                return verdict("unverifiable", "not checked out (sparse checkout)", path)
            deletion = self._first_deletion(path, base.commit) if base else None
            return self._traced(citation, self._trace(path, deletion))
        if path not in self._index.blobs:
            return verdict("ok", "exists, not tracked by Git", path)

        if citation.symbol:
            missing = self._check_symbol(citation, path, base)
            if missing is not None:
                return missing

        edited = self._is_edited(path)
        if edited:
            return verdict("changed", "edited in the worktree (not committed)", path)
        if base is None:
            return verdict("ok", "exists; no baseline commit to compare with", path)
        if path in base.added:
            return verdict("ok", "exists; added after the baseline", path)
        note = "" if edited is False else "; the worktree copy was not compared"
        if path not in base.modified:
            return verdict("ok", f"unchanged{note}", path)

        what = "edited since"
        if citation.line is not None:
            hunks = self._hunks_since(base.commit, path)
            if hunks is None:
                what = "edited since; the cited lines could not be compared"
            else:
                kept = _lines_kept(citation, hunks, path)
                if kept is not None:
                    return verdict("ok", f"{kept}{note}", path)
                what = "the cited lines were edited"
        commit = self._last_commit_since(base, path)
        if commit is None and path in self._staged[2]:
            what += " (not committed)"
        return verdict("changed", what, path, commit)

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

        name = re.split(r"::|\.", citation.symbol or "")[-1]
        data = self._read(path)
        if data is None:
            return unknown("the file cannot be read as text")
        if _mentions(data, name):
            return None
        if base is None or path in base.added:
            return unknown(f"{path} does not mention {name}; no baseline to compare with")
        before = self._git("cat-file", "blob", f"{base.commit}:{path}")
        if before is None:
            return unknown(f"{path} does not mention {name}; its baseline could not be read")
        if not _mentions(os.fsencode(before), name):
            return unknown(f"{path} never mentioned {name}")
        commit = None if self._is_edited(path) else self._last_commit_since(base, path)
        return CheckedCitation(
            citation, "symbol_gone", f"{path} no longer mentions {name}", path, commit
        )

    def _check_absent(self, citation: Citation, cited: str, memory: MemoryText) -> CheckedCitation:
        """A path that is neither here now nor at the baseline."""
        history = self._history
        if history is None:
            return CheckedCitation(citation, "unverifiable", "not here; history was not read")
        deletions = [
            (deletion, path)
            for path in history.deleted_by_name.get(_name(cited), ())
            if path == cited or path.endswith(f"/{cited}")
            for deletion in history.deletions[path]
        ]
        if not deletions:
            known = "in the history this shallow clone has" if self.shallow else "in this branch"
            return CheckedCitation(citation, "unverifiable", f"never {known}")
        written = _utc(memory.written_at)
        after = [row for row in deletions if row[0].when > written]
        if not after:
            last = max(deletions, key=lambda row: row[0].when)[0]
            detail = "already gone when the memory was written"
            return CheckedCitation(citation, "unverifiable", detail, None, last.sha)
        deletion, path = min(after, key=lambda row: row[0].when)
        return self._traced(citation, self._trace(path, deletion))


_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", re.MULTILINE)


def _lines_kept(citation: Citation, hunks: list[tuple[int, int, int]], path: str) -> str | None:
    """What to say when the cited lines survived the edits, ``None`` when they did not."""
    start = citation.line or 1
    end = citation.end_line or start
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
    if shift == 0:
        return "the file changed, the cited lines did not"
    moved = str(start + shift) + (f"-{end + shift}" if end != start else "")
    return f"the cited lines are unchanged, now at {path}:{moved}"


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


def _name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _blob_id(data: bytes, like: str) -> str:
    """Git's id for a blob, in the hash the repository uses."""
    content = b"blob %d\0" % len(data) + data
    if len(like) == 64:
        return hashlib.sha256(content).hexdigest()
    return hashlib.sha1(content, usedforsecurity=False).hexdigest()


def _mentions(data: bytes, symbol: str) -> bool:
    text = data.decode("utf-8", errors="replace")
    return re.search(rf"(?<!\w){re.escape(symbol)}(?!\w)", text) is not None


def _utc(when: datetime) -> datetime:
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
