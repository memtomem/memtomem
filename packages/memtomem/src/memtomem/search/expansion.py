"""Query expansion — enrich search queries with related terms."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, cast

from memtomem.embedding.identity import embedder_identity
from memtomem.errors import SearchDeadlineExceeded

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from memtomem.embedding.base import EmbeddingProvider
    from memtomem.llm.base import LLMProvider
    from memtomem.models import NamespaceFilter, ScopeFilter
    from memtomem.storage.base import StorageBackend

logger = logging.getLogger(__name__)


async def expand_query_tags(
    query: str,
    storage: StorageBackend,
    max_terms: int = 3,
    *,
    project_context_root: Path | None = None,
    scope_filter: ScopeFilter | None = None,
    namespace_filter: NamespaceFilter | None = None,
    report_failure: Callable[[], None] | None = None,
) -> str:
    """Expand query by appending matching tag names.

    ``project_context_root``, ``scope_filter`` and ``namespace_filter`` are the
    outer search's, so tag discovery stays inside the scope, project and
    namespace boundary of the retrieval stages that consume the expanded query.
    The expanded query is embedded and reranked, so a tag from outside that
    boundary would reach those providers on a search that excludes it.

    ``report_failure`` (#1802) is an optional no-op-by-default callback invoked
    when expansion catches an error and falls back to the original query. It lets
    a caller (the replay engine) observe the otherwise-silent degradation without
    changing the fallback behavior — the function still returns the plain query.
    """
    try:
        tag_counts = await storage.get_tag_counts(
            project_context_root=project_context_root,
            scope_filter=scope_filter,
            namespace_filter=namespace_filter,
        )
    except Exception:
        logger.warning("Tag expansion failed; returning original query", exc_info=True)
        if report_failure is not None:
            report_failure()
        return query

    query_lower = query.lower()
    matched = []
    for tag, _count in tag_counts:
        tag_lower = tag.lower()
        if tag_lower in query_lower or query_lower in tag_lower:
            continue  # already in query
        # Check if any query word is a substring of the tag or vice versa
        words = query_lower.split()
        if any(w in tag_lower or tag_lower in w for w in words if len(w) >= 3):
            matched.append(tag)
    if matched:
        expanded = query + " " + " ".join(matched[:max_terms])
        logger.debug("Query expanded: %r -> %r", query, expanded)
        return expanded
    return query


async def expand_query_headings(
    query: str,
    storage: StorageBackend,
    embedder: EmbeddingProvider,
    max_terms: int = 3,
    *,
    project_context_root: Path | None = None,
    scope_filter: ScopeFilter | None = None,
    namespace_filter: NamespaceFilter | None = None,
    exhaustive: bool = False,
    report_failure: Callable[[], None] | None = None,
    deadline: float | None = None,
) -> str:
    """Expand query by appending related heading terms from dense search.

    ``deadline`` (a ``time.monotonic()`` instant from the search's ``deadline_ms``)
    is passed to the probe's embedding and read; an expiry propagates instead of
    falling back to the un-expanded query.

    ``project_context_root``, ``scope_filter`` and ``namespace_filter`` are the
    outer ``SearchPipeline.search`` call's, threaded onto this probe's
    ``dense_search`` so heading candidates respect the same scope, project and
    namespace boundary as the retrieval stages (ADR-0011). Without them a
    ``scope="user"`` search inside a project would sample that project's
    headings, and an out-of-project search with an explicit project scope
    would sample only user-tier headings.

    ``exhaustive`` propagates the caller's deterministic-evaluation mode
    (#1802) into this leg's own dense probe: heading expansion changes the
    query text, so a nondeterministic dense cutoff here would perturb the
    whole downstream ranking during replay.

    ``report_failure`` (#1802): optional no-op-by-default callback invoked on the
    catch-and-fallback path, so a replay can observe the silent degradation. The
    fallback behavior (return the un-expanded query) is unchanged.
    """
    deadline_kwargs: dict[str, Any] = {"deadline": deadline} if deadline is not None else {}
    try:
        if deadline is None:
            embedding = await embedder.embed_query(query)
        elif getattr(embedder, "supports_query_deadline", False) is True:
            embedding = await cast(Any, embedder).embed_query(query, deadline=deadline)
        else:
            if time.monotonic() >= deadline:
                raise SearchDeadlineExceeded(
                    "search deadline exceeded at heading expansion; no results were returned"
                )
            embedding = await embedder.embed_query(query)
        results = await storage.dense_search(
            embedding,
            top_k=3,
            namespace_filter=namespace_filter,
            scope_filter=scope_filter,
            project_context_root=project_context_root,
            exhaustive=exhaustive,
            # The boundary filters run after the KNN pool is cut, so a sparse one
            # would escalate this optional probe up to a full-table pass before
            # retrieval starts. Outside exhaustive mode it keeps to its first KNN
            # attempt and appends fewer heading terms when few rows survive.
            escalate=False,
            probe_identity=embedder_identity(embedder),
            **deadline_kwargs,
        )
    except SearchDeadlineExceeded:
        raise
    except Exception:
        logger.warning("Heading expansion failed; returning original query", exc_info=True)
        if report_failure is not None:
            report_failure()
        return query

    terms: list[str] = []
    seen = set(query.lower().split())
    for r in results:
        for heading in r.chunk.metadata.heading_hierarchy:
            # Strip markdown heading markers
            text = heading.lstrip("#").strip()
            for word in text.split():
                w = word.lower().strip(".,;:!?")
                if len(w) >= 3 and w not in seen:
                    terms.append(w)
                    seen.add(w)
    if terms:
        expanded = query + " " + " ".join(terms[:max_terms])
        logger.debug("Query expanded (headings): %r -> %r", query, expanded)
        return expanded
    return query


# ---------------------------------------------------------------------------
# LLM-based expansion
# ---------------------------------------------------------------------------

_EXPANSION_SYSTEM_PROMPT = (
    "You are a search query expansion assistant. Given a user's search "
    "query, generate synonyms and closely related terms that would help "
    "retrieve relevant documents. Output ONLY a comma-separated list of "
    "terms, nothing else. Do not repeat words already in the query."
)

# Hard timeout to prevent search latency blow-up (seconds).
_LLM_EXPANSION_TIMEOUT = 3.0


async def expand_query_llm(
    query: str,
    llm_provider: LLMProvider,
    max_terms: int = 3,
) -> str:
    """Expand query using an LLM to generate synonyms / related terms.

    A hard timeout of 3 seconds prevents search from hanging when the
    LLM provider is slow. On timeout the original query is returned
    (handled by the caller).
    """
    from memtomem.llm.utils import strip_llm_response

    prompt = f'Expand this search query with up to {max_terms} related terms:\n"{query}"'

    raw = await asyncio.wait_for(
        llm_provider.generate(prompt, system=_EXPANSION_SYSTEM_PROMPT, max_tokens=256),
        timeout=_LLM_EXPANSION_TIMEOUT,
    )
    cleaned = strip_llm_response(raw)

    query_words = set(query.lower().split())
    terms: list[str] = []
    for part in cleaned.split(","):
        term = part.strip()
        if term and term.lower() not in query_words:
            terms.append(term)
    if not terms:
        return query
    expanded = query + " " + " ".join(terms[:max_terms])
    logger.debug("Query expanded (llm): %r -> %r", query, expanded)
    return expanded
