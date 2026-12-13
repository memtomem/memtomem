"""Memory add/upload/index schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from memtomem.config import TargetScope
from memtomem.server.validation import MAX_CONTENT_LENGTH


class AddMemoryRequest(BaseModel):
    content: str = Field(min_length=1, max_length=MAX_CONTENT_LENGTH)
    title: str | None = None
    tags: list[str] = []
    file: str | None = None
    namespace: str | None = None
    # Issue #2005: appending into a file that already holds a different
    # namespace lets re-chunking restamp the existing entries with this
    # write's namespace. Refused by default; this opts into that outcome.
    allow_namespace_mix: bool = False
    # Bypass the trust-boundary redaction guard for this write. Default
    # False so the server rejects accidental secret pastes; the SPA
    # surfaces the matched-pattern count and asks the user to confirm
    # before retrying with this flag set.
    force_unsafe: bool = False
    # ADR-0011 Gate B / ADR-0016 §7: explicit tier selection for the
    # canonical residency of this write. Defaults to ``user`` so the
    # existing SPA flow (which does not yet send the field) keeps writing
    # to the user-tier ``memory_dirs[0]``. Project tiers require explicit
    # opt-in from the caller; ``project_shared`` additionally requires
    # ``confirm_project_shared=True`` (Gate B confirm — mirrors the MCP
    # ``mem_add`` kwarg and the chunks.py PATCH/DELETE confirm pattern).
    scope: TargetScope = "user"
    confirm_project_shared: bool = False


class RedactionBlockedResponse(BaseModel):
    """Body shape returned with HTTP 403 when the redaction guard blocks
    a write. The matched bytes are intentionally not echoed; only the
    hit count is exposed so the SPA can surface a confirm-and-retry UI.
    """

    detail: str = "redaction_blocked"
    hits: int
    surface: str


class IndexBlockedResponse(BaseModel):
    """Body shape returned with HTTP 409 when the indexer may not store a write's
    result: the file already holds content the redaction guard refuses, it is
    under a reviewed masking manifest, or the write's own result is refused.

    ``written`` says whether the write itself stayed on disk (an append that is
    now unindexed). ``held`` mirrors the source hold (#2629). Matched bytes are
    never echoed.
    """

    detail: str = "index_blocked"
    message: str
    hits: int | None = None
    held: bool | None = None
    written: bool = False
    file: str | None = None


class ProjectTierBlockedResponse(BaseModel):
    """Body shape returned with HTTP 403 when ``/api/add`` is rejected
    for a ``scope='project_shared'`` write without an explicit
    ``confirm_project_shared=true`` (ADR-0011 §5 Gate B — Web-side
    parallel of the MCP ``confirm_project_shared`` kwarg).

    ``cli_hint`` names the equivalent CLI invocation so the SPA can
    surface "rejected — to proceed, either retry with confirm or run
    this command" without rewriting the message client-side. ``docs_url``
    points at the canonical-residency ADR; ADR-0011 §1's settings-row
    cleanup landed in PR #925 so the link target is stable.
    """

    detail: Literal["blocked_project_shared"] = "blocked_project_shared"
    surface: str
    scope: TargetScope
    message: str
    cli_hint: str
    docs_url: str


class AddMemoryResponse(BaseModel):
    file: str
    indexed_chunks: int
    # Set when the file became excluded while the entry was appended (#3165).
    warning: str | None = None


class UploadFileResult(BaseModel):
    filename: str
    indexed_chunks: int
    path: str | None = None
    error: str | None = None


class UploadResponse(BaseModel):
    files: list[UploadFileResult]
    total_indexed: int


class UploadUsageResponse(BaseModel):
    file_count: int
    total_bytes: int
    oldest_mtime: float | None = None


class ExportStatsResponse(BaseModel):
    total_chunks: int
    omitted_held_sources: int = 0


class ImportResponse(BaseModel):
    total_chunks: int
    imported_chunks: int
    skipped_chunks: int
    failed_chunks: int
    conflict_skipped_chunks: int = 0
    updated_chunks: int = 0
    excluded_chunks: int = 0
    restored_relations: int = 0
    skipped_relations: int = 0
    failed_relations: int = 0
    warnings: list[str] = []
    missing_source_files: int = 0
    unavailable_source_files: int = 0


class IndexRequest(BaseModel):
    path: str = "."
    recursive: bool = True
    force: bool = False
    # ADR-0006 PR-B (Axis E.1): bypass the secret-redaction gate for this run.
    # The Web UI routes its "Index without privacy gate" bypass through this
    # CSRF-protected POST (not the token-exempt GET SSE stream). Audit-logged in
    # the engine; does not override the ``project_shared`` hard-refusal.
    force_unsafe: bool = False
    namespace: str | None = None

    @field_validator("force_unsafe", mode="before")
    @classmethod
    def _only_literal_true(cls, v: object) -> bool:
        # Only a JSON literal ``true`` enables the security bypass. Pydantic's
        # default bool would coerce ``"true"`` / ``"yes"`` / ``1`` to True; for a
        # redaction override we fail closed on any non-boolean instead, matching
        # ``add_memory_dir``'s ``body.get(...) is True`` and the ADR's
        # "literal true only" contract.
        return v is True


class IndexResponse(BaseModel):
    total_files: int
    total_chunks: int
    indexed_chunks: int
    skipped_chunks: int
    deleted_chunks: int
    duration_ms: float
    errors: list[str] = []
    # Subset of ``errors`` whose cause was typed retryable (issue #2018) —
    # transient store outages the client may retry, vs. broken files it
    # should not.
    retryable_errors: list[str] = []
    resolved_namespaces: list[str | None] = []
    # Authoritative subset of ``resolved_namespaces``. Values outside this
    # subset are preview-only bulk fallbacks.
    applied_namespaces: list[str | None] = []
    # ADR-0006 PR-A: files skipped by the secret-redaction gate during bulk
    # indexing (count + paths). Zero/empty on the common path.
    blocked_files: int = 0
    blocked_paths: list[str] = []
    # Subset that is project_shared — hard-refused even with force_unsafe.
    blocked_project_shared_files: int = 0
    # #2076 / ADR-0006 Axis E.5: files indexed under a frontmatter-declared
    # ``redaction: documents-patterns`` exemption (count + paths). The
    # declaration is persistent, so surfacing it per run is what keeps a
    # standing bypass from going unnoticed. Zero/empty on the common path.
    exempted_files: int = 0
    exempted_paths: list[str] = []
    # #2061: files that kept their stored namespace while the current path
    # rules would have assigned a different one. ``force`` re-embeds without
    # re-resolving namespaces, so this is how a client learns a rule change
    # has not been applied (and that `mm index --reassign-namespaces` applies
    # it). ``namespace_moves`` records any reassignment as
    # ``{"from", "to", "files"}`` entries — structured so a client can tell a
    # move between system namespaces from one that makes chunks newly visible
    # — and both stay zero/empty on the common path.
    namespaces_preserved_against_rules: int = 0
    namespaces_reassigned: int = 0
    namespace_moves: list[dict[str, object]] = []
    # ADR-0043: files that took their namespace from their day-file name,
    # and day-file-shaped names that did not decode. Zero on the common path.
    namespaces_restored_from_name: int = 0
    day_file_names_undecoded: int = 0
    # #2115: chunks the run skipped as unchanged that have no dense vector —
    # the state a plain re-index leaves after an embedding reset, where every
    # surviving content hash matches and nothing is re-embedded. Stays zero on
    # the common path and on BM25-only stores.
    chunks_missing_vectors: int = 0


class PreviewNamespaceResponse(BaseModel):
    resolved_namespaces: list[str | None] = []
    truncated: bool = False
    scanned_files: int = 0


class PreviewNamespaceRequest(BaseModel):
    path: str
    recursive: bool = True
