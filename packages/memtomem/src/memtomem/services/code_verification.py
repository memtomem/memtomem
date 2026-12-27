"""Select memories and check the code they cite (ADR-0049).

Shared by ``mem_verify_code`` and ``mm memory verify`` so both read the same
memories, and say the same thing about them. Read-only throughout.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from memtomem.models import Chunk, NamespaceFilter, ScopeFilter
from memtomem.tools.code_refs import (
    MAX_SECONDS,
    STALE,
    STATUS_ORDER,
    CheckedCitation,
    CodeVerifier,
    MemoryCheck,
    MemoryText,
)

MAX_LIMIT = 200
MAX_CHUNK_IDS = 50

_MARKS = {
    "gone": "❌ gone",
    "moved": "➜ moved",
    "symbol_gone": "❌ symbol gone",
    "changed": "△ changed",
    "ok": "✅ ok",
    "unverifiable": "? not checkable",
}


@dataclass(frozen=True)
class VerificationReport:
    worktree: Path
    head: str
    shallow: bool
    history_read: bool
    #: False when a time or size limit left citations unchecked.
    complete: bool
    scanned: int
    #: More memories matched than ``limit`` let through.
    truncated: bool
    checked: tuple[tuple[Chunk, MemoryCheck], ...]

    @property
    def counts(self) -> Counter[str]:
        return Counter(check.status for _, check in self.checked)

    @property
    def stale(self) -> int:
        return sum(n for status, n in self.counts.items() if status in STALE)


async def verify_code(
    storage,
    root: Path,
    *,
    project_context_root: Path | None,
    chunk_ids: Sequence[UUID] | None = None,
    source_filter: str | None = None,
    tag_filter: str | None = None,
    namespace_filter: NamespaceFilter | None = None,
    scope_filter: ScopeFilter | None = None,
    limit: int = 50,
    max_seconds: float = MAX_SECONDS,
) -> VerificationReport:
    """Check the newest ``limit`` memories, or exactly ``chunk_ids``, against ``root``.

    ``root`` only names the worktree. Cited paths are read relative to
    ``project_context_root``, so the answer does not depend on the directory the
    check runs in.

    The rows come from ``recall_chunks``, so held sources and other projects'
    memories stay out the way they do everywhere else. A memory whose validity
    window has closed is already retired and is left out.
    """
    wanted = len(chunk_ids) if chunk_ids is not None else limit
    chunks = await storage.recall_chunks(
        limit=wanted + 1,
        source_filter=source_filter,
        tag_filter=tag_filter,
        namespace_filter=namespace_filter,
        scope_filter=scope_filter,
        project_context_root=project_context_root,
        chunk_ids=chunk_ids,
    )
    truncated = len(chunks) > wanted
    now = int(time.time())
    chunks = [
        c
        for c in chunks[:wanted]
        if c.metadata.valid_to_unix is None or c.metadata.valid_to_unix >= now
    ]
    memories = [MemoryText(c.content, c.created_at, c.metadata.tags) for c in chunks]

    def run() -> tuple[CodeVerifier, list[MemoryCheck | None]]:
        verifier = CodeVerifier(root, project_root=project_context_root, max_seconds=max_seconds)
        return verifier, verifier.check(memories)

    verifier, checks = await asyncio.to_thread(run)
    checked = [(c, check) for c, check in zip(chunks, checks) if check is not None]
    checked.sort(key=lambda row: STATUS_ORDER.index(row[1].status))
    return VerificationReport(
        worktree=verifier.top,
        head=verifier.head,
        shallow=verifier.shallow,
        history_read=verifier.history_read,
        complete=not verifier.incomplete,
        scanned=len(chunks),
        truncated=truncated,
        checked=tuple(checked),
    )


def _needs_attention(status: str) -> bool:
    return status in STALE or status == "changed"


def report_payload(report: VerificationReport, *, show_all: bool) -> dict[str, object]:
    """The JSON form. Without ``show_all`` it lists what needs attention; counts cover all."""
    return {
        "kind": "code_verification",
        "worktree": str(report.worktree),
        "head": report.head,
        "shallow": report.shallow,
        "history_read": report.history_read,
        "complete": report.complete,
        "scanned": report.scanned,
        "truncated": report.truncated,
        "citing_code": len(report.checked),
        "stale": report.stale,
        "counts": {status: report.counts[status] for status in STATUS_ORDER},
        "memories": [
            {
                "chunk_id": str(chunk.id),
                "source": chunk.metadata.source_file.as_posix(),
                "start_line": chunk.metadata.start_line,
                "end_line": chunk.metadata.end_line,
                "hierarchy": " > ".join(chunk.metadata.heading_hierarchy),
                "created_at": chunk.created_at.isoformat(),
                "status": check.status,
                "baseline": check.baseline,
                "citations": [
                    {
                        "cited": str(c.citation),
                        "status": c.status,
                        "detail": c.detail,
                        "current_path": c.current_path,
                        "commit": c.commit,
                    }
                    for c in check.citations
                    if show_all or _needs_attention(c.status)
                ],
            }
            for chunk, check in report.checked
            if show_all or _needs_attention(check.status)
        ],
    }


def format_report(report: VerificationReport, *, show_all: bool) -> str:
    """The text form, worst first."""
    counts = report.counts
    noun = "memory" if report.scanned == 1 else "memories"
    lines = [
        f"Checked {report.scanned} {noun} against {report.worktree.as_posix()} "
        f"at {report.head[:12]}: {len(report.checked)} cite code.",
        f"Stale: {report.stale} (gone {counts['gone']}, moved {counts['moved']}, "
        f"symbol gone {counts['symbol_gone']}) · changed: {counts['changed']} · "
        f"ok: {counts['ok']} · not checkable: {counts['unverifiable']}",
    ]
    for chunk, check in report.checked:
        if not (show_all or _needs_attention(check.status)):
            continue
        meta = chunk.metadata
        title = " > ".join(h.lstrip("# ") for h in meta.heading_hierarchy) or meta.source_file.name
        since = f"baseline {check.baseline[:12]}" if check.baseline else "no baseline"
        lines.append(f"\n{_MARKS[check.status]} — {title}")
        lines.append(
            f"  {meta.source_file.as_posix()}:{meta.start_line}-{meta.end_line} "
            f"(chunk {chunk.id}, written {chunk.created_at:%Y-%m-%d}, {since})"
        )
        lines.extend(
            _format_citation(c) for c in check.citations if show_all or _needs_attention(c.status)
        )
    notes = []
    if report.truncated:
        notes.append("Older memories were not checked; raise limit or narrow the filter.")
    if report.shallow:
        notes.append("This clone is shallow, so older deletions and moves cannot be seen.")
    if not report.history_read:
        notes.append("This branch's history could not be read, so moves are not traced.")
    if not report.complete:
        notes.append("The run reached a limit before every citation was checked; lower limit.")
    if notes:
        lines.append("")
        lines.extend(f"Note: {note}" for note in notes)
    return "\n".join(lines)


def _format_citation(c: CheckedCitation) -> str:
    commit = f" [{c.commit[:12]}]" if c.commit else ""
    return f"  - {c.citation}: {_MARKS[c.status]} — {c.detail}{commit}"
