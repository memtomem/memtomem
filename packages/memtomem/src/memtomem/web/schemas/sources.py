"""Source and chunk-list schemas."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from memtomem.config import MemoryDirKind
from memtomem.web.schemas.core import ChunkOut


class SourceOut(BaseModel):
    path: str
    chunk_count: int = 0
    last_indexed_at: datetime | None = None
    file_size: int | None = None
    namespaces: list[str] = ["default"]
    avg_tokens: int = 0
    min_tokens: int = 0
    max_tokens: int = 0
    # The configured index root that contains this source — from any tier
    # (``memory_dirs``, ``project_memory_dirs``, ``read_only_memory_dirs``;
    # #2522), resolved to an absolute path. ``None`` for orphan sources no
    # configured root owns (uploads, a root unregistered after indexing) —
    # they still appear in the General view so users can prune or
    # re-register them.
    memory_dir: str | None = None
    # ``"memory"`` for agent / user-memory dirs (auto-classified by path
    # pattern) and ``"general"`` for arbitrary indexed folders. ``None``
    # for orphans (no owning dir to classify). Drives the Sources page's
    # Memory / General sub-toggle.
    kind: MemoryDirKind | None = None
    # ADR-0016 §7 canonical-residency tier of the source itself,
    # path-classified via :func:`memtomem.config.classify_scope`. Always
    # one of ``user`` / ``project_shared`` / ``project_local``. The
    # SPA renders this verbatim as a per-row tier badge; the route also
    # supports ``?target_scope=`` filtering (project_local hidden by
    # default per ADR-0015 §4a).
    target_scope: str = "user"
    # Heuristic preview derived at read-time from the first indexed chunk:
    # ``title`` is the file's first heading (``#`` markers stripped) and
    # ``excerpt`` is up to ~200 chars of the first section's body. Both
    # ``None`` when the file has no heading / no body. The Source tab
    # falls back to these when no LLM-generated summary is cached yet.
    title: str | None = None
    excerpt: str | None = None
    # LLM-generated 2-3 sentence prose summary (per-source AI preview).
    # Populated from the ``ai_summary`` cache in ``_memtomem_meta`` when
    # ``IndexingConfig.auto_summarize`` is enabled and a summary has been
    # generated. ``ai_summary_language`` carries the language tag of the
    # cached entry so the frontend can flag drift against the current
    # ``summary_language`` setting.
    ai_summary: str | None = None
    ai_summary_language: str | None = None


class LanguageDriftInfo(BaseModel):
    """How many cached AI summaries are in a language that differs from the
    current ``IndexingConfig.summary_language`` setting.

    Surfaced in the ``/api/sources`` response when ``count > 0`` so the
    Source tab can show a "regenerate all" banner. Always omitted (null in
    JSON) when nothing drifts — keeps the banner trigger trivially derivable.
    """

    count: int
    current_setting: str


class SourcesResponse(BaseModel):
    sources: list[SourceOut]
    total: int = 0
    offset: int = 0
    limit: int = 0
    # Optional drift summary — populated only when one or more cached
    # AI summaries are in a language that doesn't match the current
    # config. The banner UI checks for non-null + count > 0.
    language_drift: LanguageDriftInfo | None = None


class SourceContentMatchesResponse(BaseModel):
    query: str
    paths: list[str]
    # The lookup stopped at ``limit`` with more candidates left, so matches
    # past it may be missing from ``paths`` (#2572).
    truncated: bool = False


class RegenerateStartResponse(BaseModel):
    """Reply from ``POST /api/sources/regenerate-summaries``.

    ``started`` is True when this call kicked off a fresh job; False
    means a job is already running (idempotent — caller polls status).
    ``total`` is the number of paths the running job will touch.
    """

    started: bool
    total: int


class RegenerateStatusResponse(BaseModel):
    """Reply from ``GET /api/sources/regenerate-status``.

    All counters are 0 when no job has run since startup. ``running`` is
    True while a background task is still iterating; the totals (done +
    failed + skipped) eventually equal ``total`` once it completes.
    """

    running: bool
    total: int
    done: int
    failed: int
    skipped: int


class ChunksListResponse(BaseModel):
    chunks: list[ChunkOut]
    total: int


class ChunkSourceOut(BaseModel):
    """A chunk's source text, as the editor edits it (``GET /api/chunks/{id}/source``)."""

    text: str
    # ``base_hash`` for the edit that replaces ``text``.
    base_hash: str
    start_line: int
    end_line: int


class ChunkFrontmatterOut(BaseModel):
    """Whether a chunk's content opens with its file's frontmatter (``GET /api/chunks/{id}/frontmatter``)."""

    # True only when the indexed content is the file's frontmatter block, or
    # starts with it: the content alone cannot say, since a file that opens
    # ``# Topic`` / ``---`` / ``text`` / ``---`` stores the same shape.
    leading: bool


class EditRequest(BaseModel):
    new_content: str
    # Hash of the source text the editor showed (``GET /api/chunks/{id}/source``).
    # Set, ``new_content`` replaces that text verbatim; absent, it is an edit of
    # the indexed content, accepted only where that content is the span's body.
    base_hash: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # Bypass the trust-boundary redaction guard. Default False — the SPA
    # confirms the matched-pattern count with the user before retrying
    # with this flag set.
    force_unsafe: bool = False
    # ADR-0011 §5 Gate B (#2317): required when the edited chunk lives in
    # scope='project_shared'. Rewriting a repository-tracked note puts the
    # new bytes on a path the project commits and shares, and the DELETE
    # route already takes the same consent to remove that very chunk.
    # Default False — an unconfirmed request gets the disclose-then-confirm
    # envelope below, not a write.
    confirm_project_shared: bool = False


class ChunkEditNeedsConfirmation(BaseModel):
    """Unconfirmed edit of a ``project_shared`` chunk (#2317).

    The shared disclose-then-confirm envelope
    (``_confirm.needs_confirmation_envelope``), returned at HTTP **200**
    because a missing consent is application state, not a transport error —
    the same shape ``DELETE /api/sources`` and the Pull apply route use, and
    the reason this gate does not reuse the ``blocked_project_shared`` 403.
    That discriminant already carries Gate A's ``force_unsafe`` refusal on
    this very route, and that refusal is *never* satisfiable by re-sending:
    a client seeing it cannot tell "ask the user and retry" from "stop".

    ``confirm`` names the exact request-body field whose ``true`` completes
    the round-trip. The SPA checks that name against the one confirmation
    it knows how to answer and refuses anything else, rather than following
    it dynamically — so a future envelope asking for a *different* consent
    fails loudly instead of being answered with the wrong flag. The field
    still earns its place: it is what makes that check possible.
    """

    status: Literal["needs_confirmation"]
    confirm: str
    reason: str


class ChunkSizeBucket(BaseModel):
    bucket: str
    count: int


class HomeFileTypeCount(BaseModel):
    file_type: str
    count: int


class StatsResponse(BaseModel):
    total_chunks: int = Field(
        description="Chunks counted under the Sources tree's default rules, applied in SQL "
        "to the stored paths: held and pending sources, and project_local sources under a "
        "registered project root, are left out. A stored path that no longer resolves to "
        "itself can be counted differently from the Sources tree."
    )
    total_sources: int = Field(description="Sources counted the same way as total_chunks.")
    stored_chunks: int = Field(
        default=0, description="Every stored chunk, held and pending sources included."
    )
    chunk_size_distribution: list[ChunkSizeBucket] = Field(
        default=[], description="The chunks total_chunks counts, per token-size bucket."
    )
    home_sources: list[SourceOut] = []
    home_recent_sources: list[SourceOut] = []
    home_total_source_size: int = 0
    home_file_type_distribution: list[HomeFileTypeCount] = []


class TimelineResponse(BaseModel):
    chunks: list[ChunkOut]
    total: int
    has_more: bool = False


class TimelineActivityResponse(BaseModel):
    counts: dict[str, int]
    total_chunks: int
    days: int
    tz: str
