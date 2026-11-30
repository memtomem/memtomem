"""Whether a chunk's content opens with its file's YAML frontmatter.

The Web UI shows that block as metadata rather than as Markdown (#3030), and
starts a result snippet at the note's body (#3092). Indexed content cannot tell
a frontmatter-led chunk from a file that opens ``# Topic``, ``---``, a line,
``---``; the file can. Only one bit about content the caller already holds is
answered, so read-only sources are answered too, and every refusal past
screening is the same ``False`` as "no frontmatter".
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import HTTPException

from memtomem.chunking.markdown import MARKDOWN_EXTENSIONS, leading_frontmatter
from memtomem.search.visibility import resolve_visible_chunk

logger = logging.getLogger(__name__)

# Sources a search response probes, in rank order; later candidates answer
# ``False``. The Search tab's and Settings' largest Top-K option is 50.
PROBE_SOURCE_LIMIT = 50


def _may_open_with_frontmatter(chunk) -> bool:
    meta = chunk.metadata
    return (
        meta.start_line == 1
        and Path(meta.source_file).suffix in MARKDOWN_EXTENSIONS
        and not meta.redaction_count
        and chunk.content.startswith("---\n")
    )


async def _source_text(storage, source_file) -> str | None:
    """The file behind the stored key, read as the indexer reads it, or None."""
    from memtomem.web.routes.sources import resolve_readable_source

    # The raw-text gates, unchanged: they judge visibility on the file a read
    # reaches, which a parent directory retargeted since indexing can move.
    try:
        path = await resolve_readable_source(storage, str(source_file))
    except (HTTPException, OSError):
        # ``OSError``: the resolver's own filesystem checks, e.g. a source
        # removed between its ``exists()`` and ``stat()``.
        return None

    def _read() -> str:
        # As the indexer reads (``IndexEngine`` file read), so the span below is
        # the one the chunker saw.
        try:
            return path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return path.read_text(encoding="utf-8", errors="replace")

    try:
        return await asyncio.to_thread(_read)
    except OSError:
        return None


def _content_opens_with(content: str, text: str | None) -> bool:
    if text is None:
        return False
    span = leading_frontmatter(text)
    if span is None:
        return False
    block = span.rstrip("\n")
    # Indexing can strip the closing line's padding when it trims the
    # frontmatter chunk, including before merging it with the body.
    return any(
        content == candidate or content.startswith(candidate + "\n")
        for candidate in (block, block.rstrip(" \t"))
    )


async def chunk_opens_with_frontmatter(storage, chunk) -> bool:
    """The answer for one chunk the caller has already screened."""
    if not _may_open_with_frontmatter(chunk):
        return False
    text = await _source_text(storage, chunk.metadata.source_file)
    return _content_opens_with(chunk.content, text)


async def leading_frontmatter_flags(
    storage, chunks, *, project_context_root: Path | None
) -> list[bool]:
    """The answer for each of a search's result chunks, in order.

    Each candidate is re-read by id under the id routes' own rule
    (``resolve_visible_chunk``: withheld rows and rows outside the project
    boundary are absent) before any file work, so a result search may return
    but its id may not — an out-of-project ``scope=project_shared`` hit, or a
    row held since retrieval — answers ``False`` without opening the file. The
    re-read row must still hold the content being annotated. Only the file's
    text is shared between results of one source. The first
    ``PROBE_SOURCE_LIMIT`` distinct sources among the candidates, in rank
    order, are the ones answered; a candidate of any later source is ``False``.
    """
    flags = [False] * len(chunks)
    slots: set[str] = set()
    texts: dict[str, str | None] = {}
    for i, chunk in enumerate(chunks):
        if not _may_open_with_frontmatter(chunk):
            continue
        key = str(chunk.metadata.source_file)
        if key not in slots:
            if len(slots) >= PROBE_SOURCE_LIMIT:
                continue
            slots.add(key)
        # A display hint: a failure answers ``False`` and the snippet shows the
        # content as it always has.
        try:
            flags[i] = await _answer(storage, chunk, key, texts, project_context_root)
        except Exception:
            logger.debug("frontmatter probe failed for chunk %s", chunk.id, exc_info=True)
    return flags


async def _answer(storage, chunk, key, texts, project_context_root) -> bool:
    fresh = await resolve_visible_chunk(
        storage, chunk.id, project_context_root=project_context_root
    )
    if (
        fresh is None
        or fresh.content != chunk.content
        or str(fresh.metadata.source_file) != key
        or not _may_open_with_frontmatter(fresh)
    ):
        return False
    if key not in texts:
        # Set first: a read that raises is not retried for the source's other rows.
        texts[key] = None
        texts[key] = await _source_text(storage, key)
    return _content_opens_with(chunk.content, texts[key])
