"""Result formatting functions for search output."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, get_args

if TYPE_CHECKING:
    from memtomem.models import Chunk

from memtomem.models import CODE_CHUNK_TYPES

OutputFormat = Literal["compact", "verbose", "structured"]
"""Format spec shared by ``mem_search`` and ``mem_agent_search``.

``mem_recall`` uses a 2-format subset (``"compact" | "structured"``) and
intentionally does not import this alias — its surface lacks a semantic
equivalent for ``"verbose"``.
"""

# Membership set derived from OutputFormat so adding a 4th format only
# requires editing the Literal — call-site validators pick it up via
# get_args (drift prevention; see feedback_literal_drives_frozenset.md).
_VALID_OUTPUT_FORMATS: frozenset[str] = frozenset(get_args(OutputFormat))


#: Whether mem_read would resolve this chunk for the caller.
ChunkCheck = Callable[["Chunk"], bool]

# About one chunk at the default ``max_chunk_tokens``, so most results come back whole.
_BODY_CHARS = 2000


def _display_path(path) -> str:
    """Return a user-friendly path string.

    On macOS, /tmp is a symlink to /private/tmp. Resolve back to the
    user-facing path so output isn't confusing.
    """
    s = Path(path).as_posix()
    if sys.platform == "darwin" and s.startswith("/private/tmp/"):
        return s[len("/private") :]
    return s


def _short_path(path) -> str:
    """Return just the filename from a path."""
    return PurePosixPath(_display_path(path)).name


def _body(chunk, can_read: ChunkCheck | None) -> tuple[str, str]:
    """The matched text, and a line saying how to get the rest when it had to be cut.

    A decision's reason often comes after its first few hundred characters. The compact
    format shows no UUID, so a cut without one could not be read further. ``can_read``
    says whether mem_read would resolve the chunk: a search that names a tier can return
    another project's chunk, and ids do not resolve across projects (ADR-0036).
    """
    text = chunk.content
    if len(text) <= _BODY_CHARS:
        return text, ""
    left = f"{len(text) - _BODY_CHARS} more characters"
    if can_read is None or can_read(chunk):
        note = f"[{left}: mem_read chunk_id={chunk.id}]"
    else:
        note = f'[{left}: repeat this search with output_format="structured"]'
    return text[:_BODY_CHARS] + "...", note


def _fenced(text: str) -> str:
    """``text`` in a code block that no fence inside it, whole or cut open, can end."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text}\n{fence}"


def _format_results(
    results: list, *, verbose: bool = False, can_read: ChunkCheck | None = None
) -> str:
    """Format search results."""
    parts: list[str] = []
    for r in results:
        parts.append(_format_single_result(r, verbose=verbose, can_read=can_read))
    return f"Found {len(results)} results:\n\n" + "\n\n".join(parts)


def _format_single_result(r, *, verbose: bool = False, can_read: ChunkCheck | None = None) -> str:
    """Format a single SearchResult."""
    if verbose:
        return _format_verbose_result(r, can_read)
    return _format_compact_result(r, can_read)


def _format_line_range(start_line: object, end_line: object, *, parens: bool) -> str:
    if not isinstance(start_line, int) or isinstance(start_line, bool) or start_line <= 0:
        return ""
    span = (
        f"L{start_line}-{end_line}"
        if (isinstance(end_line, int) and not isinstance(end_line, bool) and end_line >= start_line)
        else f"L{start_line}"
    )
    return f"({span})" if parens else span


def _format_compact_result(r, can_read: ChunkCheck | None = None) -> str:
    """Compact format: minimal tokens, short path, score 2dp; a UUID only where text was cut.

    Preserves ``{source}`` immediately after ``|`` (and any ``[namespace]``
    badge) for ``memtomem-stm`` ``CompactResultParser`` compatibility, placing
    ``(Lstart-end)`` at the tail after `` > `` when ``start_line > 0``.
    """
    body, rest = _body(r.chunk, can_read)
    shown = f"{body}\n{rest}" if rest else body
    meta = r.chunk.metadata
    hierarchy = " > ".join(meta.heading_hierarchy) if meta.heading_hierarchy else ""
    ns_badge = f" [{meta.namespace}]" if meta.namespace != "default" else ""
    source = _short_path(meta.source_file)
    line_badge = _format_line_range(
        getattr(meta, "start_line", 0), getattr(meta, "end_line", 0), parens=True
    )

    header = f"[{r.rank}] {r.score:.2f} |{ns_badge} {source}"
    if hierarchy:
        header += f" > {hierarchy}"
        if line_badge:
            header += f" {line_badge}"
    elif line_badge:
        header += f" > {line_badge}"

    ctx = getattr(r, "context", None)
    if ctx and (ctx.window_before or ctx.window_after):
        pos_info = f" [{ctx.chunk_position}/{ctx.total_chunks_in_file}]"
        parts = [header + pos_info]
        if ctx.window_before:
            for wc in ctx.window_before:
                parts.append(f"...{wc.content[-200:]}")
        parts.append(shown)
        if ctx.window_after:
            for wc in ctx.window_after:
                parts.append(f"{wc.content[:200]}...")
        return "\n".join(parts)

    return header + "\n" + shown


def _format_verbose_result(r, can_read: ChunkCheck | None = None) -> str:
    """Verbose format: full UUID, full path, score 4dp, code blocks."""
    body, rest = _body(r.chunk, can_read)
    shown = f"{_fenced(body)}\n{rest}" if rest else _fenced(body)
    meta = r.chunk.metadata
    hierarchy = " > ".join(meta.heading_hierarchy) if meta.heading_hierarchy else ""
    ns_badge = f" [{meta.namespace}]" if meta.namespace != "default" else ""

    chunk_id = str(r.chunk.id)
    source = _display_path(meta.source_file)
    line_info = _format_line_range(
        getattr(meta, "start_line", 0), getattr(meta, "end_line", 0), parens=False
    )
    header = (
        f"**[{r.rank}]** score={r.score:.4f} | id={chunk_id} |{ns_badge} {source}"
        + (f" | {hierarchy}" if hierarchy else "")
        + (f" | {line_info}" if line_info else "")
    )

    ctx = getattr(r, "context", None)
    if ctx and (ctx.window_before or ctx.window_after):
        pos_info = f"[chunk {ctx.chunk_position}/{ctx.total_chunks_in_file}]"
        parts = [f"{header} {pos_info}"]
        if ctx.window_before:
            parts.append("--- context before ---")
            for wc in ctx.window_before:
                parts.append(_fenced(f"...{wc.content[-200:]}"))
        parts.append("--- matched ---")
        parts.append(shown)
        if ctx.window_after:
            parts.append("--- context after ---")
            for wc in ctx.window_after:
                parts.append(_fenced(f"{wc.content[:200]}..."))
        return "\n".join(parts)

    return header + "\n" + shown


def _source_fields(meta) -> dict:
    out: dict[str, object] = {
        "source_file": _display_path(meta.source_file),
        "heading_hierarchy": list(meta.heading_hierarchy),
        "section_start_line": meta.section_start_line,
        "start_line": meta.start_line,
        "end_line": meta.end_line,
    }
    if meta.chunk_type in CODE_CHUNK_TYPES:
        out["chunk_type"] = str(meta.chunk_type)
        if meta.language and meta.language != "en":
            out["language"] = meta.language
    if meta.scope != "user":
        out["scope"] = meta.scope
    for key in ("valid_from_unix", "valid_to_unix"):
        value = getattr(meta, key)
        if value is not None:
            out[key] = value
    return out


def _format_structured_results(
    results: list,
    hints: list[str] | None = None,
    score_scale: str | None = None,
    reranker: str | None = None,
    query_run_id: str | None = None,
    recorded: bool | None = None,
) -> str:
    """JSON structured format for machine consumption.

    Returns a JSON string with all result fields untruncated.
    Unlike compact/verbose, namespace is always included (even "default")
    and content is never cut.

    When ``hints`` is non-empty, the output also includes a ``hints`` array
    so machine consumers can surface the same trust-UX notices (archive
    filter, embedding mismatch, etc.) that compact/verbose append as text.

    ``score_scale`` (#1767) names the base scale the ``score`` values are
    on ("rerank" | "rrf" | "bm25" | "dense" | "none") so consumers can
    pick a threshold per scale — or skip score gating for a scale they
    don't recognize — instead of inferring from the value range. Optional
    modifier stages (time decay, access/importance boosts; all
    default-off) multiply on top of the base scale when the server has
    them enabled. ``reranker`` carries the rerank model ID when the scale
    is "rerank" (ranges are model-dependent). Both are top-level keys,
    omitted when None.

    ``recorded`` echoes the ``record`` mode the search ran with: ``True`` for
    the default (access counts and query history are written, in the
    background, except on cache hits and for empty result sets), ``False``
    for ``record=False``. It is not an acknowledgement that any write
    happened. A caller that searches in the background without recording
    reads it on every response to confirm that the server it reached treats
    ``record=False`` as "do not record" (#2671) instead of inferring that
    from a version string; a connection can be replaced under such a caller
    with no visible failure. Emitted on empty responses too; omitted when
    None (formatters that are not a search).
    """
    out = []
    for r in results:
        meta = r.chunk.metadata
        hierarchy = " > ".join(meta.heading_hierarchy) if meta.heading_hierarchy else ""
        entry: dict[str, object] = {
            "rank": r.rank,
            "score": round(r.score, 4),
            "source": _short_path(meta.source_file),
            "hierarchy": hierarchy,
            "namespace": meta.namespace,
            "chunk_id": str(r.chunk.id),
            "content": r.chunk.content,
            **_source_fields(meta),
        }
        # Same rule as the provenance key below, and for the same reason: a
        # bounded-chunking description and an index-masking count are both
        # absent on the common path, so emitting them unconditionally would put
        # an empty string and a zero on every result of every ordinary search
        # in addition to the always-present source coordinates. Present
        # means "this chunk has one".
        if meta.retrieval_context:
            entry["retrieval_context"] = meta.retrieval_context
        if meta.redaction_count:
            entry["redaction_count"] = meta.redaction_count
        if meta.source_read_only:
            entry["source_read_only"] = True
        # RFC P1 Phase C: surface session-summary rescue provenance only
        # when set, so the common case (organic hit) keeps a stable
        # shape beyond the always-present full source path, heading list and
        # line coordinates, and consumers can branch on this optional key.
        if getattr(r, "via_session_summary", False):
            entry["via_session_summary"] = True
        out.append(entry)
    payload: dict[str, object] = {"results": out}
    if score_scale is not None:
        payload["score_scale"] = score_scale
    if reranker is not None:
        payload["reranker"] = reranker
    if query_run_id is not None:
        payload["query_run_id"] = query_run_id
    if recorded is not None:
        payload["recorded"] = recorded
    if hints:
        payload["hints"] = list(hints)
    return json.dumps(payload, ensure_ascii=False)


def _format_recall_structured(chunks: list, hints: list[str] | None = None) -> str:
    """JSON structured format for ``mem_recall`` output.

    Recall returns bare ``Chunk`` objects (no rank/score), so this shares the
    shared-meaning field names with ``_format_structured_results`` — namely
    ``chunk_id``, ``namespace``, ``source``, ``hierarchy``, ``content`` — and
    adds ``created_at`` + ``tags`` which are recall-specific. ``retrieval_context``
    and ``redaction_count`` are shared too, and shared in their optionality:
    both appear only when set. The top-level
    ``kind`` field lets consumers distinguish recall from search payloads on
    the first property; search remains ``kind``-less for backwards compat.

    Matches ``_format_structured_results`` on two invariants:
    * content is untruncated (machine consumer gets the full chunk)
    * ``hints`` key is omitted when the hint list is empty, so clients do not
      render an empty-array UI badge.
    """
    out = []
    for c in chunks:
        meta = c.metadata
        hierarchy = " > ".join(meta.heading_hierarchy) if meta.heading_hierarchy else ""
        entry: dict[str, object] = {
            "chunk_id": str(c.id),
            "namespace": meta.namespace,
            "source": _short_path(meta.source_file),
            "hierarchy": hierarchy,
            "content": c.content,
            "created_at": c.created_at.isoformat(),
            "tags": list(meta.tags),
            **_source_fields(meta),
        }
        # Optional, present-means-set — see ``_format_structured_results``.
        if meta.retrieval_context:
            entry["retrieval_context"] = meta.retrieval_context
        if meta.redaction_count:
            entry["redaction_count"] = meta.redaction_count
        if meta.source_read_only:
            entry["source_read_only"] = True
        out.append(entry)
    payload: dict[str, object] = {"kind": "recall", "results": out}
    if hints:
        payload["hints"] = list(hints)
    return json.dumps(payload, ensure_ascii=False)
