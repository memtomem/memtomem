"""Tools: mem_agent_register, mem_agent_search, mem_agent_share."""

from __future__ import annotations

import logging
import re

from memtomem.constants import (
    AGENT_NAMESPACE_PREFIX,
    INVALID_OUTPUT_FORMAT_PREFIX,
    SHARED_NAMESPACE,
    validate_agent_id,
    validate_namespace,
)
from memtomem.models import ChunkType
from memtomem.server import mcp
from memtomem.server.context import AppContext, CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.formatters import OutputFormat, _VALID_OUTPUT_FORMATS
from memtomem.server.helpers import _announce_dim_mismatch_once
from memtomem.server.tool_registry import register
from memtomem.server.tools._id_access import (
    caller_boundary,
    in_boundary,
    not_found,
    resolve_chunk,
)
from memtomem.services.search_service import run_search

logger = logging.getLogger(__name__)


def _resolve_agent_namespace(app: AppContext, agent_id: str | None) -> str | None:
    """Resolve the namespace a session-aware MCP tool should target.

    Used by both the read path (``mem_agent_search``,
    ``mem_agent_share``) and the write path (``mem_add``,
    ``mem_batch_add``, ``mem_index``, ``mem_fetch``) so the
    "session bound writes go to the agent scope" contract holds
    across the entire MCP surface — see G1 in
    ``memtomem-docs/memtomem/planning/multi-agent-public-surface-review-2026-04-26.md``.

    What the caller does with the answer differs by surface. The add
    surfaces stamp it on the content they create. ``mem_index`` re-indexes
    content it did not necessarily write, so it applies this namespace only
    to sources with no stored rows — an already-indexed file keeps its own
    (#2104).

    Priority order (each falls back to the next when ``None``):

    1. Explicit ``agent_id`` argument — the caller wants to override the
       session context for this single call. Only the read tools take
       an ``agent_id`` arg today; write tools always pass ``None``.
    2. ``app.current_agent_id`` — set by ``mem_session_start(agent_id=...)``;
       lets agents avoid repeating their identity on every tool call.
    3. ``app.current_namespace`` — pre-multi-agent legacy fallback. Kept
       so workflows that pre-date session-driven agent inheritance keep
       working unchanged.

    This helper deliberately does **not** special-case the reserved
    ``"default"`` agent id. A session that named no agent leaves
    ``app.current_agent_id`` as ``None`` *by construction* at the binding
    surface (``normalize_bound_agent_id``), so step 2 simply does not
    fire — enforcing the rule at the one producer instead of at each of
    this helper's six consumers (#1875). Step 1 keeps working for an
    explicit ``"default"``: ``agent-runtime:default`` stays addressable,
    which is the only read path back to data written there before the fix.

    Returns ``None`` if no source resolved a namespace, in which case
    the caller treats the operation as un-pinned (read tools search
    everything; write tools defer to the indexing engine's auto-NS
    rules and config default).
    """

    if agent_id:
        return f"{AGENT_NAMESPACE_PREFIX}{agent_id}"
    if app.current_agent_id:
        return f"{AGENT_NAMESPACE_PREFIX}{app.current_agent_id}"
    return app.current_namespace


class AgentScopeRequiredError(ValueError):
    """``include_shared=False`` was asked for with no agent to scope to.

    A ``ValueError`` so the MCP path renders it through ``tool_handler``'s
    ``_KNOWN_EXCEPTIONS`` branch without a second mapping, and its message is
    written in **that** surface's vocabulary — ``agent_id``,
    ``mem_session_start``, ``mem_search`` — because ``tool_handler`` surfaces
    the string verbatim and has nowhere to translate it.

    Every other surface catches it and re-states the same refusal in its own
    names: ``mm agent search`` has no ``agent_id`` argument and no
    ``mem_search`` command, so passing this message through unchanged would
    hand the reader remediation they cannot carry out. A distinct type rather
    than a bare ``ValueError`` is what lets them tell this refusal apart from
    the validation errors raised a few lines earlier.
    """


def merge_agent_namespace_filter(
    agent_ns: str | None,
    include_shared: bool,
    shared_namespace: str | None = None,
) -> str | None:
    """Build the namespace filter an agent-scoped read searches.

    The merge rule for the two buckets an agent can see: its own
    ``agent-runtime:<id>`` scope, and the shared one. ``shared_namespace``
    re-points only the *shared* leg — a per-project team passes
    ``shared:<project>`` so the merge stays inside that project's shared
    scope (ADR-0028); the private leg is untouched.

    ``None`` means "no filter": an unresolved agent searching *with* the
    shared bucket runs unpinned at default visibility rather than falling back
    to an ambient namespace. That is not "every namespace" —
    ``search.system_namespace_prefixes`` still hides ``agent-runtime:`` and
    ``archive:`` from an unpinned query, so an unresolved agent sees less of
    the store than the merge would have shown it, not more.

    ``include_shared=False`` with no agent is refused rather than answered
    (#2296). It selects **zero** buckets: there is no private leg to keep and
    the caller asked for the shared one to be dropped. Answering it with
    ``None`` used to run an unpinned search instead, and default visibility
    hides ``agent-runtime:`` and ``archive:`` but *not* ``shared`` — so the one
    namespace the argument exists to exclude was the one namespace the query
    still reached. Disclosing that in prose was the previous state and is not
    the same as honoring the argument.

    The alternative — emitting "default visibility, except shared" — is not a
    narrowing of this merge but a new negative-filter meaning, and it does not
    have one obvious reading: ADR-0028 documents ``shared:<project>`` as
    deliberately *not* a system prefix, so whether the exclusion covers
    ``shared`` exactly or ``shared:*`` as well is an open product decision that
    ADR defers. Refusing costs nothing and forecloses neither answer.

    Shared by ``mem_agent_search``, ``mm agent search`` and the hidden
    ``mm agent debug-resolve``, whose whole job is to report what the MCP
    tool would resolve — three copies of one rule is how the debug helper
    would come to disagree with the thing it exists to describe. The refusal
    lives here for the same reason the merge does.
    """
    shared_ns = shared_namespace or SHARED_NAMESPACE
    if not agent_ns:
        if not include_shared:
            raise AgentScopeRequiredError(
                "include_shared=False needs a resolved agent: with no agent there is "
                "no private bucket to keep, and dropping the shared one selects "
                "nothing at all. Pass agent_id, start an agent-bound session with "
                "mem_session_start, or call mem_search for an unpinned search."
            )
        return None
    if include_shared:
        return f"{agent_ns},{shared_ns}"
    return agent_ns


@mcp.tool()
@tool_handler
@register("multi_agent")
async def mem_agent_register(
    agent_id: str,
    description: str | None = None,
    color: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Register an agent in the multi-agent memory system.

    Creates a namespace for the agent (``agent-runtime:{agent_id}``) and
    optionally registers metadata. If the agent is already registered,
    updates metadata.

    ``agent_id`` must match the canonical ``[A-Za-z0-9._-]`` charset used
    everywhere else that builds an ``agent-runtime:`` namespace; hostile
    shapes like ``"foo:bar"`` or ``"../x"`` are rejected loudly rather
    than silently sanitised. This keeps the read/write contract symmetric
    with ``mem_session_start`` so the same id either works on every
    surface or fails on every surface.

    Args:
        agent_id: Unique identifier for the agent
        description: Optional description of the agent's role
        color: Optional color hex code for UI display
    """
    validate_agent_id(agent_id)
    app = await _get_app_initialized(ctx)
    namespace = f"{AGENT_NAMESPACE_PREFIX}{agent_id}"

    await app.storage.set_namespace_meta(
        namespace, description=description, color=color, surface="mem_agent_register"
    )

    # Ensure shared namespace exists
    shared_meta = await app.storage.get_namespace_meta(SHARED_NAMESPACE)
    if shared_meta is None:
        await app.storage.set_namespace_meta(
            SHARED_NAMESPACE,
            description="Shared knowledge base for all agents",
            surface="mem_agent_register",
        )

    return (
        f"Agent registered: {agent_id}\n"
        f"- Namespace: {namespace}\n"
        f"- Shared namespace: {SHARED_NAMESPACE}\n"
        f"Use namespace='{namespace}' for agent-specific memories,\n"
        f"or namespace='{SHARED_NAMESPACE}' for cross-agent knowledge."
    )


@mcp.tool()
@tool_handler
@register("multi_agent")
async def mem_agent_search(
    query: str,
    agent_id: str | None = None,
    include_shared: bool = True,
    top_k: int = 10,
    output_format: OutputFormat = "compact",
    shared_namespace: str | None = None,
    record: bool = True,
    ctx: CtxType = None,
) -> str:
    """Search memories with multi-agent scope awareness.

    Searches the agent's private namespace and optionally the shared
    namespace, merging results by relevance.

    When ``agent_id`` is supplied it must match the canonical
    ``[A-Za-z0-9._-]`` charset enforced at registration / session start;
    hostile shapes are rejected loudly so a typoed lookup can't quietly
    fall back to "search everything". Pass ``None`` to use the active
    session's agent (set by ``mem_session_start``) or the legacy
    ``current_namespace`` fallback.

    By default ``include_shared`` merges the single global shared bucket
    (``SHARED_NAMESPACE`` = ``"shared"``). For per-project agent teams that
    keep a project-scoped shared bucket — the ADR-0028 convention where the
    project is encoded in both the ``agent_id`` (``"<project>-<role>"`` →
    ``agent-runtime:<project>-<role>``) and the shared bucket
    (``"shared:<project>"``) — pass ``shared_namespace="shared:<project>"``
    so the merge stays inside that project instead of pooling every project's
    teams into the one global ``shared``. ``shared_namespace`` is validated
    through :func:`validate_namespace` and is ignored when
    ``include_shared=False``. The ``agent_id`` axis remains the private
    isolation boundary; this only re-points the *shared* leg of the merge.

    ``include_shared=False`` requires an agent to have resolved — from
    ``agent_id``, from the session, or from the legacy ``current_namespace``
    fallback, the three steps :func:`_resolve_agent_namespace` tries in order
    — and raises otherwise (#2296): with no
    agent there is no private bucket to keep, so dropping the shared one
    selects nothing. It used to run an unpinned search instead, which reaches
    ``shared`` — that bucket is deliberately not a system-namespace prefix
    (ADR-0028) — and so returned the one namespace the argument excludes.

    Args:
        query: Search query
        agent_id: Agent ID to search (omit for current agent)
        include_shared: Also search the shared namespace (default True)
        top_k: Maximum results to return
        shared_namespace: Override the shared bucket merged when
            ``include_shared`` is set. Defaults to the global
            ``"shared"``; pass ``"shared:<project>"`` for a per-project
            team's shared scope. No effect when ``include_shared=False``.
        output_format: Output format — ``"compact"`` (default,
            human-readable), ``"verbose"`` (full details with UUID), or
            ``"structured"`` (JSON for machine parsing — exposes
            ``chunk_id`` directly so callers can capture UUIDs without
            scraping). Mirrors the same option on ``mem_search`` /
            ``mem_recall`` so callers don't have to switch tools to get
            structured output.
        record: ``False`` makes this a background read — no access-count
            increments, no query history, caches neither read nor filled,
            so results can differ from a cached answer. Defaults to
            recording, as on ``mem_search``; a worker fanning out over a
            shared store is the case for turning it off.
    """
    if agent_id is not None:
        validate_agent_id(agent_id)
    if shared_namespace is not None:
        validate_namespace(shared_namespace)
    if output_format not in _VALID_OUTPUT_FORMATS:
        return f"Error: {INVALID_OUTPUT_FORMAT_PREFIX} '{output_format}'."
    app = await _get_app_initialized(ctx)
    from memtomem.server.formatters import _format_results, _format_structured_results

    agent_ns = _resolve_agent_namespace(app, agent_id)

    ns_filter = merge_agent_namespace_filter(agent_ns, include_shared, shared_namespace)

    # ADR-0011 PR-D round 9: thread project context onto the always-on
    # scope filter so an agent search running inside a registered
    # project still surfaces project_shared / project_local agent rows.
    from memtomem.server.tools.search import _resolve_project_context_root

    project_context_root = _resolve_project_context_root(app)

    # Share mem_search's retrieval half so the trust-UX hints have parity in
    # semantic content by construction, not by a copy kept in step by hand.
    # ``current_namespace`` stays None deliberately: an unresolved agent means
    # "search everything", not "fall back to the ambient namespace", and it is
    # also what arms the archive hint inside the service.
    results, stats, hints = await run_search(
        app.search_pipeline,
        query=query,
        top_k=top_k,
        namespace=ns_filter,
        current_namespace=None,
        record=record,
        project_context_root=project_context_root,
        origin="mcp",
    )

    # The dimension-mismatch notice is per-process announcement state, not a
    # property of this query, so it is appended here rather than in the core.
    # Skipped when this query already carries the per-search degradation hint
    # (#2063): that hint names the same dimensions and the same fix, so
    # emitting both duplicates one notice. The announce flag is deliberately
    # left unconsumed in that branch, so mem_add / mem_recall still get their
    # one-shot on the write side.
    if not stats.dense_suppressed_mismatch:
        dim_notice = await _announce_dim_mismatch_once(app)
        if dim_notice:
            hints.append(dim_notice)

    if not results:
        if output_format == "structured":
            return _format_structured_results(
                [], hints=hints or None, query_run_id=stats.query_run_id
            )
        # Hints matter most on an empty result set — the caller may have
        # archived rows they don't know about. Rendered exactly as mem_search
        # renders its own empty-result hints.
        tail = "\n\n" + "\n".join(f"({h})" for h in hints) if hints else ""
        return f"No results found for agent '{agent_id or 'current'}'." + tail

    if output_format == "structured":
        return _format_structured_results(
            results,
            hints=hints or None,
            score_scale=stats.score_scale,
            reranker=stats.reranker_model,
            query_run_id=stats.query_run_id,
        )
    output = _format_results(
        results,
        verbose=output_format == "verbose",
        can_read=lambda chunk: in_boundary(chunk, project_context_root),
    )
    for hint in hints:
        output += f"\n\n({hint})"
    return output


_SHARED_FROM_TAG_PREFIX = "shared-from="
_SHARED_TITLE_PREFIX = "Shared: "
_HEADING_MARKER_RE = re.compile(r"^#{1,6} ")


def _clean_heading_entry(text: str, is_markdown: bool) -> str:
    """Strip leading markdown heading marker (if markdown) and ``Shared: `` prefixes."""
    stripped = text.strip()
    if is_markdown:
        stripped = _HEADING_MARKER_RE.sub("", stripped)
    while stripped.startswith(_SHARED_TITLE_PREFIX):
        stripped = stripped[len(_SHARED_TITLE_PREFIX) :]
        if is_markdown:
            stripped = _HEADING_MARKER_RE.sub("", stripped)
    return stripped


def _build_shared_title(
    heading_hierarchy: tuple[str, ...] | list[str] | None,
    *,
    chunk_type: ChunkType | str | None = None,
) -> str:
    """Return the ``mem_agent_share`` copy's title.

    Strips markdown heading markers (e.g. ``## ``) and any leading
    ``Shared: `` prefixes from each heading entry before re-prepending a
    single one. Gated on markdown chunks so non-markdown hierarchy entries
    (JSON/YAML keys, reST titles) preserve their text. Without this,
    a chain of re-shares accumulates ``Shared: ## Shared: ...`` because
    indexed Markdown entries carry their heading markers.
    Preserves multi-level hierarchy paths joined with `` > ``.
    Mirrors the audit-tag chain in :func:`_build_shared_tags` which also
    collapses re-share history (immediate parent only).
    """
    if not heading_hierarchy:
        return f"{_SHARED_TITLE_PREFIX}memory"

    is_markdown = chunk_type is ChunkType.MARKDOWN_SECTION or chunk_type == "markdown_section"

    cleaned: list[str] = []
    for heading in heading_hierarchy:
        c = _clean_heading_entry(heading, is_markdown)
        if c:
            cleaned.append(c)

    if not cleaned:
        return f"{_SHARED_TITLE_PREFIX}memory"

    return f"{_SHARED_TITLE_PREFIX}{' > '.join(cleaned)}"


def _build_shared_tags(source_tags: tuple[str, ...] | list[str], source_chunk_id: str) -> list[str]:
    """Return the tag list to put on a ``mem_agent_share`` copy.

    Strips any inherited ``shared-from=...`` entries (so a chain of
    re-shares produces ``shared-from=<immediate-parent>`` only, not a
    growing audit chain) and appends a single ``shared-from=<source>``
    pointing at the immediate parent. Extracted as a top-level function
    so the dedup contract can be unit-tested without spinning up MCP
    components.
    """

    inherited = [t for t in source_tags if not t.startswith(_SHARED_FROM_TAG_PREFIX)]
    inherited.append(f"{_SHARED_FROM_TAG_PREFIX}{source_chunk_id}")
    return inherited


@mcp.tool()
@tool_handler
@register("multi_agent")
async def mem_agent_share(
    chunk_id: str,
    target: str = SHARED_NAMESPACE,
    idempotency_key: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Copy a memory chunk's content into another namespace.

    Despite the name, this performs a content **copy** into ``target``,
    not a reference link. The new chunk has a fresh UUID; deleting the
    source does not delete the copy and updating the source does not
    propagate. Source linkage is recorded only via a
    ``shared-from=<source-uuid>`` tag on the new chunk so audit tools
    can trace provenance. The function name is preserved for API
    stability — true cross-reference / link semantics (no duplication,
    bidirectional propagation) are tracked as a separate RFC follow-up.

    Tags from the source chunk are carried over verbatim, with one
    exception: any pre-existing ``shared-from=...`` tag is **dropped**
    so a chain of re-shares produces ``shared-from=<immediate-parent>``
    only, not a growing audit chain. Use the parent UUID to walk back
    one hop at a time if needed.

    ``target`` is run through :func:`validate_namespace` before any
    storage write — it is the same caller-supplied bypass shape that
    issue #496 closes on the session-start surfaces. Without the gate a
    caller could land a ``"shared:foo:bar"`` or ``"agent-runtime:foo:bar"``
    chunk_links row even though the equivalent ``mem_session_start`` and
    ``mem_agent_register`` paths refuse the same shape.

    Args:
        chunk_id: UUID of the chunk to copy
        target: Target namespace — ``'shared'`` or ``'agent-runtime:{agent_id}'``
        idempotency_key: Optional client-chosen key (max 256 chars) making this
                         share idempotent for 24h: a retried call with the same
                         key returns the original result and does not create a
                         second content copy. A concurrent same-key call gets an
                         "in progress" error and can retry. Only a successful
                         share is recorded — a failed call may be retried with
                         the same key. Note the structured provenance link stays
                         best-effort (as without a key): if the copy succeeds but
                         the ``chunk_links`` write fails, the share is still
                         recorded, so a replay will not repair a missing link.
    """
    from uuid import UUID

    validate_namespace(target)
    app = await _get_app_initialized(ctx)

    # Idempotency claim first (issue #1573): the share's claim covers the copy
    # as one unit and must precede ``_mem_add_core`` (on replay there are no
    # ``stats`` to attribute the copy from anyway). Unlike mem_add, a share
    # has no target-file lock, so this global (tool, key) claim is its *only*
    # concurrency guard — a second same-key caller gets "pending" and does not
    # copy. Helpers are imported lazily — ``memory_crud`` imports from this
    # module, so a top-level import would be circular (mirrors the lazy
    # ``_mem_add_core`` import below).
    from memtomem.server.tools.memory_crud import (
        _REPLAY_MARKER,
        _idempotency_in_progress_error,
        _release_idempotency_claim,
        _validate_idempotency_key,
    )

    if idempotency_key is not None:
        key_err = _validate_idempotency_key(idempotency_key)
        if key_err:
            return key_err
        state, stored = await app.storage.idempotency_claim("mem_agent_share", idempotency_key)
        if state == "completed":
            if stored is None:
                return "Error: completed idempotency record has no stored result."
            return stored + _REPLAY_MARKER
        if state == "pending":
            return _idempotency_in_progress_error(idempotency_key)
        # state == "won": we own the share. Every early error return *before*
        # the copy (below) releases the claim (nothing landed → re-runnable).
        # But a *raise* from ``_mem_add_core`` may come after its internal
        # append is durable, so we deliberately do NOT release there — the
        # claim is left pending (retry blocks until TTL) rather than risk a
        # duplicate copy.

    async def _fail(msg: str) -> str:
        if idempotency_key is not None:
            await _release_idempotency_claim(app, "mem_agent_share", idempotency_key)
        return msg

    # Pre-copy prep (UUID parse, chunk fetch, tag build) — all *before* any
    # durable write, so a failure here (a handled ``_fail`` return OR a raised
    # exception, e.g. a storage error from ``get_chunk``) releases the claim so
    # the key stays re-runnable. ``_mem_add_core`` is deliberately outside this
    # guard — a raise there may be post-append.
    try:
        try:
            uid = UUID(chunk_id)
        except (ValueError, TypeError):
            return await _fail(f"Error: invalid chunk ID format: {chunk_id}")

        # Screened, not just fetched: this path does not show a chunk, it
        # *republishes* one into a shared namespace where it outlives the
        # boundary check entirely. Of every id-addressed surface it is the
        # one where a foreign-project row does lasting damage (ADR-0036).
        boundary = caller_boundary(app)
        chunk = await resolve_chunk(app, uid, boundary=boundary)
        if chunk is None:
            return await _fail(not_found(chunk_id))

        inherited_tags = _build_shared_tags(chunk.metadata.tags, chunk_id)
    except Exception:
        if idempotency_key is not None:
            await _release_idempotency_claim(app, "mem_agent_share", idempotency_key)
        raise

    from memtomem.server.tools.memory_crud import _mem_add_core

    # No release-on-raise wrapper here on purpose (see the "won" note above):
    # if ``_mem_add_core`` raises after its append lands, releasing would let a
    # retry duplicate the copy. ``stats is None`` (a handled error *return*)
    # means nothing landed and is released below.
    from memtomem.indexing.engine import PrivacyRejection

    from datetime import datetime, timezone

    from memtomem.memory_scope import share_copy_file_name

    appended: list[str] = []
    try:
        result, stats = await _mem_add_core(
            content=chunk.content,
            title=_build_shared_title(
                chunk.metadata.heading_hierarchy,
                chunk_type=chunk.metadata.chunk_type,
            ),
            tags=inherited_tags,
            file=None,
            namespace=target,
            template=None,
            ctx=ctx,
            event_type="agent_share",
            # A file of its own, not the namespace's day file: there a short
            # copy merges into the entry before it, and when that entry is an
            # earlier copy, its link stops the re-index (#3324).
            file_name=share_copy_file_name(
                target,
                app.config.namespace.default_namespace,
                date_str=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            ),
            new_file_only=True,
            on_appended=appended.append,
        )
    except PrivacyRejection as exc:
        if exc.mutation_outcome != "appended":
            raise
        # The copy landed but is unindexed. The claim is kept, not released,
        # for the reason above: a retry must not append it again.
        return exc.mutation_detail("mem_agent_share", outcome="appended", surface="mcp")

    # Record the structured link (PR-2 of the chunk_links series). The
    # markdown ``shared-from=`` audit tag is still written into content
    # + metadata.tags for humans and for the back-fill of pre-RFC DBs,
    # but structured queries (fanout / provenance walk / per-NS audit)
    # use ``chunk_links`` because that's what has a covering index.
    #
    # The link targets the chunk the copy became, as the indexer attributes
    # it to this append (#3315), not ``new_chunk_ids``: that covers the whole
    # file's re-index, so it can hold a pending edit's chunk and misses a copy
    # whose chunk kept an existing id. Only an ``exact`` attribution links:
    # a chunk that holds more than the copy is not a copy of the source, and
    # a link on it would make the other text's next edit fail the engine's
    # linked-identity guard. The copy's file holds only the copy (#3324), so
    # that takes an edit to the file by hand.
    #
    # ``stats`` is ``None`` on the early-error paths of ``_mem_add_core``
    # (empty content, oversized, template failure) — those paths also
    # return an error message so the copy did not happen and there is
    # nothing to link.
    if stats is not None:
        from memtomem.server.tools._append_target import own_appended_chunk_id

        # Best effort, like the link itself: the copy is durable by now, and
        # an error here must not invite a retry that appends it again.
        try:
            copy_id = await own_appended_chunk_id(
                app, stats, appended, allow_merged=False, boundary=boundary
            )
        except Exception:
            logger.warning("mem_agent_share: could not attribute the share copy", exc_info=True)
            copy_id = None
        if copy_id is None:
            logger.warning(
                "mem_agent_share: could not tell which chunk holds the share copy "
                "(%d appended chunk ids, %s); chunk_links not recorded",
                len(stats.appended_chunk_ids),
                stats.appended_attribution,
            )
        else:
            try:
                await app.storage.add_chunk_link(
                    source_id=uid,
                    target_id=copy_id,
                    link_type="shared",
                    namespace_target=target,
                )
            except Exception:
                # Link recording is best-effort — the copy itself is durable
                # via the markdown file and ``shared-from=`` tag, so a writer
                # failure here must not surface to the user or roll the copy
                # back. Log for diagnostic use.
                logger.warning("chunk_links writer failed for share copy", exc_info=True)

    if stats is None:
        # ``result`` is the core's refusal (an excluded target #2488, a
        # namespace mix, the redaction guard): nothing durable landed, so it
        # must not be announced as a share, and the key stays re-runnable.
        if idempotency_key is not None:
            await _release_idempotency_claim(app, "mem_agent_share", idempotency_key)
        return result

    final = f"Shared to namespace '{target}'.\n{result}"

    # Complete the claim only on a successful copy; a refusal released it
    # above. (The best-effort chunk_links write does not gate this — the copy
    # is the durable artifact; see the idempotency_key note in the docstring.)
    if idempotency_key is not None:
        try:
            await app.storage.idempotency_complete("mem_agent_share", idempotency_key, final)
        except Exception:
            # Leave the row pending on a (rare) complete failure — the copy
            # is durable, so releasing could let a retry duplicate it.
            logger.warning(
                "idempotency ledger complete failed; mem_agent_share key left "
                "pending (retry blocks until TTL)",
                exc_info=True,
            )

    return final
