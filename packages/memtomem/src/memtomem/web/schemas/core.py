"""Core schemas used across multiple routes."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class ChunkOut(BaseModel):
    source_read_only: bool = False
    retrieval_context: str = ""
    redaction_count: int = 0
    id: str
    content: str
    source_file: str
    chunk_type: str
    section_start_line: int | None = None
    start_line: int
    end_line: int
    heading_hierarchy: list[str]
    tags: list[str]
    namespace: str = "default"
    created_at: datetime
    updated_at: datetime
    # Temporal-validity window (RFC: temporal-validity §Goal 7).
    # Both ``None`` => always-valid; one-sided window allowed. Frontend
    # surfaces a badge with ∞ sentinel for the unbounded side.
    valid_from_unix: int | None = None
    valid_to_unix: int | None = None
    # ADR-0016 §7 canonical-residency tier. Always one of the three
    # literal tokens ``user`` / ``project_shared`` / ``project_local``
    # — no display aliases (the SPA renders the token verbatim per the
    # PR-F badge contract). Mirrors ``ChunkMetadata.scope`` in
    # ``memtomem/models.py``; missing on legacy chunks defaults to
    # ``user`` via ``chunk_to_out``.
    target_scope: str = "user"
    # Set only on an edit's response, when the edit is on disk but the source
    # was held instead of re-indexed: its project tier stopped being registered
    # while the edit ran (#2923).
    warning: str | None = None


class ContextInfoOut(BaseModel):
    window_before: list[ChunkOut] = []
    window_after: list[ChunkOut] = []
    chunk_position: int = 0
    total_chunks_in_file: int = 0


class SearchResultOut(BaseModel):
    chunk: ChunkOut
    score: float
    rank: int
    source: str
    context: ContextInfoOut | None = None
    # Whether ``chunk.content`` opens with its file's YAML frontmatter, as
    # ``GET /api/chunks/{id}/frontmatter`` answers it; the UI starts the
    # snippet at the body when it does (#3092).
    leading_frontmatter: bool = False


class RetrievalStatsOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    bm25_candidates: int = 0
    dense_candidates: int = 0
    fused_total: int = 0
    final_total: int = 0
    bm25_error: str | None = None
    dense_error: str | None = None
    # The dense leg was skipped or refused because the store's embedding model
    # is not the one in use; ``dense_error`` stays empty then (#4439).
    dense_suppressed_mismatch: bool = False
    query_run_id: str | None = None
    cache_hit: bool = False
    latency_ms: float | None = None


class DeleteResponse(BaseModel):
    deleted: int
    # Set when the delete is on disk but the source was held instead of
    # re-indexed, because its project tier stopped being registered (#2923).
    warning: str | None = None


def chunk_to_out(chunk) -> ChunkOut:
    """Convert a domain Chunk to ChunkOut schema."""
    meta = chunk.metadata
    return ChunkOut(
        id=str(chunk.id),
        content=chunk.content,
        source_read_only=meta.source_read_only,
        retrieval_context=meta.retrieval_context,
        redaction_count=meta.redaction_count,
        source_file=str(meta.source_file),
        chunk_type=meta.chunk_type,
        section_start_line=meta.section_start_line,
        start_line=meta.start_line,
        end_line=meta.end_line,
        heading_hierarchy=list(meta.heading_hierarchy),
        tags=list(meta.tags),
        namespace=meta.namespace,
        created_at=chunk.created_at,
        updated_at=chunk.updated_at,
        valid_from_unix=meta.valid_from_unix,
        valid_to_unix=meta.valid_to_unix,
        target_scope=meta.scope or "user",
    )


def to_result_out(r) -> SearchResultOut:
    """Convert a domain SearchResult to SearchResultOut schema."""
    ctx_out = None
    ctx = getattr(r, "context", None)
    if ctx and (ctx.window_before or ctx.window_after):
        ctx_out = ContextInfoOut(
            window_before=[chunk_to_out(c) for c in ctx.window_before],
            window_after=[chunk_to_out(c) for c in ctx.window_after],
            chunk_position=ctx.chunk_position,
            total_chunks_in_file=ctx.total_chunks_in_file,
        )
    return SearchResultOut(
        chunk=chunk_to_out(r.chunk),
        score=r.score,
        rank=r.rank,
        source=r.source,
        context=ctx_out,
    )
