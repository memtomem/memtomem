"""Tools: mem_entity_scan, mem_entity_search, mem_entity_graph."""

from __future__ import annotations

import logging

from memtomem.models import InvalidFilterSyntaxError, NamespaceFilter, ScopeFilter
from memtomem.runtime.project_context import _resolve_project_context_root
from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register
from memtomem.services.search_service import validate_scope_vocabulary

logger = logging.getLogger(__name__)


@mcp.tool()
@tool_handler
@register("entity")
async def mem_entity_scan(
    namespace: str | None = None,
    source_filter: str | None = None,
    entity_types: list[str] | None = None,
    overwrite: bool = False,
    dry_run: bool = False,
    ctx: CtxType = None,
) -> str:
    """Scan indexed chunks and extract structured entities (people, dates, decisions, etc.).

    Entities are stored in a searchable index for later retrieval via mem_entity_search.

    Args:
        namespace: Only scan chunks in this namespace
        source_filter: Only scan chunks from matching source files (glob)
        entity_types: Entity types to extract (default: all). Options: person, date, decision, action_item, technology, concept
        overwrite: Replace existing entities for scanned chunks (default: false, skip already-scanned); a chunk whose LLM extraction fails is left unchanged
        dry_run: Preview extraction without saving (default: false)
    """
    from memtomem.tools.entity_extraction import _VALID_ENTITY_TYPES, extract_entities_with_llm

    # Validate before anything can write. An unknown type is silently ignored by
    # the extractor, so a typo makes every chunk look entity-less — and under
    # ``overwrite`` that is indistinguishable from "this content no longer has
    # entities", which clears the rows. A misspelling must not be able to erase
    # an extraction pass.
    if entity_types is not None:
        invalid = sorted(set(entity_types) - set(_VALID_ENTITY_TYPES))
        if invalid:
            return (
                f"Error: unknown entity type(s): {', '.join(invalid)}. "
                f"Valid types: {', '.join(sorted(_VALID_ENTITY_TYPES))}."
            )

    app = await _get_app_initialized(ctx)
    storage = app.storage

    # Get all source files
    sources = await storage.get_all_source_files()

    # Filter by namespace/source
    total_chunks = 0
    total_entities = 0
    scanned_sources = 0
    cleared_chunks = 0
    llm_failed_chunks = 0
    entity_type_counts: dict[str, int] = {}
    # Every ``upsert_entities`` / ``delete_entities_for_chunk`` below commits on
    # its own, so a failure part-way through still leaves ranking inputs changed.
    # Tracked here and flushed in ``finally`` so the search cache can never
    # outlive the rows it was computed from.
    mutated = False

    # Glob-only contract — see ``match_source_filter_glob`` for the
    # separator-fold rule (#720) and rationale for not sharing the
    # substring-aware ``match_source_filter``.
    from memtomem.search.pipeline import match_source_filter_glob

    try:
        for source in sources:
            if source_filter and not match_source_filter_glob(source_filter, str(source)):
                continue

            # ``limit=None``: ``list_chunks_by_source`` defaults to ``limit=50``,
            # and a bare call silently scanned only the first 50 chunks of every
            # source. No cap and no paging — a large file must be covered whole
            # (``overwrite=False`` re-runs can never reach a skipped tail), and
            # one query is one snapshot, where OFFSET pages would each read the
            # store anew and a concurrent re-index between them could make the
            # walk skip or repeat rows while still reporting completion.
            # Held sources are skipped in the read: their text does not go to
            # the extractor and no entities are written for them.
            chunks = await storage.list_chunks_by_source(
                source, limit=None, exclude_hidden=True, as_stored=True
            )
            if namespace:
                chunks = [c for c in chunks if c.metadata.namespace == namespace]
            if not chunks:
                continue

            scanned_sources += 1

            # Pre-fetch already-extracted chunk IDs (single query instead of N).
            # Needed under ``overwrite`` too: it identifies the chunks whose old
            # rows an empty extraction has to clear.
            already_extracted = await storage.get_extracted_chunk_ids([str(c.id) for c in chunks])

            for chunk in chunks:
                if not overwrite and str(chunk.id) in already_extracted:
                    continue

                result = await extract_entities_with_llm(
                    chunk.content, entity_types, app.llm_provider
                )
                if result.llm_failed:
                    # A failed LLM call is not an extraction: the regex result
                    # it fell back to would replace the chunk's LLM rows, or
                    # clear them when it found nothing. Leave the chunk as it
                    # is, rows or none, and report it.
                    llm_failed_chunks += 1
                    continue
                entities = result.entities
                if not entities:
                    # An overwrite pass that now extracts nothing must clear the
                    # chunk's old rows. Skipping the write would strand entities
                    # from a previous scan of different content, and stale rows
                    # boost the chunk for a query it no longer matches.
                    if overwrite and str(chunk.id) in already_extracted:
                        cleared_chunks += 1
                        if not dry_run:
                            await storage.delete_entities_for_chunk(str(chunk.id))
                            mutated = True
                    continue

                total_chunks += 1
                total_entities += len(entities)

                for e in entities:
                    entity_type_counts[e.entity_type] = entity_type_counts.get(e.entity_type, 0) + 1

                if not dry_run:
                    await storage.upsert_entities(
                        str(chunk.id),
                        [
                            {
                                "entity_type": e.entity_type,
                                "entity_value": e.entity_value,
                                "confidence": e.confidence,
                                "position": e.position,
                            }
                            for e in entities
                        ],
                    )
                    mutated = True
    finally:
        # Entities are a ranking input once the Stage-7b boost is enabled, so
        # any committed write invalidates cached search results — same contract
        # as the other explicit bulk mutations (import, consolidate). In
        # ``finally`` because the writes above are already committed even when a
        # later source raises.
        if mutated:
            app.search_pipeline.invalidate_cache()

    # Format result
    lines = [
        f"Entity scan {'(dry run) ' if dry_run else ''}complete",
        f"- Sources scanned: {scanned_sources}",
        f"- Chunks with entities: {total_chunks}",
        f"- Total entities found: {total_entities}",
    ]
    if cleared_chunks:
        lines.append(
            f"- Chunks cleared (no entities on re-scan): {cleared_chunks}"
            + (" (dry run — not applied)" if dry_run else "")
        )
    if llm_failed_chunks:
        lines.append(
            f"- Chunks left unchanged (LLM extraction failed): {llm_failed_chunks}"
            + (" (dry run)" if dry_run else "")
        )
        lines.append(
            "  (fix the LLM provider, then rerun with the same options; see the server log)"
        )
    if entity_type_counts:
        lines.append("- By type:")
        for etype, count in sorted(entity_type_counts.items(), key=lambda x: -x[1]):
            lines.append(f"    {etype}: {count}")

    return "\n".join(lines)


@mcp.tool()
@tool_handler
@register("entity")
async def mem_entity_search(
    entity_type: str | None = None,
    value: str | None = None,
    namespace: str | None = None,
    limit: int = 20,
    scope: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Search for chunks containing specific entities.

    Find chunks that mention a person, date, decision, action item, or technology.

    Args:
        entity_type: Filter by type (person, date, decision, action_item, technology, concept)
        value: Search for entities matching this value (literal substring match)
        namespace: Exact name, comma list, glob (``proj:*``) or ``!system``.
            Omitted, the session namespace applies; with neither, system
            namespaces (``archive:*`` by default) are hidden.
        limit: Maximum results (default 20)
        scope: ADR-0011 tier filter — value, comma list (``user,project_local``)
            or glob (``project_*``), not both. Omitted, the default merge
            applies: inside a project ``user`` + that project's tiers, outside
            one ``user`` only. Pass ``project_shared`` from outside a project to
            search across projects.
    """
    if not 1 <= limit <= 500:
        return f"Error: limit must be between 1 and 500, got {limit}."

    # Reject a malformed filter before touching the app, the way mem_search
    # does: an unparseable scope or a value outside the tier vocabulary is a
    # caller mistake, and an empty result set would read as "no such
    # entities" instead of "that filter never ran".
    try:
        NamespaceFilter.parse(namespace)
        scope = validate_scope_vocabulary(scope)
        scope_filter = ScopeFilter.parse(scope)
    except InvalidFilterSyntaxError as e:
        return f"Error: {e}"

    app = await _get_app_initialized(ctx)
    # Resolved the way mem_search and mem_recall resolve it: the session
    # namespace stands in for an omitted one, and system namespaces are hidden
    # unless the caller named them.
    ns_filter = NamespaceFilter.parse(
        namespace or app.current_namespace,
        system_prefixes=tuple(app.config.search.system_namespace_prefixes),
    )
    results = await app.storage.search_entities(
        entity_type=entity_type,
        value=value,
        namespace_filter=ns_filter,
        limit=limit,
        scope_filter=scope_filter,
        project_context_root=_resolve_project_context_root(app, scope=scope),
    )

    if not results:
        parts = []
        if entity_type:
            parts.append(f"type={entity_type}")
        if value:
            parts.append(f"value='{value}'")
        return f"No entities found{' for ' + ', '.join(parts) if parts else ''}."

    lines = [f"Found {len(results)} entities:"]
    for r in results:
        ns_badge = f" [{r['namespace']}]" if r["namespace"] != "default" else ""
        lines.append(
            f"\n- **{r['entity_type']}**: {r['entity_value']} "
            f"(confidence={r['confidence']:.0%}){ns_badge}"
        )
        lines.append(f"  Source: {r['source_file']}")
        if r["content_preview"]:
            lines.append(f"  Context: {r['content_preview']}...")

    return "\n".join(lines)


def _format_evidence(rows: list[dict], indent: str) -> list[str]:
    lines = []
    for ev in rows:
        span = f":{ev['start_line']}-{ev['end_line']}" if ev["end_line"] else ""
        lines.append(f"{indent}↳ {ev['source_file']}{span} (chunk {ev['chunk_id']})")
        if ev["content_preview"]:
            lines.append(f"{indent}  “{ev['content_preview']}”")
    return lines


@mcp.tool()
@tool_handler
@register("entity")
async def mem_entity_graph(
    entity: str,
    entity_type: str | None = None,
    connect_to: str | None = None,
    connect_to_type: str | None = None,
    neighbor_types: list[str] | None = None,
    max_hops: int = 3,
    limit: int = 15,
    evidence: int = 1,
    as_of: str | None = None,
    namespace: str | None = None,
    scope: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Show what an entity is connected to, or how two entities are connected.

    The graph is derived when asked: two entities are linked when the same
    chunk mentions both, and every link cites the chunks it comes from. Nothing
    is stored, so it always matches the index and needs no rebuild.

    Args:
        entity: Entity value to start from (exact, case-insensitive), e.g. "Redis"
        entity_type: Its type, when the value is stored under more than one
            (person, date, decision, action_item, technology, concept)
        connect_to: A second entity value. Given, the answer is the shortest
            chain of co-mentions found from ``entity`` to it (the answer says
            when a shorter one may exist); omitted, the answer is ``entity``'s
            neighbours.
        connect_to_type: Type of ``connect_to``, when ambiguous
        neighbor_types: Only list neighbours of these types (neighbour mode)
        max_hops: Longest chain to look for, 1-4 (default 3)
        limit: Maximum neighbours to list, 1-100 (default 15)
        evidence: Source chunks to cite per link, 0-5 (default 1)
        as_of: ``YYYY-MM-DD`` or ``YYYY-QN``. The graph as it stood then: only
            notes whose validity window covers that date count. Default: today,
            so notes retired with ``valid_to`` drop out.
        namespace: Exact name, comma list, glob (``proj:*``) or ``!system``.
            Omitted, the session namespace applies; with neither, system
            namespaces (``archive:*`` by default) are hidden.
        scope: ADR-0011 tier filter — value, comma list (``user,project_local``)
            or glob (``project_*``), not both. Omitted, the default merge
            applies: inside a project ``user`` + that project's tiers, outside
            one ``user`` only.
    """
    import time

    from memtomem.services.search_service import InvalidTemporalBoundError, parse_as_of_bound
    from memtomem.storage.mixins.entities import ENTITY_BACKFILL_DONE
    from memtomem.tools.entity_extraction import _VALID_ENTITY_TYPES
    from memtomem.tools.entity_graph import (
        MAX_HOPS_LIMIT,
        PATH_FANOUT,
        GraphBoundary,
        find_path,
        node_key,
    )

    entity = entity.strip()
    if not entity:
        return "Error: entity must not be empty."
    if not 1 <= limit <= 100:
        return f"Error: limit must be between 1 and 100, got {limit}."
    if not 1 <= max_hops <= MAX_HOPS_LIMIT:
        return f"Error: max_hops must be between 1 and {MAX_HOPS_LIMIT}, got {max_hops}."
    if not 0 <= evidence <= 5:
        return f"Error: evidence must be between 0 and 5, got {evidence}."
    given_types = [
        t for t in (entity_type, connect_to_type, *(neighbor_types or [])) if t is not None
    ]
    invalid = sorted(set(given_types) - set(_VALID_ENTITY_TYPES))
    if invalid:
        return (
            f"Error: unknown entity type(s): {', '.join(invalid)}. "
            f"Valid types: {', '.join(sorted(_VALID_ENTITY_TYPES))}."
        )
    try:
        NamespaceFilter.parse(namespace)
        scope = validate_scope_vocabulary(scope)
        scope_filter = ScopeFilter.parse(scope)
        as_of_unix = parse_as_of_bound(as_of)
    except (InvalidFilterSyntaxError, InvalidTemporalBoundError) as e:
        return f"Error: {e}"

    app = await _get_app_initialized(ctx)
    storage = app.storage
    boundary = GraphBoundary(
        namespace_filter=NamespaceFilter.parse(
            namespace or app.current_namespace,
            system_prefixes=tuple(app.config.search.system_namespace_prefixes),
        ),
        scope_filter=scope_filter,
        project_context_root=_resolve_project_context_root(app, scope=scope),
        as_of_unix=as_of_unix if as_of_unix is not None else int(time.time()),
    )

    # ADR-0034's honesty rule, inherited: an answer read from an index with a
    # known coverage gap says so instead of passing for a complete one.
    backfill_state = await storage.entity_backfill_get_state()
    footer: list[str] = []
    if backfill_state != ENTITY_BACKFILL_DONE:
        footer = [
            "",
            "Note: entity coverage is incomplete on this store "
            f"(entity_backfill_v1={backfill_state or 'not started'}), so links may be "
            "missing. Run mem_entity_scan to fill the gap.",
        ]
    when = f" as of {as_of}" if as_of else ""

    async def resolve(value: str, etype: str | None) -> tuple[dict | None, str]:
        nodes = await storage.resolve_entity_nodes(value, etype, **boundary.kwargs())
        if nodes:
            return nodes[0], ""
        # Behind the same boundary as the lookup that just missed, validity
        # window included: a suggestion must be an entity this call would find.
        near = await storage.suggest_entity_nodes(value, etype, limit=5, **boundary.kwargs())
        names = [f"{r['entity_type']}: {r['entity_value']}" for r in near]
        hint = f" Similar entities: {'; '.join(names)}." if names else ""
        typed = f" of type {etype}" if etype else ""
        return None, f"No entity '{value}'{typed} found{when}.{hint}"

    start, problem = await resolve(entity, entity_type)
    if start is None:
        return "\n".join([problem, *footer])
    start_key = node_key(start["entity_type"], start["entity_value"])
    start_label = f"{start['entity_type']}: {start['entity_value']}"

    if connect_to is not None and connect_to.strip():
        goal, problem = await resolve(connect_to.strip(), connect_to_type)
        if goal is None:
            return "\n".join([problem, *footer])
        goal_key = node_key(goal["entity_type"], goal["entity_value"])
        goal_label = f"{goal['entity_type']}: {goal['entity_value']}"
        if goal_key == start_key:
            return f"Error: entity and connect_to are the same entity ({start_label})."
        result = await find_path(storage, start_key, goal_key, boundary, max_hops=max_hops)
        if not result.hops:
            reason = (
                f"No connection found within {max_hops} hop(s)"
                if result.truncated
                else "No connection exists"
            )
            tail = (
                " The search stopped at a limit, so one may still exist."
                if result.truncated
                else ""
            )
            return "\n".join(
                [f"{reason} between {start_label} and {goal_label}{when}.{tail}", *footer]
            )
        lines = [
            f"{start_label} → {goal_label}: connected in {len(result.hops)} hop(s){when}",
        ]
        for i, hop in enumerate(result.hops, 1):
            src = start["entity_value"] if i == 1 else result.hops[i - 2]["entity_value"]
            lines.append(
                f"\n{i}. {src} — {hop['entity_type']}: {hop['entity_value']} "
                f"(together in {hop['chunks']} chunk(s), {hop['sources']} file(s))"
            )
            if evidence:
                rows = await storage.get_entity_edge_evidence(
                    hop["from"], hop["to"], limit=evidence, **boundary.kwargs()
                )
                lines.extend(_format_evidence(rows, "   "))
        if result.shorter_possible:
            lines.extend(
                [
                    "",
                    "Note: an entity on the way has more links than the search reads "
                    f"({PATH_FANOUT} per entity), so a shorter chain may exist.",
                ]
            )
        return "\n".join([*lines, *footer])

    neighbors = await storage.get_entity_neighbors(
        start_key[0],
        start_key[1],
        neighbor_types=neighbor_types,
        limit=limit,
        **boundary.kwargs(),
    )
    lines = [
        f"{start_label} — mentioned in {start['chunks']} chunk(s) "
        f"across {start['sources']} file(s){when}"
    ]
    if not neighbors:
        lines.append("No other entity is mentioned alongside it.")
        return "\n".join([*lines, *footer])
    # A full page may be a cut one. Count before calling it the neighbourhood.
    total = len(neighbors)
    if total >= limit:
        total = await storage.count_entity_neighbors(
            start_key[0], start_key[1], neighbor_types=neighbor_types, **boundary.kwargs()
        )
    shown = (
        f"{len(neighbors)} of {total}, strongest first; raise limit to see more"
        if total > len(neighbors)
        else f"{len(neighbors)}, strongest first"
    )
    lines.append(f"Connected entities ({shown}):")
    for n in neighbors:
        first, last = (n["first_seen"] or "")[:10], (n["last_seen"] or "")[:10]
        seen_when = first if first == last else f"{first} → {last}"
        lines.append(
            f"\n- **{n['entity_type']}**: {n['entity_value']} "
            f"— {n['chunks']} chunk(s), {n['sources']} file(s), seen {seen_when}"
        )
        if evidence:
            rows = await storage.get_entity_edge_evidence(
                start_key, (n["entity_type"], n["key"]), limit=evidence, **boundary.kwargs()
            )
            lines.extend(_format_evidence(rows, "  "))
    return "\n".join([*lines, *footer])
