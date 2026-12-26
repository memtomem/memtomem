"""Write checked memories as Markdown, index them, and take a whole run back.

Files are ``<project>/.memtomem/memories.local/backfill/<area>.md``, one ``##`` section per
memory. What a run wrote is recorded in ``<project>/.memtomem/backfill/runs/<id>.json``, with
a hash of every section: a section that no longer has its recorded hash was edited by the
person and is theirs, so nothing here replaces or removes it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, get_args

from memtomem.backfill.model import Memory, MemoryKind, RunReport, SourceItem, SourceKind
from memtomem.errors import Mem2MemError

if TYPE_CHECKING:
    from memtomem.server.component_factory import Components

logger = logging.getLogger(__name__)

TAG = "backfill"
#: Below the project_local tier.
DIRNAME = "backfill"
STATE_REL = Path(".memtomem") / "backfill"
RUNS_REL = STATE_REL / "runs"
SOURCES_REL = STATE_REL / "sources"
HINTS_REL = STATE_REL / "hints.jsonl"
#: Small enough to read and edit by hand, and one file's re-index stays quick.
SECTIONS_PER_FILE = 30
#: A directory with fewer memories than this stays in its parent's file.
_MIN_SPLIT = 10
#: No honest memory is this long; it would be cut into several chunks.
_MAX_SECTION_CHARS = 4_000
_TITLE_CHARS = 100
_RECORD_VERSION = 1

#: ``writing`` until the run ends, so it also marks one that was killed. ``stopped`` ended
#: before it had read everything.
RunStatus = Literal["writing", "done", "stopped", "undone"]


class BackfillWriteError(Mem2MemError):
    """Backfill cannot write here. The message says why and what to do."""


# ── One memory as Markdown ────────────────────────────────────────────

# Bidirectional and zero-width controls can make a line read as something it is not.
# U+200C and U+200D stay: Persian, Indic scripts and emoji need them.
_HIDDEN_RE = re.compile(
    "[\x00-\x08\x0e-\x1b\x7f-\x84\x86-\x9f\u200b\u202a-\u202e\u2060-\u206f\ufeff]"
)
_CODE_SPAN_RE = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)")
_TAG_START_RE = re.compile(r"(?<!\\)<(?=[A-Za-z/!?])")
_WIKILINK_OPEN_RE = re.compile(r"\[(?=\[)")
# What Markdown reads as a block at the start of a line.
_BLOCK_START_RE = re.compile(r"#|>|\||`{3}|~{3}|\[|[-+*](?=\s|$)|([-*_])(?:\s*\1){2,}\s*$|=+\s*$")
_LIST_NUMBER_RE = re.compile(r"^(\d{1,9})([.)])(?=\s|$)")
_REF_RE = re.compile(r"(?:commit|pull|issue|session):[^\s`\[\]<>]{1,300}")
_ID_RE = re.compile(r"[0-9a-f]{8,64}")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_KINDS = frozenset(get_args(MemoryKind))


def _one_line(text: str) -> str:
    text = _HIDDEN_RE.sub("", text.encode("utf-8", "ignore").decode("utf-8"))
    return " ".join(text.split())


def _inline(text: str) -> str:
    """*text* on one line, with nothing in it that Markdown or the chunker acts on.

    A model wrote it from history that other people wrote, so an HTML comment, a tag or a
    ``[[link]]`` is shown as text. Tags in a code span already are.
    """
    text = _one_line(text)
    parts: list[str] = []
    at = 0
    for span in _CODE_SPAN_RE.finditer(text):
        parts += [_TAG_START_RE.sub(r"\\<", text[at : span.start()]), span[0]]
        at = span.end()
    parts.append(_TAG_START_RE.sub(r"\\<", text[at:]))
    # In code spans too: the chunker resolves links before it knows about code.
    return _WIKILINK_OPEN_RE.sub(r"[\\", "".join(parts))


def _paragraph(text: str) -> str:
    """:func:`_inline` text that stays a plain paragraph at the start of a line."""
    text = _inline(text)
    if _BLOCK_START_RE.match(text):
        return "\\" + text
    return _LIST_NUMBER_RE.sub(r"\1\\\2", text)


def _path(path: str) -> str | None:
    """*path* if it can be cited as a file of this repository."""
    path = path.strip().removeprefix("./")
    if not path or path != _one_line(path) or "`" in path or "[[" in path or "\\" in path:
        return None
    if path.startswith(("/", "~")) or ".." in path.split("/"):
        return None
    return path


def memory_id(memory: Memory) -> str:
    if _ID_RE.fullmatch(memory.id):
        return memory.id
    return hashlib.sha256(memory.id.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def title_of(memory: Memory) -> str:
    title = _inline(memory.title) or _inline(memory.statement)
    return title if len(title) <= _TITLE_CHARS else title[: _TITLE_CHARS - 1].rstrip() + "…"


def render_section(
    memory: Memory, *, head: str, created: str, title: str | None = None, max_chars: int = 2_000
) -> str:
    """The section for one memory, in the layout ``mm add`` writes.

    ``> backfill:`` holds the memory's id. The chunker strips the whole quoted header, so
    neither it nor the tags are searched as text. ``Checked:`` is a citation that
    ``mm memory verify`` reads, compared with the commit in the ``git-head-`` tag.
    """
    kind = memory.kind if memory.kind in _KINDS else "context"
    tags = [TAG, kind]
    if _SHA_RE.fullmatch(head):
        tags.append(f"git-head-{head}")
    proof = _path(memory.proof.path)
    required = [_paragraph(memory.statement)]
    if why := _inline(memory.why):
        required.append(f"Why: {why}")
    if gloss := _paragraph(memory.gloss):
        required.append(gloss)
    required.append(f"Checked: `{proof}:{max(1, memory.proof.line)}` at {head[:12]}")
    refs = [r for r in memory.sources if _REF_RE.fullmatch(r)]
    date = _one_line(memory.date)
    required.append(f"Source: {', '.join(refs)}" + (f" ({date})" if date else ""))

    optional: list[str] = []
    files = [p for p in map(_path, memory.paths) if p and p != proof]
    if files:
        optional.append("Files: " + ", ".join(f"`{p}`" for p in dict.fromkeys(files[:3])))
    terms = [t for t in map(_inline, memory.search_terms) if t]
    if terms:
        optional.append("Also: " + ", ".join(dict.fromkeys(terms)))
    # One chunk per memory: what only helps search goes before the section gets too long.
    while optional and len("\n\n".join(required + optional)) > max_chars:
        optional.pop()
    if gloss and len("\n\n".join(required + optional)) > max_chars:
        required.remove(gloss)
    body = "\n\n".join(required + optional)
    header = (
        f"> created: {created}\n> {TAG}: {memory_id(memory)}\n"
        f"> tags: {json.dumps(tags, ensure_ascii=False)}"
    )
    return f"## {title or title_of(memory)}\n\n{header}\n\n{body}\n"


def _refusal(memory: Memory) -> str | None:
    """Why *memory* is not written, whatever its section looks like."""
    if not _one_line(memory.statement):
        return "empty"
    if _path(memory.proof.path) is None:
        return "no_proof"
    if not any(_REF_RE.fullmatch(r) for r in memory.sources):
        return "no_source"
    return None


# ── Sections in a file ────────────────────────────────────────────────

_SECTION_HEADING_RE = re.compile(r"#{1,2}\s+\S")
_HEADER_LINE_RE = re.compile(rf"^> (created|{TAG}): (.*)$")


@dataclass(frozen=True)
class Section:
    """The exact text from one ``#``/``##`` heading to the next. ``id`` only if a run wrote it."""

    text: str
    title: str = ""
    id: str | None = None
    created: str = ""

    @property
    def hash(self) -> str:
        return section_hash(self.text)


def section_hash(text: str) -> str:
    """Of the text without what an editor or a neighbouring section changes: line ends, blanks."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    return hashlib.sha256("\n".join(lines).strip().encode()).hexdigest()


def split_sections(text: str) -> list[Section]:
    """*text* cut at its top headings as the chunker sees them. Joined, the parts are *text*."""
    from memtomem.chunking.base import split_source_lines
    from memtomem.chunking.markdown import _fence_line_set, _frontmatter_line_set

    lines = split_source_lines(text, keepends=True)
    skipped = _fence_line_set(text) | _frontmatter_line_set(text)
    starts = [
        n
        for n, line in enumerate(lines)
        if n + 1 not in skipped and _SECTION_HEADING_RE.match(line)
    ]
    cuts = sorted({0, *starts, len(lines)})
    return [_section(lines[a:b], a in set(starts)) for a, b in zip(cuts, cuts[1:], strict=False)]


def _section(lines: list[str], headed: bool) -> Section:
    text = "".join(lines)
    if not headed:
        return Section(text)
    header: dict[str, str] = {}
    quoted = False
    for line in lines[1:]:
        if line.startswith(">"):
            quoted = True
            if m := _HEADER_LINE_RE.match(line.rstrip()):
                header.setdefault(m[1], m[2].strip())
        elif quoted or line.strip():
            break
    found = header.get(TAG, "")
    return Section(
        text,
        title=lines[0].lstrip("#").strip(),
        id=found if _ID_RE.fullmatch(found) else None,
        created=header.get("created", ""),
    )


# ── Which file ────────────────────────────────────────────────────────

_WINDOWS_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"{d}{n}" for d in ("com", "lpt") for n in range(1, 10))}
)


def _slug(parts: Sequence[str]) -> str:
    slug = re.sub(r"[^\w.]+", "-", "-".join(parts).lower()).strip("-._")[:60].rstrip("-._")
    return f"{slug}-files" if slug.partition(".")[0] in _WINDOWS_NAMES else slug or "general"


_TEST_PATH_RE = re.compile(r"(?:^|/)(?:tests?|__tests__|specs?)/")


class Areas:
    """Which file a memory about a path goes to: its top directory, or a deeper one where many
    memories meet.

    Decided once from *paths*, about one for each memory to come. A run is saved in parts, and
    judging each part alone would put them all in the top directory's files.
    """

    def __init__(self, paths: Iterable[str]) -> None:
        self._stems: dict[tuple[str, ...], str] = {}
        grouped: dict[str, list[tuple[str, ...]]] = defaultdict(list)
        for path in filter(None, map(_path, paths)):
            if parts := PurePosixPath(path).parts[:-1]:
                grouped[parts[0]].append(parts)
        for top, rows in grouped.items():
            self._place(rows, (top,), (top,))

    def _place(
        self, rows: list[tuple[str, ...]], directory: tuple[str, ...], name: tuple[str, ...]
    ) -> None:
        self._stems[directory] = _slug(name)
        if len(rows) <= SECTIONS_PER_FILE:
            return
        children: dict[str, list[tuple[str, ...]]] = defaultdict(list)
        for row in rows:
            if len(row) > len(directory):
                children[row[len(directory)]].append(row)
        for child, inside in children.items():
            if len(inside) >= _MIN_SPLIT:
                # A directory that holds everything says nothing about its memories.
                alone = len(inside) == len(rows)
                self._place(inside, (*directory, child), name if alone else (*name, child))

    def stem(self, memory: Memory) -> str:
        path = subject_path(memory)
        if path is None:
            return "general"
        parts = PurePosixPath(path).parts[:-1]
        for depth in range(len(parts), 0, -1):
            if (stem := self._stems.get(parts[:depth])) is not None:
                return stem
        return _slug(parts[:1]) if parts else "top-level"


def subject_path(memory: Memory) -> str | None:
    """The file a memory is about: the one that proves it, or the first it names.

    A test often proves what is true of the code it tests, so another file goes first.
    """
    paths = [p for p in map(_path, [memory.proof.path, *memory.paths]) if p]
    return next((p for p in paths if not _TEST_PATH_RE.search(p)), paths[0] if paths else None)


# ── Run records ───────────────────────────────────────────────────────


@dataclass
class RunRecord:
    id: str
    created_at: str
    status: RunStatus = "writing"
    head: str = ""
    agent: str = ""
    model: str | None = None
    memories: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Id -> ``file`` (name in the backfill directory), ``hash`` of the section as written and,
    where it took the place of an earlier run's section, ``replaced`` (``run`` and ``text``)."""
    files: dict[str, str] = field(default_factory=dict)
    """File name -> SHA-256 of its bytes after this run wrote it."""
    processed_refs: list[str] = field(default_factory=list)
    outcome: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)
    kept_on_undo: list[str] = field(default_factory=list)
    version: int = _RECORD_VERSION


def _state_path(project_root: Path, rel: Path) -> Path:
    """*rel* in the project, refusing a linked directory: it could lead out of the project."""
    from memtomem.memory_scope import ProjectEntryRelinked, refuse_relinked_project_entry

    try:
        refuse_relinked_project_entry(project_root, rel, judge_leaf=True)
    except ProjectEntryRelinked as exc:
        raise BackfillWriteError(str(exc)) from exc
    return project_root / rel


def runs_dir(project_root: Path) -> Path:
    return _state_path(project_root, RUNS_REL)


def load_runs(project_root: Path) -> list[RunRecord]:
    """Every readable record, oldest first.

    One that cannot be read is skipped. That is safe: its sections then have no recorded
    hash, so they count as the person's own.
    """
    records: list[RunRecord] = []
    for path in sorted(runs_dir(project_root).glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["version"] != _RECORD_VERSION or data["id"] != path.stem:
                raise ValueError("not a record this version reads")
            records.append(RunRecord(**data))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Skipping backfill record %s: %s", path.name, exc)
    return sorted(records, key=lambda r: (r.created_at, r.id))


def _save(project_root: Path, record: RunRecord) -> None:
    from memtomem.context._atomic import atomic_write_text

    text = json.dumps(asdict(record), ensure_ascii=False)
    atomic_write_text(prepare_state(project_root, RUNS_REL) / f"{record.id}.json", text + "\n")


def prepare_state(project_root: Path, rel: Path = STATE_REL) -> Path:
    """The directory for what memtomem keeps beside the memories, made if it is not there."""
    from memtomem.context._atomic import atomic_write_text

    directory = _state_path(project_root, rel)
    directory.mkdir(parents=True, exist_ok=True)
    # The project's ``.gitignore`` covers ``.memtomem/*.local/`` only, and the records name
    # sessions on this computer.
    ignore = project_root / STATE_REL / ".gitignore"
    if not ignore.exists():
        atomic_write_text(ignore, "*\n", mode=0o644)
    return directory


# ── Source text that Git does not have ────────────────────────────────

_KEPT_REF_RE = re.compile(r"(pull|issue):(\d{1,12})")


def _source_path(directory: Path, ref: str) -> Path | None:
    match = _KEPT_REF_RE.fullmatch(ref)
    return directory / f"{match[1]}-{match[2]}.json" if match else None


def load_source(project_root: Path, ref: str) -> SourceItem | None:
    """The masked text of a pull request or issue, if a run kept it."""
    try:
        path = _source_path(_state_path(project_root, SOURCES_REL), ref)
        if path is None:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        kind: SourceKind = "pull" if ref.startswith("pull:") else "issue"
        return SourceItem(ref, kind, str(data["date"]), str(data["title"]), str(data["text"]))
    except (OSError, ValueError, KeyError, TypeError, BackfillWriteError):
        return None


def _keep_sources(project_root: Path, items: Iterable[SourceItem]) -> None:
    from memtomem.context._atomic import atomic_write_text

    for item in items:
        directory = prepare_state(project_root, SOURCES_REL)
        if path := _source_path(directory, item.ref):
            data = {"ref": item.ref, "date": item.date, "title": item.title, "text": item.text}
            atomic_write_text(path, json.dumps(data, ensure_ascii=False) + "\n")


def cited_refs(section: str) -> tuple[str, ...]:
    """The sources that a section written by a run names, in its order."""
    line = next((x for x in section.splitlines() if x.startswith("Source: ")), "")
    return tuple(dict.fromkeys(ref.rstrip(",") for ref in _REF_RE.findall(line)))


def _drop_unused_sources(project_root: Path, files: dict[str, list[Section]]) -> None:
    """Remove the kept text that no section cites, an edited one included, and no hint finds."""
    directory = _state_path(project_root, SOURCES_REL)
    cited = {
        _source_path(directory, ref)
        for sections in files.values()
        for section in sections
        if section.id
        for ref in cited_refs(section.text)
    }
    cited |= {_source_path(directory, ref) for ref in load_hints(project_root)}
    for path in directory.glob("*.json"):
        if path not in cited:
            path.unlink(missing_ok=True)


# ── Questions that lead to a source (``hints``) ───────────────────────

_HINTED_REF_RE = re.compile(r"commit:[0-9a-f]{7,64}|(?:pull|issue):\d{1,12}")


def _hint_rows(project_root: Path) -> list[dict[str, str]]:
    try:
        data = _state_path(project_root, HINTS_REL).read_bytes()
    except OSError:
        return []
    rows = []
    for line in data.decode("utf-8", "replace").split("\n"):
        try:
            row = json.loads(line)
            rows.append({key: str(row[key]) for key in ("run", "ref", "text")})
        except (ValueError, KeyError, TypeError):
            continue  # Blank, or cut off when a run was killed.
    return rows


def load_hints(project_root: Path) -> dict[str, str]:
    """Ref -> questions it answers, the newest run's. For searching only, never to be shown."""
    return {row["ref"]: row["text"] for row in _hint_rows(project_root)}


def _append_hints(project_root: Path, run: str, hints: dict[str, str]) -> None:
    prepare_state(project_root)
    path = _state_path(project_root, HINTS_REL)
    lines = [
        json.dumps({"run": run, "ref": r, "text": t}, ensure_ascii=False) for r, t in hints.items()
    ]
    with path.open("ab") as file:
        # The line feed in front ends a line that a killed run left open.
        file.write(("\n" + "\n".join(lines) + "\n").encode("utf-8", "replace"))


def _drop_hints(project_root: Path, run: str) -> None:
    from memtomem.context._atomic import atomic_write_text

    rows = _hint_rows(project_root)
    kept = [json.dumps(row, ensure_ascii=False) for row in rows if row["run"] != run]
    if len(kept) == len(rows):
        return
    path = _state_path(project_root, HINTS_REL)
    if kept:
        atomic_write_text(path, "\n".join(kept) + "\n")
    else:
        path.unlink(missing_ok=True)


def known_refs(project_root: Path) -> frozenset[str]:
    """Sources whose memories are saved, so the next run need not read them.

    A run that was stopped or killed counts for what it had saved.
    """
    return frozenset(
        ref for r in load_runs(project_root) if r.status != "undone" for ref in r.processed_refs
    )


def is_running(project_root: Path) -> bool:
    """Whether a backfill or undo holds the lock now. Creates nothing."""
    from memtomem.context._atomic import _file_lock

    lock = runs_dir(project_root).parent / ".lock"
    if not lock.exists():
        return False
    try:
        with _file_lock(lock, timeout=0):
            return False
    except TimeoutError:
        return True


@contextmanager
def run_lock(project_root: Path) -> Iterator[None]:
    """One backfill or undo at a time in a project. A second one is refused, not queued."""
    from memtomem.context._atomic import _file_lock

    lock = prepare_state(project_root) / ".lock"
    manager = _file_lock(lock, timeout=0.2)
    try:
        manager.__enter__()
    except TimeoutError as exc:
        raise BackfillWriteError(
            "another mm backfill is running in this project; wait for it to finish."
        ) from exc
    try:
        yield
    finally:
        manager.__exit__(None, None, None)


# ── Files and index ───────────────────────────────────────────────────


class _FileRefused(Exception):
    """This file was left as it was. The message is for the person."""


def backfill_dir(comp: Components, project_root: Path) -> Path:
    """The directory the sections go to, after the gates every project-tier write passes."""
    from memtomem.memory_scope import (
        MemoryScopeError,
        is_project_tier_registered,
        project_tier_registration_error,
        resolve_project_tier_write_dir,
        resolve_scope_target,
    )

    registered = comp.config.indexing.project_memory_dirs
    try:
        tier = resolve_project_tier_write_dir("project_local", project_root)
        if not is_project_tier_registered(tier, registered):
            raise BackfillWriteError(project_tier_registration_error(tier, "project_local"))
        return resolve_scope_target(
            tier, DIRNAME, scope="project_local", project_memory_dirs=registered
        )
    except MemoryScopeError as exc:
        raise BackfillWriteError(str(exc)) from exc


def check_target(comp: Components, project_root: Path) -> None:
    """Refuse before any text is sent to an agent if its memories could not be stored."""
    target = backfill_dir(comp, project_root) / "general.md"
    if comp.index_engine.is_excluded(target) or comp.index_engine.is_read_only_source(target):
        raise BackfillWriteError(
            f"your configuration excludes {target.parent} from indexing or makes it read-only "
            "(indexing.exclude_patterns, indexing.read_only_memory_dirs)."
        )


class _Files:
    """The sections in the backfill directory. A file is parsed again only when it changed."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._seen: dict[str, tuple[tuple[int, int, int], list[Section]]] = {}

    def read(self) -> dict[str, list[Section]]:
        """File name -> its sections. One that cannot be read is left out and left alone."""
        found: dict[str, list[Section]] = {}
        directory = self._directory
        for path in sorted(directory.glob("*.md")) if directory.is_dir() else ():
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
                version = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
                known = self._seen.get(path.name)
                if known is None or known[0] != version:
                    known = (version, split_sections(path.read_bytes().decode("utf-8")))
                    self._seen[path.name] = known
                found[path.name] = known[1]
            except (OSError, UnicodeDecodeError) as exc:
                logger.warning("Skipping %s: %s", path, exc)
        return found


def _scan(directory: Path) -> dict[str, list[Section]]:
    return _Files(directory).read()


async def _change_file(
    comp: Components,
    directory: Path,
    name: str,
    edit: Callable[[str], str],
    before_write: Callable[[str], None],
    ours: str | None = None,
) -> list[str]:
    """Rewrite one file and its index rows under the locks every memory writer takes.

    *edit* gets the text as it is under the lock and returns the new one; text without
    content removes the file. *before_write* sees the new text just before it lands. *ours* is
    the SHA-256 of the file as this run last wrote it. Returns problems with the index; the
    file is written then, and ``mm index`` can retry.
    """
    from memtomem.context._atomic import (
        _CRUD_SIDECAR_LOCK_BUDGET_S,
        AppendLockError,
        async_writable_memory_file_lock,
        atomic_write_bytes,
    )
    from memtomem.memory_scope import MemoryScopeError, resolve_scope_target
    from memtomem.tools.memory_mutation import preflight_refusal
    from memtomem.tools.memory_writer import read_for_append

    engine = comp.index_engine
    try:
        path = resolve_scope_target(
            directory,
            name,
            scope="project_local",
            project_memory_dirs=comp.config.indexing.project_memory_dirs,
        )
    except MemoryScopeError as exc:
        raise _FileRefused(str(exc)) from exc
    if path != directory / name:
        # A link to another memory of this tier: an atomic replace would write there.
        raise _FileRefused(f"{name} is a link.")
    if engine.is_excluded(path) or engine.is_read_only_source(path):
        raise _FileRefused(f"{name} is excluded from indexing or read-only.")
    try:
        async with async_writable_memory_file_lock(
            path, resolved_append=True, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S
        ):
            judged = read_for_append(path)
            if hashlib.sha256(judged.data).hexdigest() != ours:
                # Not needed for the bytes this run wrote and indexed itself, and a run comes
                # back to its files often.
                refusal, judged = await preflight_refusal(
                    engine, path, op="mm backfill", needs_valve=False, surface="cli"
                )
                if refusal is not None:
                    raise _FileRefused(refusal.removeprefix("Error: "))
            try:
                old = judged.data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise _FileRefused(f"{name} is not UTF-8 text.") from exc
            new = edit(old)
            if new == old:
                return []
            if new.strip() and engine.preview_redaction_decision(path, new) != "pass":
                # Every section passed alone, so only the file as a whole matches a pattern.
                # Indexing it would be refused and hide what it already holds.
                raise _FileRefused(f"{name} would match a privacy pattern as a whole.")

            def unchanged() -> None:
                # An editor takes no lock. Its save between our read and now must win.
                current = path.read_bytes() if path.exists() else b""
                if current != judged.data:
                    raise _FileRefused(f"{name} was changed while it was being written.")

            before_write(new)
            if not new.strip():
                unchanged()
                path.unlink(missing_ok=True)
                await comp.storage.delete_by_source(path)
                return []
            mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
            atomic_write_bytes(path, new.encode(), mode=mode, before_replace=unchanged)
            try:
                # No namespace: the project's rules decide, and a file already indexed keeps
                # its own.
                stats = await engine.index_file(
                    path,
                    ingress_guarded=True,
                    lock_held=True,
                    hold_if_relinked=True,
                    purge_if_excluded=True,
                )
            except Exception as exc:  # noqa: BLE001 - the file is written; the others go on
                logger.warning("Indexing %s failed", path, exc_info=True)
                return [f"{name} is written but not indexed: {exc}"]
            if stats.excluded_files or stats.relinked_files:
                return [f"{name} is written but not indexed."]
            return [f"{name}: {error}" for error in stats.errors]
    except (AppendLockError, TimeoutError) as exc:
        raise _FileRefused(f"{name} is locked by another process.") from exc
    except OSError as exc:
        raise _FileRefused(f"{name}: {exc.strerror or exc}") from exc


# ── Writing a run ─────────────────────────────────────────────────────


class RunWriter:
    """One run, saved in parts so that it can be searched and stopped while it goes on.

    The caller holds :func:`run_lock` throughout. Every part goes into one record, written
    before each file changes, so whatever is on disk can be undone at any time. Sources are
    recorded as read only once their memories are in the files.
    """

    def __init__(
        self,
        comp: Components,
        project_root: Path,
        head: str,
        *,
        agent: str = "",
        model: str | None = None,
        paths: Iterable[str] = (),
        items: Iterable[SourceItem] = (),
    ) -> None:
        now = datetime.now(timezone.utc)
        self.record = RunRecord(
            id=f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(2)}",
            created_at=now.isoformat(timespec="microseconds"),
            head=head,
            agent=agent,
            model=model,
        )
        self._comp = comp
        self._root = project_root
        self._directory = backfill_dir(comp, project_root)
        self._areas = Areas(paths)
        self._tracked = _tracked_paths(project_root, head)
        # Git keeps what a commit said. For these only this run has the text.
        self._keepable = {i.ref: i for i in items if _KEPT_REF_RE.fullmatch(i.ref)}
        self._files = _Files(self._directory)
        self._outcome: Counter[str] = Counter()
        self._refs: set[str] = set()
        self._hinted = False
        self._taken: set[str] = set()
        self._max_chars = min(2_000, comp.config.indexing.max_chunk_tokens * 4)
        runs = load_runs(project_root)
        self._owners = {
            (key, entry["hash"]): run.id for run in runs for key, entry in run.memories.items()
        }
        self._earlier = [
            (run.memories.keys(), frozenset(run.processed_refs))
            for run in runs
            if run.status != "undone"
        ]

    @property
    def saved(self) -> int:
        """Memories this run has written, new and updated."""
        return len(self.record.memories)

    async def save(self, memories: Sequence[Memory], refs: Iterable[str]) -> None:
        """Write and index one part, touching only the files it adds to.

        A memory already in a file is replaced only if its section is as a run wrote it; one
        the person deleted stays deleted. A file that cannot be changed now is left alone and
        its new memories go to another one.
        """
        self._directory.mkdir(parents=True, exist_ok=True)
        files = self._files.read()
        home = {s.id: name for name, sections in files.items() for s in sections if s.id}
        left = self._accept([self._with_known_paths(m) for m in memories], home)
        cited = {ref for memory in left.values() for ref in memory.sources}
        _keep_sources(self._root, [self._keepable[r] for r in cited & self._keepable.keys()])
        refused: dict[str, str] = {}
        for _attempt in range(2):
            work = self._assign(left, home, files, refused)
            left = {}
            for name, batch in work.items():
                if name not in refused:
                    try:
                        await self._write(name, batch)
                        continue
                    except _FileRefused as exc:
                        refused[name] = str(exc)
                left |= batch
            if not left:
                break
        self._comp.search_pipeline.invalidate_cache()
        unread: set[str] = set()
        if left:
            self._outcome["not_written"] += len(left)
            known = self.record.errors
            known += [e for e in dict.fromkeys(refused.values()) if e not in known]
            unread = {ref for memory in left.values() for ref in memory.sources}
        self._refs |= set(refs) - unread
        self.record.processed_refs = sorted(self._refs)
        self.record.outcome = dict(self._outcome)
        self._store()

    def add_hints(self, hints: dict[str, str]) -> None:
        """Keep questions that lead to a source, for ``mm why`` to search in.

        Those about a session are left out: its text is not kept, so there is nothing to find.
        """
        from memtomem.backfill.sources.text import mask_secrets

        kept = {
            ref: text
            for ref, raw in hints.items()
            if _HINTED_REF_RE.fullmatch(ref) and (text := mask_secrets(raw)[0].strip())
        }
        if not kept:
            return
        # The record first: without one, ``undo`` could not take them back.
        self._store()
        self._hinted = True
        _keep_sources(self._root, [self._keepable[r] for r in kept.keys() & self._keepable.keys()])
        _append_hints(self._root, self.record.id, kept)

    def abandon(self) -> None:
        """Leave no trace of a run that failed before it had read anything."""
        if self._hinted:
            _drop_hints(self._root, self.record.id)
            _drop_unused_sources(self._root, self._files.read())
            (runs_dir(self._root) / f"{self.record.id}.json").unlink(missing_ok=True)

    def finish(self, report: RunReport, *, complete: bool = True) -> RunRecord:
        """Close the record. A run that saved nothing and read nothing leaves none."""
        self.record.report = asdict(report)
        self.record.status = "done" if complete else "stopped"
        if complete or self._refs or self.record.memories or self._hinted:
            self._store()
        return self.record

    def _with_known_paths(self, memory: Memory) -> Memory:
        """Without the files that history names and HEAD no longer has."""
        if self._tracked is None:
            return memory
        return replace(memory, paths=tuple(p for p in memory.paths if p in self._tracked))

    def _store(self) -> None:
        _save(self._root, self.record)

    def _accept(self, memories: Sequence[Memory], home: dict[str, str]) -> dict[str, Memory]:
        accepted: dict[str, Memory] = {}
        for memory in memories:
            key = memory_id(memory)
            reason = _refusal(memory) or _blocked(memory, self.record)
            if reason is None and key in self._taken:
                reason = "duplicate"
            elif reason is None and key not in home and self._was_deleted(key, memory):
                reason = "removed_by_hand"
            if reason is not None:
                self._outcome[reason] += 1
                continue
            self._taken.add(key)
            accepted[key] = memory
        return accepted

    def _was_deleted(self, key: str, memory: Memory) -> bool:
        """Whether an earlier run had this memory in a file that no longer has it.

        A run that was killed may have recorded a memory it did not get to write. Its sources
        are not recorded as read then.
        """
        return any(key in keys and refs.issuperset(memory.sources) for keys, refs in self._earlier)

    def _assign(
        self,
        memories: dict[str, Memory],
        home: dict[str, str],
        files: dict[str, list[Section]],
        refused: dict[str, str],
    ) -> dict[str, dict[str, Memory]]:
        """File name -> the memories to put there: where they are now, or a file with room."""
        from memtomem.chunking.markdown import unclosed_fence

        room: dict[str, int] = {}

        def free(name: str) -> int:
            if name not in room:
                sections = files.get(name, [])
                # A fence somebody left open would swallow whatever comes after it.
                full = (
                    name in refused
                    or unclosed_fence("".join(s.text for s in sections)) is not None
                    or (name not in files and (self._directory / name).exists())
                )
                room[name] = 0 if full else SECTIONS_PER_FILE - len(sections)
            return room[name]

        work: dict[str, dict[str, Memory]] = defaultdict(dict)
        for key, memory in memories.items():
            if key in home:
                work[home[key]][key] = memory
                continue
            stem = self._areas.stem(memory)
            path = self._directory / f"{stem}.md"
            engine = self._comp.index_engine
            if engine.is_excluded(path) or engine.is_read_only_source(path):
                stem = "general"  # e.g. a ``credentials`` directory: the name alone is denied
            name, part = f"{stem}.md", 1
            while free(name) <= 0:
                part += 1
                name = f"{stem}-{part}.md"
            room[name] -= 1
            work[name][key] = memory
        return work

    async def _write(self, name: str, batch: dict[str, Memory]) -> None:
        record = self.record
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        edit = _Merge(batch, self._owners, record.head, created, self._max_chars)
        file_before = record.files.get(name)

        def before_write(new: str) -> None:
            record.memories.update({k: {"file": name, **v} for k, v in edit.entries.items()})
            record.files[name] = hashlib.sha256(new.encode()).hexdigest()
            self._store()

        try:
            record.errors += await _change_file(
                self._comp, self._directory, name, edit, before_write, file_before
            )
        except _FileRefused:
            for key in edit.entries:
                record.memories.pop(key, None)
            if file_before is None:
                record.files.pop(name, None)
            else:
                record.files[name] = file_before
            raise
        self._outcome.update(edit.outcome)


def _tracked_paths(project_root: Path, head: str) -> frozenset[str] | None:
    """Every file and directory at *head*, or ``None`` if Git cannot say."""
    from memtomem.backfill.tree import HistoryError, git

    if not _SHA_RE.fullmatch(head):
        return None
    try:
        out = git(project_root, "ls-tree", "-r", "-z", "--name-only", head)
    except HistoryError:
        return None
    files = [os.fsdecode(raw) for raw in out.split(b"\0") if raw]
    parents = {str(parent) for path in files for parent in PurePosixPath(path).parents}
    return frozenset(files) | parents | {f"{parent}/" for parent in parents}


async def write_memories(
    comp: Components,
    project_root: Path,
    memories: Sequence[Memory],
    report: RunReport,
    processed_refs: Iterable[str],
) -> RunRecord:
    """A whole run in one part. The caller holds :func:`run_lock`."""
    paths = [p for p in map(subject_path, memories) if p]
    run = RunWriter(comp, project_root, report.head, paths=paths)
    await run.save(memories, processed_refs)
    return run.finish(report)


def _blocked(memory: Memory, record: RunRecord) -> str | None:
    """The write guard's answer for exactly the text that would land in the file."""
    from memtomem import privacy

    section = render_section(memory, head=record.head, created=record.created_at)
    if len(section) > _MAX_SECTION_CHARS:
        return "too_long"
    guard = privacy.enforce_write_guard(
        section,
        surface="cli_mm_backfill",
        scope="project_local",
        audit_context={"memory": memory_id(memory)},
    )
    return None if guard.decision == "pass" else "secret"


@dataclass
class _Merge:
    """Put a batch of memories into one file's text, around what the person wrote there."""

    batch: dict[str, Memory]
    owners: dict[tuple[str, str], str]
    head: str
    created: str
    max_chars: int
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    outcome: Counter[str] = field(default_factory=Counter)

    def __call__(self, text: str) -> str:
        sections = split_sections(text)
        titles = {s.title for s in sections if s.title}
        parts: list[str] = []
        seen: set[str] = set()
        for section in sections:
            memory = self.batch.get(section.id or "")
            if memory is None or section.id is None or section.id in seen:
                parts.append(section.text)
                continue
            seen.add(section.id)
            parts.append(self._replace(section, memory, titles - {section.title}))
        merged = "".join(parts)
        for key, memory in self.batch.items():
            if key in seen:
                continue
            title = self._title(memory, titles)
            titles.add(title)
            new = self._render(memory, title, self.created)
            self.entries[key] = {"hash": section_hash(new)}
            self.outcome["added"] += 1
            if merged and not merged.endswith("\n"):
                merged += "\n"
            merged += ("\n" if merged.strip() else "") + new
        return merged

    def _replace(self, section: Section, memory: Memory, titles: set[str]) -> str:
        key = memory_id(memory)
        owner = self.owners.get((key, section.hash))
        if owner is None:
            self.outcome["kept_edited"] += 1
            return section.text
        # The first writing time stays, so a section with nothing new in it is left alone.
        new = self._render(memory, self._title(memory, titles), section.created or self.created)
        if section_hash(new) == section.hash:
            self.outcome["unchanged"] += 1
            return section.text
        self.entries[key] = {
            "hash": section_hash(new),
            "replaced": {"run": owner, "text": section.text},
        }
        self.outcome["replaced"] += 1
        return new + _trailing_blank_lines(section.text)

    def _render(self, memory: Memory, title: str, created: str) -> str:
        return render_section(
            memory, head=self.head, created=created, title=title, max_chars=self.max_chars
        )

    @staticmethod
    def _title(memory: Memory, taken: set[str]) -> str:
        """Neighbouring sections with one heading are merged into one chunk, so none share it."""
        title = title_of(memory)
        return title if title not in taken else f"{title} ({memory_id(memory)})"


def _trailing_blank_lines(text: str) -> str:
    kept = text.rstrip()
    return "\n" * max(0, text[len(kept) :].count("\n") - 1)


# ── Status and undo ───────────────────────────────────────────────────


@dataclass
class RunState:
    """What is in the files now of what one run wrote."""

    untouched: int = 0
    edited: list[str] = field(default_factory=list)
    replaced_later: int = 0
    gone: int = 0


@dataclass
class UndoResult:
    run: str
    removed: int = 0
    restored: int = 0
    kept: list[str] = field(default_factory=list)
    """``file: title`` of every section the person had edited."""
    replaced_later: int = 0
    gone: int = 0
    errors: list[str] = field(default_factory=list)


def _whose(run: RunRecord, section: Section, hashes: set[tuple[str, str]]) -> str:
    """``mine``, ``later`` (another run rewrote it) or ``edited``, for a section of *run*."""
    key = section.id or ""
    if section.hash == run.memories[key]["hash"]:
        return "mine"
    return "later" if (key, section.hash) in hashes else "edited"


def _hashes(runs: Iterable[RunRecord]) -> set[tuple[str, str]]:
    return {(key, entry["hash"]) for run in runs for key, entry in run.memories.items()}


def run_states(project_root: Path) -> list[tuple[RunRecord, RunState]]:
    """Every run with what is left of it, oldest first. Reads files only."""
    from memtomem.memory_scope import project_tier_dir

    runs = load_runs(project_root)
    hashes = _hashes(runs)
    files = _scan(project_tier_dir("project_local", project_root) / DIRNAME)
    states = []
    for run in runs:
        state = RunState()
        seen: set[str] = set()
        for name, sections in files.items():
            for section in sections:
                if section.id not in run.memories:
                    continue
                seen.add(section.id or "")
                match _whose(run, section, hashes):
                    case "mine":
                        state.untouched += 1
                    case "later":
                        state.replaced_later += 1
                    case _:
                        state.edited.append(f"{name}: {section.title}")
        state.gone = len(run.memories.keys() - seen)
        states.append((run, state))
    return states


def pick_run(runs: Sequence[RunRecord], wanted: str | None) -> RunRecord:
    """The run named by *wanted* (or the start of its id), or the newest that wrote anything."""
    active = [r for r in runs if r.status != "undone"]
    if wanted is None:
        if not active:
            raise BackfillWriteError("there is no backfill run to undo in this project.")
        return next((r for r in reversed(active) if r.memories), active[-1])
    matches = [r for r in runs if r.id == wanted] or [r for r in runs if r.id.startswith(wanted)]
    if len(matches) != 1:
        problem = "matches several runs" if matches else "is not a run of this project"
        raise BackfillWriteError(f"{wanted!r} {problem}; `mm backfill status` lists them.")
    if matches[0].status == "undone":
        raise BackfillWriteError(f"run {matches[0].id} is already undone.")
    return matches[0]


async def undo_run(comp: Components, project_root: Path, run_id: str) -> UndoResult:
    """Take back one run: its untouched sections and their index rows go, edited ones stay.

    A section it had put in the place of an earlier run's gets the earlier text back. Its
    sources count as unread again. The caller holds :func:`run_lock`.
    """
    runs = load_runs(project_root)
    record = pick_run(runs, run_id)
    active = {r.id for r in runs if r.status != "undone"} - {record.id}
    hashes = _hashes(runs)
    directory = backfill_dir(comp, project_root)
    result = UndoResult(run=record.id)
    found: set[str] = set()
    for name, sections in _scan(directory).items():
        if not any(s.id in record.memories for s in sections):
            continue
        edit = _TakeBack(record, active, hashes)
        try:
            result.errors += await _change_file(comp, directory, name, edit, lambda _new: None)
        except _FileRefused as exc:
            result.errors.append(str(exc))
            found.update(s.id for s in sections if s.id)
            continue
        found |= edit.seen
        result.removed += edit.removed
        result.restored += edit.restored
        result.replaced_later += edit.later
        result.kept += [f"{name}: {title}" for title in edit.kept]
    comp.search_pipeline.invalidate_cache()
    result.gone = len(record.memories.keys() - found)
    now = _scan(directory)
    _drop_hints(project_root, record.id)
    _drop_unused_sources(project_root, now)
    left = any(
        s.id in record.memories and _whose(record, s, hashes) == "mine"
        for sections in now.values()
        for s in sections
    )
    if not left:
        # With a file still refused the run stays open, so ``undo`` can be run again.
        record.status = "undone"
        record.kept_on_undo = result.kept
        _save(project_root, record)
    return result


@dataclass
class _TakeBack:
    record: RunRecord
    active: set[str]
    hashes: set[tuple[str, str]]
    removed: int = 0
    restored: int = 0
    later: int = 0
    kept: list[str] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)

    def __call__(self, text: str) -> str:
        parts: list[str] = []
        for section in split_sections(text):
            if section.id is None or section.id not in self.record.memories:
                parts.append(section.text)
                continue
            self.seen.add(section.id)
            whose = _whose(self.record, section, self.hashes)
            if whose == "mine":
                earlier = self.record.memories[section.id].get("replaced")
                if earlier and earlier["run"] in self.active:
                    parts.append(earlier["text"])
                    self.restored += 1
                else:
                    self.removed += 1
                continue
            parts.append(section.text)
            if whose == "later":
                self.later += 1
            else:
                self.kept.append(section.title)
        return "".join(parts)
