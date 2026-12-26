"""Tool: mem_why — the reason behind code, from memories and Git history."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Literal

from memtomem.constants import INVALID_OUTPUT_FORMAT_PREFIX
from memtomem.models import InvalidFilterSyntaxError, NamespaceFilter, ScopeFilter
from memtomem.server import mcp
from memtomem.server.client_paths import client_cwd_of
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.server.validation import MAX_QUERY_LENGTH
from memtomem.services.search_service import run_search, validate_scope_vocabulary


@mcp.tool()
@tool_handler
@register("search")
async def mem_why(
    question: str,
    top_k: int = 5,
    namespace: str | None = None,
    scope: str | None = None,
    output_format: Literal["context", "structured"] = "context",
    ctx: CtxType = None,
) -> str:
    """Why is this code the way it is, and what breaks if I change it? Ask before you edit it.

    Use it before changing code you did not write, removing something that
    looks unneeded, or choosing between approaches. It finds memories like
    mem_search, then quotes the commits, pull requests and issues they came
    from, and up to three more commits from the Git history that match. Works
    in any Git repository, also without memories. Read-only for memories and
    the repository, no model call.

    Args:
        question: A question that names the function, file, option or behaviour,
            e.g. "why does fetch() retry only on timeouts"
        top_k: Number of memories, 1-20 (default 5)
        namespace: Exact name, comma list, glob (``proj:*``) or ``!system``.
            Omitted, the session namespace applies.
        scope: ADR-0011 tier filter — value, comma list (``user,project_local``)
            or glob (``project_*``), not both
        output_format: "context" (Markdown, default) or "structured" (JSON)
    """
    from memtomem.backfill import why as service
    from memtomem.runtime.project_context import _resolve_project_context_root

    if not question.strip():
        return "Error: question cannot be empty."
    if len(question) > MAX_QUERY_LENGTH:
        return f"Error: question too long (max 10,000 characters, got {len(question)})."
    if not 1 <= top_k <= 20:
        return f"Error: top_k must be between 1 and 20, got {top_k}."
    if output_format not in ("context", "structured"):
        return (
            f"Error: {INVALID_OUTPUT_FORMAT_PREFIX} '{output_format}'. "
            "Supported: context, structured."
        )
    try:
        NamespaceFilter.parse(namespace)
        scope = validate_scope_vocabulary(scope)
        ScopeFilter.parse(scope)
    except InvalidFilterSyntaxError as e:
        return f"Error: {e}"

    app = await _get_app_initialized(ctx)
    tokenizer = app.storage.fts_tokenizer_effective
    results, _, hints = await run_search(
        app.search_pipeline,
        query=service.search_query(question, tokenizer),
        top_k=top_k,
        namespace=namespace,
        current_namespace=app.current_namespace,
        scope=scope,
        project_context_root=_resolve_project_context_root(app, scope=scope),
        origin="mcp",
    )
    # The repository is where the client works. A bound server was started elsewhere.
    start = app.bound_project_root or client_cwd_of(app) or Path(os.getcwd())
    answer = await asyncio.to_thread(
        service.explain,
        question,
        results,
        start,
        tokenizer=tokenizer,
        hints=hints,
    )
    if output_format == "structured":
        return json.dumps(service.as_payload(answer), ensure_ascii=False)
    tail = "".join(f"\n\n({hint})" for hint in answer.hints)
    if not answer.found:
        return "Nothing found. Try the names that the code uses." + tail
    return service.as_context(answer) + tail
