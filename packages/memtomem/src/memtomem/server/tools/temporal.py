"""Tools: mem_timeline, mem_activity."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from memtomem.models import InvalidFilterSyntaxError, ScopeFilter
from memtomem.runtime.project_context import _resolve_project_context_root
from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.server.helpers import _names_a_whole_day, _parse_recall_date
from memtomem.services.search_service import dense_degraded_hint, validate_scope_vocabulary

logger = logging.getLogger(__name__)

_TIMELINE_MAX_LIMIT = 500


@mcp.tool()
@tool_handler
@register("analytics")
async def mem_timeline(
    topic: str,
    since: str | None = None,
    until: str | None = None,
    namespace: str | None = None,
    limit: int = 50,
    scope: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Show how memories about a topic evolved over time.

    Groups matching memories into time periods (weeks or months) and shows
    the progression of knowledge on that topic.

    Args:
        topic: Subject to track through time
        since: Start date (YYYY, YYYY-MM, YYYY-MM-DD)
        until: End date
        namespace: Namespace scope
        limit: Maximum memories in the timeline (default 50, max 500).
            since/until select before this limit, so older or newer matches
            do not take the slots. A closing note says when more matched
            than limit; no note does not prove the period is complete.
        scope: ADR-0011 tier filter — value, comma list (``user,project_local``)
            or glob (``project_*``), not both. Omitted, the default merge
            applies: inside a project ``user`` + that project's tiers, outside
            one ``user`` only. Pass ``project_shared`` from outside a project to
            search across projects.
    """
    if not 1 <= limit <= _TIMELINE_MAX_LIMIT:
        return f"Error: limit must be between 1 and {_TIMELINE_MAX_LIMIT}, got {limit}."

    # Same pre-app validation mem_search does: a comma/glob mix or a value
    # outside the tier vocabulary is a caller mistake, and reporting it as an
    # empty timeline would be a lie. Rebind: the pipeline parses the string it
    # is handed, so the normalized value is the one that must reach it.
    try:
        scope = validate_scope_vocabulary(scope)
        ScopeFilter.parse(scope)
    except InvalidFilterSyntaxError as e:
        return f"Error: {e}"

    # Parse the window before app initialization and search: it selects at
    # retrieval below, and a malformed bound must be reported even when
    # nothing matches.
    try:
        since_dt = _parse_recall_date(since) if since else None
        until_dt = _parse_recall_date(until, end_of_period=True) if until else None
    except ValueError as exc:
        return f"Error: {exc}"

    if since_dt and until_dt and since_dt >= until_dt:
        return "Error: 'since' must be earlier than 'until'."

    # With date bounds forwarded, a blank query would turn into the pipeline's
    # filter-only browse of the whole window. A timeline is about a topic, so
    # keep the answer a blank topic always had. ``or ""``: ``mem_do`` does not
    # type-check strings, and the pipeline normalizes ``None`` the same way.
    if not (topic or "").strip():
        return f"No memories found for topic '{topic}'."

    from memtomem.tools.temporal import build_timeline, format_timeline

    app = await _get_app_initialized(ctx)

    # ADR-0011 PR-D round 9: thread project context so the always-on
    # storage scope filter sees the same boundary the primary mem_search
    # uses. Without this, mem_temporal_search inside a registered
    # project would silently drop project_shared / project_local rows.
    project_context_root = _resolve_project_context_root(app, scope=scope)

    # The window selects inside the retrievers, before the ``top_k`` cut:
    # filtering afterwards let out-of-window matches fill the slots and drop
    # an in-window memory ranked below them (#3005). One extra slot lets a
    # returned surplus confirm that more matched than ``limit``.
    results, stats = await app.search_pipeline.search(
        query=topic,
        top_k=limit + 1,
        namespace=namespace,
        scope=scope,
        project_context_root=project_context_root,
        created_from=since_dt,
        created_before=until_dt,
    )

    # Convert search results to dicts for timeline builder. The date check
    # repeats the retrieval bound for a backend or stub that does not apply it.
    chunks = []
    for r in results:
        chunk = r.chunk
        dt = chunk.created_at
        if since_dt and dt < since_dt:
            continue
        # ``>=``, not ``>``: ``until_dt`` is the start of the period *after*
        # the requested one, so a chunk landing exactly on it belongs to the
        # next period.
        if until_dt and dt >= until_dt:
            continue

        tags = list(chunk.metadata.tags) if chunk.metadata.tags else []

        chunks.append(
            {
                "content": chunk.content,
                "created_at": dt.isoformat(),
                "source_file": str(chunk.metadata.source_file),
                "tags": tags,
                "score": r.score,
            }
        )

    overflow = len(chunks) > limit
    buckets = build_timeline(chunks[:limit])
    out = format_timeline(topic, buckets)
    if overflow:
        # Only a confirmed overflow is reported. Fewer results than ``limit``
        # do not prove the period is complete: the rerank pool (``max_pool``),
        # the validity filter after the ranked cut, and the dense leg can each
        # hold matches back. Each dense search sees at most the
        # ``VEC_MAX_KNN_K`` (4096) nearest embeddings before the window
        # applies, so an in-window match outside that pool is found by BM25
        # only.
        if limit < _TIMELINE_MAX_LIMIT:
            out += (
                f"\n\nMore memories in this period match; showing the top {limit}. "
                f"Raise limit (max {_TIMELINE_MAX_LIMIT}) to see more."
            )
        else:
            out += (
                f"\n\nMore memories in this period match; showing the top {limit}. "
                "Try a narrower topic or since/until; the timeline may still be incomplete."
            )
    if getattr(stats, "dense_suppressed_mismatch", False) is True:
        detail = getattr(stats, "mismatch_detail", None)
        out += f"\n\n({dense_degraded_hint(detail if isinstance(detail, dict) else None)})"
    return out


_ACTIVITY_NOTE = (
    "\nCreated and updated count stored chunk rows, held and pending sources included; "
    "accessed counts recorded accesses, in every namespace."
)


@mcp.tool()
@tool_handler
@register("analytics")
async def mem_activity(
    since: str | None = None,
    until: str | None = None,
    namespace: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Show memory activity summary by day.

    Displays how many memories were created, updated, and accessed
    per day within the given time range.

    Args:
        since: Start date (YYYY, YYYY-MM, YYYY-MM-DD, default: 30 days ago)
        until: End date, inclusive — the last day counted (default: now).
            Counts are per day, so a time of day is refused rather than
            rounded up to the whole day.
        namespace: Namespace scope
    """
    from memtomem.tools.temporal import ActivityDay, format_activity

    app = await _get_app_initialized(ctx)

    # This summary groups by ``DATE(created_at)``, so it can only express whole
    # days. An intraday bound would have to be rounded to one, which counts the
    # rest of that day — the caller asked for less than they get, silently. The
    # documented shapes are all whole periods, so refuse the rest rather than
    # round. (The implicit ``now`` default is the one instant that does round,
    # and it rounds to "through today", which is what "default: now" means.)
    for name, raw in (("since", since), ("until", until)):
        if raw and not _names_a_whole_day(raw):
            return (
                f"Error: {name}={raw!r} names a time of day, but this summary counts "
                "whole days. Use YYYY, YYYY-MM, or YYYY-MM-DD."
            )

    # Day labels are rendered with ``date().isoformat()`` rather than
    # ``strftime("%Y-%m-%d")``: glibc does not zero-pad ``%Y``, so year 1 comes
    # out as ``1-01-01`` on Linux and ``0001-01-01`` on macOS. These strings are
    # compared lexically by SQL, and ``'1-01-01' >= '0001-06-01'`` is True — a
    # bound that renders unpadded silently selects the wrong rows. ``isoformat``
    # pads on every platform.
    now = datetime.now(timezone.utc)
    try:
        if since:
            since_dt = _parse_recall_date(since)
            since_str = since_dt.date().isoformat()
        else:
            since_dt = now - timedelta(days=30)
            since_str = since_dt.date().isoformat()

        if until:
            until_dt = _parse_recall_date(until, end_of_period=True)
            # ``until_dt`` is exclusive — ``_parse_recall_date`` advances a
            # whole period to the start of the next one — but
            # ``get_activity_summary`` compares ``DATE(created_at) <= ?``,
            # which is inclusive. Passing the exclusive bound straight through
            # counted one day too many: ``until="2026-04"`` reached 2026-05-01.
            # Step back to the last instant the bound admits and take its date,
            # which is also the right label for the rendered range. Everything
            # reaching here names a whole period (guarded above), so the step
            # back never underflows the minimum representable date.
            until_str = (until_dt - timedelta(microseconds=1)).date().isoformat()
        else:
            # ``now`` is already *inside* the day it names, so it needs no step
            # back — and must not get one: at exactly 00:00:00 the subtraction
            # lands on yesterday and drops today's activity entirely.
            until_dt = now
            until_str = now.date().isoformat()
    except ValueError as exc:
        return f"Error: {exc}"

    if since_dt >= until_dt:
        return "Error: 'since' must be earlier than 'until'."

    # Get activity from storage
    summary = await app.storage.get_activity_summary(
        since=since_str,
        until=until_str,
        namespace=namespace,
    )

    days = [
        ActivityDay(
            date=d["date"],
            created=d.get("created", 0),
            updated=d.get("updated", 0),
            accessed=d.get("accessed", 0),
        )
        for d in summary
    ]

    out = format_activity(days, since_str, until_str)
    if not days:
        return out
    # The counts are of stored rows, not of what the Sources tree lists (#3718).
    return out + _ACTIVITY_NOTE
