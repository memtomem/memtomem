"""Tool: mem_recall.

``tag_filter`` semantics, kept here rather than in the wire docstring — the
nine core descriptions share a hard character budget
(``test_core_descriptions_fit_the_budget``) and every one of them sits in the
model's context on every turn, so rationale belongs in the source:

* Comma-separated tags match **ANY**, not all. Two independent facts therefore
  need one combined tag rather than two tags — the handoff workflow's
  ``handoff-to-<runtime>`` is that shape, because ``handoff,to-<runtime>``
  would also admit non-handoff memories.
* The filter is applied in SQL *before* ``limit``. ``mem_search`` now selects
  on the same tag before its ranking cap too (#2191), so a tagged match is no
  longer crowded out of either tool; what still separates them is the
  ordering — recall pages the newest tagged rows, search ranks by relevance,
  and search's dense leg can only see tags within its KNN pool.
"""

from __future__ import annotations

import logging
from typing import Literal

from memtomem.constants import INVALID_OUTPUT_FORMAT_PREFIX, NON_SYSTEM_NAMESPACES
from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.formatters import _display_path, _format_recall_structured
from memtomem.server.helpers import _announce_dim_mismatch_once, _parse_recall_date
from memtomem.services.search_service import hidden_namespace_hint, validate_scope_vocabulary

logger = logging.getLogger(__name__)


@mcp.tool()
@tool_handler
async def mem_recall(
    since: str | None = None,
    until: str | None = None,
    source_filter: str | None = None,
    tag_filter: str | None = None,
    namespace: str | None = None,
    limit: int = 20,
    output_format: Literal["compact", "structured"] = "compact",
    scope: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Recall memories created within a date range.

    Returns chunks ordered by creation date (newest first).

    Args:
        since: Inclusive start date (YYYY, YYYY-MM, YYYY-MM-DD, or ISO datetime)
        until: Date-only includes UTC period; full datetime exclusive
        source_filter: Filter by source file path (substring match, or glob pattern with *, ?, [])
        tag_filter: Comma-separated tags, matching ANY; applied before *limit*.
        namespace: Namespace scope — single, comma list, or glob ("project:*"), not both.
        limit: Maximum number of chunks to return (default 20)
        output_format: Output format — "compact" (default, human-readable) or "structured"
            (JSON for machine parsing, includes trust-UX hints as a "hints" field).
        scope: ADR-0011 scope-axis filter — single, comma list (``user,project_local``),
            or glob (``project_*``), not both. Omitted, the default merge applies:
            in-project recalls return ``user`` + that project's tiers, out-of-project
            ``user`` only.

    Examples::

        mem_recall(since="2025-01", until="2025-03")
        mem_recall(since="2025-06-01", source_filter="notes")
        mem_recall(namespace="work", limit=10)
    """
    if not 1 <= limit <= 500:
        return f"Error: limit must be between 1 and 500, got {limit}."
    if output_format not in ("compact", "structured"):
        return (
            f"Error: {INVALID_OUTPUT_FORMAT_PREFIX} '{output_format}'. "
            "Supported: compact, structured."
        )

    from memtomem.models import InvalidFilterSyntaxError, NamespaceFilter, ScopeFilter
    from memtomem.server.tools.search import _resolve_project_context_root

    # Same pre-app check mem_search does (#2295): the tier vocabulary is
    # closed, so a misspelled tier is answerable here instead of being served
    # as an empty recall. The validator also normalizes — ``scope`` is rebound
    # to what comes back so a padded or blank value never reaches storage.
    try:
        scope = validate_scope_vocabulary(scope)
        ScopeFilter.parse(scope)
    except InvalidFilterSyntaxError as e:
        return f"Error: {e}"

    app = await _get_app_initialized(ctx)

    try:
        since_dt = _parse_recall_date(since) if since else None
        until_dt = _parse_recall_date(until, end_of_period=True) if until else None
    except ValueError as exc:
        return f"Error: {exc}"

    if since_dt and until_dt and since_dt >= until_dt:
        return "Error: 'since' must be earlier than 'until'."

    effective_ns = namespace or app.current_namespace
    # Mirror mem_search default behavior: when no explicit namespace is set,
    # hide system namespaces (``archive:*`` by default) so archived and
    # auto-consolidated chunks don't pollute the standard recall stream.
    ns_filter = NamespaceFilter.parse(
        effective_ns,
        system_prefixes=tuple(app.config.search.system_namespace_prefixes),
    )
    scope_filter = ScopeFilter.parse(scope)
    project_context_root = _resolve_project_context_root(app, scope=scope)
    chunks = await app.storage.recall_chunks(
        since=since_dt,
        until=until_dt,
        source_filter=source_filter,
        tag_filter=tag_filter,
        limit=limit,
        namespace_filter=ns_filter,
        scope_filter=scope_filter,
        project_context_root=project_context_root,
    )

    # Build trust-UX hints: archive count when no namespace was pinned, plus a
    # one-shot embedding mismatch notice. Mirrors mem_search behaviour so
    # archived/auto-consolidated memories are visible to the caller.
    hints: list[str] = []
    if effective_ns in (None, NON_SYSTEM_NAMESPACES):
        hidden_by_prefix: dict[str, int] = {}
        try:
            hidden_count, hidden_by_prefix = await app.storage.count_chunks_by_ns_prefix_detail(
                tuple(app.config.search.system_namespace_prefixes),
                boundary=(scope_filter, project_context_root),
            )
        except Exception:
            logger.debug("count_chunks_by_ns_prefix failed; skipping hint", exc_info=True)
            hidden_count = 0
        if hidden_count > 0:
            noun = "memory" if hidden_count == 1 else "memories"
            hints.append(hidden_namespace_hint(hidden_count, hidden_by_prefix, noun=noun))
    dim_notice = await _announce_dim_mismatch_once(app)
    if dim_notice:
        hints.append(dim_notice)

    if output_format == "structured":
        return _format_recall_structured(chunks, hints=hints or None)

    tail = "\n\n" + "\n".join(f"({h})" for h in hints) if hints else ""

    if not chunks:
        filters = []
        if since:
            filters.append(f"since={since}")
        if until:
            filters.append(f"until={until}")
        if source_filter:
            filters.append(f"source={source_filter!r}")
        if effective_ns:
            filters.append(f"namespace={effective_ns!r}")
        suffix = f" ({', '.join(filters)})" if filters else ""
        return f"No memories found{suffix}." + tail

    parts: list[str] = []
    for i, chunk in enumerate(chunks, 1):
        meta = chunk.metadata
        date_str = chunk.created_at.strftime("%Y-%m-%d")
        hierarchy = " > ".join(meta.heading_hierarchy) if meta.heading_hierarchy else ""
        tags_str = f"  tags: {', '.join(meta.tags)}" if meta.tags else ""
        ns_badge = f" [{meta.namespace}]" if meta.namespace != "default" else ""
        preview = chunk.content[:400] + ("..." if len(chunk.content) > 400 else "")
        parts.append(
            f"**[{i}]** {date_str} |{ns_badge} {_display_path(meta.source_file)}"
            + (f" | {hierarchy}" if hierarchy else "")
            + tags_str
            + f"\n```\n{preview}\n```"
        )

    header = f"Found {len(chunks)} memor{'y' if len(chunks) == 1 else 'ies'}"
    if since or until:
        header += f" ({since or '…'} → {until or 'now'})"
    return header + ":\n\n" + "\n\n".join(parts) + tail
