"""Find the code at HEAD that can confirm or contradict a candidate memory."""

from __future__ import annotations

import math
import os
import re
import subprocess
import threading
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from multiprocessing import get_context
from pathlib import Path, PurePosixPath

from memtomem.backfill.extract import Candidate
from memtomem.errors import Mem2MemError

MAX_FILE_BYTES = 600_000
MAX_TREE_BYTES = 250_000_000
#: A name on more lines than this says nothing about where to look.
MAX_HITS = 400
WINDOW = 7
MAX_WINDOWS = 5
MAX_EVIDENCE_LINES = 80
_MAX_LINE = 220

_SKIP_DIRS = frozenset(("node_modules", "vendor", "third_party", "dist", "__snapshots__"))
_SKIP_NAMES = re.compile(
    r"(?:^|/)(?:[\w.-]*lock(?:\.json|\.yaml)?|go\.sum|[\w.-]+\.(?:min\.js|min\.css|map|svg|snap|"
    r"po|pot|csv|ipynb|lock))$",
    re.IGNORECASE,
)
_NAME = re.compile(r"[^\W\d][\w$]*(?:[.\-/:]+[\w$]+)*|--[\w-]+", re.UNICODE)
_PART = re.compile(r"[\w$]+")
_COMMIT = re.compile(r"^([0-9a-f]{40,64})$")
_DROPPED_GIT_VARIABLES = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_NAMESPACE",
    "GIT_EXTERNAL_DIFF",
    "GIT_DIFF_OPTS",
)


class HistoryError(Mem2MemError):
    """Git could not answer."""


def git(root: Path, *args: str, stdin: bytes | None = None, timeout: float = 300) -> bytes:
    """Git's stdout. Reads only: no hooks, pagers, external diffs or network."""
    env = {k: v for k, v in os.environ.items() if k not in _DROPPED_GIT_VARIABLES}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    command = ["git", "--no-pager", "--no-replace-objects", "-C", str(root)]
    command += ["-c", "core.fsmonitor=false", "-c", "log.showSignature=false", *args]
    source: dict[str, object] = (
        {"input": stdin} if stdin is not None else {"stdin": subprocess.DEVNULL}
    )
    try:
        done = subprocess.run(  # type: ignore[call-overload]
            command, check=False, capture_output=True, env=env, timeout=timeout, **source
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HistoryError(f"git {args[0]} could not be run ({type(exc).__name__})") from exc
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip().splitlines()
        raise HistoryError(f"git {args[0]} failed: {detail[0] if detail else 'no message'}")
    return bytes(done.stdout)


def _write_masked(job: tuple[str, str]) -> None:
    from memtomem.backfill.sources import mask_secrets

    target, text = Path(job[0]), job[1]
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(mask_secrets(text)[0], encoding="utf-8", errors="replace")
    except OSError:
        pass  # A name this system cannot hold. One file less to look at.


@dataclass
class Evidence:
    text: str
    """Numbered lines at HEAD, grouped by file, as the checker sees them."""
    shown: frozenset[tuple[str, int]]
    """Every (path, line) in ``text``; a verdict may only point at one of these."""


@dataclass
class _Wanted:
    names: dict[str, float] = field(default_factory=dict)
    lines: frozenset[str] = frozenset()
    paths: frozenset[str] = frozenset()


class Tree:
    """The text files at HEAD and where each name in them is. Safe to share between threads."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.head = git(root, "rev-parse", "HEAD").decode().strip()
        self.files = self._load()
        self.paths = frozenset(self.files)
        self._names: dict[str, list[tuple[str, int]]] = {}
        self._lines: dict[str, list[tuple[str, int]]] = {}
        self._counts: dict[str, int] = {}
        self._indexed = False
        self._index_lock = threading.Lock()

    def _load(self) -> dict[str, list[str]]:
        entries: list[tuple[str, str]] = []
        total = 0
        for record in git(self.root, "ls-tree", "-r", "-z", "--long", "HEAD").split(b"\0"):
            info, _, raw = record.partition(b"\t")
            parts = info.split()
            if len(parts) != 4 or parts[1] != b"blob" or parts[0] == b"120000":
                continue
            path, size = raw.decode("utf-8", "surrogateescape"), int(parts[3])
            if size > MAX_FILE_BYTES or _SKIP_NAMES.search(path):
                continue
            if _SKIP_DIRS.intersection(path.split("/")[:-1]):
                continue
            total += size
            if total > MAX_TREE_BYTES:
                break
            entries.append((parts[2].decode(), path))
        out = git(
            self.root,
            "cat-file",
            "--batch",
            stdin="".join(f"{oid}\n" for oid, _ in entries).encode(),
        )
        files: dict[str, list[str]] = {}
        at = 0
        for _, path in entries:
            end = out.index(b"\n", at)
            size = int(out[at:end].rsplit(b" ", 1)[1])
            data = out[end + 1 : end + 1 + size]
            at = end + size + 2
            if b"\0" not in data[:8000]:
                files[path] = data.decode("utf-8", "replace").splitlines()
        return files

    def copy_to(self, directory: Path) -> None:
        """Write the text files at HEAD into *directory*, for an agent that looks around.

        A copy, so that nothing uncommitted or ignored, such as ``.env``, is in its reach, and
        with secrets masked like all other text that leaves for the agent. Masking takes about
        two seconds a megabyte, so it runs in processes of its own.
        """
        jobs = []
        for path, lines in self.files.items():
            relative = PurePosixPath(path)
            if not relative.is_absolute() and ".." not in relative.parts:
                jobs.append((str(directory / relative), "\n".join(lines) + "\n"))
        if sum(len(text) for _, text in jobs) < 1_000_000:
            for job in jobs:
                _write_masked(job)
            return
        workers = min(4, os.cpu_count() or 1)
        try:
            with ProcessPoolExecutor(workers, mp_context=get_context("spawn")) as pool:
                for _ in pool.map(_write_masked, jobs, chunksize=16):
                    pass
        except (BrokenProcessPool, OSError):
            for job in jobs:  # Processes cannot be started here. Slower, but the same copy.
                _write_masked(job)

    def added_lines(self, commits: Iterable[str]) -> dict[str, frozenset[str]]:
        """What each commit added, to see how much of it is still there."""
        added: dict[str, set[str]] = defaultdict(set)
        wanted = list(dict.fromkeys(commits))
        for start in range(0, len(wanted), 300):
            out = git(
                self.root,
                "diff-tree",
                "--stdin",
                "-r",
                "--root",
                "-p",
                "-U0",
                "--no-ext-diff",
                "--no-textconv",
                "--no-color",
                stdin="".join(f"{sha}\n" for sha in wanted[start : start + 300]).encode(),
            ).decode("utf-8", "replace")
            current = ""
            for line in out.split("\n"):
                if line[:1] == "+":
                    text = line[1:].strip()
                    wanted_line = len(text) >= 16 and not line.startswith("+++ ")
                    if current and wanted_line and len(added[current]) < 400:
                        added[current].add(text)
                elif _COMMIT.match(line):
                    current = line
        return {sha: frozenset(lines) for sha, lines in added.items()}

    def evidence(self, candidates: Sequence[Candidate]) -> list[Evidence]:
        shas = [c.item.ref.removeprefix("commit:") for c in candidates if c.item.kind == "commit"]
        full = self._full_shas(shas)
        added = self.added_lines(full.values())
        wanted = [self._wanted(c, added, full) for c in candidates]

        self._build_index()
        return [self._gather(c, w) for c, w in zip(candidates, wanted, strict=True)]

    def _build_index(self) -> None:
        """Where every name and every distinct line is, read once and then only looked up."""
        with self._index_lock:
            if self._indexed:
                return
            names, lines, counts = self._names, self._lines, self._counts
            for path, content in self.files.items():
                for number, raw in enumerate(content, 1):
                    if len(raw) > 2000:
                        continue
                    place = (path, number)
                    stripped = raw.strip()
                    if len(stripped) >= 16:
                        lines.setdefault(stripped, []).append(place)
                    for part in set(_PART.findall(raw)):
                        if len(part) < 3:
                            continue
                        seen = counts.get(part, 0) + 1
                        counts[part] = seen
                        if seen == 1:
                            names[part] = [place]
                        elif seen <= MAX_HITS:
                            names[part].append(place)
                        elif seen == MAX_HITS + 1:
                            del names[part]
            self._indexed = True

    def _full_shas(self, shas: Iterable[str]) -> dict[str, str]:
        unique = list(dict.fromkeys(shas))
        if not unique:
            return {}
        out = git(
            self.root,
            "cat-file",
            "--batch-check=%(objectname)",
            stdin="".join(f"{sha}\n" for sha in unique).encode(),
        ).decode()
        found = out.splitlines()
        return {s: f for s, f in zip(unique, found, strict=True) if _COMMIT.match(f)}

    def _wanted(
        self, c: Candidate, added: dict[str, frozenset[str]], full: dict[str, str]
    ) -> _Wanted:
        names: dict[str, float] = {}
        for text, weight in (
            *((s, 3.0) for s in c.symbols),
            (c.statement, 1.5),
            (c.title, 1.5),
            (c.quote, 1.0),
            (c.why, 1.0),
        ):
            for name in _NAME.findall(text):
                # ``Session.close()`` in prose is ``close`` in code more often than not.
                for part in _PART.findall(name):
                    if len(part) < 3:
                        continue
                    codelike = (
                        weight == 3.0
                        or "_" in part
                        or any(ch.isdigit() for ch in part)
                        or part[1:] != part[1:].lower()
                    )
                    score = weight if codelike else weight * 0.35
                    names[part] = max(names.get(part, 0.0), score)
        sha = full.get(c.item.ref.removeprefix("commit:"), "")
        return _Wanted(names, added.get(sha, frozenset()), frozenset((*c.paths, *c.item.files)))

    @staticmethod
    def _code_names(c: Candidate) -> list[str]:
        """Names in the statement, the title and the symbols that can only be code."""
        parts = [p for text in (*c.symbols, c.statement, c.title) for p in _PART.findall(text)]
        return [
            p
            for p in dict.fromkeys(parts)
            if len(p) > 3 and ("_" in p.strip("_") or re.search(r"[a-z][A-Z]", p))
        ]

    def gone(self, c: Candidate) -> bool:
        """Whether nothing the statement names is left at HEAD."""
        names = self._code_names(c)
        return bool(names) and not any(self._counts.get(n) for n in names)

    def _gather(self, c: Candidate, w: _Wanted) -> Evidence:
        score: dict[tuple[str, int], float] = defaultdict(float)
        for name, weight in w.names.items():
            n = self._counts.get(name, 0)
            if not n or n > MAX_HITS:
                continue
            for place in self._names[name]:
                near = 1.8 if place[0] in w.paths else 1.0
                score[place] += near * weight / math.log2(2 + n)
        kept = 0
        for line in w.lines:
            places = self._lines.get(line)
            if not places:
                continue
            kept += 1
            if len(places) > 3:
                continue
            words = sum(1 for p in set(_PART.findall(line)) if w.names.get(p, 0) >= 1)
            for place in places:
                if place[0] in w.paths or len(places) == 1:
                    score[place] += 0.25 + 0.5 * min(words, 4)

        rows: dict[str, dict[int, float]] = defaultdict(dict)
        for (path, number), value in score.items():
            rows[path][number] = value
        ranked: list[tuple[float, str, int]] = []
        for path, numbers in rows.items():
            for number in numbers:
                around = sum(
                    numbers.get(k, 0.0) for k in range(number - WINDOW, number + WINDOW + 1)
                )
                ranked.append((around + numbers[number], path, number))
        ranked.sort(key=lambda r: (-r[0], r[1], r[2]))

        chosen: dict[str, set[int]] = defaultdict(set)
        windows = 0
        budget = MAX_EVIDENCE_LINES
        per_file: Counter[str] = Counter()
        for _, path, number in ranked:
            if windows == MAX_WINDOWS or budget <= 0:
                break
            if number in chosen[path] or per_file[path] == 3:
                continue
            fresh = [
                k
                for k in range(max(1, number - WINDOW), number + WINDOW + 1)
                if k <= len(self.files[path]) and k not in chosen[path]
            ]
            chosen[path].update(fresh)
            budget -= len(fresh)
            windows += 1
            per_file[path] += 1

        out: list[str] = []
        if w.lines:
            out.append(f"({kept} of the {len(w.lines)} lines this change added are still there)")
        gone = [p for p in c.paths if p not in self.paths and "/" in p]
        if gone:
            out.append(f"(not at HEAD: {', '.join(gone[:4])})")
        missing = [n for n in self._code_names(c) if not self._counts.get(n)]
        if missing:
            out.append(f"(names found nowhere at HEAD: {', '.join(missing[:8])})")
        shown: set[tuple[str, int]] = set()
        for path, picked in chosen.items():
            if not picked:
                continue
            out.append(f"--- {path}")
            last = 0
            for number in sorted(picked):
                if last and number != last + 1:
                    out.append("  ...")
                out.append(f"{number}: {self.files[path][number - 1].rstrip()[:_MAX_LINE]}")
                shown.add((path, number))
                last = number
        from memtomem.backfill.sources import mask_secrets

        return Evidence(mask_secrets("\n".join(out))[0], frozenset(shown))
