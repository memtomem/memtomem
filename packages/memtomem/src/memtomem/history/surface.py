"""Decide whether a stored reason is worth showing to somebody who did not ask for it.

``mm why`` answers a question, so it always shows its best match. Here nobody asked, and a note
that has nothing to do with the work costs attention and trust. So this says nothing unless one
of two things holds:

* a prompt shares enough rare words with one note, and a name of the code if it has any;
* an edit removes or rewrites lines whose commit gave a reason for them.

No model decides, so the same prompt gives the same answer, and it can say why.
"""

from __future__ import annotations

import difflib
import math
import re
import sqlite3
import threading
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from memtomem.history.commits import cleaned, head_commit, read_commits, searchable
from memtomem.history.git import git
from memtomem.history.why import _HANGUL_RE, Said, _History, nearest


#: Everything one note may take. What an agent wants to know beyond it, it can ask ``why``.
NOTE_CHARS = 400
_TITLE_CHARS = 120


@dataclass(frozen=True)
class Note:
    key: str
    """What it is about, so that a session sees it once."""
    source: str
    text: str
    because: str
    """Why it is shown, for the person."""


# ── Prompts ───────────────────────────────────────────────────────────

# Tuned on six repositories, on questions, on the titles of later changes, and on the same of
# other repositories. Below these a note was more often about something else.
_MASS = 15.0
"""Sum of the rarity of the shared words, in nats."""
_SHARE = 0.35
"""The part of the prompt's rarity that is shared."""
_SHARE_WITH_NAME = 0.25
_RARE_NAME = 3.0
_SHOWN_MASS = 14.0
_SHOWN_SHARE = 0.20
#: Fewer documents than this do not tell which words are rare.
_ENOUGH = 200
_MAX_PROMPT = 1_500

_CODE_SPAN = re.compile(r"`([^`\n]{3,80})`")
_TOKEN = re.compile(r"\w[\w.:/()-]*")
_NAME = re.compile(r"[a-z][A-Z]|[A-Z]{2,}[a-z]|\w_\w|[A-Za-z]\d")
_PARTS = re.compile(r"[^\W_]+")


def names_in(text: str) -> set[str]:
    """Names that only code has: ``camelCase``, ``snake_case``, and what is in backticks."""
    found = {
        part.strip("_")
        for token in _TOKEN.findall(text)
        for part in re.split(r"[./:()-]+", token)
        if _NAME.search(part)
    }
    for span in _CODE_SPAN.findall(text):
        found.update(word.strip("_") for word in re.findall(r"\w{4,}", span))
    return {name for name in found if len(name) > 3 and not name.isdigit()}


class _Words:
    """How rare a word is in a project, by the messages of its commits."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self.size = db.execute("SELECT count(*) FROM commits").fetchone()[0]

    def rows(self, term: str) -> list[int]:
        return [
            r for (r,) in self._db.execute("SELECT rowid FROM words WHERE words MATCH ?", (term,))
        ]

    def rarity(self, holders: int) -> float:
        return math.log((self.size + 1) / (holders + 0.5))


def _phrase(name: str) -> str:
    return f'"{" ".join(_PARTS.findall(name))}"'


@dataclass
class _Overlap:
    mass: float = 0.0
    share: float = 0.0
    words: int = 0
    name: str = ""

    def enough(self, names: bool) -> bool:
        if self.words < 2 or self.mass < _MASS:
            return False
        return self.share >= _SHARE_WITH_NAME and bool(self.name) if names else self.share >= _SHARE


_KEPT = 4
_kept: dict[tuple[Path, str], tuple[threading.Lock, sqlite3.Connection]] = {}
_kept_lock = threading.Lock()


class Surface(_History):
    """What a project's history has to say unasked."""

    def _with_index(
        self, head: str, read: Callable[[sqlite3.Connection], list[Said]]
    ) -> list[Said]:
        if (self._repo.project / ".memtomem").is_dir():
            return super()._with_index(head, read)
        # Nothing is written there. This is asked on every prompt, so the index stays in memory.
        with _kept_lock:
            key = (self._repo.top, self._tokenizer)
            if key not in _kept:
                db = sqlite3.connect(":memory:", check_same_thread=False)
                _kept[key] = (threading.Lock(), db)
            _kept[key] = lock, db = _kept.pop(key)  # The latest is last.
            while len(_kept) > _KEPT:
                _kept.pop(next(iter(_kept)))
        with lock:
            self._update(db, head)
            return read(db)

    @property
    def top(self) -> Path:
        return self._repo.top

    def for_prompt(
        self,
        prompt: str,
        memories: Sequence[tuple[str, str, str]] = (),
        seen: Collection[str] = (),
    ) -> Note | None:
        """The one note that fits *prompt*, or ``None``, which is the usual answer.

        *memories* are search results as (id, title, text). A memory goes before a commit: it
        was written to be read again. One whose key is in *seen*, or whose excerpt does not
        fit, makes way for the commit.
        """
        prompt = prompt[:_MAX_PROMPT]
        head = head_commit(self._repo.top)
        terms = self._terms(prompt)
        if head is None or len(terms) < 2:
            return None

        def read(db: sqlite3.Connection) -> list[Said]:
            words = _Words(db)
            if words.size < _ENOUGH:
                return []
            weights = {term: words.rarity(len(words.rows(term))) for term in terms}
            names = {
                name: rarity
                for name in names_in(prompt)
                if (rarity := words.rarity(len(words.rows(_phrase(name))))) >= _RARE_NAME
            }
            named = bool(names_in(prompt))

            def as_shown(found: Said | None) -> list[Said]:
                if found is None:
                    return []
                # A long text gathers ordinary words from all over. What is shown has to fit too.
                shown = _short(found.title, found.text, prompt)
                overlap = self._overlaps_with([shown], weights, names).get(0)
                if overlap is None or overlap.mass < _SHOWN_MASS or overlap.share < _SHOWN_SHARE:
                    return []
                return [replace(found, title="", text=shown)]

            memory = self._fitting_memory(memories, weights, names, named)
            if memory is not None and memory.ref in seen:
                memory = None
            return as_shown(memory) or as_shown(
                self._fitting_commit(db, prompt, weights, names, named)
            )

        found = self._with_index(head, read)
        if not found:
            return None
        said = found[0]
        shared = said.date  # Of a memory: the words, see ``_fitting_memory``.
        if said.ref.startswith("memory:"):
            return Note(said.ref, "memory", said.text, shared)
        return Note(
            said.ref,
            f"{said.ref}, {said.date}",
            said.text,
            "it is about what you asked",
        )

    def _fitting_memory(
        self,
        memories: Sequence[tuple[str, str, str]],
        weights: dict[str, float],
        names: dict[str, float],
        named: bool,
    ) -> Said | None:
        overlaps = self._overlaps_with(
            [f"{title}\n{text}" for _, title, text in memories], weights, names
        )
        best = max(overlaps, key=lambda row: overlaps[row].mass, default=None)
        if best is None or not overlaps[best].enough(named):
            return None
        key, title, text = memories[best]
        return Said(f"memory:{key}", "it is about what you asked", title, text)

    def _overlaps_with(
        self, texts: Sequence[str], weights: dict[str, float], names: dict[str, float]
    ) -> dict[int, _Overlap]:
        """What each of *texts* shares with the prompt, matched as the index matches."""
        if not texts:
            return {}
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE words USING fts5(text, tokenize='porter unicode61')")
            db.executemany(
                "INSERT INTO words (rowid, text) VALUES (?, ?)",
                [(row, self._indexed(text)) for row, text in enumerate(texts)],
            )

            def rows(term: str) -> list[int]:
                asked = db.execute("SELECT rowid FROM words WHERE words MATCH ?", (term,))
                return [r for (r,) in asked]

            return _overlaps(weights, names, rows)

    def _fitting_commit(
        self,
        db: sqlite3.Connection,
        prompt: str,
        weights: dict[str, float],
        names: dict[str, float],
        named: bool,
    ) -> Said | None:
        overlaps = _overlaps(weights, names, _Words(db).rows)
        # The order that ``mm why`` has, over what fits.
        fitting = {row: o for row, o in overlaps.items() if o.enough(named)}
        if not fitting:
            return None
        scored = db.execute(
            "SELECT c.id, c.sha, bm25(words, 1.5, 1.0) FROM words JOIN commits c "
            "ON c.id = words.rowid WHERE words MATCH ?",
            (" OR ".join(weights),),
        )
        ranked = sorted((s * fitting[row].words, sha) for row, sha, s in scored if row in fitting)
        here = self._here([sha for _, sha in ranked[:20]])
        for _, sha in ranked[:20]:
            # One that only says what was done is no answer to anybody.
            if sha in here and (said := self._commit(sha, prompt)) and _REASON.search(said.text):
                return said
        return None

    # -- edits --

    def for_edit(self, path: Path, old: str, new: str) -> list[Note]:
        """The reasons given for the lines that an edit of *path* takes away, best first."""
        try:
            name = path.resolve().relative_to(self._repo.top).as_posix()
            if path.stat().st_size > _MAX_FILE:
                return []
            text = path.read_bytes().decode("utf-8")
        except (OSError, ValueError):
            return []
        # The indexes of lines count from one, as Git's do.
        lines = _lines_taken(text.replace("\r\n", "\n"), old.replace("\r\n", "\n"), new)
        if not lines:
            return []
        owners = self._owners(name, lines)
        if not owners:
            return []
        total = sum(owners.values())
        code = _code_words(old)
        found: list[tuple[float, Note]] = []
        for commit in read_commits(self._repo.top, [sha for sha, _ in owners.most_common(8)]):
            if searchable(commit) is None:
                continue
            title, body = cleaned(commit)
            reason = _reason_in(body, old, NOTE_CHARS - len(title[:_TITLE_CHARS]))
            if not reason:
                continue
            shared = len(code & _code_words(f"{title}\n{reason}"))
            if shared < _SHARED_WORDS or self._files(commit.sha) > _FILES:
                continue
            score = owners[commit.sha] / total + min(shared, 6) / 6
            note = Note(
                commit.ref,
                f"{commit.ref}, {commit.date}",
                f"{_title(title)}\n{reason}",
                f"it wrote {owners[commit.sha]} of the lines this edit replaces in {name}",
            )
            found.append((score, note))
        found.sort(key=lambda pair: -pair[0])
        return [note for _, note in found]

    def memory_for_edit(
        self, path: Path, old: str, memories: Sequence[tuple[str, str, str]]
    ) -> Note | None:
        """A memory that names the edited file and speaks of the code that is edited."""
        code = _code_words(old)
        named = re.compile(rf"(?<![\w.-]){re.escape(path.name)}(?!\w)")
        for key, title, text in memories:
            if named.search(text) and len(code & _code_words(text)) >= _SHARED_WORDS:
                return Note(
                    f"memory:{key}",
                    "memory",
                    _short(title, text, old),
                    f"it is about the code this edit changes in {path.name}",
                )
        return None

    def _files(self, sha: str) -> int:
        out = git(self._repo.top, "show", "--format=", "--name-only", "-z", sha, timeout=5)
        return out.count(b"\0")

    def _owners(self, name: str, lines: list[tuple[int, int]]) -> Counter[str]:
        """The commits that last wrote *lines*, with how many of them each wrote."""
        ranges = [arg for first, last in lines[:_MAX_RANGES] for arg in ("-L", f"{first},{last}")]
        out = git(
            self._repo.top, "blame", "-w", "--porcelain", *ranges, "--", name, timeout=_BLAME_SECONDS
        )  # fmt: skip
        owners: Counter[str] = Counter()
        sha = ""
        for line in out.decode("utf-8", "replace").split("\n"):
            if line.startswith("\t"):
                if len(line.strip()) > 2 and sha.strip("0"):  # Not a brace, not an unsaved line.
                    owners[sha] += 1
            elif match := _BLAMED.match(line):
                sha = match[1]
        return owners


# Judged on what replaying 145 later commits of six repositories would have shown. One shared word
# is chance, and a commit over many files is seldom about the line it happened to touch.
_SHARED_WORDS = 2
_FILES = 20
_ORDINARY = frozenset(
    "this that with from when then have will would should return none true false self else import "
    "function const static public private void class test tests assert string value values name type "
    "file line code async await into only also more been them they".split()
)


def _code_words(text: str) -> set[str]:
    """The words in names and prose alike: ``retryTimeout`` holds two."""
    split = re.sub(r"([a-z\d])([A-Z])", r"\1 \2", text)
    words = {w.casefold() for w in re.findall(r"[^\W\d_]{4,}|[\uac00-\ud7a3]{2,}", split)}
    return words - _ORDINARY


_MAX_FILE = 2_000_000
_MAX_RANGES = 20
_BLAME_SECONDS = 2.0
_BLAMED = re.compile(r"([0-9a-f]{40,64}) \d+ \d+")
# What a reason is written with. Without one of these a message says what was done.
_REASON = re.compile(
    r"\b(?:because|since|so that|otherwise|therefore|instead of|rather than|to avoid|avoids?|"
    r"prevents?|to prevent|would|must(?: not)?|cannot|can't|couldn't|doesn't|didn't|won't|broke|"
    r"breaks?|broken|fails?|failed|failing|crash(?:es|ed)?|race|deadlock|leak(?:s|ed)?|regress\w*|"
    r"wrong(?:ly)?|bug|incorrect(?:ly)?|unsafe|never|only when|even (?:if|when|though)|due to|"
    r"caused|causes|turns out|workaround|compat\w*|deliberate(?:ly)?|on purpose|intentional(?:ly)?)\b"
    r"|때문|않도록|않게|위해|대신|깨지|깨졌|실패|막는|막기|방지|의도",
    re.IGNORECASE,
)
_MIN_REASON_WORDS = 8


def _reason_in(body: str, about: str, limit: int) -> str:
    """The part of a message that says why, if a part does."""
    paragraphs = [p.strip() for p in re.split(r"\n[ \t]*\n", body)]
    telling = [
        p
        for p in paragraphs
        if _REASON.search(p)
        and len(p.split()) + 2 * len(_HANGUL_RE.findall(p)) // 5 >= _MIN_REASON_WORDS
    ]
    if not telling:
        return ""
    return _clipped(nearest("\n\n".join(telling), about, max(160, limit)), max(160, limit))


def _lines_taken(text: str, old: str, new: str) -> list[tuple[int, int]]:
    """The lines of *text* that replacing *old* by *new* removes or rewrites, as ranges."""
    at = text.find(old) if old else -1
    if at < 0:
        return []
    first = text.count("\n", 0, at) + 1
    before, after = old.split("\n"), new.replace("\r\n", "\n").split("\n")
    if len(before) > 2_000 or len(after) > 2_000:
        return []
    ranges = []
    matcher = difflib.SequenceMatcher(None, before, after, autojunk=False)
    for what, start, end, _, _ in matcher.get_opcodes():
        if what in ("replace", "delete") and any(line.strip() for line in before[start:end]):
            ranges.append((first + start, first + end - 1))
    last = text.count("\n") + 1
    return [(a, min(b, last)) for a, b in ranges if a <= last]


def _overlaps(
    weights: dict[str, float], names: dict[str, float], rows: Callable[[str], list[int]]
) -> dict[int, _Overlap]:
    total = sum(weights.values())
    found: dict[int, _Overlap] = {}
    for term, weight in weights.items():
        for row in rows(term):
            overlap = found.setdefault(row, _Overlap())
            overlap.mass += weight
            overlap.words += 1
    for overlap in found.values():
        overlap.share = overlap.mass / total if total else 0.0
    for name in names:
        for row in rows(_phrase(name)):
            if row in found:
                found[row].name = found[row].name or name
    return found


def _title(title: str) -> str:
    return title if len(title) <= _TITLE_CHARS else f"{title[:_TITLE_CHARS].rstrip()}..."


def _clipped(text: str, limit: int) -> str:
    text = re.sub(r"[ \t]*\n[ \t]*", " ", re.sub(r"\n[ \t]*\n", "\n", text)).strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 3]
    # At the end of a sentence, if that leaves most of it.
    ends = [m.end() for m in re.finditer(r"[.!?。](?=\s)", cut)]
    if ends and ends[-1] > limit // 2:
        return cut[: ends[-1]]
    return f"{cut.rpartition(' ')[0] or cut}..."


def _short(title: str, text: str, about: str) -> str:
    room = NOTE_CHARS - min(len(title), _TITLE_CHARS)
    return f"{_title(title)}\n{_clipped(nearest(text, about, room), room)}".strip()
