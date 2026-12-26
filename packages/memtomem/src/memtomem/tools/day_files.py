"""The entries of a shared day file, one by one (ADR-0051 §5).

A day file holds many entries, so two branches that change it in place conflict
in git, or worse, are merged line by line. In a repository that opted in to
entry files an entry leaves its day file when it is changed
(``tools/entry_replacement.py``), and :func:`split_day_files` moves all of them
at once.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from memtomem.chunking.markdown import _fence_line_set
from memtomem.memory_scope import (
    SPLIT_DAY_FILE_LINE,
    is_day_file_name,
    resolve_entry_target,
)

_H2_RE = re.compile(r"## \S")
#: The header ``memory_writer.format_entry_block`` puts under an entry's heading.
#: An ``## `` line without it is part of the entry it is in.
CREATED_LINE_RE = re.compile(r"> created: \d{4}-\d{2}-\d{2}T[0-9:.+Z-]+")


@dataclass(frozen=True, slots=True)
class EntrySpan:
    """One entry of a day file: ``text[start:end]``, exactly what its write appended."""

    start: int
    end: int
    #: 1-based and inclusive, for matching a chunk's lines.
    first_line: int
    last_line: int


def day_file_entries(text: str) -> list[EntrySpan] | None:
    """The entries of a day file, or ``None`` when it holds anything else.

    ``None`` for text before the first entry (frontmatter, a note written by
    hand, or an entry from before #2762, whose header is above its heading):
    where such text belongs is not known, so the file is left as it is.
    """
    lines = text.split("\n")
    fenced = _fence_line_set(text)
    starts = []
    for i, line in enumerate(lines):
        if not _H2_RE.match(line) or i + 1 in fenced:
            continue
        below = next((row for row in lines[i + 1 :] if row.strip()), "")
        if CREATED_LINE_RE.fullmatch(below):
            # The writer puts one empty line before the heading.
            starts.append(i - 1 if i and not lines[i - 1].strip() else i)
    if not starts or "".join(lines[: starts[0]]).strip():
        return None
    starts[0] = 0
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line) + 1)
    bounds = [*starts, len(lines)]
    return [
        EntrySpan(offsets[a], min(offsets[b], len(text)), a + 1, b)
        for a, b in zip(bounds, bounds[1:], strict=False)
    ]


def entry_at(text: str, first_line: int, last_line: int) -> EntrySpan | None:
    """The one entry of a day file that holds these lines, or ``None``.

    A chunk ends with the empty line before the next heading, which the next
    entry's write put there and :class:`EntrySpan` counts as that entry's.
    """
    lines = text.split("\n")
    while first_line < last_line <= len(lines) and not lines[last_line - 1].strip():
        last_line -= 1
    for span in day_file_entries(text) or ():
        if span.first_line <= first_line and last_line <= span.last_line:
            return span
    return None


@dataclass(frozen=True, slots=True)
class DayFileSplit:
    """What splitting one day file writes. ``entries`` maps new file to its text."""

    path: Path
    text: str
    entries: tuple[tuple[Path, str], ...] = ()
    #: Why the file is left alone, when it is.
    skipped: str | None = None


def plan_day_file(path: Path, text: str, project_memory_dirs: list) -> DayFileSplit | None:
    """How ``path`` would be split; ``None`` when there is nothing in it to split.

    The new names follow from the day file and the entry, so two people who
    split the same file on two branches write the same files, which merge.

    Raises:
        MemoryScopeError: An entry file's path leads out of the tier.
    """
    if not text.strip() or text.strip() == SPLIT_DAY_FILE_LINE:
        return None
    spans = day_file_entries(text)
    if spans is None:
        return DayFileSplit(path, text, skipped="it holds text that is not a saved entry")
    stem, date = path.stem, path.stem[:10]
    seen: dict[str, int] = {}
    entries = []
    for span in spans:
        entry = text[span.start : span.end]
        seen[entry] = seen.get(entry, 0) + 1
        parts = f"{path.name}\0{seen[entry]}\0{entry}"
        token = hashlib.sha256(parts.encode("utf-8", "surrogatepass")).hexdigest()[:12]
        target = resolve_entry_target(
            path.parent, f"{date}/{stem}-{token}.md", project_memory_dirs=project_memory_dirs
        )
        entries.append((target, entry))
    return DayFileSplit(path, text, tuple(entries))


def plan_split(tier_dir: Path, project_memory_dirs: list) -> list[DayFileSplit]:
    """How each day file of the tier would be split. Reads only."""
    from memtomem.indexing.redaction_exemption import indexer_text
    from memtomem.tools.memory_writer import read_pre_image

    plans = []
    for path in sorted(tier_dir.glob("*.md")):
        if not is_day_file_name(path.name) or path.is_symlink():
            continue
        plan = plan_day_file(path, indexer_text(read_pre_image(path).data), project_memory_dirs)
        if plan is not None:
            plans.append(plan)
    return plans


async def split_day_file(storage, index_engine, plan: DayFileSplit) -> str | None:
    """Carry one plan out and index the result; why it was not, or ``None``.

    Every entry is in its own file before the day file changes, so a run that
    stops keeps all of them, and the next run finds the files and goes on. The
    entries keep the namespace this store has them under.
    """
    from memtomem.context._atomic import (
        _CRUD_SIDECAR_LOCK_BUDGET_S,
        AppendLockError,
        async_writable_memory_file_lock,
    )
    from memtomem.source_provenance import StaleSourceProvenanceError, UnsupportedSourceError
    from memtomem.tools.memory_writer import (
        SourceChangedError,
        append_blocks,
        read_bound_pre_image,
        read_for_append,
        rewrite_whole_file,
    )

    def _create(target: Path, entry: str) -> bool:
        from memtomem.indexing.redaction_exemption import indexer_text

        judged = read_for_append(target)
        if judged.existed:
            return indexer_text(judged.data, errors="replace") == entry
        append_blocks(target, [entry], judged=judged)
        return True

    def _unchanged(text: str) -> str:
        if text != plan.text:
            raise StaleSourceProvenanceError("changed")
        return f"{SPLIT_DAY_FILE_LINE}\n"

    # The new files are in directories of the same tier.
    if index_engine.is_read_only_source(plan.path):
        return "its directory is read-only for memtomem"
    try:
        async with async_writable_memory_file_lock(plan.path, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S):
            pre_image, source_path = await asyncio.to_thread(read_bound_pre_image, plan.path)
            preflight = await asyncio.to_thread(
                index_engine.preflight_mutation, plan.path, pre_image.data, source_path=source_path
            )
            if preflight.relinked:
                await index_engine.hold_relinked_mutation(plan.path, preflight)
            blocker = preflight.blocker("split", plan.path.name, needs_valve=False)
            if preflight.rejection is not None or blocker is not None:
                return "it holds text the index refuses; `mm index` names it"
            stored = await storage.namespaces_for_source(plan.path)
            namespace = next(iter(stored)) if len(stored) == 1 else None
            for target, entry in plan.entries:
                if not await asyncio.to_thread(_create, target, entry):
                    return f"{target} is there already with other text"
            await asyncio.to_thread(rewrite_whole_file, plan.path, pre_image.identity, _unchanged)
    except (
        AppendLockError,
        SourceChangedError,
        StaleSourceProvenanceError,
        UnsupportedSourceError,
        TimeoutError,
    ):
        return "it changed or was in use; run this again"
    for target, _entry in plan.entries:
        await index_engine.index_file(target, namespace=namespace)
    await index_engine.index_file(plan.path)
    return None
