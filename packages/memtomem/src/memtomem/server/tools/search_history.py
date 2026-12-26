"""Search history and auto-suggest MCP tools."""

from __future__ import annotations

from uuid import UUID

from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.server.tools._id_access import caller_boundary, not_found, resolve_chunk


@mcp.tool()
@tool_handler
@register("analytics")
async def mem_search_history(
    limit: int = 20,
    since: str | None = None,
    ctx: CtxType = None,
) -> str:
    """List past search queries with result counts.

    Args:
        limit: Maximum number of queries to return (default 20).
        since: ISO date filter — only queries after this date.
    """
    if not 1 <= limit <= 200:
        return f"Error: limit must be between 1 and 200, got {limit}."

    app = await _get_app_initialized(ctx)
    # Searches persist their observation in the background (#2183); settle the
    # in-flight ones so this listing includes runs this process just answered.
    await app.search_pipeline.flush_observation()
    rows = await app.storage.get_query_history(
        limit=limit, since=since, project_context_root=caller_boundary(app)
    )
    if not rows:
        return "No search history found."
    lines = [f"Search History ({len(rows)} queries):"]
    for r in rows:
        result_count = len(r.get("result_chunk_ids", []))
        run_suffix = f" run={r['run_id']}" if r.get("run_id") else ""
        lines.append(
            f'  [{r["created_at"]}]{run_suffix} "{r["query_text"]}" -> {result_count} results'
        )
    return "\n".join(lines)


@mcp.tool()
@tool_handler
@register("analytics")
async def mem_search_feedback(
    run_id: str,
    chunk_id: str | None = None,
    judgment: str | None = None,
    replace: bool = False,
    ctx: CtxType = None,
) -> str:
    """Record or list relevance judgments for one observed search run.

    With ``judgment`` (requires ``chunk_id``): record "relevant" or
    "not_relevant" for that snapshotted result. Resubmitting the same
    judgment is a no-op; a different judgment needs ``replace=True``.
    Without ``judgment``: list the run's current judgments.

    Args:
        run_id: The query_run_id returned by a ranked search.
        chunk_id: Chunk from that run's result snapshot to judge.
        judgment: One of "relevant" / "not_relevant"; omit to read.
        replace: Allow overwriting a different existing judgment.
    """
    if judgment is None:
        if chunk_id is not None:
            return "Error: judgment is required when chunk_id is given."
        if replace:
            return "Error: replace is only valid when judgment is given."
        app = await _get_app_initialized(ctx)
        # The run's own write may still be in flight (#2183).
        await app.search_pipeline.flush_observation(run_id)
        judgments = await app.storage.get_search_feedback(
            run_id, project_context_root=caller_boundary(app)
        )
        if not judgments:
            return f"No feedback recorded for run {run_id}."
        lines = [f"Feedback for run {run_id} ({len(judgments)} judgments):"]
        for j in judgments:
            lines.append(f"  {j['chunk_id']}: {j['judgment']} (updated {j['updated_at']})")
        return "\n".join(lines)

    if chunk_id is None:
        return "Error: chunk_id is required when judgment is given."
    app = await _get_app_initialized(ctx)
    # Recording a judgment is a write about that chunk, so the same boundary
    # applies as everywhere else a chunk id is named (ADR-0036). Snapshot
    # membership is not a substitute: it proves the id was in *some* run's
    # results, not that this caller may address it. The run-id axis itself is
    # unscoped and out of ADR-0036's scope — see #2243.
    try:
        uid: UUID | None = UUID(chunk_id)
    except (ValueError, TypeError):
        # A malformed id cannot name a chunk, so there is nothing to screen.
        # Left to storage's existing snapshot-membership error rather than
        # given a new message — this change is about the boundary, not about
        # how a typo is reported.
        uid = None
    # One boundary for the screen and the run lookup: a run belongs to a project,
    # so a root that changed in between would report a valid run as not found.
    boundary = caller_boundary(app)
    if uid is not None and await resolve_chunk(app, uid, boundary=boundary) is None:
        return not_found(chunk_id)
    # An agent posts feedback in the tool call right after its search, so the
    # run's backgrounded history row may not be committed yet (#2183); without
    # this the foreign key rejects a run ID that is entirely valid.
    await app.search_pipeline.flush_observation(run_id)
    saved = await app.storage.save_search_feedback(
        run_id,
        chunk_id,
        judgment,
        replace=replace,
        project_context_root=boundary,
    )
    if saved["created"]:
        return (
            f"Feedback recorded: run={run_id} chunk={chunk_id} "
            f"judgment={saved['judgment']} (created {saved['created_at']})"
        )
    if saved["replaced"]:
        return (
            f"Feedback replaced: run={run_id} chunk={chunk_id} -> "
            f"{saved['judgment']} (updated {saved['updated_at']})"
        )
    return (
        f"Feedback unchanged: run={run_id} chunk={chunk_id} already "
        f"{saved['judgment']} (created {saved['created_at']})"
    )


@mcp.tool()
@tool_handler
@register("analytics")
async def mem_search_suggest(
    prefix: str,
    limit: int = 5,
    ctx: CtxType = None,
) -> str:
    """Autocomplete search queries from history.

    Args:
        prefix: The query prefix to match.
        limit: Maximum suggestions (default 5).
    """
    if not prefix.strip():
        return "Error: prefix cannot be empty."

    app = await _get_app_initialized(ctx)
    # Suggestions read the same history table the search path writes in the
    # background (#2183).
    await app.search_pipeline.flush_observation()
    suggestions = await app.storage.suggest_queries(
        prefix=prefix, limit=limit, project_context_root=caller_boundary(app)
    )
    if not suggestions:
        return f'No suggestions for "{prefix}".'
    lines = [f'Suggestions for "{prefix}":']
    for s in suggestions:
        lines.append(f"  - {s}")
    return "\n".join(lines)
