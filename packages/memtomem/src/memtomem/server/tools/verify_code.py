"""Tool: mem_verify_code (ADR-0049)."""

from __future__ import annotations

import json
from typing import Literal
from uuid import UUID

from memtomem.constants import INVALID_OUTPUT_FORMAT_PREFIX
from memtomem.models import InvalidFilterSyntaxError, NamespaceFilter, ScopeFilter
from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.services.search_service import validate_scope_vocabulary


@mcp.tool()
@tool_handler
@register("verification")
async def mem_verify_code(
    chunk_ids: list[str] | None = None,
    source_filter: str | None = None,
    tag_filter: str | None = None,
    namespace: str | None = None,
    scope: str | None = None,
    limit: int = 50,
    show_all: bool = False,
    output_format: Literal["compact", "structured"] = "compact",
    ctx: CtxType = None,
) -> str:
    """Check whether the code that memories cite is still there in the live Git worktree.

    Reads file citations (``src/a.py``, ``src/a.py:10-20``, ``src/a.py::name``)
    out of the memories and compares each with the commit the memory was
    written against. Stale means the file is gone, moved, or no longer mentions
    the cited name. Read-only, no model call. It checks the citations, not
    whether the prose is true.

    Args:
        chunk_ids: Check exactly these memories, e.g. search results about to
            be relied on; at most 50. Omitted, the newest memories are checked.
        source_filter: Filter by memory file path (substring match)
        tag_filter: Comma-separated tags, matching ANY
        namespace: Exact name, comma list, glob (``proj:*``) or ``!system``.
            Omitted, the session namespace applies.
        scope: ADR-0011 tier filter — value, comma list (``user,project_local``)
            or glob (``project_*``), not both
        limit: Newest memories to check, 1-200 (default 50)
        show_all: Also list memories and citations with nothing wrong
        output_format: "compact" (default) or "structured" (JSON)
    """
    from memtomem.runtime.project_context import _resolve_project_context_root
    from memtomem.services.code_verification import (
        MAX_CHUNK_IDS,
        MAX_LIMIT,
        format_report,
        report_payload,
        verify_code,
    )
    from memtomem.tools.code_refs import GitCheckError

    if not 1 <= limit <= MAX_LIMIT:
        return f"Error: limit must be between 1 and {MAX_LIMIT}, got {limit}."
    if output_format not in ("compact", "structured"):
        return (
            f"Error: {INVALID_OUTPUT_FORMAT_PREFIX} '{output_format}'. "
            "Supported: compact, structured."
        )
    ids: list[UUID] | None = None
    if chunk_ids is not None:
        # ``mem_do`` passes params unvalidated.
        if not isinstance(chunk_ids, list) or not 1 <= len(chunk_ids) <= MAX_CHUNK_IDS:
            return f"Error: chunk_ids must be a list of 1 to {MAX_CHUNK_IDS} chunk ids."
        try:
            ids = list(dict.fromkeys(UUID(str(value)) for value in chunk_ids))
        except ValueError:
            return "Error: chunk_ids holds a value that is not a chunk id (UUID)."
    try:
        NamespaceFilter.parse(namespace)
        scope = validate_scope_vocabulary(scope)
        scope_filter = ScopeFilter.parse(scope)
    except InvalidFilterSyntaxError as e:
        return f"Error: {e}"

    app = await _get_app_initialized(ctx)
    root = _resolve_project_context_root(app, scope=scope)
    if root is None:
        return (
            "Error: no project context, so there is no worktree to check against. Run from "
            "inside a project with a registered .memtomem tier, or bind one with project_bind."
        )
    # Ids name their memories already, so the session namespace does not narrow them.
    effective_ns = namespace if ids is not None else namespace or app.current_namespace
    try:
        report = await verify_code(
            app.storage,
            root,
            project_context_root=root,
            chunk_ids=ids,
            source_filter=source_filter,
            tag_filter=tag_filter,
            namespace_filter=NamespaceFilter.parse(
                effective_ns,
                # Ids alone reach any namespace. A filter given with them still applies.
                system_prefixes=()
                if ids is not None and not namespace
                else tuple(app.config.search.system_namespace_prefixes),
            ),
            scope_filter=scope_filter,
            limit=limit,
        )
    except GitCheckError as e:
        return f"Error: nothing was checked: {e}."

    missing = len(ids) - report.scanned if ids is not None else 0
    if output_format == "structured":
        payload = report_payload(report, show_all=show_all)
        if missing:
            payload["not_found"] = missing
        return json.dumps(payload, ensure_ascii=False)
    text = format_report(report, show_all=show_all)
    if missing:
        text += f"\n\nNote: {missing} of the given chunk ids were not found or are retired."
    return text
