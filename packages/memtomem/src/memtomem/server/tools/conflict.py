"""Tool: mem_conflict_check."""

from __future__ import annotations

from memtomem._display import chunk_preview
from memtomem.errors import StaleQueryEmbeddingError
from memtomem.generation import hold_app_generation
from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.services.search_service import dense_degraded_hint


@mcp.tool()
@tool_handler
@register("analytics")
async def mem_conflict_check(
    content: str,
    threshold: float = 0.75,
    ctx: CtxType = None,
) -> str:
    """Check for potential contradictions with existing memories.

    Finds chunks with high semantic similarity but low text overlap,
    which may indicate conflicting information.

    Args:
        content: Content to check against existing memories.
        threshold: Minimum similarity score to consider (default 0.75).
    """
    app = await _get_app_initialized(ctx)

    from memtomem.search.conflict import detect_conflicts
    from memtomem.server.tools.search import _resolve_project_context_root

    # ADR-0011 PR-D round 11: thread project context so conflict
    # candidates respect the same scope boundary as the rest of the
    # MCP read surface.
    project_context_root = _resolve_project_context_root(app)

    mismatch = getattr(app.storage, "embedding_mismatch", None)
    if isinstance(mismatch, dict):
        return f"Error: conflict check could not run — {dense_degraded_hint(mismatch)}"

    # Short, but it reaches the embedder — so it counts into the generation
    # like every other embedder user (#2180/#2199).
    try:
        with hold_app_generation(app):
            conflicts = await detect_conflicts(
                content,
                app.storage,
                app.embedder,
                threshold=threshold,
                project_context_root=project_context_root,
            )
    except StaleQueryEmbeddingError as exc:
        stale_mismatch = getattr(exc, "mismatch", None)
        detail = stale_mismatch if isinstance(stale_mismatch, dict) else None
        return f"Error: conflict check could not run — {dense_degraded_hint(detail)}"

    if not conflicts:
        return "No conflicts detected."

    lines = [f"Potential conflicts ({len(conflicts)}):"]
    for c in conflicts:
        preview = chunk_preview(c.existing_chunk.content, 100)
        lines.append(
            f"  - similarity={c.similarity:.0%} overlap={c.text_overlap:.0%} "
            f"score={c.conflict_score:.2f}\n    {preview}..."
        )
    return "\n".join(lines)
