"""Tools: mem_procedure_save, mem_procedure_list."""

from __future__ import annotations

from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.services.search_service import dense_degraded_hint
from memtomem.tools.temporal import format_source_name


@mcp.tool()
@tool_handler
@register("procedures")
async def mem_procedure_save(
    name: str,
    steps: str,
    trigger: str | None = None,
    tags: list[str] | None = None,
    namespace: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Save a reusable procedure (workflow/pattern) to memory.

    Procedures capture "how to do something" — successful workflows,
    tool usage patterns, or step-by-step processes for future reuse.

    Args:
        name: Name of the procedure (e.g. "deploy-to-production")
        steps: Step-by-step instructions (numbered list recommended)
        trigger: When to use this procedure (e.g. "when deploying a new version")
        tags: Additional tags (procedure tag is added automatically)
        namespace: Namespace for the procedure
    """
    from memtomem.server.tools.memory_crud import mem_add

    cleaned_name = name.strip()
    if (
        not cleaned_name
        or "/" in cleaned_name
        or "\\" in cleaned_name
        or ".." in cleaned_name
        or "\x00" in cleaned_name
    ):
        return (
            "Error: procedure name must not be empty or contain path separators ('/', '\\', '..')."
        )

    all_tags = list(tags or [])
    if "procedure" not in all_tags:
        all_tags.append("procedure")

    content_parts = [f"**Trigger**: {trigger or '(not specified)'}"]
    content_parts.append(f"**Steps**:\n{steps}")

    content = "\n".join(content_parts)

    return await mem_add(
        content=content,
        title=f"Procedure: {cleaned_name}",
        tags=all_tags,
        file=f"procedures/{cleaned_name.replace(' ', '-').lower()}.md",
        namespace=namespace,
        ctx=ctx,
    )


@mcp.tool()
@tool_handler
@register("procedures")
async def mem_procedure_list(
    ctx: CtxType = None,
) -> str:
    """List all saved procedures."""
    app = await _get_app_initialized(ctx)

    # ADR-0011 PR-D round 9: thread project context so procedures
    # tagged in project_shared / project_local tiers surface when the
    # server runs inside a registered project.
    from memtomem.server.tools.search import _resolve_project_context_root

    project_context_root = _resolve_project_context_root(app)

    # Find all chunks tagged with "procedure". record=False: the query is
    # fixed text, so a listing is neither an access nor a user query (#2691).
    results, stats = await app.search_pipeline.search(
        query="procedure workflow steps",
        top_k=50,
        tag_filter="procedure",
        project_context_root=project_context_root,
        record=False,
    )

    detail = getattr(stats, "mismatch_detail", None)
    hint_tail = (
        f"\n\n({dense_degraded_hint(detail if isinstance(detail, dict) else None)})"
        if getattr(stats, "dense_suppressed_mismatch", False) is True
        else ""
    )

    if not results:
        return "No procedures found." + hint_tail

    # Deduplicate by source file
    seen_sources: set[str] = set()
    lines = [f"Procedures: {len(results)} found\n"]
    for r in results:
        source = str(r.chunk.metadata.source_file)
        if source in seen_sources:
            continue
        seen_sources.add(source)
        heading = (
            " > ".join(r.chunk.metadata.heading_hierarchy)
            if r.chunk.metadata.heading_hierarchy
            else format_source_name(source)
        )
        tags = ", ".join(t for t in r.chunk.metadata.tags if t != "procedure")
        tag_suffix = f" [{tags}]" if tags else ""
        lines.append(f"  {heading}{tag_suffix}")

    return "\n".join(lines) + hint_tail
