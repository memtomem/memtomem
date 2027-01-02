"""CLI: memtomem search <query>."""

from __future__ import annotations
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from memtomem.llm.base import LLMProvider
    from memtomem.models import SearchResult
    from memtomem.search.pipeline import RetrievalStats

import asyncio
import json

import click

from memtomem._display import chunk_preview, escaped
from memtomem.cli._errors import exit_json_failure, raise_cli_error
from memtomem.services.search_service import hidden_namespace_hint, run_search
from memtomem.tools.temporal import format_source_name

# ADR-0011 §6: re-export the project-context resolver from the MCP tool so
# CLI and MCP surfaces share one resolution rule. Both ``app`` (server) and
# ``comp`` (CLI) carry the same ``.config.indexing.project_memory_dirs``
# field, so the helper is interchangeable.
from memtomem.runtime.project_context import (
    _resolve_project_context_root as _resolve_project_context_root_from_cwd,
)


# What the ``Score`` column actually means, per ``RetrievalStats.score_scale``
# (#1767 exposed the scale in the JSON payload; the table left the number bare).
# A fused score is a rank sum — ``weight / (k + rank)`` summed over the legs that
# fired, so a single-leg top hit reads ``0.0164`` (``1/61``). Without a caption
# that reads as "1.6% match", which is the misreading this maps away.
_SCORE_SCALE_NOTES: dict[str, str] = {
    "rrf": "RRF fusion score, not a similarity or a percentage",
    "rerank": "cross-encoder score; the range is model-dependent",
    "bm25": "BM25 keyword score, not a similarity or a percentage",
    "dense": "cosine similarity",
    # "none" is deliberately absent: that scale means the result set was not
    # ranked for relevance at all, so any caption would overstate it.
}

# ``score_scale`` names the *base* scale. The decay and access / importance /
# entity-match boosts (Stages 4/6/7/7b) multiply on top when enabled, and
# ``RetrievalStats`` carries no per-call flag saying whether they did — so the
# caption qualifies the number rather than claiming a bare cosine or fusion
# value. Naming a scale the run may have scaled away from would be a more
# confident lie than the bare number this replaces.
_SCORE_MODIFIER_CAVEAT = "decay/boost stages, when enabled, scale it"


@dataclass(frozen=True)
class SearchPayload:
    """One search's results and everything derived from them that needs the
    store, so rendering can happen with the store already closed."""

    results: list[SearchResult]
    stats: RetrievalStats
    hints: list[str]
    empty_message: str
    translation_merged: bool = False


# ``\b`` is Click's raw-paragraph marker: without it Click rewraps the epilog as
# prose and the examples collapse into one run-on paragraph, which is exactly
# what makes them useless to copy-paste (#1667).
SEARCH_EPILOG = """\
Examples:

\b
  mm search "payment timeout"
  mm search "onboarding flow" --tag-filter onboarding --top-k 5
  mm search "incident" --scope project_shared --format context
  mm search "캐시 무효화" --translate en
"""


@click.command(epilog=SEARCH_EPILOG)
@click.argument("query")
@click.option("--top-k", "-k", default=10, help="Number of results")
@click.option("--source-filter", "-s", default=None, help="Source file filter")
@click.option("--tag-filter", "-t", default=None, help="Tag filter (comma-separated)")
@click.option(
    "--chunk-type",
    "chunk_type",
    default=None,
    help=(
        "Chunk type filter (comma-separated): ChunkType values or aliases "
        "(code, doc, prose, class, function)."
    ),
)
@click.option(
    "--language",
    "language",
    default=None,
    help=(
        "Language filter (comma-separated): language names, file extensions (.py, .ts), or 'code'."
    ),
)
@click.option(
    "--namespace",
    "-n",
    default=None,
    help=(
        "Namespace filter: single value, comma list (work,personal), or glob "
        "(proj:*) — the two spellings cannot be combined. When omitted, system "
        "namespaces (archive:*, agent-runtime:*) are hidden."
    ),
)
@click.option(
    "--scope",
    default=None,
    help=(
        "Scope filter (ADR-0011): single value, comma list "
        "(``user,project_local``), or glob (``project_*``). When omitted, "
        "in-project searches return user + this project's tiers; out-of-"
        "project searches return user only."
    ),
)
@click.option(
    "--as-of",
    "as_of",
    default=None,
    help=(
        "Temporal bound (YYYY-MM-DD or YYYY-QN). Default = now. Filters "
        "validity windows and anchors time-decay scoring to that instant "
        "instead of the wall clock."
    ),
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["table", "json", "plain", "context", "smart"]),
    default="table",
    show_default=True,
    help=(
        "Output format: table (aligned columns), json (machine-readable), "
        "plain (bare source+content lines), context (markdown 'Relevant "
        "Memories' block ready to paste into a prompt), smart "
        "(namespace-grouped, relevance-tiered truncation)."
    ),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Output results as JSON (shorthand for --format json).",
)
@click.option(
    "--no-rerank",
    "no_rerank",
    is_flag=True,
    default=False,
    help=(
        "Skip cross-encoder reranking for this query (faster, lower "
        "precision; otherwise follows server config)."
    ),
)
@click.option(
    "--translate",
    "translate_to",
    type=click.Choice(["en"]),
    help="Search the original query and its English translation using the configured LLM.",
)
def search(
    query: str,
    top_k: int,
    source_filter: str | None,
    tag_filter: str | None,
    chunk_type: str | None,
    language: str | None,
    namespace: str | None,
    scope: str | None,
    as_of: str | None,
    fmt: str,
    as_json: bool = False,
    no_rerank: bool = False,
    translate_to: str | None = None,
) -> None:
    """Search the knowledge base."""
    if as_json:
        fmt = "json"
    try:
        asyncio.run(
            _search(
                query,
                top_k,
                source_filter,
                tag_filter,
                namespace,
                scope,
                as_of,
                fmt,
                chunk_type=chunk_type,
                language=language,
                rerank=False if no_rerank else None,
                translate_to=translate_to,
            )
        )
    except Exception as e:
        if fmt == "json":
            exit_json_failure(e, shape="error")
        raise_cli_error(e)


async def _search(
    query: str,
    top_k: int,
    source_filter: str | None,
    tag_filter: str | None,
    namespace: str | None,
    scope: str | None,
    as_of: str | None,
    fmt: str,
    rerank: bool | None = None,
    translate_to: str | None = None,
    *,
    chunk_type: str | None = None,
    language: str | None = None,
) -> None:
    from memtomem.cli._bootstrap import cli_components
    from memtomem.models import (
        InvalidFilterSyntaxError,
        InvalidNamespaceFilterError,
        InvalidScopeFilterError,
        NamespaceFilter,
        ScopeFilter,
    )
    from memtomem.services.search_service import (
        InvalidTemporalBoundError,
        parse_as_of_bound,
        validate_scope_vocabulary,
    )
    from memtomem.storage.base import parse_chunk_type_filter, parse_language_filter

    # Validate before any component setup: a malformed bound must not pay for
    # opening the DB. ``parse_as_of_bound`` is exposed for exactly this, but
    # its message names the service argument, so re-word it with the CLI flag.
    try:
        parse_as_of_bound(as_of)
    except InvalidTemporalBoundError:
        raise click.ClickException(
            f"invalid --as-of value '{as_of}'. "
            "Accepted formats: 'YYYY-MM-DD' (date) or 'YYYY-QN' (quarter, N in 1-4)."
        ) from None

    # Two failures reach this catch — a comma/glob mix and the ``!system``
    # selector inside a list — so the message is the exception's own, after
    # the flag the user typed.
    try:
        NamespaceFilter.parse(namespace)
    except InvalidNamespaceFilterError as e:
        raise click.ClickException(f"invalid --namespace value '{namespace}': {e}") from None
    # Two failures reach this catch now — a comma/glob mix and a value that is
    # not a tier — so the message has to be the exception's own. The previous
    # wording asserted the mix unconditionally and would have told someone who
    # typed ``--scope User`` to stop combining spellings they never combined.
    # ``validate_scope_vocabulary`` also normalizes, so the searched value is
    # kept apart from the typed one: ``run_search`` gets what was validated,
    # while the error above and the empty-result diagnostic below still quote
    # the command line as the user wrote it — ``--scope ""`` normalizes to no
    # filter at all, and a diagnostic that dropped it would leave the caller
    # looking for the option they actually typed.
    try:
        effective_scope = validate_scope_vocabulary(scope)
        ScopeFilter.parse(effective_scope)
    except InvalidScopeFilterError as e:
        raise click.ClickException(f"invalid --scope value '{scope}': {e}") from None
    try:
        parse_chunk_type_filter(chunk_type)
    except InvalidFilterSyntaxError as e:
        raise click.ClickException(f"invalid --chunk-type value '{chunk_type}': {e}") from None
    try:
        parse_language_filter(language)
    except InvalidFilterSyntaxError as e:
        raise click.ClickException(f"invalid --language value '{language}': {e}") from None

    async with cli_components() as comp:
        payload = await _search_with_components(
            comp,
            query=query,
            top_k=top_k,
            source_filter=source_filter,
            tag_filter=tag_filter,
            chunk_type=chunk_type,
            language=language,
            namespace=namespace,
            scope=effective_scope,
            as_of=as_of,
            fmt=fmt,
            typed_filters=[
                (flag, value)
                for flag, value in (
                    ("--source-filter", source_filter),
                    ("--tag-filter", tag_filter),
                    ("--chunk-type", chunk_type),
                    ("--language", language),
                    ("--namespace", namespace),
                    ("--scope", scope),
                    ("--as-of", as_of),
                )
                if value is not None
            ],
            count_flag="-k",
            rerank=rerank,
            translate_to=translate_to,
        )

    render_search_results(query, fmt, payload)


async def _search_with_components(
    comp,
    *,
    query: str,
    top_k: int,
    source_filter: str | None,
    tag_filter: str | None,
    chunk_type: str | None = None,
    language: str | None = None,
    namespace: str | None,
    scope: str | None,
    as_of: str | None,
    fmt: str,
    typed_filters: Sequence[tuple[str, str | None]] = (),
    count_flag: str | None = None,
    namespace_label: str = "--namespace",
    scope_note: str | None = None,
    rerank: bool | None = None,
    translate_to: str | None = None,
) -> SearchPayload:
    """Run one search against already-open components and return its payload.

    Split out of :func:`_search` so a sibling verb that has to resolve
    something from the store first — ``mm agent search`` reads the active
    session's agent binding — shares one retrieval and one renderer instead
    of opening a second set of components or growing a third copy of the
    formats (``mm search`` and the interactive shell already have one each).
    The caller owns validation; by the time this runs, the flags parsed.

    Everything here needs the store; nothing here writes to stdout. The
    caller renders the returned payload **after** leaving the components
    block, so a slow or blocked stdout cannot hold the SQLite connection,
    the embedder and the reranker open behind it.

    The retrieval arguments and the diagnostic ones are deliberately separate.
    ``namespace`` and ``scope`` are what the search *runs with* — a merged
    namespace one caller built, a scope the other normalized through
    ``validate_scope_vocabulary`` — while ``typed_filters``, ``count_flag`` and
    ``namespace_label`` are that command's own vocabulary, used only to explain
    an empty result. Each verb reaching this helper has a different one:
    ``mm search`` types ``--namespace``/``--scope`` directly, ``mm agent search``
    types neither and derives its namespace from ``--agent-id`` and friends. A
    caller that let this helper name the flags would report options the user
    could not have typed, which is worse than saying nothing. ``scope_note`` is
    the other half of that: a caller that narrowed the query on its own has to
    say so, or dropping the wrong label drops the fact along with it.
    """
    from memtomem.cli._empty_results import explain_empty_result

    project_context_root = _resolve_project_context_root_from_cwd(comp, scope=scope)
    results, stats, hints = await run_search(
        comp.search_pipeline,
        query=query,
        top_k=top_k,
        source_filter=source_filter,
        tag_filter=tag_filter,
        chunk_type=chunk_type,
        language=language,
        namespace=namespace,
        current_namespace=None,
        as_of=as_of,
        scope=scope,
        project_context_root=project_context_root,
        rerank=rerank,
        origin="cli",
    )
    translation_merged = False
    if translate_to == "en" and query.strip():
        from memtomem.search.fusion import reciprocal_rank_fusion

        translated, warning = await _english_query(comp.llm, query, timeout=comp.config.llm.timeout)
        if warning:
            hints = [*hints, warning]
        if translated and translated.casefold() != " ".join(query.split()).casefold():
            # Query history and access counts describe the original search, before CLI fusion.
            other, other_stats, other_hints = await run_search(
                comp.search_pipeline,
                query=translated,
                top_k=top_k,
                source_filter=source_filter,
                tag_filter=tag_filter,
                chunk_type=chunk_type,
                language=language,
                namespace=namespace,
                current_namespace=None,
                as_of=as_of,
                scope=scope,
                project_context_root=project_context_root,
                rerank=rerank,
                origin="cli",
                record=False,
            )
            if stats.hidden_system_ns and other_stats.hidden_system_ns:
                # Counts describe individual queries and may count the same chunks.
                translated_hidden_hint = hidden_namespace_hint(
                    other_stats.hidden_system_ns, other_stats.hidden_by_prefix
                )
                other_hints = [hint for hint in other_hints if hint != translated_hidden_hint]
            hints = list(dict.fromkeys([*hints, *other_hints]))
            if other:
                results = reciprocal_rank_fusion(
                    [results, other],
                    k=60,
                    top_k=top_k,
                    list_labels=["original", "translated"],
                )
                stats = replace(
                    stats,
                    bm25_candidates=stats.bm25_candidates + other_stats.bm25_candidates,
                    dense_candidates=stats.dense_candidates + other_stats.dense_candidates,
                    dense_suppressed_mismatch=(
                        stats.dense_suppressed_mismatch or other_stats.dense_suppressed_mismatch
                    ),
                    final_total=len(results),
                    score_scale="rrf",
                    reranker_model=None,
                )
                translation_merged = True
    # Built inside the block: naming the filter that emptied the result
    # needs the store, and ``cli_components`` has closed it by the time
    # the message is printed (#2255). Gated on the format that prints it
    # so ``--format json`` keeps its bare ``[]`` — and cannot start
    # failing on a store read whose answer it would never show.
    # ``run_search`` resolves the namespace as ``namespace or
    # current_namespace``, so an empty one is no namespace at all — the
    # branch that names a namespace as the cause must see what the query
    # saw. ``filters`` is separate: it reports the command line as typed,
    # claiming nothing about which option narrowed anything.
    effective_namespace = namespace or None
    empty_message = (
        await explain_empty_result(
            comp.storage,
            namespace=effective_namespace,
            filters=typed_filters,
            count_flag=count_flag,
            namespace_label=namespace_label,
            scope_note=scope_note,
        )
        if not results and fmt in ("table", "plain")
        else ""
    )

    return SearchPayload(
        results=results,
        stats=stats,
        hints=hints,
        empty_message=empty_message,
        translation_merged=translation_merged,
    )


async def _english_query(
    provider: LLMProvider | None, query: str, *, timeout: float
) -> tuple[str, str | None]:
    from memtomem.llm.utils import strip_llm_response

    if provider is None:
        return "", "--translate en requires a configured LLM; showing original-query results."
    try:
        response = await asyncio.wait_for(
            provider.generate(
                query,
                system=(
                    "Translate the search query into concise English. Preserve exact technical "
                    "names, identifiers, paths, negations and requested document type. "
                    "Do not answer the query or add information. If the input is already English, "
                    "return it unchanged. Return only the query."
                ),
                max_tokens=128,
            ),
            timeout=timeout,
        )
        translated = " ".join(strip_llm_response(response).split())
    except TimeoutError:
        return "", (
            f"English query translation timed out (configured limit: {timeout:g}s); "
            "showing original-query results. Adjust MEMTOMEM_LLM__TIMEOUT if needed."
        )
    except Exception:
        # Provider failures may contain credentials, endpoints, or query text.
        return "", "English query translation failed; showing original-query results."
    if not translated:
        return "", "English query translation was empty; showing original-query results."
    return translated, None


def render_search_results(query: str, fmt: str, payload: SearchPayload) -> None:
    """Write one search's output, with no store open.

    The counterpart to :func:`_search_with_components`. Kept separate so
    retrieval releases its components before anything touches stdout — a
    consumer that stops reading a pipe blocks the writer, and holding the
    SQLite connection, the embedder and the reranker for the duration of
    that block is a cost the query itself already finished paying.
    """
    results, stats, hints, empty_message = (
        payload.results,
        payload.stats,
        payload.hints,
        payload.empty_message,
    )

    # Hints go to stderr for every format, and before any format-specific
    # return: ``context``/``smart`` return early on an empty result set, which
    # is exactly when a degradation notice matters most. stderr also keeps the
    # ``--format json`` payload a bare list, byte-compatible for pipes.
    for hint in hints:
        click.secho(f"({hint})", fg="yellow", err=True)

    if not results and fmt in ("table", "plain"):
        click.secho(empty_message, fg="yellow", err=True)

    if fmt == "context":
        if not results:
            return
        score_digits = 4 if payload.translation_merged else 3
        lines = [f"## Relevant Memories (query: {query})", ""]
        for r in results:
            source = str(r.chunk.metadata.source_file)
            heading = (
                " > ".join(r.chunk.metadata.heading_hierarchy)
                if r.chunk.metadata.heading_hierarchy
                else ""
            )
            lines.append(f"### [{r.rank}] {heading or source} (score: {r.score:.{score_digits}f})")
            lines.append(f"Source: {source}")
            lines.append("")
            lines.append(r.chunk.content.strip())
            lines.append("")
        click.echo("\n".join(lines))
        return

    if fmt == "smart":
        if not results:
            return
        # Group by namespace, show tags, adjust detail by relevance
        groups: dict[str, list[SearchResult]] = {}
        for r in results:
            ns = r.chunk.metadata.namespace or "default"
            groups.setdefault(ns, []).append(r)

        score_digits = 4 if payload.translation_merged else 2
        lines = [f"## Memory Context (query: {query})", ""]
        for ns, group in groups.items():
            lines.append(f"### [{ns}]")
            for r in group:
                source = str(r.chunk.metadata.source_file)
                heading = (
                    " > ".join(r.chunk.metadata.heading_hierarchy)
                    if r.chunk.metadata.heading_hierarchy
                    else ""
                )
                tags = ", ".join(r.chunk.metadata.tags) if r.chunk.metadata.tags else ""
                label = heading or format_source_name(source)
                tag_suffix = f" `{tags}`" if tags else ""

                # High relevance (top 3): full content; lower: truncated
                if r.rank <= 3:
                    content = r.chunk.content.strip()
                else:
                    content = r.chunk.content[:200].strip() + "..."

                lines.append(f"- **{label}** ({r.score:.{score_digits}f}){tag_suffix}")
                lines.append(f"  {content}")
                lines.append("")
        click.echo("\n".join(lines))
        return

    if fmt == "json":
        # The payload is a bare list, so score provenance rides per item
        # (#1767): keys omitted when the pipeline produced no ranked scale.
        # ``reranker`` accompanies the "rerank" scale because rerank score
        # ranges are model-dependent — mirroring the MCP structured payload.
        # ``chunk_id`` uses the same key name and canonical UUID string as
        # the MCP structured payload (``server/formatters.py``) so a shell
        # pipeline can feed it straight to ``mm agent share`` (#2064).
        out = [
            {
                "rank": r.rank,
                "score": round(r.score, 4),
                **({"score_scale": stats.score_scale} if stats.score_scale is not None else {}),
                **({"reranker": stats.reranker_model} if stats.reranker_model is not None else {}),
                "source": str(r.chunk.metadata.source_file),
                "chunk_id": str(r.chunk.id),
                "content": r.chunk.content,
                "content_preview": r.chunk.content[:200],
                "retrieval_context": r.chunk.metadata.retrieval_context,
            }
            for r in results
        ]
        click.echo(json.dumps(out, indent=2, ensure_ascii=False))
    elif fmt == "plain":
        for r in results:
            click.echo(f"[{r.rank}] {r.score:.4f} {r.chunk.metadata.source_file}")
            click.echo(r.chunk.content[:200])
            click.echo()
    else:
        # table
        click.echo(f"{'Rank':<6}{'Score':<10}{'Source':<40}{'Content'}")
        click.echo("-" * 80)
        for r in results:
            src = escaped(str(r.chunk.metadata.source_file))
            if len(src) > 38:
                src = "..." + src[-35:]
            snippet = chunk_preview(r.chunk.content, 60)
            click.echo(f"{r.rank:<6}{r.score:<10.4f}{src:<40}{snippet}")
        dense_note = " (suppressed: embedding mismatch)" if stats.dense_suppressed_mismatch else ""
        search_note = " across both queries" if payload.translation_merged else ""
        click.echo(
            f"\n{stats.bm25_candidates} BM25 + {stats.dense_candidates} dense{dense_note}"
            f"{search_note} → {stats.final_total} results"
        )
        scale_note = _SCORE_SCALE_NOTES.get(stats.score_scale or "")
        if payload.translation_merged:
            click.echo("Score: RRF of original-query and English-query ranks")
        elif scale_note is not None:
            click.echo(f"Score: {scale_note} ({_SCORE_MODIFIER_CAVEAT})")
