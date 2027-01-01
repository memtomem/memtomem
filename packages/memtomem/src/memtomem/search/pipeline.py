"""Search pipeline: BM25 + Dense + RRF fusion.

Stage order (keyword path, fixed — see ``CLAUDE.md`` invariants):
expansion → BM25 + dense (parallel, with always-on scope-context filter
per ADR-0011 §6 and the tag filter per #2191; BM25 also pushes down
``as_of_unix`` validity and ``exclude_source_roots``) → RRF fusion →
cross-encoder rerank (optional) → source filter (defensive recheck) →
validity filter (filters dense rows; defensive recheck for BM25 rows) →
time-decay → access-freq boost → importance boost → entity-match boost →
MMR → context-window expansion.

Stage 1 enrichment (session-summary rescue, RFC P1 Phase C): between
retrieval and fusion, when the caller named no namespace and a
``SessionSummaryConfig`` with ``expansion_lookup_top_k > 0`` is wired,
an ``archive:session:*`` summary lookup + one batched ``summarizes``
chunk-links walk builds a boost-source set and a retrieval restricted
to those sources joins RRF as a third input list weighted by
``expansion_rescue_weight`` (#2184: the BM25 leg pushes the restriction
into storage SQL via ``SearchMetadataFilter.source_exact``; the dense
leg post-filters in Python — see ``_rescue_retrieval``). Rescue widens
ranking, never visibility: both its legs and the summary-target read
carry the caller's namespace filter and scope context (#3108). Failures
degrade to two-leg fusion (loud once — see ``_log_rescue_failure``).

The scope-context filter is applied **at the BM25 + dense storage
calls** (not as a post-fusion stage) because the SQL fragment is the
single chokepoint that prevents cross-project leak; running it at the
storage layer rather than after fusion guarantees no candidate ever
reaches the pipeline that the project-context boundary would have
excluded. Tie-break ordering ``project_local > project_shared > user``
applies at the same site (storage ORDER BY) so same-relevance ranks
surface freshest-context-first.

``tag_filter`` moved to the same site for the same reason (#2191): as a
post-rerank stage it could only trim an already-capped pool, so a tag
rare enough to rank outside ``bm25_candidates``/``dense_candidates``
returned nothing. It rides ``SearchMetadataFilter.tags_any``, which BM25
and recall compile into SQL. Dense is the deliberate exception — it
applies the same field in Python after its bounded KNN pass, because a
sparse tag inside the KNN subquery escalates the adaptive over-fetch
into a full vector-table scan (#2184/#2221). A dense-only search can
therefore still miss a match outside its KNN pool; note that FTS does
not index tag text, so the BM25 guarantee covers tagged chunks that
also match the query lexically.

Empty-query path (``query=""`` / ``None`` with ``tag_filter`` /
``source_filter`` set, #750) routes through ``_filter_only_search``
and skips expansion / BM25 / dense / RRF / rerank / MMR / entity-match
boost — none of those have a meaningful signal without a query (the
entity boost matches *query* entities, so with no query there is
nothing to match; a "chunk has entities" prior would be a different
feature). Validity → decay → access → importance → context-window
still apply so the rank reflects recency × access × importance. The
scope-context filter applies in this branch too via ``recall_chunks``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterator
from functools import lru_cache
from datetime import UTC, datetime
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from dataclasses import dataclass, field

from dataclasses import replace as dataclass_replace
from copy import deepcopy
from uuid import UUID, uuid4

from memtomem.config import (
    MAX_CONTEXT_WINDOW_CHUNKS,
    AccessConfig,
    ContextWindowConfig,
    DecayConfig,
    MMRConfig,
    RerankConfig,
    SearchConfig,
    SessionSummaryConfig,
)
from memtomem.constants import SearchOrigin, normalize_search_origin
from memtomem.embedding.identity import embedder_identity
from memtomem.errors import (
    ExhaustiveDenseSearchLimitError,
    Mem2MemError,
    RetryableError,
    SearchDeadlineExceeded,
    StaleQueryEmbeddingError,
    TransactionOwnedError,
)
from memtomem.generation import ComponentGeneration
from memtomem.models import (
    Chunk,
    ContextInfo,
    NamespaceFilter,
    ScopeFilter,
    SearchResult,
)
from memtomem.search.deadline import SearchDeadline
from memtomem.search.deadline import bound_to_current_task
from memtomem.search.deadline import check as check_deadline
from memtomem.search.fusion import reciprocal_rank_fusion
from memtomem.search.visibility import chunk_valid_at, neighbor_visible
from memtomem.search.reranker.base import close_reranker_safely
from memtomem.search.reranker.language import reranker_reads_query
from memtomem.storage.base import ContextWindowRows, SearchMetadataFilter, parse_tag_filter
from memtomem.storage.fts_tokenizer import is_question
from memtomem.storage.sqlite_helpers import (
    comparison_path as _comparison_path,  # noqa: F401
    match_source_filter_value,
    norm_path,
    normalize_source_roots as _normalize_source_roots,
    source_is_excluded as _source_is_excluded,
)

logger = logging.getLogger(__name__)

# How long a zero-lease ``swap_reranker`` waits for the retired instance's
# close before returning with the close still running (#3102). A local or
# fastembed close joins an inference a rerank timeout abandoned, which takes
# as long as that inference, and the Web PATCH and ``mem_config`` callers
# hold a config lock while they wait.
_RETIRED_RERANKER_CLOSE_WAIT_S = 5.0


class _DeadlineKwargs(TypedDict, total=False):
    """``deadline`` for storage reads, present only when the search has a budget."""

    deadline: float


class _AnyWordKwargs(TypedDict, total=False):
    """``any_word`` for every BM25 call of a search, present only when it holds."""

    any_word: bool


class _MetadataKwargs(TypedDict, total=False):
    """``**``-spread into a leg's search call: absent, not ``None``, when the caller
    supplied no metadata filter. Typed so ``**`` cannot be read as filling the
    calls' boolean keywords (``exhaustive``, ``escalate``)."""

    metadata_filter: SearchMetadataFilter


class _Bm25PushdownKwargs(TypedDict, total=False):
    """Optional ``as_of_unix`` and ``exclude_source_roots`` pushdowns accepted by ``bm25_search``."""

    as_of_unix: int
    exclude_source_roots: tuple[Path, ...]


_BM25_EXTRA_KWARGS = frozenset({"as_of_unix", "exclude_source_roots", "any_word"})


@lru_cache(maxsize=64)
def _bm25_accepted_extra_kwargs(target: object) -> frozenset[str]:
    """Return which of ``_BM25_EXTRA_KWARGS`` *target* accepts."""
    try:
        sig = inspect.signature(target)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return _BM25_EXTRA_KWARGS
    params = sig.parameters.values()
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return _BM25_EXTRA_KWARGS
    named = {
        p.name
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    return frozenset(named & _BM25_EXTRA_KWARGS)


def _bm25_accepts_any_word(bm25_fn: object) -> bool:
    """Whether *bm25_fn* takes ``any_word``; a backend with the earlier signature does not."""
    return "any_word" in _bm25_accepted_extra_kwargs(getattr(bm25_fn, "__func__", bm25_fn))


def _build_bm25_pushdown_kwargs(
    bm25_fn: object,
    *,
    as_of_unix: int | None,
    exclude_source_roots: tuple[Path, ...] = (),
) -> tuple[_Bm25PushdownKwargs, bool]:
    """Build supported ``as_of_unix`` / ``exclude_source_roots`` kwargs for *bm25_fn*.

    Returns ``(kwargs, pushed_as_of)`` so custom ``StorageBackend`` adapters
    implementing the previous ``bm25_search`` signature neither raise
    ``TypeError`` before ``asyncio.create_task`` nor let unfiltered expired
    BM25 rows enter RRF fusion.
    """
    cache_target = getattr(bm25_fn, "__func__", bm25_fn)
    accepted = _bm25_accepted_extra_kwargs(cache_target)
    kwargs: _Bm25PushdownKwargs = {}
    pushed_as_of = False
    if as_of_unix is not None and "as_of_unix" in accepted:
        kwargs["as_of_unix"] = as_of_unix
        pushed_as_of = True
    if exclude_source_roots and "exclude_source_roots" in accepted:
        kwargs["exclude_source_roots"] = exclude_source_roots
    return kwargs, pushed_as_of


# Fallback for the rescue leg's RRF weight when no SessionSummaryConfig
# is wired. Mirrors ``SessionSummaryConfig.expansion_rescue_weight``'s
# default (config.py) — keep the two in sync.
_DEFAULT_RESCUE_WEIGHT = 0.5

# A backgrounded observation write (#2183) can find the writer connection held
# by another task's ``transaction()``. It is off the response path, so it can
# afford to wait — but only briefly: a bounded ~100ms of retries covers the
# short transactions it realistically collides with, and a longer one (a bulk
# index run) exhausts the budget and leaves the run ID unresolvable. That is
# the pre-#2183 outcome for the same collision, which dropped the row with no
# retry at all.
_OBSERVATION_WRITE_ATTEMPTS = 3
_OBSERVATION_WRITE_RETRY_DELAY_S = 0.05

# Rescue-leg failures silently degrade search to two-leg fusion, which
# is invisible in production — loud (warning, not debug) on the first
# occurrence per site per feedback_silent_except_log_level (reference
# pattern: storage/mixins/schedules.py), DEBUG afterwards so a
# persistently failing dependency doesn't spam the log on every query.
_RESCUE_WARNED: set[str] = set()


def _leg_error_text(exc: BaseException) -> str:
    """What callers see of a failed retrieval leg (``bm25_error``/``dense_error``).

    Never ``str(exc)``: an embedder's message can carry its endpoint, user-info
    and query-string credentials included, and these fields reach the MCP
    response, the Web API and the result cache (#2675). A memtomem error's
    vetted ``public_message`` keeps its remediation; anything else is named by
    class only and the full text stays in the server log. Never empty, so the
    ``is not None`` checks downstream still read "this leg failed".
    """
    if isinstance(exc, Mem2MemError) and exc.public_message:
        return exc.public_message
    name = type(exc).__name__
    if isinstance(exc, RetryableError):
        return f"a transient failure ({name}) — retry shortly; details are in the server log"
    return f"{name} — details are in the server log"


def _log_rescue_failure(site: str, msg: str, *args: object) -> None:
    """warn-once-per-process logger for rescue-leg swallow sites."""
    level = logging.DEBUG if site in _RESCUE_WARNED else logging.WARNING
    _RESCUE_WARNED.add(site)
    logger.log(level, msg, *args, exc_info=True)


# MMR-without-dense is a config mismatch that silently disables diversity
# re-ranking (#1619) — log once per process, DEBUG afterwards, mirroring
# the rescue-leg pattern above.
_MMR_NO_DENSE_WARNED = False


def _log_mmr_no_dense_once() -> None:
    global _MMR_NO_DENSE_WARNED
    level = logging.DEBUG if _MMR_NO_DENSE_WARNED else logging.INFO
    _MMR_NO_DENSE_WARNED = True
    logger.log(
        level,
        "MMR diversity re-ranking is enabled (mmr.enabled=True) but dense "
        "retrieval is off (search.enable_dense=False) — MMR is skipped. "
        "mem_status reports this as a `mmr_disabled_no_dense` warning.",
    )


@lru_cache(maxsize=32)
def _signature_accepts_created_at(func: Callable) -> bool:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        # Un-introspectable callable (some builtins, exotic proxies): assume
        # the older contract, which only costs a drain-time timestamp.
        return False
    if "created_at" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _saver_takes_created_at(saver: Callable) -> bool:
    """Whether an observation saver accepts the #2183 ``created_at`` keyword.

    Cached on the underlying function, not the bound method: a bound method is
    a fresh object per attribute access, so caching on it would grow without
    bound and never hit.
    """
    return _signature_accepts_created_at(getattr(saver, "__func__", saver))


@lru_cache(maxsize=32)
def _signature_accepts_project_boundary(func: Callable) -> bool:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if "project_context_root" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _saver_takes_project_boundary(saver: Callable) -> bool:
    """Whether a duck-typed saver implements project-isolated history."""
    return _signature_accepts_project_boundary(getattr(saver, "__func__", saver))


@lru_cache(maxsize=32)
def _signature_accepts_effective_scope(func: Callable) -> bool:
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if "effective_scope" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _saver_takes_effective_scope(saver: Callable) -> bool:
    """Whether a duck-typed saver accepts the resolved search scope."""
    return _signature_accepts_effective_scope(getattr(saver, "__func__", saver))


async def _settle_task(task: asyncio.Task[Any]) -> None:
    """Cancel ``task`` and wait until it has finished, whatever cancels this wait.

    A storage read in flight finishes its worker thread before the task ends
    (``_run_read_in_thread``), so this can wait for that read. A cancel that
    arrives meanwhile is held until the task is done, then re-raised.
    """
    task.cancel()
    interrupted = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            interrupted = True
    if not task.cancelled():
        task.exception()  # retrieved: a failure here is superseded, never logged as lost
    if interrupted:
        raise asyncio.CancelledError


def _bg_task_error_cb(task: asyncio.Task) -> None:
    """Log errors from fire-and-forget background tasks."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        logger.warning("Background task %s failed: %s", task.get_name(), exc)


class _RerankerEntry:
    """One (reranker, config) generation with an in-flight lease count (#1777).

    Identity-hashed on purpose: retired generations live in a set keyed by
    the entry object itself, so two generations wrapping the same values
    never collide.
    """

    __slots__ = ("reranker", "config", "leases")

    def __init__(self, reranker: object | None, config: RerankConfig | None) -> None:
        self.reranker = reranker
        self.config = config
        self.leases = 0


def _coerce_weight_pair(raw: object) -> tuple[float, float] | None:
    """Coerce a caller/config weight value into a usable ``(bm25, dense)`` pair.

    Returns ``None`` for anything fusion cannot honor — wrong container,
    boolean or non-numeric items, non-finite or negative values, or an
    all-zero pair — so the caller can fall back to the neutral pair with a
    warning instead of crashing mid-search (#2094). Missing positions
    default to 1.0; extra positions are ignored (only two legs exist).
    Fully defensive by design: this sees values that bypassed every
    validated surface.
    """

    if not isinstance(raw, (list, tuple)):
        return None
    items = list(raw)
    pair: list[float] = []
    for idx in range(2):
        item: object = items[idx] if idx < len(items) else 1.0
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            return None
        try:
            value = float(item)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(value) or value < 0:
            return None
        pair.append(value)
    if not any(pair):
        return None
    return (pair[0], pair[1])


def match_source_filter(filter_str: str, source_path: str) -> bool:
    """Match source_filter: glob when pattern chars present, substring otherwise.

    Both sides are folded to forward-slash form before comparing so a
    user-typed ``/tmp/keep/`` matches a Windows-stored
    ``\\tmp\\keep\\file.md`` (#720, sibling of #647). On POSIX
    ``str.replace("\\", "/")`` is a no-op for the typical case where
    paths don't contain backslashes.

    The ``source_filter`` parameter is shared across the search pipeline
    and several MCP tools (``mem_list``, ``mem_consolidate``); this
    helper is the canonical matcher for callers whose contract is
    "substring or glob, autodetected by pattern chars". Callers with a
    stricter contract use one of the two siblings below
    (``match_source_filter_substring``, ``match_source_filter_glob``)
    so the separator-fold rule still lives in one module per contract
    while the contract differences stay explicit at the call site.

    POSIX edge case: backslash is a legal filename character on POSIX, so
    a chunk indexed under ``foo\\bar.md`` would match a filter
    ``foo/bar`` after the fold. This is rare in practice (most tools and
    users avoid backslashes in POSIX filenames) and is the trade-off for
    a Windows-portable comparison.
    """
    return match_source_filter_value(filter_str, source_path)


def match_source_filter_substring(filter_str: str, source_path: str) -> bool:
    """Substring-only variant of :func:`match_source_filter`.

    Same separator-fold rule (#720), no glob fallback. Used by callers
    whose contract is substring-only (``mem_decay`` /
    :func:`~memtomem.search.decay.expire_chunks`, ``mem_auto_tag``,
    ``mem_export_chunks``). Sharing the substring + glob auto-detecting
    helper would silently broaden their behaviour to glob, which is a
    contract change. The fold lives in this single helper so a future
    "tidy-up" that strips the ``.replace("\\", "/")`` calls fails the
    POSIX-runnable pin in ``TestMatchSourceFilterSubstring`` instead of
    only the Windows CI leg.
    """
    return filter_str.replace("\\", "/") in source_path.replace("\\", "/")


def match_source_filter_glob(filter_str: str, source_path: str) -> bool:
    """Glob-only variant of :func:`match_source_filter`.

    Same separator-fold rule (#720), no substring fallback. Used by
    callers whose contract is glob-only (``mem_entity_scan``); a
    substring filter that lacks ``*?[`` characters returns ``False``
    here unless it happens to be an exact-match glob, mirroring the
    pre-fix behaviour. The fold lives in this single helper so the
    POSIX-runnable pin in ``TestMatchSourceFilterGlob`` catches a
    revert without depending on the Windows CI leg.
    """
    return fnmatch(source_path.replace("\\", "/"), filter_str.replace("\\", "/"))


def _matches_metadata(
    result: SearchResult,
    metadata_filter: SearchMetadataFilter | None,
    *,
    allowed_sources: set[str] | None = None,
) -> bool:
    if metadata_filter is None:
        return True
    chunk = result.chunk
    if metadata_filter.source_exact:
        allowed = (
            allowed_sources
            if allowed_sources is not None
            else {norm_path(Path(value)) for value in metadata_filter.source_exact}
        )
        if norm_path(chunk.metadata.source_file) not in allowed:
            return False
    if metadata_filter.chunk_types:
        if str(chunk.metadata.chunk_type) not in set(metadata_filter.chunk_types):
            return False
    if metadata_filter.languages:
        from memtomem.storage.sqlite_helpers import sqlite_ascii_nocase

        allowed_langs = {sqlite_ascii_nocase(lang) for lang in metadata_filter.languages}
        if sqlite_ascii_nocase(chunk.metadata.language) not in allowed_langs:
            return False
    if metadata_filter.tags_any:
        if not set(metadata_filter.tags_any) & set(chunk.metadata.tags):
            return False
    created_at = chunk.created_at
    if created_at.tzinfo is None:
        # Legacy/imported rows may carry an offset-less ISO timestamp. The
        # storage contract has always treated those values as UTC, so preserve
        # that meaning before comparing with the route's aware UTC bounds.
        created_at = created_at.replace(tzinfo=UTC)
    else:
        created_at = created_at.astimezone(UTC)
    if metadata_filter.created_from is not None and created_at < metadata_filter.created_from:
        return False
    if metadata_filter.created_before is not None and created_at >= metadata_filter.created_before:
        return False
    return True


def _exclude_source_roots(
    results: list[SearchResult], roots: tuple[Path, ...]
) -> list[SearchResult]:
    if not roots:
        return results
    return [r for r in results if not _source_is_excluded(r.chunk.metadata.source_file, roots)]


def _apply_validity_filter(results: list[SearchResult], as_of_unix: int) -> list[SearchResult]:
    """Drop chunks whose temporal-validity window excludes ``as_of_unix``.

    Inclusive on both ends (``valid_from <= as_of <= valid_to``); ``None`` on
    a bound means unbounded on that side; both ``None`` means always-valid
    (RFC §Comparison semantics — opt-in default for chunks without a window).

    Order is preserved. The function returns a new list so callers can
    chain it after the source filter without mutating the input.

    Granularity note: when the pipeline falls back to the default
    ``int(time.time())``, results may be served from the search-result TTL
    cache for up to ``cache_ttl`` seconds. A chunk whose window expires at
    midnight can therefore continue to surface for the cache-TTL window
    after expiry. This is acceptable because the RFC's date-only bounds
    already operate at 24h granularity; sub-minute drift is invisible at
    that resolution.
    """
    return [r for r in results if chunk_valid_at(r.chunk.metadata, as_of_unix)]


# Closed vocabulary for ``RetrievalStats.score_scale`` (#1767) — typing the
# field makes a misspelled label fail at the assignment site instead of
# escaping into structured output.
ScoreScale = Literal["rerank", "rrf", "bm25", "dense", "none"]


@dataclass
class RetrievalStats:
    bm25_candidates: int = 0
    dense_candidates: int = 0
    fused_total: int = 0
    final_total: int = 0
    bm25_error: str | None = None
    dense_error: str | None = None
    # Stable, path-free classification for evaluation reports.
    dense_error_code: str | None = None
    # Chunks that live in namespaces matching ``system_namespace_prefixes``
    # (e.g. ``archive:*``) and were therefore excluded from the default,
    # namespace=None search. Non-zero only when the caller did not pick an
    # explicit namespace — surfaces as a hint in mem_search's output so
    # users know their archived memories still exist.
    hidden_system_ns: int = 0
    # Same hidden rows, split by the prefix that hid them, so a hint can name
    # the namespace worth searching instead of guessing one. Omits prefixes
    # with no matches; a namespace matching two prefixes counts under both, so
    # the values can sum past ``hidden_system_ns``. Empty when nothing was
    # hidden or the count failed.
    hidden_by_prefix: dict[str, int] = field(default_factory=dict)
    # Whether Stage 3b cross-encoder reranking actually ran for this call —
    # the per-call effective decision (#1766), not the live server config,
    # so hint builders stay accurate across concurrent hot reloads.
    rerank_applied: bool = False
    # Which BASE scale the returned ``score`` values are on (#1767):
    # "rerank" (cross-encoder output — range is model-dependent, see
    # ``reranker_model``), "rrf" (reciprocal-rank fusion, bounded near
    # ``legs/rrf_k``), "bm25"/"dense" (single-retriever passthrough:
    # unfused BM25 / cosine scores), "none" (filter-only enumeration —
    # no relevance scale, the filter is the selector), or None (no
    # scoring path taken, e.g. both retrievers disabled; a taken path
    # keeps its scale even when it yielded zero results — public
    # formatters omit the key for empty responses either way). Base
    # means pre-modifier: decay / access /
    # importance / entity-match boosts (Stages 4/6/7/7b, all default-off)
    # multiply on top
    # when enabled, so absolute thresholds are only portable across
    # servers with the same modifier config. Unlike ``rerank_applied``
    # (the pre-Stage-3b decision), this is derived from the results
    # actually returned, so a reranker that fails and silently falls back
    # to the fused order keeps the label truthful.
    score_scale: ScoreScale | None = None
    # Rerank model identifier, set only when ``score_scale == "rerank"`` —
    # rerank ranges differ per provider (local cross-encoders emit raw
    # logits, Cohere emits [0, 1] relevance), so clients calibrating a
    # threshold need the model, not just the scale family.
    reranker_model: str | None = None
    # Quality Lab observation envelope. ``query_run_id`` is present once the
    # local history write is *scheduled* — the write itself runs in the
    # background (#2183), so the ID is provisional: a failed write leaves it
    # unresolvable. Search availability never depends on observation
    # persistence, and ``SearchPipeline.flush_observation`` settles a run
    # before a reader that needs its row.
    query_run_id: str | None = None
    cache_hit: bool = False
    latency_ms: float | None = None
    # Quality Lab replay degradation telemetry (#1802). These make
    # otherwise-silent ranking-affecting fallbacks observable so a replay can
    # exclude a case whose ranking did not reflect the requested profile. All
    # three are pure telemetry — they never change search behavior.
    #
    # ``expansion_failed``: a Stage-0 query-expansion helper (tags / headings /
    # LLM) caught an error and fell back to the un-expanded query. Any strategy,
    # including either component of ``strategy="both"``.
    expansion_failed: bool = False
    # ``rescue_failed``: a session-summary rescue sub-step (summary lookup, link
    # walk, batch load, or a rescue retrieval leg) caught an error and returned
    # an empty rescue contribution — the leg silently degraded to two-leg fusion.
    rescue_failed: bool = False
    # ``dense_suppressed_mismatch``: dense retrieval was configured
    # (``enable_dense``) but suppressed for this call because the stored
    # embeddings were written under a different policy/model/dimension
    # (``storage.embedding_mismatch``). The ranking silently dropped to BM25-only.
    dense_suppressed_mismatch: bool = False
    # ``mismatch_detail``: the ``storage.embedding_mismatch`` payload as it
    # stood when this call decided to suppress dense retrieval. Snapshotted
    # rather than re-read by the caller: an ``mm embedding-reset`` landing
    # between the search and the hint render would otherwise describe a
    # mismatch this query never saw (or none at all). ``None`` whenever
    # ``dense_suppressed_mismatch`` is False.
    mismatch_detail: dict[str, Any] | None = None


if TYPE_CHECKING:
    from memtomem.config import Mem2MemConfig
    from memtomem.embedding.base import EmbeddingProvider
    from memtomem.llm.base import LLMProvider
    from memtomem.storage.base import StorageBackend


_EXPANSION_CACHE_MAX = 100


class SearchPipeline:
    def __init__(
        self,
        storage: StorageBackend,
        embedder: EmbeddingProvider,
        config: SearchConfig,
        decay_config: DecayConfig | None = None,
        mmr_config: MMRConfig | None = None,
        access_config: AccessConfig | None = None,
        reranker: object | None = None,
        rerank_config: RerankConfig | None = None,
        expansion_config: object | None = None,
        importance_config: object | None = None,
        entity_boost_config: object | None = None,
        context_window_config: ContextWindowConfig | None = None,
        llm_provider: LLMProvider | None = None,
        session_summary_config: SessionSummaryConfig | None = None,
        generation: ComponentGeneration | None = None,
    ) -> None:
        self._storage = storage
        self._embedder = embedder
        # The embedder/pipeline/engine generation this pipeline belongs to
        # (#2180). Callers that publish a whole generation (``create_components``,
        # the ``revert_to_stored`` swap) pass the shared handle so a search
        # pins the embedder against a concurrent retirement. A pipeline built
        # on its own gets a private handle that is never retired — inert, but
        # it keeps ``search`` free of ``None`` checks.
        self._generation = generation or ComponentGeneration()
        self._config = config
        self._decay_config = decay_config or DecayConfig()
        self._mmr_config = mmr_config or MMRConfig()
        self._access_config = access_config or AccessConfig()
        self._rerank_entry = _RerankerEntry(reranker, rerank_config)
        self._retired_rerank_entries: set[_RerankerEntry] = set()
        self._expansion_config = expansion_config
        self._importance_config = importance_config
        self._entity_boost_config = entity_boost_config
        self._context_window_config = context_window_config
        self._llm_provider = llm_provider
        self._session_summary_config = session_summary_config
        self._warned_invalid_rrf_weights = False
        # The single teardown task, shared by every ``close()`` caller (#2180).
        self._close_task: asyncio.Future | None = None

        # Search result TTL cache (per-instance) with version counter
        self._search_cache: dict[str, tuple[float, int, list[SearchResult], RetrievalStats]] = {}
        self._cache_ttl = config.cache_ttl
        self._cache_version = 0
        self._source_visibility_epoch: int | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        # In-flight observation writes, keyed by the run ID already advertised to
        # the caller (#2183). ``flush_observation`` settles one before a reader
        # that needs the row — feedback, run detail, history listings.
        self._pending_observations: dict[str, asyncio.Task] = {}

        # LLM query expansion cache (cleared on invalidate_cache)
        self._expansion_cache: dict[str, str] = {}

    async def _record_ranked_search(
        self,
        *,
        query: str,
        query_embedding: list[float],
        results: list[SearchResult],
        stats: RetrievalStats,
        top_k: int,
        origin: SearchOrigin,
        namespace: str | list[str] | None,
        scope: str | list[str] | None,
        source_filter: str | None,
        tag_filter: str | None,
        metadata_filter: SearchMetadataFilter | None,
        as_of_unix: int | None,
        rrf_weights: list[float],
        project_context_root: Path | None,
    ) -> str | None:
        """Schedule a content-minimized ranked-search observation when supported.

        The run ID is minted here, not by the database, so it is advertised to
        the caller as soon as the write is *scheduled* rather than after it
        commits (#2183): the INSERT, its commit, and the periodic history prune
        all ran on the response path before, cache hits included. The write
        itself lands on the background-task set, so a returned ID is provisional
        — if persistence ultimately fails, the ID stays unresolvable and later
        feedback on it is rejected, which is the same outcome as the pre-#2183
        ``None`` for a failed write, one step later. Callers that must read the
        row back await :meth:`flush_observation` first.

        Alternate storage backends that only implement legacy query history
        keep the old fire-and-forget behavior and receive no public run ID.
        """
        # Avoid ``getattr(instance, ...)`` as the capability probe: dynamic
        # mocks/proxies may fabricate any attribute. A real class method or an
        # explicitly attached instance method counts as support, and the same
        # bound callable is then used for dispatch.
        class_saver = getattr(type(self._storage), "save_search_observation", None)
        instance_has_saver = "save_search_observation" in vars(self._storage)
        saver = (
            getattr(self._storage, "save_search_observation")
            if class_saver is not None or instance_has_saver
            else None
        )
        if saver is None:
            # Preserve the pre-Quality-Lab contract for alternate backends:
            # cache hits returned before scheduling legacy history writes.
            if stats.cache_hit:
                return None

            legacy_saver: Callable[..., Awaitable[None]] = self._storage.save_query_history
            if project_context_root is not None and not _saver_takes_project_boundary(legacy_saver):
                # An old alternate backend has no way to isolate this row from
                # user history. Dropping optional history is safer than storing
                # project query text under the backend's default user key.
                logger.warning(
                    "Skipping legacy query history: backend does not accept project_context_root"
                )
                return None

            legacy_kwargs: dict[str, object] = {}
            if _saver_takes_project_boundary(legacy_saver):
                legacy_kwargs["project_context_root"] = project_context_root
            if _saver_takes_effective_scope(legacy_saver):
                legacy_kwargs["effective_scope"] = scope

            async def _save_legacy_history() -> None:
                await legacy_saver(
                    query,
                    query_embedding,
                    [str(result.chunk.id) for result in results[:top_k]],
                    [result.score for result in results[:top_k]],
                    **legacy_kwargs,
                )

            task = asyncio.create_task(_save_legacy_history())
            task.add_done_callback(_bg_task_error_cb)
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return None

        normalized_origin = normalize_search_origin(origin)
        if any("\uac00" <= char <= "\ud7a3" for char in query):
            query_language = "ko"
        elif any(char.isascii() and char.isalpha() for char in query):
            query_language = "en"
        else:
            query_language = "other"

        profile: dict[str, object] = {
            "bm25_enabled": self._config.enable_bm25,
            "dense_enabled": self._config.enable_dense,
            "bm25_candidates": self._config.bm25_candidates,
            "dense_candidates": self._config.dense_candidates,
            "rrf_weights": list(rrf_weights),
            "embedding_provider": type(self._embedder).__name__,
            "embedding_model": getattr(self._embedder, "model_name", None),
            "embedding_dimension": self._embedder.dimension,
            "rerank_applied": stats.rerank_applied,
            "reranker": stats.reranker_model,
        }
        canonical_profile = json.dumps(
            profile, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        observation: dict[str, object] = {
            "origin": normalized_origin,
            "purpose": "search",
            "query_language": query_language,
            "top_k": top_k,
            "filters": {
                # Copied, not referenced: the write now runs after ``search()``
                # returns, and a caller reusing its filter list would otherwise
                # rewrite the observation out from under it (#2183).
                "namespace": list(namespace) if isinstance(namespace, list) else namespace,
                "scope": list(scope) if isinstance(scope, list) else scope,
                "has_source_filter": source_filter is not None,
                "has_tag_filter": tag_filter is not None,
                "has_metadata_filter": metadata_filter is not None,
                "has_as_of": as_of_unix is not None,
            },
            "cache_hit": stats.cache_hit,
            "latency_ms": stats.latency_ms,
            "score_scale": stats.score_scale,
            "reranker": stats.reranker_model,
            "bm25_candidates": stats.bm25_candidates,
            "dense_candidates": stats.dense_candidates,
            "final_total": stats.final_total,
            "bm25_degraded": stats.bm25_error is not None,
            "dense_degraded": stats.dense_error is not None,
            "profile_id": hashlib.sha256(canonical_profile.encode()).hexdigest(),
            "profile": profile,
        }
        result_snapshot = [
            {
                "chunk_id": str(result.chunk.id),
                "rank": result.rank,
                "score": result.score,
                "source_name": result.chunk.metadata.source_file.name,
                "content_hash": result.chunk.content_hash,
                "heading_hierarchy": list(result.chunk.metadata.heading_hierarchy),
                "namespace": result.chunk.metadata.namespace,
                "language": result.chunk.metadata.language,
            }
            for result in results[:top_k]
        ]
        run_id = str(uuid4())
        # Every saver argument is materialized here, on the response path, so the
        # row reflects the search as it was answered even if the caller mutates
        # its lists before the background write runs (#2183).
        result_ids = [str(result.chunk.id) for result in results[:top_k]]
        result_scores = [result.score for result in results[:top_k]]
        embedding_snapshot = list(query_embedding)
        # Stamped here, not in the writer: history is ordered and filtered on
        # created_at, so a backlogged or retried write must still say when the
        # search actually ran. Stamps are second-precision and the listing
        # breaks ties on insertion id, so this pins chronology to the second —
        # two searches inside one second can still be listed in the order their
        # writes drained.
        created_at = datetime.now(UTC).isoformat(timespec="seconds")
        # ``save_search_observation`` is a duck-typed capability, not an ABC
        # method (see the probe above), so a backend may implement the
        # pre-#2183 signature. Passing an unknown keyword would TypeError
        # inside the background task and strand the run ID; such a backend
        # simply keeps stamping the write itself, as it did before.
        if project_context_root is not None and not _saver_takes_project_boundary(saver):
            logger.warning(
                "Skipping search observation: backend does not accept project_context_root"
            )
            return None

        extra_kwargs: dict[str, object] = (
            {"created_at": created_at} if _saver_takes_created_at(saver) else {}
        )
        if _saver_takes_project_boundary(saver):
            extra_kwargs["project_context_root"] = project_context_root
        if _saver_takes_effective_scope(saver):
            extra_kwargs["effective_scope"] = scope

        async def _persist() -> None:
            try:
                for attempt in range(_OBSERVATION_WRITE_ATTEMPTS):
                    try:
                        await saver(
                            query,
                            embedding_snapshot,
                            result_ids,
                            result_scores,
                            run_id=run_id,
                            observation=observation,
                            result_snapshot=result_snapshot,
                            **extra_kwargs,
                        )
                        return
                    except TransactionOwnedError:
                        # A busy writer, not a broken one (#2185): the owning
                        # task commits and the connection frees up. Off the
                        # response path there is no reason not to wait for it.
                        if attempt == _OBSERVATION_WRITE_ATTEMPTS - 1:
                            raise
                        await asyncio.sleep(_OBSERVATION_WRITE_RETRY_DELAY_S)
            except Exception:
                logger.warning(
                    "search observation persistence failed for run %s; the run ID "
                    "stays unresolvable",
                    run_id,
                    exc_info=True,
                )
            finally:
                self._pending_observations.pop(run_id, None)

        task = asyncio.create_task(_persist())
        task.add_done_callback(_bg_task_error_cb)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        self._pending_observations[run_id] = task
        return run_id

    async def flush_observation(self, run_id: str | None = None) -> None:
        """Wait for scheduled observation writes to settle (#2183).

        Readers that need the ``query_history`` row — feedback, run detail,
        history listings — call this first so a run ID handed out by a search in
        this process is never missing from its own follow-up. An unknown ``run_id``
        (already written, never scheduled, or failed) is a no-op, as is a flush
        with nothing pending; a failed write is logged by the writer, so this
        never raises.

        ``asyncio.wait`` rather than ``gather``: a cancelled feedback request must
        not cancel the persistence task and strand the ID it already advertised.

        Cross-instance caveat: the map is per-pipeline. After a component swap
        (``revert_to_stored``) the replacement cannot flush the retired
        pipeline's writes; those land when the old instance is closed and drained.
        """
        if run_id is None:
            tasks = set(self._pending_observations.values())
        else:
            pending = self._pending_observations.get(run_id)
            tasks = {pending} if pending is not None else set()
        if not tasks:
            return
        await asyncio.wait(tasks)

    @property
    def rerank_active(self) -> bool:
        """True when a reranker instance is wired and configured (server-side on).

        Hot reload keeps the pair consistent: the two always live on one
        ``_RerankerEntry`` generation, swapped atomically by
        :meth:`swap_reranker`.
        """
        return self._reranker is not None and self._rerank_config is not None

    @property
    def live_rerank_config(self) -> RerankConfig | None:
        """The config the reranker in use was installed with, ``None`` when none is in use.

        A record of what is live only for a pair installed together: the
        constructor and :meth:`swap_reranker`, which is how startup, the PATCH
        route and the config reload install one. The ``_reranker`` and
        ``_rerank_config`` setters replace one half and leave the other.
        """
        return self._rerank_config if self.rerank_active else None

    @property
    def llm_provider(self) -> LLMProvider | None:
        """The wired LLM provider (read-only).

        Read by the Quality Lab (#1802) to classify whether LLM query expansion
        makes replay nondeterministic — a config knob alone is not enough, since
        ``strategy="llm"`` with no provider wired never calls a model.
        """
        return self._llm_provider

    @property
    def storage(self) -> StorageBackend:
        """The storage backend this pipeline reads (read-only)."""
        return self._storage

    @property
    def _reranker(self) -> object | None:
        return self._rerank_entry.reranker

    @_reranker.setter
    def _reranker(self, value: object | None) -> None:
        # Direct assignment installs a fresh generation and abandons the old
        # one WITHOUT closing it (the assigner owns its lifecycle) — exactly
        # the pre-#1777 contract. Hot-reload paths must use swap_reranker.
        # getattr: the plain-attribute contract allowed assignment on a bare
        # instance (tests build one via __new__ to probe _cache_key).
        prev = getattr(self, "_rerank_entry", None)
        self._rerank_entry = _RerankerEntry(value, prev.config if prev else None)

    @property
    def _rerank_config(self) -> RerankConfig | None:
        return self._rerank_entry.config

    @_rerank_config.setter
    def _rerank_config(self, value: RerankConfig | None) -> None:
        # See the _reranker setter: fresh generation, old one abandoned unclosed.
        prev = getattr(self, "_rerank_entry", None)
        self._rerank_entry = _RerankerEntry(prev.reranker if prev else None, value)

    @contextlib.contextmanager
    def _lease_reranker(self) -> Iterator[tuple[object | None, RerankConfig | None]]:
        """Lease the current reranker generation for the duration of a search.

        Acquire/release are synchronous ops between awaits on one event
        loop, so a plain counter suffices — no lock. A generation retired
        by :meth:`swap_reranker` while leased is closed here, on its last
        release, as a background task so the unlucky last search doesn't
        pay the close latency (``close()`` gathers ``_bg_tasks``).
        """
        entry = self._rerank_entry
        entry.leases += 1
        try:
            yield entry.reranker, entry.config
        finally:
            entry.leases -= 1
            if entry.leases == 0 and entry in self._retired_rerank_entries:
                # Popping synchronously before scheduling is the once-only
                # latch: no other release (or close()) can see the entry.
                self._retired_rerank_entries.discard(entry)
                t = asyncio.create_task(close_reranker_safely(entry.reranker))
                t.add_done_callback(_bg_task_error_cb)
                self._bg_tasks.add(t)
                t.add_done_callback(self._bg_tasks.discard)

    async def swap_reranker(self, reranker: object | None, config: RerankConfig | None) -> None:
        """Atomically install a new (reranker, config) generation (#1777).

        The single hot-swap API for the web hot-reload and PATCH paths and
        ``mem_config``'s rerank toggle.
        Publishes the new pair before any await — a hanging close still
        leaves the pipeline on the new reranker. Closes the old instance
        immediately when no in-flight search leases it, waiting for that
        close up to ``_RETIRED_RERANKER_CLOSE_WAIT_S`` (#3102) — past it the
        close goes on in its tracked task and this returns; otherwise defers
        the close to the last lease release.

        Contract: ``reranker`` must be ``None`` or a fresh instance never
        previously installed. Re-installing the live instance early-returns
        below WITHOUT retiring the old generation, so its leases no longer
        guard the instance — a later swap would see zero leases on the new
        generation and close it out from under an in-flight search. All
        production call sites always pass a fresh ``create_reranker``
        product or ``None``; supporting identity re-install would take a
        per-instance (not per-generation) refcount.
        """
        old = self._rerank_entry
        self._rerank_entry = _RerankerEntry(reranker, config)
        if old.reranker is None or old.reranker is reranker:
            return
        if old.leases == 0:
            # The swap is committed once published, so cancelling the caller
            # must not abandon the retirement: the close runs as a tracked
            # task, which ``close()`` gathers if it is still running.
            # ``asyncio.wait`` cancels ``t`` neither on its timeout nor when
            # the caller is cancelled.
            t = asyncio.create_task(close_reranker_safely(old.reranker))
            t.add_done_callback(_bg_task_error_cb)
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)
            await asyncio.wait({t}, timeout=_RETIRED_RERANKER_CLOSE_WAIT_S)
            if not t.done():
                logger.warning(
                    "Retired reranker %s did not close within %.0f s (a timed-out "
                    "inference may still be running); the close continues in the "
                    "background",
                    type(old.reranker).__name__,
                    _RETIRED_RERANKER_CLOSE_WAIT_S,
                )
        else:
            self._retired_rerank_entries.add(old)

    def _cache_key(
        self,
        query: str,
        top_k: int,
        source_filter: str | None,
        tag_filter: str | None,
        namespace: str | list[str] | None,
        context_window: int | None = None,
        scope: str | list[str] | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        exclude_source_roots: tuple[Path, ...] = (),
        effective_rrf_weights: list[float] | tuple[float, ...] | None = None,
        apply_rerank: bool | None = None,
        rerank_cfg: RerankConfig | None = None,
    ) -> str:
        import hashlib

        ctx_win = self._resolve_context_window(context_window)
        # ``apply_rerank`` is the per-call effective decision and
        # ``rerank_cfg`` the config snapshot taken alongside it (#1766) —
        # ``search()`` passes both so the key never re-reads attributes a
        # concurrent hot reload may have swapped. Direct callers omitting
        # them fall back to the live server state. A bypassed call
        # (rerank=False) is byte-identical to a server-off call with the
        # same args, so both deliberately share the "off" slot.
        if apply_rerank is None:
            apply_rerank = self.rerank_active
        if rerank_cfg is None:
            rerank_cfg = self._rerank_config
        if apply_rerank and rerank_cfg is not None:
            rerank_signal = (
                f"on:{rerank_cfg.oversample}:{rerank_cfg.min_pool}:{rerank_cfg.max_pool}"
            )
        else:
            rerank_signal = "off"
        # ADR-0011: scope + project_context_root MUST participate in the cache
        # key. Two callers from different projects must not share a cache slot
        # — the always-on context-boundary fragment differs.
        scope_signal = f"{scope}|{project_context_root}"
        cache_rrf_weights = (
            tuple(effective_rrf_weights)
            if effective_rrf_weights is not None
            else tuple(self._config.rrf_weights)
        )
        exempt_code = bool(getattr(self._decay_config, "exempt_code_chunks", False))
        eb_cfg = self._entity_boost_config
        eb_enabled = bool(eb_cfg and getattr(eb_cfg, "enabled", False))
        eb_max = getattr(eb_cfg, "max_boost", 1.0) if eb_enabled else 1.0
        eb_min_conf = getattr(eb_cfg, "min_confidence", 0.0) if eb_enabled else 0.0
        eb_types = tuple(getattr(eb_cfg, "query_entity_types", ())) if eb_enabled else ()
        sym_enabled = bool(eb_cfg and getattr(eb_cfg, "symbol_boost_enabled", False))
        sym_max = getattr(eb_cfg, "symbol_max_boost", 1.0) if sym_enabled else 1.0
        # ``!r``: the string ``"['a,b']"`` is a comma list and the list
        # ``["a,b"]`` one literal name, and both print as ``['a,b']``.
        raw = (
            f"{query}|{top_k}|{source_filter}|{tag_filter}|{namespace!r}"
            f"|bm25={self._config.enable_bm25}:{self._config.bm25_candidates}"
            f"|dense={self._config.enable_dense}:{self._config.dense_candidates}"
            f"|rrf_k={self._config.rrf_k}|w={cache_rrf_weights}"
            f"|decay={self._decay_config.enabled}:{self._decay_config.half_life_days}:{exempt_code}"
            f"|eb={eb_enabled}:{eb_max}:{eb_min_conf}:{eb_types}|sym_eb={sym_enabled}:{sym_max}"
            f"|mmr={self._mmr_config.enabled}:{self._mmr_config.lambda_param}"
            f"|ctx_win={ctx_win}"
            f"|rerank={rerank_signal}"
            f"|scope={scope_signal}"
            f"|metadata={metadata_filter}"
            f"|exclude_roots={tuple(str(root) for root in exclude_source_roots)}"
        )
        return hashlib.md5(raw.encode()).hexdigest()

    def apply_config(self, config: Mem2MemConfig) -> None:
        """Use the ``search``, ``decay`` and ``mmr`` sections of a reloaded *config*.

        The pipeline shares these objects with the config, so a later in-place
        edit reaches it as well. Synchronous on purpose: the caller installs
        *config* and calls this with no await in between, so overlapping
        reloads cannot leave the two on different configs.

        ``rerank`` goes through :meth:`swap_reranker`, which guards the
        searches that still use the old one. The other sections keep their
        startup values: ``access``, ``importance`` and ``entity_boost`` take a
        restart by decision (see ``EntityBoostConfig``), and
        ``query_expansion`` depends on the LLM client built at startup.
        """
        self._config = config.search
        self._decay_config = config.decay
        self._mmr_config = config.mmr
        self._cache_ttl = config.search.cache_ttl
        self.invalidate_cache()

    def invalidate_cache(self) -> None:
        """Clear the search result TTL cache (call after data/config changes)."""
        self._cache_version += 1
        self._search_cache.clear()
        self._expansion_cache.clear()

    def _resolve_context_window(self, override: int | None) -> int:
        """Return the effective context window size (0 = disabled)."""
        if override is not None:
            return max(0, min(override, MAX_CONTEXT_WINDOW_CHUNKS))
        cfg = self._context_window_config
        if cfg and cfg.enabled:
            return max(0, min(cfg.window_size, MAX_CONTEXT_WINDOW_CHUNKS))
        return 0

    async def _session_summary_boost_sources(
        self,
        query: str,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        report_failure: Callable[[], None] | None = None,
        namespace_filter: NamespaceFilter | None = None,
        as_of_unix: int | None = None,
        exclude_source_roots: tuple[Path, ...] = (),
        any_word_kwargs: _AnyWordKwargs | None = None,
    ) -> set[str]:
        """Stage-1 enrichment lookup against ``archive:session:*``.

        Runs a small BM25 lookup against the session-summary namespace
        (top-k = ``expansion_lookup_top_k``) and, in one batched
        ``chunk_links`` walk over every hit above
        ``expansion_score_threshold``, follows links of type
        ``"summarizes"`` from the summary chunks back to the source
        chunks they summarized. The set of source files spanned by those
        chunks becomes the boost-sources list.

        ADR-0011 PR-D review: ``scope_filter`` / ``project_context_root``
        are threaded through so the rescue lookup honors the same
        always-on scope-context fragment as the primary retrieval.
        Without these, the new storage default ("no project context →
        user only") would silently exclude project_shared /
        project_local summaries from the rescue path even when the
        outer search is pinned to a project.

        A ``summarizes`` target only contributes its path when the search
        could have returned that target itself, judged in the statement that
        reads it: the caller's ``namespace_filter`` (the system-namespace
        exclusion on an unpinned search), the scope context, and source
        visibility (held or pending sources). The rescue legs already drop
        such a target, but its path would still pull in a visible chunk that
        shares it, flag that chunk ``via_session_summary`` and turn
        two-leg passthrough into three-list fusion — ranking driven by a
        link into rows the caller cannot see (#3108).

        Returns an empty set when the feature is disabled, the lookup
        fails, no summary scores above threshold, or no surviving
        ``summarizes`` link points at any source. The caller treats an
        empty set as "skip the rescue leg". A ``SearchDeadlineExceeded``
        from any of its three reads propagates instead.
        """
        cfg = self._session_summary_config
        if cfg is None or cfg.expansion_lookup_top_k <= 0:
            return set()

        archive_filter = NamespaceFilter(pattern="archive:session:*")
        effective_as_of = int(time.time()) if as_of_unix is None else as_of_unix
        summary_pushdown_kwargs, summary_pushed_as_of = _build_bm25_pushdown_kwargs(
            self._storage.bm25_search,
            as_of_unix=as_of_unix,
            exclude_source_roots=exclude_source_roots,
        )
        try:
            summary_hits = await self._storage.bm25_search(
                query,
                top_k=cfg.expansion_lookup_top_k,
                namespace_filter=archive_filter,
                # A store may hold no summary at all, and the caller did not
                # ask for this lookup.
                probe_namespace=True,
                scope_filter=scope_filter,
                project_context_root=project_context_root,
                **(any_word_kwargs or {}),
                **summary_pushdown_kwargs,
            )
        except SearchDeadlineExceeded:
            raise
        except Exception:
            _log_rescue_failure("summary_lookup", "session-summary lookup failed; skipping rescue")
            if report_failure is not None:
                report_failure()
            return set()

        if not summary_pushed_as_of and summary_hits:
            summary_hits = _apply_validity_filter(summary_hits, effective_as_of)
        if exclude_source_roots and summary_hits:
            summary_hits = _exclude_source_roots(summary_hits, exclude_source_roots)

        threshold = cfg.expansion_score_threshold
        candidate_summaries = [
            r
            for r in summary_hits
            if (r.raw_score if r.raw_score is not None else r.score) >= threshold
        ]
        if not candidate_summaries:
            return set()

        # Walk chunk_links(summarizes) for every above-threshold summary
        # in one batched query (#2184) to reach the original source
        # chunks, then collect their source_file paths. The batch is
        # all-or-nothing: a SQLite failure on the statement would fail
        # every summary identically, so per-summary isolation bought
        # nothing — on failure, log loudly and degrade to organic.
        try:
            links_by_source = await self._storage.get_chunks_shared_from_batch(
                [r.chunk.id for r in candidate_summaries], link_type="summarizes"
            )
        except SearchDeadlineExceeded:
            raise
        except Exception:
            _log_rescue_failure(
                "links_walk",
                "get_chunks_shared_from_batch failed for %d summaries",
                len(candidate_summaries),
            )
            if report_failure is not None:
                report_failure()
            return set()
        target_chunk_ids = list(
            dict.fromkeys(link.target_id for links in links_by_source.values() for link in links)
        )

        if not target_chunk_ids:
            return set()

        try:
            targets = await self._storage.recall_chunks(
                chunk_ids=target_chunk_ids,
                limit=len(target_chunk_ids),
                namespace_filter=namespace_filter,
                scope_filter=scope_filter,
                project_context_root=project_context_root,
            )
        except SearchDeadlineExceeded:
            raise
        except Exception:
            _log_rescue_failure("chunks_batch", "target hydration failed for rescue targets")
            if report_failure is not None:
                report_failure()
            return set()

        return {
            str(c.metadata.source_file)
            for c in targets
            if chunk_valid_at(c.metadata, effective_as_of)
        }

    async def _rescue_retrieval(
        self,
        query: str,
        query_embedding: list[float],
        top_k: int,
        boost_sources: set[str],
        use_bm25: bool,
        use_dense: bool,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        source_filter: str | None = None,
        exhaustive: bool = False,
        report_failure: Callable[[], None] | None = None,
        namespace_filter: NamespaceFilter | None = None,
        as_of_unix: int | None = None,
        exclude_source_roots: tuple[Path, ...] = (),
        any_word_kwargs: _AnyWordKwargs | None = None,
        deadline: float | None = None,
    ) -> list[SearchResult]:
        """Parallel BM25+dense retrieval restricted to boost_sources.

        ``deadline`` bounds both legs' read-connection waits; an expiry is raised
        after both legs have finished, never left running.

        The BM25 leg pushes the source restriction into storage SQL via
        the existing ``SearchMetadataFilter.source_exact`` field (#2184):
        no new storage parameter, and the FTS candidate selection stops
        fetching rows that would be discarded. When the outer
        ``metadata_filter`` already pins sources, the leg runs on the
        intersection (normalized on both sides) and returns nothing when
        that intersection is empty — an outer source pin disjoint from
        the boost set is a valid "no rescue", not a failure.

        The dense leg deliberately stays unrestricted + Python
        post-filtered: ``dense_search`` reacts to a selective metadata
        filter by adaptively escalating its inner KNN K up to a full
        vector-table scan, so pushing a sparse boost-source set into it
        would trade one bounded KNN for up to three escalating passes
        (Codex design review). Revisit with a rowid-restricted KNN.

        ``tags_any`` on the incoming filter needs no special handling on
        either leg: it survives the ``source_exact`` replace for BM25, and
        ``dense_search`` applies it after its own KNN pass for the same
        escalation reason described above (#2191).

        The leg is merged into RRF as a third input list, weighted by
        ``expansion_rescue_weight``.

        ADR-0011 PR-D review: scope context is threaded through so the
        rescue legs honor the same always-on scope filter the primary
        retrieval uses. The default ("no project context → user only")
        would otherwise drop project_shared / project_local rescue
        candidates whenever the outer search was pinned to a project.

        ``namespace_filter`` is the caller's, carried by both legs exactly as
        the organic legs carry it (#3108). Rescue only runs unpinned, so it is
        the system-namespace exclusion or ``None``; without it, a boost source
        whose rows sit in ``archive:*`` or ``agent-runtime:*`` surfaced them in
        a search that hides those namespaces. On the dense leg the exclusion is
        SQL inside the KNN pass, so a pool dominated by system rows can take
        the adaptive over-fetch's escalation, bounded as on the organic leg.
        """
        if not boost_sources:
            return []
        normalized_boost = {norm_path(Path(s)) for s in boost_sources}
        if metadata_filter is not None and metadata_filter.source_exact:
            outer_norm = {norm_path(Path(v)) for v in metadata_filter.source_exact}
            allowed_sources = outer_norm & normalized_boost
            if not allowed_sources:
                return []
        else:
            allowed_sources = normalized_boost
        base_filter = metadata_filter if metadata_filter is not None else SearchMetadataFilter()
        # Sorted for deterministic SQL params (replay stability); outer
        # chunk_type / created_* bounds survive the replace.
        bm25_filter = dataclass_replace(base_filter, source_exact=tuple(sorted(allowed_sources)))
        # Headroom for RRF and downstream validity/decay/MMR attrition.
        # Bounded by existing candidate caps.
        oversample = max(top_k, self._config.bm25_candidates)
        dense_metadata_kwargs: _MetadataKwargs = (
            {"metadata_filter": metadata_filter} if metadata_filter is not None else {}
        )
        rescue_deadline: _DeadlineKwargs = {"deadline": deadline} if deadline is not None else {}
        rescue_pushdown_kwargs, rescue_pushed_as_of = _build_bm25_pushdown_kwargs(
            self._storage.bm25_search,
            as_of_unix=as_of_unix,
            exclude_source_roots=exclude_source_roots,
        )

        async def _bm25_leg() -> list[SearchResult]:
            if not use_bm25:
                return []
            try:
                hits = await self._storage.bm25_search(
                    query,
                    top_k=oversample,
                    namespace_filter=namespace_filter,
                    scope_filter=scope_filter,
                    project_context_root=project_context_root,
                    metadata_filter=bm25_filter,
                    source_filter=source_filter,
                    **(any_word_kwargs or {}),
                    **rescue_pushdown_kwargs,
                    **rescue_deadline,
                )
            except SearchDeadlineExceeded:
                raise
            except Exception:
                _log_rescue_failure("bm25_leg", "rescue bm25 leg failed")
                if report_failure is not None:
                    report_failure()
                return []
            if not rescue_pushed_as_of and hits and as_of_unix is not None:
                hits = _apply_validity_filter(hits, as_of_unix)
            return hits

        async def _dense_leg() -> list[SearchResult]:
            if not use_dense or not query_embedding:
                return []
            try:
                hits = await self._storage.dense_search(
                    query_embedding,
                    top_k=oversample,
                    namespace_filter=namespace_filter,
                    scope_filter=scope_filter,
                    project_context_root=project_context_root,
                    source_filter=source_filter,
                    exhaustive=exhaustive,
                    probe_identity=embedder_identity(self._embedder),
                    **dense_metadata_kwargs,
                    **rescue_deadline,
                )
            except SearchDeadlineExceeded:
                raise
            except Exception:
                _log_rescue_failure("dense_leg", "rescue dense leg failed")
                if report_failure is not None:
                    report_failure()
                return []
            return [r for r in hits if str(r.chunk.metadata.source_file) in boost_sources]

        if deadline is None:
            bm25_rescue, dense_rescue = await asyncio.gather(_bm25_leg(), _dense_leg())
        else:
            # Both legs finish before an expiry propagates, so neither outlives the search.
            legs = await asyncio.gather(_bm25_leg(), _dense_leg(), return_exceptions=True)
            for leg in legs:
                if isinstance(leg, BaseException):
                    raise leg
            bm25_rescue, dense_rescue = legs  # type: ignore[assignment]

        # Merge the rescue leg's BM25 + dense candidates into a single
        # ranked list (keep best rank across the two legs) so we feed
        # one rescue list into the outer RRF rather than two — this
        # matches the RFC's "third input list" framing and avoids
        # over-weighting rescue when it dominates both legs.
        seen: dict[UUID, SearchResult] = {}
        for r in bm25_rescue + dense_rescue:
            existing = seen.get(r.chunk.id)
            if existing is None or r.score > existing.score:
                seen[r.chunk.id] = r
        return sorted(seen.values(), key=lambda r: r.score, reverse=True)[:oversample]

    async def _embed_query(self, query: str, deadline: SearchDeadline | None) -> list[float]:
        """The dense leg's query vector, under the search's budget when it has one.

        An embedder that declares ``supports_query_deadline`` (ONNX) checks the
        budget when its slice starts, so a slice still queued past it never runs;
        any other embedder is called exactly as without a budget, after a check.
        """
        if deadline is None:
            return await self._embedder.embed_query(query)
        if getattr(self._embedder, "supports_query_deadline", False) is True:
            # Only an embedder that says so takes the keyword; the protocol stays one-argument.
            embed_query = cast(Any, self._embedder).embed_query
            return await embed_query(query, deadline=deadline.at)
        deadline.check("embedding")
        return await self._embedder.embed_query(query)

    async def _expand_context(
        self,
        results: list[SearchResult],
        window: int,
        *,
        ns_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        as_of_unix: int | None = None,
        deadline: float | None = None,
    ) -> list[SearchResult]:
        """Attach ±window adjacent chunks to each result (one query group per file).

        Neighbours are taken from the file's true chunk order and then
        screened by :func:`memtomem.search.visibility.neighbor_visible`, so a
        hidden chunk shrinks the
        window rather than being replaced by a distant one — what is returned
        is always genuinely adjacent to the match. ``chunk_position`` and
        ``total_chunks_in_file``, by contrast, are counted over the visible
        chunks only: reporting the raw total would leak how many chunks the
        caller is not allowed to see.

        Storage fetches the neighbours and counts the visible rows around the
        anchor (#2237); reading the file into Python to slice it capped both
        at 10,000 chunks, past which a hit came back with no context and a
        total that understated its file. The counts arrive anchor-free, so the
        anchor is added to both here — see below.
        """
        if not results or window <= 0:
            return results

        system_prefixes = tuple(self._config.system_namespace_prefixes or ())

        def visible(chunk: Chunk) -> bool:
            return neighbor_visible(
                chunk,
                ns_filter=ns_filter,
                system_prefixes=system_prefixes,
                scope_filter=scope_filter,
                project_context_root=project_context_root,
                as_of_unix=as_of_unix,
            )

        by_source: dict[Path, list[UUID]] = {}
        for r in results:
            by_source.setdefault(r.chunk.metadata.source_file, []).append(r.chunk.id)

        windows: dict[UUID, ContextWindowRows | None] = {}
        for source_file, anchor_ids in by_source.items():
            windows.update(
                await self._storage.get_context_windows(
                    source_file,
                    anchor_ids,
                    window,
                    ns_filter=ns_filter,
                    system_prefixes=system_prefixes,
                    scope_filter=scope_filter,
                    project_context_root=project_context_root,
                    as_of_unix=as_of_unix,
                    hide_unavailable=True,
                    **({"deadline": deadline} if deadline is not None else {}),
                )
            )

        expanded: list[SearchResult] = []
        for r in results:
            rows = windows.get(r.chunk.id)
            if rows is None:
                expanded.append(r)
                continue

            before = [c for c in rows.before if visible(c)]
            after = [c for c in rows.after if visible(c)]
            # The anchor is part of the accounting set whether or not the
            # neighbour rules would hide it: it is being returned as the
            # match, so counting around it as if it were absent would report a
            # position that does not describe what the caller is reading. It
            # can genuinely be hidden — a re-index between retrieval and here
            # keeps the id but may change the metadata screened on, and a
            # hand-built result (tests, callers bypassing retrieval) never
            # passed the filters at all. Its ordinal still comes from the
            # visible chunks ahead of it rather than its raw position, which
            # would publish where it sits among the hidden ones.
            anchor_rank = rows.visible_before + 1
            visible_total = rows.visible_total_excluding_anchor + 1

            expanded.append(
                SearchResult(
                    chunk=r.chunk,
                    score=r.score,
                    rank=r.rank,
                    source=r.source,
                    context=ContextInfo(
                        window_before=tuple(before),
                        window_after=tuple(after),
                        chunk_position=anchor_rank,
                        total_chunks_in_file=visible_total,
                        context_tier_used="standard",
                    ),
                )
            )
        return expanded

    async def _filter_only_search(
        self,
        *,
        top_k: int | None,
        source_filter: str | None,
        tag_filter: str | None,
        namespace: str | list[str] | None,
        context_window: int | None,
        as_of_unix: int | None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        exclude_source_roots: tuple[Path, ...] = (),
        record: bool = True,
    ) -> tuple[list[SearchResult], RetrievalStats]:
        """Empty-query path (#750): enumerate by filter, skip retrievers.

        Tag and/or source filter become the primary selectors via
        ``recall_chunks``. Each candidate enters with ``score=1.0`` so
        the post-filter stages (validity → decay → access → importance)
        produce a meaningful order even without a keyword to rank by.
        MMR and the reranker are skipped — both need a query/embedding
        signal that doesn't exist in this mode.
        """
        import time

        top_k = self._config.default_top_k if top_k is None else top_k
        ns_filter = NamespaceFilter.parse(
            namespace,
            system_prefixes=tuple(self._config.system_namespace_prefixes),
        )

        # Over-sample so the validity stage can prune without starving
        # the response. ``top_k * 5`` mirrors the rerank-pool floor logic
        # used in the keyword path; floored at 100 for tiny ``top_k``.
        # Worst case ≈ 2500 candidates given the route's ``top_k <= 500``
        # cap, which is the same order as ``bm25_candidates``.
        #
        # On a popular tag (chunk count > candidate_limit) older highly
        # accessed/important chunks beyond this recency cutoff never reach
        # the boost stages — ``recall_chunks`` orders ``created_at DESC``,
        # so this is a "browse newest by tag" UX, not "rank everything by
        # importance". The keyword path doesn't have this floor because
        # BM25/dense pre-filter on relevance; here recency is the only
        # signal we have to cap on. Acceptable for the click-the-pill
        # workflow; revisit if a "show me old-but-important by tag" need
        # surfaces.
        #
        # Exclusions are applied after this bounded enumeration. A large set
        # of newer excluded sources can therefore consume the candidate
        # budget and leave fewer than ``top_k`` eligible results. Increasing
        # the storage query limit dynamically would require source-root
        # filtering in storage; keep this bounded behavior explicit for now.
        candidate_limit = max(top_k * 5, 100)
        chunks = await self._storage.recall_chunks(
            source_filter=source_filter,
            tag_filter=tag_filter,
            namespace_filter=ns_filter,
            scope_filter=scope_filter,
            project_context_root=project_context_root,
            limit=candidate_limit,
            metadata_filter=metadata_filter,
        )

        fused: list[SearchResult] = [
            SearchResult(chunk=c, score=1.0, rank=i + 1, source="recall")
            for i, c in enumerate(chunks)
        ]
        fused = _exclude_source_roots(fused, exclude_source_roots)
        # score_scale="none": there is no relevance scale — the filter is
        # the selector. Scores start at 1.0 and only the decay/access/
        # importance modifiers (when enabled) differentiate them, so there
        # is no relevance magnitude to gate on.
        stats = RetrievalStats(fused_total=len(fused), score_scale="none")

        effective_as_of = as_of_unix if as_of_unix is not None else int(time.time())
        if fused:
            fused = _apply_validity_filter(fused, effective_as_of)

        if self._decay_config.enabled and fused:
            from memtomem.search.decay import apply_score_decay

            # Pin decay to the validity instant so replay is time-stable (#1802).
            fused = apply_score_decay(
                fused,
                half_life_days=self._decay_config.half_life_days,
                now=datetime.fromtimestamp(effective_as_of, tz=UTC),
                exempt_code_chunks=bool(getattr(self._decay_config, "exempt_code_chunks", False)),
            )

        if self._access_config.enabled and fused:
            from memtomem.search.access import apply_access_boost

            access_chunk_ids = [r.chunk.id for r in fused]
            access_counts = await self._storage.get_access_counts(access_chunk_ids)
            fused = apply_access_boost(
                fused, access_counts, max_boost=self._access_config.max_boost
            )

        if self._importance_config and getattr(self._importance_config, "enabled", False) and fused:
            from memtomem.search.importance import apply_importance_boost

            chunk_ids_imp = [r.chunk.id for r in fused]
            imp_scores = await self._storage.get_importance_scores(chunk_ids_imp)
            fused = apply_importance_boost(
                fused,
                imp_scores,
                max_boost=getattr(self._importance_config, "max_boost", 1.5),
            )

        # Re-sort after boosts and trim to ``top_k``. Boost stages mutate
        # scores but preserve list order; the keyword path relies on the
        # reranker / RRF for final ordering, so this branch sorts here.
        fused.sort(key=lambda r: r.score, reverse=True)
        fused = fused[:top_k]

        ctx_win = self._resolve_context_window(context_window)
        if ctx_win > 0 and fused:
            fused = await self._expand_context(
                fused,
                ctx_win,
                ns_filter=ns_filter,
                scope_filter=scope_filter,
                project_context_root=project_context_root,
                as_of_unix=effective_as_of,
            )
            fused = _exclude_source_roots(fused, exclude_source_roots)

        stats.final_total = len(fused)

        # Skipped under ``record=False`` (#1802) — replay mutates no counters.
        if fused and record:

            async def _increment():
                await self._storage.increment_access([r.chunk.id for r in fused])

            t = asyncio.create_task(_increment())
            t.add_done_callback(_bg_task_error_cb)
            self._bg_tasks.add(t)
            t.add_done_callback(self._bg_tasks.discard)

        return fused, stats

    async def search(
        self,
        query: str,
        top_k: int | None = None,
        source_filter: str | None = None,
        tag_filter: str | None = None,
        namespace: str | list[str] | None = None,
        rrf_weights: list[float] | None = None,
        context_window: int | None = None,
        as_of_unix: int | None = None,
        scope: str | list[str] | None = None,
        project_context_root: Path | None = None,
        source_exact: list[str] | tuple[str, ...] | None = None,
        chunk_types: list[str] | tuple[str, ...] | None = None,
        created_from: datetime | None = None,
        created_before: datetime | None = None,
        exclude_source_roots: tuple[Path, ...] | None = None,
        rerank: bool | None = None,
        origin: SearchOrigin = "internal",
        record: bool = True,
        *,
        languages: list[str] | tuple[str, ...] | None = None,
        exhaustive: bool = False,
        deadline_ms: int | None = None,
    ) -> tuple[list[SearchResult], RetrievalStats]:
        # ``deadline_ms``: a processing budget for the ranked search (see
        # ``search/deadline.py``). It bounds the wait for a read connection,
        # caps the reranker timeout, and is checked at stage boundaries; it does
        # not bound the wait for a query embedding (an ONNX slice its worker
        # picks up after the budget has run out does not run). An expiry the
        # search detects raises ``SearchDeadlineExceeded``. ``None`` runs
        # exactly the search without it.
        #
        # Two independent axes (#1802, split by #2671).
        #
        # ``record``: the default (True) is the ordinary search. False is a
        # background read — it does not increment access counters, does not
        # persist a query-run observation (so ``stats.query_run_id`` stays
        # None), and bypasses the TTL result cache and the LLM-expansion
        # cache: it is never served a cached entry and never stores one. It
        # does not freeze those caches, though — a source-visibility change
        # seen by this call still invalidates them, as it does for any
        # search. Retrieval itself is the ordinary one, so a fan-out caller
        # on a large store keeps its dense leg.
        #
        # ``exhaustive``: deterministic dense selection for replay and
        # evaluation — every dense leg scans all embeddings so equal-distance
        # boundary rows are selected deterministically (see
        # ``dense_search(exhaustive=...)``), and is refused above the KNN cap.
        # Only valid with ``record=False``: the result-cache key does not
        # carry it, so a recorded exhaustive search would be served from, and
        # stored into, the ordinary search's slot. Pair it with an explicit
        # ``as_of_unix`` to pin validity + decay to a fixed instant for
        # byte-reproducible replays.
        #
        # ``rerank`` (#1766): None = follow server config; False = skip the
        # Stage 3b cross-encoder and collapse the candidate pool to top_k
        # (per-call fast path for latency-bounded callers); True = follow
        # config — it cannot force-enable when no reranker is wired, nor for
        # a query the configured model cannot read (``reranker/language.py``).
        # #750: tag/source-only branch — no keyword to rank by, so the
        # filter takes over as the primary selector. We enumerate via
        # ``recall_chunks`` and skip BM25/dense/expansion/rescue/rerank
        # entirely; post-filter stages (validity, decay, access,
        # importance, ctx-window) still apply so ranking reflects
        # recency × access × importance.

        if exhaustive and record:
            raise ValueError("exhaustive=True requires record=False")
        deadline = SearchDeadline.from_ms(deadline_ms)
        # Passed to storage reads and the embedder only when there is a budget,
        # so a search without one makes exactly the calls it made before.
        deadline_kwargs: _DeadlineKwargs = {"deadline": deadline.at} if deadline else {}
        from memtomem.storage.sqlite_helpers import sqlite_ascii_nocase

        scope_filter = ScopeFilter.parse(scope)
        metadata_candidate = SearchMetadataFilter(
            source_exact=tuple(sorted(set(source_exact or ()))),
            chunk_types=tuple(sorted(set(chunk_types or ()))),
            languages=tuple(
                sorted({sqlite_ascii_nocase(lang) for lang in (languages or ()) if lang})
            ),
            created_from=created_from,
            created_before=created_before,
        )
        metadata_filter: SearchMetadataFilter | None = metadata_candidate
        normalized_exclusion_roots = _normalize_source_roots(exclude_source_roots)
        if not any(
            (
                metadata_candidate.source_exact,
                metadata_candidate.chunk_types,
                metadata_candidate.languages,
                metadata_candidate.created_from,
                metadata_candidate.created_before,
            )
        ):
            metadata_filter = None
        required_tags = parse_tag_filter(tag_filter)
        query = (query or "").strip()
        if not query:
            if not (tag_filter or source_filter or metadata_filter):
                return [], RetrievalStats()
            return await self._filter_only_search(
                top_k=top_k,
                source_filter=source_filter,
                tag_filter=tag_filter,
                namespace=namespace,
                context_window=context_window,
                as_of_unix=as_of_unix,
                scope_filter=scope_filter,
                project_context_root=project_context_root,
                metadata_filter=metadata_filter,
                exclude_source_roots=normalized_exclusion_roots,
                record=record,
            )

        original_query = query
        top_k = self._config.default_top_k if top_k is None else top_k
        # ``is None`` — not falsy-or — so an explicitly passed ``[]`` means
        # "no weights supplied here" is false: it normalizes to the 1.0
        # defaults instead of silently re-reading config (#2092).
        # ``effective_weights`` is the normalized two-element pair the rest
        # of the body uses — cache key, persisted observation profile, and
        # fusion must all see the pair that actually ranked, not the raw
        # (possibly short) input.
        raw_weights = self._config.rrf_weights if rrf_weights is None else rrf_weights
        weights_pair = _coerce_weight_pair(raw_weights)
        if weights_pair is None:
            # Backstop for weights that bypassed the validated surfaces
            # (in-memory config mutation, LangGraph config_overrides, direct
            # pipeline callers): never raise mid-search — the caller cannot
            # fix a config-sourced value from here — warn once per pipeline
            # instance and rank with the neutral pair (#2094).
            if not self._warned_invalid_rrf_weights:
                self._warned_invalid_rrf_weights = True
                logger.warning(
                    "Ignoring invalid rrf_weights %r (weights must be finite, >= 0, "
                    "and not all zero); using [1.0, 1.0]. Fix search.rrf_weights in config.",
                    raw_weights,
                )
            weights_pair = (1.0, 1.0)
        bm25_weight, dense_weight = weights_pair
        effective_weights = [bm25_weight, dense_weight]
        started_at = time.perf_counter()

        # Lease the reranker generation for the whole ranked-search body
        # (#1777): hot reload retires (and eventually closes) these while a
        # search may be awaiting, so every rerank-dependent site below
        # (cache key, pool widening, Stage 3b) reads this one snapshot, and
        # the instance cannot be closed out from under the call.
        # The component generation is held over the same span (#2180) for the
        # same reason one level up: the dense leg awaits ``self._embedder``,
        # and ``revert_to_stored`` retires that embedder mid-search.
        with (
            self._generation.hold(),
            self._lease_reranker() as (reranker, rerank_cfg),
            bound_to_current_task(deadline),
        ):
            # An English-only model is not given a query in another script: the
            # call then runs exactly as with ``rerank=False``. Decided on the
            # caller's text, before query expansion adds stored tags to it.
            apply_rerank = (
                reranker is not None
                and rerank_cfg is not None
                and rerank is not False
                and reranker_reads_query(rerank_cfg, query)
            )
            check_deadline(deadline, "start")

            # Check TTL cache for identical queries
            # ``as_of_unix`` is intentionally excluded from ``cache_key`` and
            # bypasses the cache entirely when explicit. Default-path (None)
            # callers fall through to ``int(time.time())`` below and reuse
            # cached results within ``cache_ttl`` — accepting up-to-TTL
            # staleness near a date boundary, which the RFC's date-only
            # bounds already absorb.
            cache_key = self._cache_key(
                query,
                top_k,
                source_filter,
                tag_filter,
                namespace,
                context_window,
                scope=scope,
                project_context_root=project_context_root,
                metadata_filter=metadata_filter,
                exclude_source_roots=normalized_exclusion_roots,
                effective_rrf_weights=effective_weights,
                apply_rerank=apply_rerank,
                rerank_cfg=rerank_cfg,
            )
            version_at_start = self._cache_version
            ttl_snapshot = self._cache_ttl
            # CLI and MCP processes can hold a source while this process has
            # a warmed result cache. The persisted epoch makes that change
            # visible before a cached result can be served (#2498).
            visibility_epoch = (
                getattr(self._storage, "source_visibility_epoch", None)
                if hasattr(type(self._storage), "source_visibility_epoch")
                else None
            )
            if visibility_epoch is not None:
                current_epoch = await visibility_epoch()
                if (
                    self._source_visibility_epoch is not None
                    and current_epoch != self._source_visibility_epoch
                ):
                    self.invalidate_cache()
                    version_at_start = self._cache_version
                self._source_visibility_epoch = current_epoch
            # ``record=False`` bypasses the TTL result cache in both
            # directions: it is never served a cached result and never
            # replaces one, so this call leaves a concurrent interactive
            # search's entry as it found it (the visibility-epoch
            # invalidation just above is the one exception).
            # Pin one wall-clock instant before cache lookup and retrieval so
            # cache age, cited-path BM25 resolution, Stage β' validity
            # filtering, Stage 4 decay, and Stage 8 context expansion all refer
            # to the same instant and a slow search never extends cache TTL past
            # ``search_instant + ttl_snapshot``.
            search_instant = time.time()
            if record and as_of_unix is None and cache_key in self._search_cache:
                ts, ver, cached_results, cached_stats = self._search_cache[cache_key]
                # The storage can enter embedding-mismatch degraded mode at
                # runtime, when a vector write finds the stored policy moved
                # (#2620), and nothing invalidates this cache then. An entry
                # is served only while dense suppression is what it was when
                # the entry was stored (same expression as Stage 1), and while
                # the mismatch is still of the kind its notice was written for:
                # one that appeared under this process gets a restart notice,
                # and an entry from before that carries the reset one (#4444).
                mismatch_now = getattr(self._storage, "embedding_mismatch", None)
                suppressed_now = (
                    self._config.enable_dense
                    and dense_weight > 0
                    and isinstance(mismatch_now, dict)
                )
                changed_now = (
                    suppressed_now
                    and isinstance(mismatch_now, dict)
                    and bool(mismatch_now.get("changed_while_open"))
                )
                changed_then = bool((cached_stats.mismatch_detail or {}).get("changed_while_open"))
                if (
                    ver == self._cache_version
                    and search_instant - ts < ttl_snapshot
                    and cached_stats.dense_suppressed_mismatch == suppressed_now
                    and changed_then == changed_now
                ):
                    # Cache entries are internal snapshots. SearchResult embeds
                    # mutable Chunk/metadata objects, so handing the stored list
                    # out directly lets one caller poison every later hit.
                    results_for_return = deepcopy(cached_results)
                    run_stats = dataclass_replace(
                        cached_stats,
                        query_run_id=None,
                        cache_hit=True,
                        latency_ms=round((time.perf_counter() - started_at) * 1000, 3),
                        hidden_by_prefix=dict(cached_stats.hidden_by_prefix),
                        mismatch_detail=deepcopy(cached_stats.mismatch_detail),
                    )
                    check_deadline(deadline, "record")
                    run_stats.query_run_id = await self._record_ranked_search(
                        query=original_query,
                        query_embedding=[],
                        results=results_for_return,
                        stats=run_stats,
                        top_k=top_k,
                        origin=origin,
                        namespace=namespace,
                        scope=scope,
                        source_filter=source_filter,
                        tag_filter=tag_filter,
                        metadata_filter=metadata_filter,
                        as_of_unix=as_of_unix,
                        rrf_weights=effective_weights,
                        project_context_root=project_context_root,
                    )
                    return results_for_return, run_stats
                self._search_cache.pop(cache_key, None)

            effective_as_of = as_of_unix if as_of_unix is not None else int(search_instant)
            bm25_k = max(self._config.bm25_candidates, top_k)
            dense_k = max(self._config.dense_candidates, top_k)
            ns_filter = NamespaceFilter.parse(
                namespace,
                system_prefixes=tuple(self._config.system_namespace_prefixes),
            )

            # When the caller did not pin a namespace, count how many chunks sit
            # behind a system-namespace prefix (e.g. archive:*) so the tool layer
            # can hint "N hidden — pass namespace=... to include them". Gated on
            # the parsed filter rather than on the raw argument so the count
            # follows whatever the parser actually decided: every spelling that
            # lands on the default-hiding path, including the empty list
            # normalised in #2232, is counted. Exactly equivalent for the
            # ``None`` case this replaces, since ``exclude_prefixes`` is built
            # from ``system_namespace_prefixes`` and is empty when that is.
            hidden_system_ns = 0
            hidden_by_prefix: dict[str, int] = {}
            if ns_filter is not None and ns_filter.exclude_prefixes:
                try:
                    (
                        hidden_system_ns,
                        hidden_by_prefix,
                    ) = await self._storage.count_chunks_by_ns_prefix_detail(
                        list(ns_filter.exclude_prefixes),
                        boundary=(scope_filter, project_context_root),
                    )
                except SearchDeadlineExceeded:
                    raise
                except Exception:
                    logger.debug("count_chunks_by_ns_prefix failed; skipping hint", exc_info=True)
                    hidden_by_prefix = {}
                    hidden_system_ns = 0

            use_bm25 = self._config.enable_bm25
            # Never compare a query vector generated under the current policy
            # with stored vectors from another policy/model/dimension. BM25
            # remains available as the safe degraded path.
            mismatch = getattr(self._storage, "embedding_mismatch", None)
            # A zero RRF weight excludes the leg outright (#2092): the
            # retrieval is skipped, the passthrough branches below cannot
            # return its raw results, and the rescue sub-retrievals inherit
            # the same gate. ``dense_suppressed_mismatch`` requires a
            # positive dense weight too: a caller who weighted dense to
            # zero got exactly the search they asked for, and reporting it
            # as mismatch-degraded would make quality replay exclude a
            # healthy case.
            dense_suppressed_mismatch = (
                self._config.enable_dense and dense_weight > 0 and isinstance(mismatch, dict)
            )
            # Copy rather than alias: the caller renders this after the search
            # returns, by which point a concurrent reset may have cleared or
            # replaced the backend's live mismatch. Deep, because the payload
            # nests ``stored`` / ``configured`` sub-dicts — the cache
            # boundaries below copy it for the same reason ``hidden_by_prefix``
            # is copied there. No test can catch a shallow copy *here* while
            # ``embedding_mismatch`` builds a fresh dict on every access; the
            # depth is what keeps that an implementation detail of the backend
            # rather than something this line depends on.
            mismatch_detail = (
                deepcopy(mismatch)
                if dense_suppressed_mismatch and isinstance(mismatch, dict)
                else None
            )
            use_dense = self._config.enable_dense and not isinstance(mismatch, dict)
            use_bm25 = use_bm25 and bm25_weight > 0
            use_dense = use_dense and dense_weight > 0
            # ``tag_filter`` rides the metadata filter into the retrievers so
            # tagged chunks are selected *before* the ranking cap instead of
            # being trimmed out of a pool they never entered (#2191). The
            # request filter stays separate from this retrieval filter: the
            # cache key and the recorded observation must keep describing what
            # the caller asked for, or a tag-only search would report
            # ``has_metadata_filter`` (#2191 design review).
            retrieval_metadata_filter = metadata_filter
            if required_tags:
                retrieval_metadata_filter = dataclass_replace(
                    metadata_filter if metadata_filter is not None else SearchMetadataFilter(),
                    tags_any=required_tags,
                )
            metadata_kwargs: _MetadataKwargs = (
                {"metadata_filter": retrieval_metadata_filter}
                if retrieval_metadata_filter is not None
                else {}
            )

            # ``use_bm25 or use_dense`` guards the auxiliary retrieval
            # stages below (expansion, session-summary rescue): with every
            # leg gated off (both retrievers config-disabled; #2094's
            # backstop keeps weights from producing this state) their
            # BM25/dense side lookups must not run either (#2092 re-review).
            any_leg_active = use_bm25 or use_dense

            # Stage 0: Query expansion
            check_deadline(deadline, "expansion")
            expansion_failed = False
            if (
                any_leg_active
                and self._expansion_config
                and getattr(self._expansion_config, "enabled", False)
            ):
                from memtomem.search.expansion import (
                    expand_query_headings,
                    expand_query_llm,
                    expand_query_tags,
                )

                strategy = getattr(self._expansion_config, "strategy", "tags")
                max_terms = getattr(self._expansion_config, "max_terms", 3)

                # Quality Lab (#1802): any expansion helper that catches an error
                # and falls back to the un-expanded query trips this flag, so a
                # replay can mark the case degraded. ``report_failure`` is a
                # no-op-by-default out-param on the helpers — passing it changes
                # nothing about their fallback behavior.
                def _mark_expansion_failed() -> None:
                    nonlocal expansion_failed
                    expansion_failed = True

                if strategy in ("tags", "both"):
                    query = await expand_query_tags(
                        query,
                        self._storage,
                        max_terms,
                        project_context_root=project_context_root,
                        scope_filter=scope_filter,
                        namespace_filter=ns_filter,
                        report_failure=_mark_expansion_failed,
                    )
                if strategy in ("headings", "both"):
                    # ADR-0011 PR-D round 11: thread the outer search's
                    # project context onto the heading-expansion's dense
                    # probe so it samples from the same scope set the
                    # primary retrieval is pinned to. ``exhaustive`` carries
                    # the caller's deterministic-dense mode into this leg too.
                    query = await expand_query_headings(
                        query,
                        self._storage,
                        self._embedder,
                        max_terms,
                        project_context_root=project_context_root,
                        scope_filter=scope_filter,
                        namespace_filter=ns_filter,
                        exhaustive=exhaustive,
                        report_failure=_mark_expansion_failed,
                        **deadline_kwargs,
                    )
                if strategy == "llm":
                    # ``record=False`` neither reads nor fills the expansion
                    # cache, so it cannot depend on a prior call's expansion
                    # nor leave one behind.
                    cached_expansion = self._expansion_cache.get(query) if record else None
                    if cached_expansion is not None:
                        query = cached_expansion
                    elif self._llm_provider is not None:
                        try:
                            original = query
                            query = await expand_query_llm(
                                query,
                                self._llm_provider,
                                max_terms,  # type: ignore[arg-type]
                            )
                            if record:
                                if len(self._expansion_cache) >= _EXPANSION_CACHE_MAX:
                                    self._expansion_cache.clear()
                                self._expansion_cache[original] = query
                        except Exception:
                            logger.warning(
                                "LLM query expansion failed, using original query",
                                exc_info=True,
                            )
                            expansion_failed = True

            # Stage 1 + 2: run enabled retrievers concurrently
            bm25_results: list[SearchResult] = []
            dense_results: list[SearchResult] = []
            query_embedding: list[float] = []
            bm25_error: str | None = None

            check_deadline(deadline, "retrieval")
            dense_error: str | None = None
            dense_error_code: str | None = None
            bm25_task: asyncio.Task[list[SearchResult]] | None = None
            bm25_pushdown_kwargs, bm25_pushed_as_of = (
                _build_bm25_pushdown_kwargs(
                    self._storage.bm25_search,
                    as_of_unix=effective_as_of,
                    exclude_source_roots=normalized_exclusion_roots,
                )
                if use_bm25
                else ({}, True)
            )
            # ``use_dense`` is also True for a store without vectors, whose
            # dense search returns nothing. Decided once, from the query as the
            # caller wrote it: expansion can move its question mark. A dense
            # search that fails below keeps the all-words order, since changing
            # it would take a second full BM25 query on an error path.
            dense_runs = use_dense and getattr(self._storage, "dense_enabled", True) is not False
            any_word_kwargs: _AnyWordKwargs = (
                {"any_word": True}
                if not dense_runs
                and is_question(original_query)
                and _bm25_accepts_any_word(self._storage.bm25_search)
                else {}
            )
            try:
                if use_bm25:
                    bm25_task = asyncio.create_task(
                        self._storage.bm25_search(
                            query,
                            top_k=bm25_k,
                            namespace_filter=ns_filter,
                            scope_filter=scope_filter,
                            project_context_root=project_context_root,
                            source_filter=source_filter,
                            **any_word_kwargs,
                            **metadata_kwargs,
                            **bm25_pushdown_kwargs,
                            **deadline_kwargs,
                        )
                    )
                if use_dense:
                    try:
                        query_embedding = await self._embed_query(query, deadline)
                        check_deadline(deadline, "dense retrieval")
                        dense_results = await self._storage.dense_search(
                            query_embedding,
                            top_k=dense_k,
                            namespace_filter=ns_filter,
                            scope_filter=scope_filter,
                            project_context_root=project_context_root,
                            source_filter=source_filter,
                            exhaustive=exhaustive,
                            probe_identity=embedder_identity(self._embedder),
                            **metadata_kwargs,
                            **deadline_kwargs,
                        )
                    except SearchDeadlineExceeded:
                        raise
                    except StaleQueryEmbeddingError as exc:
                        # The mismatch above is the one this backend recorded;
                        # this one was found by the search itself (#4439). From
                        # here on the query is in the same suppressed state.
                        logger.warning("Dense search suppressed: %s", exc)
                        dense_suppressed_mismatch = True
                        mismatch_detail = exc.mismatch
                        use_dense = False
                        any_leg_active = use_bm25
                    except Exception as exc:
                        logger.warning("Dense search unavailable: %s", exc)
                        dense_results = []
                        dense_error = _leg_error_text(exc)
                        if isinstance(exc, ExhaustiveDenseSearchLimitError):
                            dense_error_code = "dense_exhaustive_limit"
                if bm25_task is not None:
                    try:
                        bm25_results = await bm25_task
                    except SearchDeadlineExceeded:
                        raise
                    except Exception as exc:
                        logger.warning("BM25 search failed: %s", exc)
                        bm25_results = []
                        bm25_error = _leg_error_text(exc)
            finally:
                # Done on every ordinary run. Left pending only when the dense
                # leg raised past its handler (an expiry) or this search was
                # cancelled: the task is cancelled and awaited so it never
                # outlives the generation hold it was started under.
                if bm25_task is not None and not bm25_task.done():
                    await _settle_task(bm25_task)
                elif bm25_task is not None and not bm25_task.cancelled():
                    bm25_task.exception()  # retrieved, so a failure here is never "lost"

            if not bm25_pushed_as_of and bm25_results:
                bm25_results = _apply_validity_filter(bm25_results, effective_as_of)
            bm25_results = _exclude_source_roots(bm25_results, normalized_exclusion_roots)
            dense_results = _exclude_source_roots(dense_results, normalized_exclusion_roots)

            # Candidate counts describe the eligible inputs entering fusion, not
            # the raw retriever hit counts. This keeps compose telemetry aligned
            # with the pool that can actually surface after source exclusion.
            stats = RetrievalStats(
                bm25_candidates=len(bm25_results),
                dense_candidates=len(dense_results),
                bm25_error=bm25_error,
                dense_error=dense_error,
                dense_error_code=dense_error_code,
                hidden_system_ns=hidden_system_ns,
                hidden_by_prefix=hidden_by_prefix,
                rerank_applied=apply_rerank,
                expansion_failed=expansion_failed,
                dense_suppressed_mismatch=dense_suppressed_mismatch,
                mismatch_detail=mismatch_detail,
            )

            # Stage 1 enrichment (RFC P1 Phase C): session-summary rescue.
            # When an above-threshold past-session summary's chunk_links
            # point at source files relevant to this query, run a parallel
            # BM25+dense retrieval restricted to those files and merge the
            # result as a third RRF input. This brings past-session chunks
            # into ranking contention without changing the retrieval
            # primitives' signatures — the restriction rides the existing
            # ``SearchMetadataFilter`` parameter, keeping ``bm25_search`` /
            # ``dense_search`` archive-agnostic. (Pure post-fusion score
            # multiplier was rejected: it can only re-rank candidates that
            # already surfaced organically; "ranking contention" requires
            # injection.)
            rescue_results: list[SearchResult] = []
            rescue_chunk_ids: set[UUID] = set()
            # "Named no namespace" is read off the parsed filter, not the raw
            # argument: an empty list is normalised to the default path
            # (#2232), and gating on ``namespace is None`` here would leave it
            # skipping rescue while omission enables it. An exclude-prefixes
            # filter carries no caller intent, so it does not suppress rescue.
            ns_unpinned = ns_filter is None or not (ns_filter.namespaces or ns_filter.pattern)
            if (
                any_leg_active
                and ns_unpinned
                and self._session_summary_config is not None
                and self._session_summary_config.expansion_lookup_top_k > 0
            ):
                # Quality Lab (#1802): any rescue sub-step that catches an error
                # and returns an empty contribution trips this, so a replay marks
                # the case degraded. Pure telemetry — the rescue leg's existing
                # degrade-to-two-leg-fusion behavior is unchanged.
                def _mark_rescue_failed() -> None:
                    stats.rescue_failed = True

                check_deadline(deadline, "rescue")
                try:
                    boost_sources = await self._session_summary_boost_sources(
                        query,
                        scope_filter=scope_filter,
                        project_context_root=project_context_root,
                        report_failure=_mark_rescue_failed,
                        namespace_filter=ns_filter,
                        as_of_unix=effective_as_of,
                        exclude_source_roots=normalized_exclusion_roots,
                        any_word_kwargs=any_word_kwargs,
                    )
                    if boost_sources:
                        rescue_results = await self._rescue_retrieval(
                            query,
                            query_embedding,
                            top_k=top_k,
                            boost_sources=boost_sources,
                            use_bm25=use_bm25,
                            use_dense=use_dense,
                            scope_filter=scope_filter,
                            project_context_root=project_context_root,
                            metadata_filter=retrieval_metadata_filter,
                            source_filter=source_filter,
                            exhaustive=exhaustive,
                            report_failure=_mark_rescue_failed,
                            namespace_filter=ns_filter,
                            as_of_unix=effective_as_of,
                            exclude_source_roots=normalized_exclusion_roots,
                            any_word_kwargs=any_word_kwargs,
                            **deadline_kwargs,
                        )
                        rescue_chunk_ids = {r.chunk.id for r in rescue_results}
                except SearchDeadlineExceeded:
                    raise
                except Exception:
                    _log_rescue_failure("rescue_wiring", "session-summary rescue leg failed")
                    stats.rescue_failed = True

            # Stage 3: fusion (or single-retriever passthrough)
            check_deadline(deadline, "fusion")
            # When reranking is active, widen the candidate pool so the
            # cross-encoder can rescue items RRF ranked just outside top_k.
            # pool = clamp(oversample * top_k, [min_pool, max_pool]), never
            # below top_k: the reranker returns at most what it is given, so
            # a pool smaller than the request silently shortens the response
            # (top_k > max_pool, or oversample < 1). ``max_pool`` therefore
            # bounds the oversampling, not the response size. Collapses to
            # top_k when reranking is disabled or bypassed per-call
            # (rerank=False, #1766) so single-retriever passthrough size is
            # unchanged — the widening exists only to feed the reranker.
            if apply_rerank and rerank_cfg is not None:
                rerank_pool = max(
                    top_k,
                    rerank_cfg.min_pool,
                    min(rerank_cfg.max_pool, int(rerank_cfg.oversample * top_k)),
                )
            else:
                rerank_pool = top_k

            # Mark rescue-leg results so fusion can OR-propagate the flag.
            if rescue_results:
                rescue_results = _exclude_source_roots(rescue_results, normalized_exclusion_roots)
                rescue_results = [
                    dataclass_replace(r, via_session_summary=True) for r in rescue_results
                ]

            # Single source for the rescue leg's RRF weight — the fallback is
            # effectively unreachable (rescue only fires when the config is
            # wired) but keeps the three fusion branches total.
            rescue_w = (
                self._session_summary_config.expansion_rescue_weight
                if self._session_summary_config is not None
                else _DEFAULT_RESCUE_WEIGHT
            )

            if use_bm25 and use_dense:
                fusion_lists = [bm25_results, dense_results]
                fusion_weights = [bm25_weight, dense_weight]
                fusion_labels = ["bm25", "dense"]
                if rescue_results:
                    fusion_lists.append(rescue_results)
                    fusion_weights.append(rescue_w)
                    fusion_labels.append("session_rescue")
                fused = reciprocal_rank_fusion(
                    fusion_lists,
                    k=self._config.rrf_k,
                    top_k=rerank_pool,
                    weights=fusion_weights,
                    list_labels=fusion_labels,
                )
                stats.score_scale = "rrf"
            elif use_bm25:
                if rescue_results:
                    fused = reciprocal_rank_fusion(
                        [bm25_results, rescue_results],
                        k=self._config.rrf_k,
                        top_k=rerank_pool,
                        weights=[bm25_weight, rescue_w],
                        list_labels=["bm25", "session_rescue"],
                    )
                    stats.score_scale = "rrf"
                else:
                    # Passthrough keeps raw retriever scores — a distinct
                    # scale (#1767): Okapi BM25 is unbounded positive, far
                    # outside the RRF ceiling.
                    fused = bm25_results[:rerank_pool]
                    stats.score_scale = "bm25"
            elif use_dense:
                if rescue_results:
                    fused = reciprocal_rank_fusion(
                        [dense_results, rescue_results],
                        k=self._config.rrf_k,
                        top_k=rerank_pool,
                        weights=[dense_weight, rescue_w],
                        list_labels=["dense", "session_rescue"],
                    )
                    stats.score_scale = "rrf"
                else:
                    fused = dense_results[:rerank_pool]
                    stats.score_scale = "dense"
            else:
                fused = []
            stats.fused_total = len(fused)

            # Stage 3b: Cross-encoder reranking (skipped when bypassed per-call
            # via rerank=False, #1766). ``apply_rerank`` already implies the
            # reranker pair is non-None; restating both here is for type
            # narrowing, mirroring the cache-key and pool-widening sites.
            if apply_rerank and reranker is not None and rerank_cfg is not None and fused:
                check_deadline(deadline, "rerank")
                # A budget shorter than the reranker's own timeout bounds the
                # wait instead; its expiry is the budget's, not a reranker
                # timeout, so it raises rather than degrading to fused order.
                rerank_timeout = rerank_cfg.timeout_s
                budget_bounds_rerank = (
                    deadline is not None and deadline.remaining() < rerank_timeout
                )
                if deadline is not None and budget_bounds_rerank:
                    rerank_timeout = max(0.0, deadline.remaining())
                try:
                    # The only wall-clock bound on this await: a hung provider
                    # (wedged ONNX session, stuck connection) otherwise hangs
                    # the whole search. Timeout degrades to the fused order
                    # through the same except arm as a provider error.
                    fused = await asyncio.wait_for(
                        reranker.rerank(query, fused, top_k=top_k),
                        timeout=rerank_timeout,
                    )
                except TimeoutError:
                    if deadline is not None and budget_bounds_rerank:
                        raise deadline.exceeded("rerank") from None
                    logger.warning(
                        "Reranking timed out after %.1fs, using original order",
                        rerank_cfg.timeout_s,
                    )
                    fused = fused[:top_k]
                except SearchDeadlineExceeded:
                    raise
                except Exception as exc:
                    logger.warning("Reranking failed, using original order: %s", exc)
                    # Fallback must still honor the caller's response size —
                    # fused is at rerank_pool (e.g. 20) right now, not top_k.
                    fused = fused[:top_k]
                else:
                    # Providers also fall back silently (returning the input
                    # unchanged) on their own errors, so the decision flag
                    # alone can't label the scale — only a list the reranker
                    # actually re-scored (every item re-stamped "reranked")
                    # switches it (#1767).
                    if fused and all(r.source == "reranked" for r in fused):
                        stats.score_scale = "rerank"
                        stats.reranker_model = rerank_cfg.model

            # Stage 3c: defensive source filter. Both retrievers already apply
            # the canonical matcher: BM25 in SQL before its LIMIT, so selective
            # sources cannot be crowded out of its candidate pool, and
            # ``dense_search`` in Python over its bounded KNN pool, so a match
            # outside that pool is not seen. Retain this boundary check for
            # alternate StorageBackend implementations.
            if source_filter:
                fused = [
                    r
                    for r in fused
                    if match_source_filter(source_filter, str(r.chunk.metadata.source_file))
                ]

            # No tag filter here: ``tag_filter`` is enforced at the retrievers
            # (SQL for BM25, post-KNN inside ``dense_search``) so a rare tag
            # can reach the ranked pool at all (#2191).
            if metadata_filter is not None:
                allowed_exact = (
                    {norm_path(Path(value)) for value in metadata_filter.source_exact}
                    if metadata_filter.source_exact
                    else None
                )
                fused = [
                    r
                    for r in fused
                    if _matches_metadata(r, metadata_filter, allowed_sources=allowed_exact)
                ]

            # Stage β': temporal-validity filter (RFC §Pipeline integration).
            # AND-combined with the source filter via sequential application —
            # a chunk must pass both to survive. Default ``as_of`` is the
            # current wall-clock pinned at ``effective_as_of`` above; explicit
            # values bypass the result cache so historical queries don't poison
            # default-path cache slots.
            if fused:
                fused = _apply_validity_filter(fused, effective_as_of)

            # Stage 4: Time decay (re-score older chunks lower)
            if self._decay_config.enabled and fused:
                from memtomem.search.decay import apply_score_decay

                # Pin decay to the same instant as validity (#1802): otherwise
                # ``apply_score_decay`` defaults to wall clock and a replay with
                # an explicit ``as_of_unix`` would still drift with real time.
                fused = apply_score_decay(
                    deepcopy(fused),
                    half_life_days=self._decay_config.half_life_days,
                    now=datetime.fromtimestamp(effective_as_of, tz=UTC),
                    exempt_code_chunks=bool(
                        getattr(self._decay_config, "exempt_code_chunks", False)
                    ),
                )

            # Stage 6: Access-frequency boost
            check_deadline(deadline, "boosts")
            if self._access_config.enabled and fused:
                from memtomem.search.access import apply_access_boost

                access_chunk_ids = [r.chunk.id for r in fused]
                access_counts = await self._storage.get_access_counts(access_chunk_ids)
                fused = apply_access_boost(
                    fused, access_counts, max_boost=self._access_config.max_boost
                )

            # Stage 7: Importance boost
            if (
                self._importance_config
                and getattr(self._importance_config, "enabled", False)
                and fused
            ):
                from memtomem.search.importance import apply_importance_boost

                chunk_ids_imp = [r.chunk.id for r in fused]
                imp_scores = await self._storage.get_importance_scores(chunk_ids_imp)
                fused = apply_importance_boost(
                    fused,
                    imp_scores,
                    max_boost=getattr(self._importance_config, "max_boost", 1.5),
                )

            # Stage 7b: Entity-match and opt-in code-symbol boost
            if self._entity_boost_config and fused:
                if getattr(self._entity_boost_config, "enabled", False):
                    from memtomem.search.entity_boost import (
                        apply_entity_boost,
                        extract_query_entities,
                    )

                    entity_keys = extract_query_entities(
                        query,
                        getattr(
                            self._entity_boost_config,
                            "query_entity_types",
                            ("technology", "person", "date"),
                        ),
                    )
                    # No entities in the query → no signal. Skip before touching
                    # storage rather than issuing a query that can only match
                    # nothing.
                    if entity_keys:
                        entity_matches = await self._storage.get_matching_entities(
                            [str(r.chunk.id) for r in fused],
                            entity_keys,
                            min_confidence=getattr(
                                self._entity_boost_config, "min_confidence", 0.0
                            ),
                        )
                        if entity_matches:
                            fused = apply_entity_boost(
                                fused,
                                entity_matches,
                                len(entity_keys),
                                max_boost=getattr(self._entity_boost_config, "max_boost", 1.5),
                            )

                if getattr(self._entity_boost_config, "symbol_boost_enabled", False):
                    from memtomem.search.entity_boost import (
                        apply_symbol_boost,
                        extract_query_code_symbols,
                    )

                    query_symbols = extract_query_code_symbols(query)
                    if query_symbols:
                        fused = apply_symbol_boost(
                            fused,
                            query_symbols,
                            max_boost=getattr(self._entity_boost_config, "symbol_max_boost", 1.35),
                        )

            # Stage 7c: MMR diversity re-ranking. Last of the ranking stages:
            # decay and every boost re-sort by score, so a boost running after
            # MMR would put its diversified order back into score order. Here
            # MMR's relevance term sees the final boosted scores and nothing
            # downstream re-sorts.
            if self._mmr_config.enabled and not self._config.enable_dense:
                # #1619: without dense retrieval there are no vectors to
                # diversify over, so an explicitly enabled MMR silently did
                # nothing. Say so once per process (INFO — it's a config
                # mismatch, not a runtime failure); mem_status carries the
                # same fact as a persistent `mmr_disabled_no_dense` warning.
                # Gated on the *config*, not ``use_dense``: a per-call zero
                # dense weight (#2092) or a mismatch suppression also skips
                # MMR below, but the message's claims (enable_dense=False,
                # matching mem_status warning) are only true config-side.
                _log_mmr_no_dense_once()
            if self._mmr_config.enabled and fused and use_dense:
                from memtomem.search.mmr import apply_mmr

                chunk_ids = [str(r.chunk.id) for r in fused]
                emb_dict_raw = await self._storage.get_embeddings_for_chunks(chunk_ids)
                if emb_dict_raw:
                    from uuid import UUID

                    emb_dict = {UUID(k): v for k, v in emb_dict_raw.items()}
                    fused = apply_mmr(fused, emb_dict, lambda_param=self._mmr_config.lambda_param)

            # Stage 8: Context window expansion (post-scoring, does not affect
            # ranking). Neighbours inherit the visibility filters — system
            # namespaces, the ADR-0011 project boundary, temporal validity —
            # but not the selection filters (chunk types, tags, created-date
            # bounds), which say what the caller searched for rather than what
            # they may see. See ``_neighbor_visible``.
            ctx_win = self._resolve_context_window(context_window)
            if ctx_win > 0 and fused:
                check_deadline(deadline, "context")
                fused = await self._expand_context(
                    fused,
                    ctx_win,
                    ns_filter=ns_filter,
                    scope_filter=scope_filter,
                    project_context_root=project_context_root,
                    as_of_unix=effective_as_of,
                    **deadline_kwargs,
                )
                fused = _exclude_source_roots(fused, normalized_exclusion_roots)
                if metadata_filter is not None and metadata_filter.source_exact:
                    # Context neighbors belong to the selected source but may have
                    # a different chunk type or timestamp. Keep that surrounding
                    # context while preserving the exact-source boundary.
                    allowed_sources = {
                        norm_path(Path(value)) for value in metadata_filter.source_exact
                    }
                    fused = [
                        r
                        for r in fused
                        if norm_path(r.chunk.metadata.source_file) in allowed_sources
                    ]

            # Re-stamp ``via_session_summary`` for any chunk that came in
            # via the rescue leg. Downstream stages (decay, MMR, access,
            # importance, entity-match, reranker, context expansion) construct fresh
            # ``SearchResult`` instances with default field values and so
            # silently drop the flag — restoring here at the boundary keeps
            # propagation a single-source-of-truth concern of the pipeline
            # rather than leaking the obligation into every stage.
            if rescue_chunk_ids:
                fused = [
                    dataclass_replace(r, via_session_summary=True)
                    if r.chunk.id in rescue_chunk_ids
                    else r
                    for r in fused
                ]

            stats.final_total = len(fused)
            # Nothing is recorded for a search that ran out of budget.
            check_deadline(deadline, "record")

            # Increment access counts for returned results (fire-and-forget).
            # Skipped under ``record=False`` (#1802): replay must not mutate the
            # counters that feed the access/importance boosts, or a later
            # baseline-vs-candidate comparison would drift.
            if fused and record:

                async def _increment():
                    await self._storage.increment_access([r.chunk.id for r in fused])

                t = asyncio.create_task(_increment())
                t.add_done_callback(_bg_task_error_cb)
                self._bg_tasks.add(t)
                t.add_done_callback(self._bg_tasks.discard)

            stats.latency_ms = round((time.perf_counter() - started_at) * 1000, 3)
            # Replay persists no observation, so no run id is minted.
            stats.query_run_id = (
                await self._record_ranked_search(
                    query=original_query,
                    query_embedding=query_embedding if use_dense else [],
                    results=fused,
                    stats=stats,
                    top_k=top_k,
                    origin=origin,
                    namespace=namespace,
                    scope=scope,
                    source_filter=source_filter,
                    tag_filter=tag_filter,
                    metadata_filter=metadata_filter,
                    as_of_unix=as_of_unix,
                    rrf_weights=effective_weights,
                    project_context_root=project_context_root,
                )
                if record
                else None
            )

            # Store in TTL cache only if version hasn't changed during search
            # and the pinned pre-retrieval instant is still within ttl_snapshot.
            # Skip the write when ``as_of_unix`` was explicit so that a
            # historical-query result never overwrites the default-path slot
            # (next default caller would otherwise be served a past-snapshot
            # filtering of the same query).
            if (
                record
                and as_of_unix is None
                and self._cache_version == version_at_start
                and ttl_snapshot > 0
                and time.time() - search_instant < ttl_snapshot
            ):
                # ``dataclass_replace`` is shallow: without the copy the cached
                # entry and the stats just handed to the caller would share one
                # ``hidden_by_prefix`` dict, and a caller mutating it would edit
                # every later cache hit's hint. ``mismatch_detail`` carries the
                # same hazard through its nested ``stored`` / ``configured``
                # dicts, so it is deep-copied rather than re-wrapped.
                cache_stats = dataclass_replace(
                    stats,
                    query_run_id=None,
                    cache_hit=False,
                    latency_ms=None,
                    hidden_by_prefix=dict(stats.hidden_by_prefix),
                    mismatch_detail=deepcopy(stats.mismatch_detail),
                )
                self._search_cache[cache_key] = (
                    search_instant,
                    version_at_start,
                    fused,
                    cache_stats,
                )
                # Evict old entries (keep max 50)
                if len(self._search_cache) > 50:
                    try:
                        oldest_key = min(self._search_cache, key=lambda k: self._search_cache[k][0])
                        self._search_cache.pop(oldest_key, None)
                    except ValueError:
                        pass  # cache emptied by concurrent invalidate_cache()

            return fused, stats

    async def close(self) -> None:
        """Release resources held by the pipeline (reranker client, etc.).

        Close-once, awaited by everyone (#2180): a retired pipeline can be
        reached by both the deferred generation close and the shutdown drain,
        and the reranker close below is not repeat-safe the way the embedder's
        is. Concurrent callers share one close task rather than short-circuit
        on a flag — a flag set before the teardown finishes would let the
        second caller return while the first is still mid-close, or after the
        first was cancelled partway, leaving the reranker open.

        The shared task survives a cancelled caller: cancelling ``close()``
        does not cancel the teardown, so a later caller (or the lifespan) can
        still await it to completion.
        """
        if self._close_task is None:
            self._close_task = asyncio.ensure_future(self._close_once())
        await asyncio.shield(self._close_task)

    async def _close_once(self) -> None:
        # Retired-but-still-leased reranker generations first (#1777):
        # emptying the set now means a lease released after this point finds
        # no retired entry and schedules nothing — no orphan task, no double
        # close. Already-scheduled deferred closes sit in _bg_tasks below.
        while self._retired_rerank_entries:
            entry = self._retired_rerank_entries.pop()
            await close_reranker_safely(entry.reranker)
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
            self._bg_tasks.clear()
        # Drained above (observation writes are registered in both sets), so
        # anything left is a stale key from a cancelled task (#2183).
        self._pending_observations.clear()
        if self._reranker is not None and hasattr(self._reranker, "close"):
            await self._reranker.close()
