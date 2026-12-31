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
    mem_search and quotes up to three commits whose messages match. Works in
    any Git repository, also without memories. Read-only for memories and the
    repository. The history is searched without a model.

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
    from memtomem.history import why as service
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
    # Where the client works comes first. Most servers know that only from the directory that was
    # bound: for a linked worktree the bound root is the main checkout, whose HEAD is another
    # branch. The root is left for a directory outside any repository, or one that is gone.
    known = (client_cwd_of(app), app.bound_directory, app.bound_project_root)
    # The server's own directory says nothing about the client's while either is known.
    places = [place for place in known if place is not None] or [Path(os.getcwd())]
    answer = await asyncio.to_thread(
        service.explain,
        question,
        results,
        *places,
        # Read after the search, which can fall back to another tokenizer.
        tokenizer=app.storage.fts_tokenizer_effective,
        hints=hints,
    )
    if output_format == "structured":
        return json.dumps(service.as_payload(answer), ensure_ascii=False)
    tail = "".join(f"\n\n({hint})" for hint in answer.hints)
    if not answer.found:
        return "Nothing found. Try the names that the code uses." + tail
    return service.as_context(answer) + tail
