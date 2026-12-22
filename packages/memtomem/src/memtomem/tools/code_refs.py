"""Check the code a memory cites against the live Git worktree (ADR-0049).

A memory that says "the retry lives in ``src/net/client.py``" was true when it
was written. This module answers whether the file it names is still there, and
if not, what happened to it. It is deterministic and read-only: it parses
citations out of the text, asks ``git`` about them, and never judges the prose.

The answer is relative to a *baseline*, the commit the memory was written
against. Without one, "missing" cannot be told apart from "was never here": a
note may cite another repository, propose a file, or record a deletion. Those
are ``unverifiable``, never ``gone``.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess  # nosec B404
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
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

_GIT_TIMEOUT_S = 30
_MAX_RENAME_HOPS = 10
_MAX_SYMBOL_FILE_BYTES = 2 * 1024 * 1024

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


class _GitTimeout(GitCheckError):
    pass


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
    """What one walk of the branch says, newest commit first."""

    commits: list[_Commit] = field(default_factory=list)
    #: The latest commit to delete, and to touch, each path.
    deleted: dict[str, _Commit] = field(default_factory=dict)
    touched: dict[str, _Commit] = field(default_factory=dict)

    def when(self, sha: str) -> datetime | None:
        return next((c.when for c in self.commits if c.sha == sha), None)


@dataclass
class _Baseline:
    """The difference between one commit and the worktree."""

    commit: str
    when: datetime | None = None
    added: set[str] = field(default_factory=set)
    modified: set[str] = field(default_factory=set)
    deleted: set[str] = field(default_factory=set)


class CodeVerifier:
    """Checks citations against one worktree. Build one per run: it caches Git's answers."""

    def __init__(self, root: Path) -> None:
        git = shutil.which("git")
        if git is None:
            raise GitCheckError("git was not found on PATH")
        self._git_path = git
        self._cwd = root
        self._env = {k: v for k, v in os.environ.items() if k not in _DROPPED_GIT_VARIABLES}
        self._env.update(
            LC_ALL="C",
            GIT_OPTIONAL_LOCKS="0",  # ``diff`` would otherwise refresh the index
            GIT_NO_LAZY_FETCH="1",  # a partial clone must not reach the network
            GIT_TERMINAL_PROMPT="0",
        )
        top = self._must("rev-parse", "--show-toplevel").removesuffix("\n")
        self.top = Path(top)
        self._cwd = self.top
        head = self._git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
        if not head:
            raise GitCheckError("the repository has no commit yet")
        self.head = head.strip()
        self.shallow = self._must("rev-parse", "--is-shallow-repository").strip() == "true"
        try:
            prefix = root.resolve().relative_to(self.top.resolve()).as_posix()
        except ValueError:
            prefix = "."
        self._prefix = "" if prefix == "." else f"{prefix}/"

        self._tracked = set(_fields(self._must("ls-files", "-z")))
        self._by_name: dict[str, list[str]] = {}
        for path in self._tracked:
            self._by_name.setdefault(_name(path), []).append(path)
        self._uncommitted_moves, self._uncommitted_deletes = self._read_uncommitted()

        self._baselines: dict[str, _Baseline | None] = {}
        self._commits: dict[str, str | None] = {}
        self._renames: dict[str, dict[str, str]] = {}
        self._hunks: dict[tuple[str, str], list[tuple[int, int, int]] | None] = {}
        self._history = self._read_history()
        self._deleted_names: dict[str, list[str]] = {}
        for path in self._history.deleted if self._history else ():
            self._deleted_names.setdefault(_name(path), []).append(path)

    @property
    def history_read(self) -> bool:
        """False when the branch was too long to walk in time: moves and deletions are unknown."""
        return self._history is not None

    # -- running git --

    def _git(self, *args: str) -> str | None:
        """Git's stdout, or ``None`` when it exits non-zero."""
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
            result = subprocess.run(  # nosec B603
                command,
                env=self._env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=_GIT_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise _GitTimeout(f"git {args[0]} gave no answer within {_GIT_TIMEOUT_S} s") from exc
        except OSError as exc:
            raise GitCheckError(f"git could not be run ({type(exc).__name__})") from exc
        return os.fsdecode(result.stdout) if result.returncode == 0 else None

    def _must(self, *args: str) -> str:
        out = self._git(*args)
        if out is None:
            raise GitCheckError(f"git {args[0]} failed; is {self._cwd} inside a Git worktree?")
        return out

    def _read_uncommitted(self) -> tuple[dict[str, str], set[str]]:
        moves: dict[str, str] = {}
        deletes: set[str] = set()
        out = self._must("diff", *_DIFF_FLAGS, "-M", "--name-status", "-z", "HEAD", "--")
        for status, old, new in _name_status(out):
            if status == "R":
                moves[old] = new
            elif status == "D":
                deletes.add(old)
        return moves, deletes

    # -- baselines --

    def _baseline_for(self, memory: MemoryText) -> _Baseline | None:
        """The commit the memory was written against, with its diff to the worktree.

        A ``git-head-<sha>`` tag names it. Otherwise it is the newest commit on
        this branch no later than the memory.
        """
        for tag in memory.tags:
            m = _GIT_HEAD_TAG_RE.fullmatch(tag)
            if m and self._is_commit(m[1]):
                return self._load_baseline(m[1])
        written = _utc(memory.written_at)
        if self._history is not None:
            commit = next((c.sha for c in self._history.commits if c.when <= written), None)
        else:
            out = self._git("rev-list", "-1", f"--before={int(written.timestamp())}", "HEAD")
            commit = (out or "").strip() or None
        return self._load_baseline(commit) if commit else None

    def _is_commit(self, sha: str) -> bool:
        if sha not in self._commits:
            known = self._git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
            self._commits[sha] = sha if known else None
        return self._commits[sha] is not None

    def _load_baseline(self, commit: str) -> _Baseline | None:
        if commit not in self._baselines:
            out = self._git(
                "diff", *_DIFF_FLAGS, "--no-renames", "--name-status", "-z", commit, "--"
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
        added = base.added if base else set()
        deleted = base.deleted if base else set()
        for exact in dict.fromkeys((self._prefix + cited, cited)):
            if exact in deleted or (exact in self._tracked and exact not in added):
                return [exact]
        name, tail = _name(cited), f"/{cited}"
        pool = {p for p in self._by_name.get(name, ()) if p not in added}
        pool.update(p for p in deleted if _name(p) == name)
        return sorted(p for p in pool if p == cited or p.endswith(tail))

    def _on_disk(self, path: str) -> bool:
        return os.path.lexists(self.top / path)

    # -- history --

    def _read_history(self) -> _History | None:
        """Every commit on this branch with the paths it touched.

        One walk without a pathspec: Git answers that several times faster than
        a walk filtered by many patterns, and it serves every question below.
        """
        try:
            out = self._must(
                "log",
                *_DIFF_FLAGS,
                "--no-renames",
                "--name-status",
                "-z",
                "--format=%x01%H %ct",
                "HEAD",
                "--",
            )
        except _GitTimeout:
            return None
        history = _History()
        parts = iter(_fields(out))
        for part in parts:
            part = part.lstrip("\n")
            if part.startswith("\x01"):
                sha, _, seconds = part[1:].partition(" ")
                commit = _Commit(sha, _from_seconds(seconds))
                history.commits.append(commit)
            elif part:
                path = next(parts, "")
                history.touched.setdefault(path, commit)
                if part == "D":
                    history.deleted.setdefault(path, commit)
        return history

    def _renames_in(self, commit: str) -> dict[str, str]:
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
            self._renames[commit] = {
                old: new for status, old, new in _name_status(out or "") if status == "R"
            }
        return self._renames[commit]

    def _follow(self, path: str) -> tuple[str | None, str | None]:
        """Where a missing file went: ``(current path or None, last commit involved)``."""
        commit: str | None = None
        seen = {path}
        for _ in range(_MAX_RENAME_HOPS):
            new = self._uncommitted_moves.get(path)
            if new is None:
                if path in self._uncommitted_deletes:
                    return None, None
                deletion = self._history.deleted.get(path) if self._history else None
                if deletion is None:
                    return None, commit
                commit = deletion.sha
                new = self._renames_in(commit).get(path)
            else:
                commit = None
            if new is None or new in seen:
                return None, commit
            if self._on_disk(new):
                return new, commit
            seen.add(new)
            path = new
        return None, commit

    # -- contents --

    def _hunks_since(self, base: str, path: str) -> list[tuple[int, int, int]] | None:
        """``(old start, old count, new count)`` per hunk, or ``None`` if Git cannot say."""
        key = (base, path)
        if key not in self._hunks:
            out = self._git(
                "diff",
                *_DIFF_FLAGS,
                "--no-renames",
                "--no-color",
                "-U0",
                "--inter-hunk-context=0",
                base,
                "--",
                f":(top,literal){path}",
            )
            hunks = [
                (int(m[1]), int(m[2] or 1), int(m[3] or 1)) for m in _HUNK_RE.finditer(out or "")
            ]
            # No hunk for a modified file: binary, or only its mode changed.
            self._hunks[key] = hunks or None
        return self._hunks[key]

    def _last_commit_since(self, base: _Baseline, path: str) -> str | None:
        """The latest commit to touch ``path`` after ``base``, ``None`` if none has."""
        last = self._history.touched.get(path) if self._history else None
        if last is None or (base.when is not None and last.when <= base.when):
            return None
        return last.sha

    def _defines(self, path: str, symbol: str) -> bool | None:
        """Whether the file mentions the symbol, or ``None`` if it cannot be read."""
        target = self.top / path
        try:
            real = target.resolve(strict=True)
            real.relative_to(self.top.resolve())
            if not real.is_file() or real.stat().st_size > _MAX_SYMBOL_FILE_BYTES:
                return None
            text = real.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError, ValueError):
            return None
        return _mentions(text, symbol)

    def _defined_at(self, commit: str, path: str, symbol: str) -> bool:
        text = self._git("show", "--no-textconv", f"{commit}:{path}")
        return text is not None and _mentions(text, symbol)

    # -- verdicts --

    def check(self, memories: Sequence[MemoryText]) -> list[MemoryCheck | None]:
        """One result per memory, ``None`` for a memory that cites no file."""
        cited = [extract_citations(m.text) for m in memories]
        bases = [self._baseline_for(m) if c else None for m, c in zip(memories, cited)]

        results: list[MemoryCheck | None] = []
        for memory, citations, base in zip(memories, cited, bases):
            if not citations:
                results.append(None)
                continue
            checked = tuple(self._check_one(c, memory, base) for c in citations)
            worst = min((c.status for c in checked), key=STATUS_ORDER.index)
            results.append(MemoryCheck(worst, base.commit if base else None, checked))
        return results

    def _relative(self, cited: str) -> str | None:
        """``cited`` relative to the worktree, or ``None`` for a path outside it."""
        if not re.match(r"/|[A-Za-z]:/", cited):
            return cited
        for top in dict.fromkeys((self.top, self.top.resolve())):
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
            found = [p for p in exact if self._on_disk(p)][:1]
        return found

    def _check_one(
        self,
        citation: Citation,
        memory: MemoryText,
        base: _Baseline | None,
    ) -> CheckedCitation:
        def verdict(status: Status, detail: str, path=None, commit=None) -> CheckedCitation:
            return CheckedCitation(citation, status, detail, path, commit)

        cited = self._relative(citation.path)
        if cited is None:
            return verdict("unverifiable", "outside this worktree")
        candidates = self._candidates(cited, base)
        if len(candidates) > 1:
            return verdict("unverifiable", f"matches {len(candidates)} files; cite a longer path")
        if not candidates:
            return self._check_absent(citation, cited, memory)

        path = candidates[0]
        if not self._on_disk(path):
            new, commit = self._follow(path)
            if new is not None:
                return verdict("moved", f"now {new}", new, commit)
            uncommitted = path in self._uncommitted_deletes and commit is None
            when = " (not committed)" if uncommitted else ""
            return verdict("gone", f"{path} was deleted{when}", None, commit)

        if citation.symbol:
            name = re.split(r"::|\.", citation.symbol)[-1]
            present = self._defines(path, name)
            if present is None:
                return verdict("unverifiable", "the file cannot be read as text", path)
            if not present:
                if base is not None and self._defined_at(base.commit, path, name):
                    commit = self._last_commit_since(base, path)
                    return verdict("symbol_gone", f"{path} no longer mentions {name}", path, commit)
                return verdict("unverifiable", f"{path} never mentioned {name}", path)

        if base is None:
            return verdict("ok", "exists; no baseline commit to compare with", path)
        if path not in base.modified:
            same = path not in base.added and path not in base.deleted
            return verdict("ok", "unchanged" if same else "exists", path)
        if citation.line is not None:
            lines = self._check_lines(citation, base.commit, path)
            if lines is not None:
                return verdict("ok", lines, path)
        commit = self._last_commit_since(base, path)
        what = "the cited lines were edited" if citation.line is not None else "edited since"
        if commit is None and self._history is not None:
            what += " (not committed)"
        return verdict("changed", what, path, commit)

    def _check_absent(
        self,
        citation: Citation,
        cited: str,
        memory: MemoryText,
    ) -> CheckedCitation:
        """A path that is neither here now nor at the baseline."""
        if self._history is None:
            return CheckedCitation(citation, "unverifiable", "not here; history was not read")
        matches = [
            (self._history.deleted[path], path)
            for path in self._deleted_names.get(_name(cited), ())
            if path == cited or path.endswith(f"/{cited}")
        ]
        if not matches:
            known = "in the history this shallow clone has" if self.shallow else "in this branch"
            return CheckedCitation(citation, "unverifiable", f"never {known}")
        deletion, path = max(matches, key=lambda m: m[0].when)
        if deletion.when <= _utc(memory.written_at):
            detail = "already gone when the memory was written"
            return CheckedCitation(citation, "unverifiable", detail, None, deletion.sha)
        new, commit = self._follow(path)
        if new is not None:
            return CheckedCitation(citation, "moved", f"now {new}", new, commit)
        return CheckedCitation(citation, "gone", f"{path} was deleted", None, commit)

    def _check_lines(self, citation: Citation, base: str, path: str) -> str | None:
        """What to say when the cited lines survived the edits, ``None`` when they did not."""
        hunks = self._hunks_since(base, path)
        if hunks is None or citation.line is None:
            return None
        start, end = citation.line, citation.end_line or citation.line
        shift = 0
        for old_start, old_count, new_count in hunks:
            if old_count == 0:
                # Inserted after ``old_start``: inside the range only if both sides are cited.
                if start <= old_start < end:
                    return None
                before = old_start < start
            else:
                if old_start <= end and start <= old_start + old_count - 1:
                    return None
                before = old_start < start
            if before:
                shift += new_count - old_count
        if shift == 0:
            return "the file changed, the cited lines did not"
        moved = str(start + shift) + (f"-{end + shift}" if end != start else "")
        return f"the cited lines are unchanged, now at {path}:{moved}"


_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", re.MULTILINE)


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


def _from_seconds(seconds: str) -> datetime:
    return datetime.fromtimestamp(int(seconds), timezone.utc)


def _mentions(text: str, symbol: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(symbol)}(?!\w)", text) is not None


def _utc(when: datetime) -> datetime:
    return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
