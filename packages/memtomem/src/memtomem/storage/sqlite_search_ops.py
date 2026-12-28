"""BM25, dense vector search, recall, and source-browsing queries for SqliteBackend."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import replace as dataclass_replace
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, NamedTuple, Sequence
from uuid import UUID

from memtomem.constants import NON_SYSTEM_NAMESPACES
from memtomem.embedding.identity import EmbeddingIdentity
from memtomem.errors import (
    ExhaustiveDenseSearchLimitError,
    QueryEmbeddingDimensionError,
)
from memtomem.models import (
    Chunk,
    NamespaceFilter,
    ScopeFilter,
    SearchResult,
)
from memtomem.storage import fts_tokenizer as _fts
from memtomem.storage.base import (
    ChunkAuditRow,
    ContextWindowRows,
    SearchMetadataFilter,
    parse_tag_filter,
)
from memtomem.storage.sqlite_helpers import (
    MAX_QUERY_CITED_PATHS,
    MAX_QUERY_CITED_PINS,
    CitedOccurrence,
    cited_path_matches_source,
    escape_like,
    match_source_filter_value,
    matched_spaced_cited_path,
    namespace_sql,
    parse_query_citation_occurrences,
    placeholders,
    serialize_f32,
    utc_bound,
)
from memtomem.storage.sqlite_scope import (
    scope_context_sql,
    scope_sort_priority,
    scope_sort_priority_case,
)
from memtomem.storage.sqlite_visibility import (
    NOT_WITHHELD_CHUNKS,
    VISIBLE_SOURCE_C,
    VISIBLE_SOURCE_CHUNKS,
    VISIBLE_SOURCE_PATH,
    neighbor_visibility_sql,
    visible_path_sql,
)

logger = logging.getLogger(__name__)


def _row_screen(hide_unavailable: bool) -> str:
    """The source-hold screen a context window's count and seek both apply.

    One fragment for both statements, so the ordinal can only count the rows
    the seek is allowed to return. Both are fixed SQL with no parameters.
    """
    if hide_unavailable:
        return f"{NOT_WITHHELD_CHUNKS} AND {VISIBLE_SOURCE_CHUNKS}"
    return NOT_WITHHELD_CHUNKS


# Hard ceiling on the ``k`` of a sqlite-vec KNN query (``embedding MATCH ?``
# with an inner ``LIMIT``). sqlite-vec 0.1.9 rejects anything larger with
# ``k value in knn query too large, provided <k> and the limit is 4096``; it is
# a compile-time constant inside vec0, not a tunable. Every inner LIMIT handed
# to a MATCH must be clamped to it — an unclamped "scan the whole table"
# attempt raises, and the raise costs the ENTIRE dense leg, including the
# candidates a smaller earlier attempt already retrieved (#2119).
VEC_MAX_KNN_K = 4096

# Maximum visible ``chunks`` rows matching an indexed ``SearchMetadataFilter``
# SQL predicate for which ``dense_search`` will fall back from a saturated
# ``VEC_MAX_KNN_K`` KNN pass to ``chunks CROSS JOIN chunks_vec`` rowid point
# lookups. Above this threshold, ``dense_search`` keeps the bounded KNN pool
# rather than decoding thousands of rows or issuing thousands of vtab lookups.
EXACT_FALLBACK_MAX_CANDIDATES = 1024

# Substring identifying sqlite-vec's own refusal of an oversized KNN ``k``
# (full text: ``k value in knn query too large, provided <k> and the limit is
# <cap>``). The clamp above should make it unreachable; it stays as the ONLY
# error we are willing to absorb by degrading to a smaller attempt's rows.
# Everything else out of SQLite — corruption, I/O, interrupt, schema — must
# propagate, or a failing store silently serves partial results forever.
_VEC_K_TOO_LARGE = "k value in knn query too large"

# BM25 can exclude held sources before LIMIT. Dense KNN must apply this
# separately after the bounded vector candidate query (see dense_search).
_VISIBLE_SOURCE_C = f"AND {VISIBLE_SOURCE_C}"
_VISIBLE_SOURCE = VISIBLE_SOURCE_CHUNKS

#: The two ``chunks_fts`` columns, as fts5 column-filter names (#2224).
#: ``content`` is what a search is *for*; ``source_file`` is a fallback so
#: typing a filename still finds that file, never a competitor to prose. It
#: holds only the file's name without its suffix (``fts_source_text``), not
#: the path: a directory word is shared by every chunk under it (#3208).
_FTS_CONTENT_COLUMN = "content"
_FTS_SOURCE_COLUMN = "source_file"


def _chunk_ids_sql(column_alias: str = "") -> str:
    """SQL fragment restricting rows to an explicit chunk-id set.

    Uses ``json_each`` over a single bound JSON array rather than an
    ``IN (?,?,…)`` list, for three reasons: ``placeholders(0)`` raises, so
    an IN-list cannot express the empty set at all; a large provenance
    set would otherwise blow past SQLite's bound-variable limit; and one
    parameter is cheaper to bind than thousands. Mirrors the ``json_each``
    idiom already used for the tag filter.
    """
    return f"{column_alias}id IN (SELECT value FROM json_each(?))"


def _chunk_ids_param(chunk_ids: Sequence[UUID]) -> str:
    return json.dumps([str(cid) for cid in chunk_ids])


def _tags_any_sql(column_alias: str = "") -> str:
    """SQL fragment matching rows carrying ANY tag from a bound JSON array.

    Two guards, both load-bearing (#2191):

    * ``CASE WHEN json_valid(...)`` rather than ``json_valid(...) AND ...``.
      SQLite does not promise left-to-right short-circuit evaluation of
      ``AND`` terms once the planner has rewritten the query, and
      ``json_each`` on malformed input raises rather than yielding no rows —
      a single legacy corrupt ``tags`` value would turn every search into an
      ``OperationalError``. ``CASE`` makes the laziness explicit.
    * ``json_type(...) = 'array'``. ``json_valid`` accepts a bare string or
      object, and ``json_each`` would then iterate its characters or its
      values — matching tags that ``_row_to_chunk`` does not see. Both sides
      degrade a non-array shape to "no tags" instead.

    The requested tags ride a single bound JSON array (as ``_chunk_ids_sql``
    does) so a large tag set cannot exceed SQLite's bound-variable limit.
    """
    return (
        f"CASE WHEN json_valid({column_alias}tags) "
        f"THEN json_type({column_alias}tags) = 'array' AND EXISTS ("
        f"SELECT 1 FROM json_each({column_alias}tags) AS ct "
        f"WHERE ct.value IN (SELECT wt.value FROM json_each(?) AS wt)) "
        f"ELSE 0 END"
    )


def _tags_any_param(tags: Sequence[str]) -> str:
    return json.dumps(list(tags))


def _metadata_filter_sql(
    metadata_filter: SearchMetadataFilter | None,
    *,
    column_alias: str = "",
) -> tuple[str, list[object]]:
    if metadata_filter is None:
        return "", []
    conditions: list[str] = []
    params: list[object] = []
    if metadata_filter.tags_any:
        # Callers that cannot afford this in SQL strip the field first —
        # ``dense_search`` does, because a sparse tag would escalate its
        # adaptive KNN over-fetch into a full vector scan (#2184/#2191).
        conditions.append(f"({_tags_any_sql(column_alias)})")
        params.append(_tags_any_param(metadata_filter.tags_any))
    if metadata_filter.source_exact:
        # ``json_each`` over one bound JSON array, not ``IN (?,?,…)`` — the
        # rescue leg can push a whole boost-source set through here (#2184)
        # and an IN-list would blow past SQLite's bound-variable limit on a
        # large set. Mirrors ``_chunk_ids_sql`` above.
        from memtomem.storage import sqlite_backend as _sb

        values = [_sb.norm_path(Path(value)) for value in metadata_filter.source_exact]
        conditions.append(f"{column_alias}source_file IN (SELECT value FROM json_each(?))")
        params.append(json.dumps(values))
    if metadata_filter.chunk_types:
        conditions.append(
            f"{column_alias}chunk_type IN ({placeholders(len(metadata_filter.chunk_types))})"
        )
        params.extend(metadata_filter.chunk_types)
    if metadata_filter.languages:
        lowered_langs = [lang.lower() for lang in metadata_filter.languages]
        conditions.append(
            f"{column_alias}language COLLATE NOCASE IN (SELECT value FROM json_each(?))"
        )
        params.append(json.dumps(lowered_langs))
    # ``chunks.created_at`` is stored as a UTC ISO-8601 string and compared
    # lexically, so the bound is normalized here rather than trusted from the
    # caller — the web route did normalize, every other caller did not.
    if metadata_filter.created_from is not None:
        conditions.append(f"{column_alias}created_at >= ?")
        params.append(utc_bound(metadata_filter.created_from))
    if metadata_filter.created_before is not None:
        conditions.append(f"{column_alias}created_at < ?")
        params.append(utc_bound(metadata_filter.created_before))
    return " AND ".join(conditions), params


def _restrict_to_column(column: str, body: str) -> str:
    """Wrap an already-tokenized expression in one ``chunks_fts`` column filter.

    fts5 spells this ``{col} : (expr)``. The braces are what make it safe to
    build by concatenation: a *bare* ``col : expr`` prefix would be re-parsed
    if ``expr`` itself began with something column-shaped, while a braced
    column list is closed before the expression starts. ``column`` is never
    user input — it is one of the two module constants above — so nothing
    interpolated here comes from the caller.

    ``body`` is whatever ``tokenize_for_fts`` produced, unchanged: quoted
    phrases, prefix wildcards and the ``OR`` fallback all survive being
    parenthesised, which is exactly why the escaping stays that function's job
    and is not re-implemented here.
    """
    if column not in (_FTS_CONTENT_COLUMN, _FTS_SOURCE_COLUMN):  # pragma: no cover - guard
        raise ValueError(f"not a chunks_fts column: {column!r}")
    return "{" + column + "} : (" + body + ")"


def _column_match(column: str, query: str, *, use_or: bool, tokenizer: str = "unicode61") -> str:
    """Tokenize *query* and restrict it to one column — one call, one analysis.

    The search path builds the bodies itself (it needs each form once, not once
    per column); this is the convenience spelling the tests and any future
    single-shot caller use.
    """
    return _restrict_to_column(
        column, _fts.tokenize_for_fts(query, for_query=True, use_or=use_or, tokenizer=tokenizer)
    )


class _ResolvedCitedSources(NamedTuple):
    """Pure-Python resolution of cited query paths against visible ``source_file`` strings."""

    sources_by_cited: dict[str, list[str]]
    caseless_bare_cited: frozenset[str]
    clear_remaining_query: bool
    pins_by_cited: dict[str, list[tuple[int, str, object]]]


def _spaced_prefix_words(matched_sfx: str, cited_path: str) -> list[str]:
    """Return alphanumeric tokens in *matched_sfx* preceding *cited_path*."""
    from memtomem.storage.sqlite_helpers import canonical_caseless_path

    if matched_sfx.endswith(cited_path):
        prefix_part = matched_sfx[: -len(cited_path)]
    else:
        cf_sfx = canonical_caseless_path(matched_sfx)
        cf_p = canonical_caseless_path(cited_path)
        prefix_part = cf_sfx[: -len(cf_p)] if cf_sfx.endswith(cf_p) else ""
    if not prefix_part:
        return []
    return [
        tok
        for tok in prefix_part.replace("/", " ").split()
        if any(ch.isalnum() or ch == "_" for ch in tok)
    ]


def _resolve_cited_sources(
    cited_paths: Sequence[str],
    candidate_sources: Sequence[str | None],
    raw_query: str,
    cited_remaining_query: str,
    *,
    paths_with_coords_or_symbols: frozenset[str] = frozenset(),
    occurrences: Sequence[CitedOccurrence] | None = None,
) -> _ResolvedCitedSources:
    """Match cited occurrences against visible *candidate_sources* without hiding exact matches.

    Resolves spaced directory prefixes per occurrence window so distinct spaced
    paths sharing a parsed suffix (such as ``My Notes/plan.md:10`` and
    ``Other Notes/plan.md:90``) keep separate candidate lists and separate pin
    associations. Bare leaf citations (``update plan.md``) prefer exact
    non-spaced matches first so a verb before a filename never hides
    ``src/plan.md`` behind ``Update plan.md``. Bare filenames without slashes,
    coordinates, or symbols that match only caselessly (such as ``Node.js`` ->
    ``node.js``) are flagged in ``caseless_bare_cited`` so content hits outrank
    path-only file rows.
    """
    clean_sources = [src for src in candidate_sources if src]
    occ_list = (
        list(occurrences)
        if occurrences is not None
        else [CitedOccurrence(path=p, window=raw_query) for p in cited_paths]
    )

    exact_cache: dict[str, tuple[list[str], set[str]]] = {}
    folded_cache: dict[str, tuple[list[str], set[str]]] = {}
    for p in dict.fromkeys(occ.path for occ in occ_list):
        ex = [src for src in clean_sources if cited_path_matches_source(p, src)]
        fl = [src for src in clean_sources if cited_path_matches_source(p, src, casefold=True)]
        exact_cache[p] = (ex, set(ex))
        folded_cache[p] = (fl, set(fl))

    sources_by_cited: dict[str, list[str]] = {}
    source_sets_by_cited: dict[str, set[str]] = {}
    pins_by_cited: dict[str, list[tuple[int, str, object]]] = {}
    seen_pins: set[tuple[str, str, object]] = set()
    caseless_bare: set[str] = set()
    upgraded_non_caseless_bare: set[str] = set()
    spaced_prefix_tokens: list[str] = []
    allow_clear_remaining = True
    any_unresolved_occurrence = False
    pin_ord = 0
    total_pins = 0

    for occ in occ_list:
        p = occ.path
        win = occ.window
        has_occ_pin = (
            occ.line_range is not None or bool(occ.sym_parts) or p in paths_with_coords_or_symbols
        )
        exact_srcs, exact_set = exact_cache[p]
        folded_srcs, _ = folded_cache[p]

        eff_key = p
        resolved_srcs: list[str] = []
        is_caseless_bare = False

        slash_spaced_exact: list[str] = []
        slash_sfx: str | None = None
        for src in clean_sources:
            sfx = matched_spaced_cited_path(p, src, win, casefold=False)
            if sfx is not None and "/" in sfx:
                slash_spaced_exact.append(src)
                if slash_sfx is None:
                    slash_sfx = sfx
        if slash_spaced_exact and slash_sfx is not None:
            slash_exact_set = set(slash_spaced_exact)
            extra_exact = [src for src in exact_srcs if src not in slash_exact_set]
            eff_key = slash_sfx
            resolved_srcs = slash_spaced_exact + extra_exact
            if not extra_exact:
                spaced_prefix_tokens.extend(_spaced_prefix_words(slash_sfx, p))
            else:
                allow_clear_remaining = False
        elif exact_srcs:
            leaf_spaced_exact = [
                src
                for src in clean_sources
                if src not in exact_set
                and matched_spaced_cited_path(p, src, win, casefold=False) is not None
            ]
            eff_key = p
            resolved_srcs = exact_srcs + leaf_spaced_exact
            allow_clear_remaining = False
        else:
            slash_spaced_folded: list[str] = []
            slash_folded_sfx: str | None = None
            for src in clean_sources:
                sfx = matched_spaced_cited_path(p, src, win, casefold=True)
                if sfx is not None and "/" in sfx:
                    slash_spaced_folded.append(src)
                    if slash_folded_sfx is None:
                        slash_folded_sfx = sfx
            if slash_spaced_folded and slash_folded_sfx is not None:
                slash_folded_set = set(slash_spaced_folded)
                extra_folded = [src for src in folded_srcs if src not in slash_folded_set]
                eff_key = slash_folded_sfx.casefold()
                resolved_srcs = slash_spaced_folded + extra_folded
                if not extra_folded:
                    spaced_prefix_tokens.extend(_spaced_prefix_words(slash_folded_sfx, p))
                else:
                    allow_clear_remaining = False
            elif folded_srcs:
                eff_key = p
                resolved_srcs = folded_srcs
                allow_clear_remaining = False
                if "/" not in p and not has_occ_pin:
                    is_caseless_bare = True
            else:
                for casefold_flag in (False, True):
                    leaf_spaced: list[str] = []
                    leaf_sfx: str | None = None
                    for src in clean_sources:
                        sfx = matched_spaced_cited_path(p, src, win, casefold=casefold_flag)
                        if sfx is not None:
                            leaf_spaced.append(src)
                            if leaf_sfx is None:
                                leaf_sfx = sfx
                    if leaf_spaced and leaf_sfx is not None:
                        eff_key = leaf_sfx.casefold() if casefold_flag else leaf_sfx
                        resolved_srcs = leaf_spaced
                        spaced_prefix_tokens.extend(_spaced_prefix_words(leaf_sfx, p))
                        if casefold_flag and "/" not in p and not has_occ_pin:
                            is_caseless_bare = True
                        break

        if not resolved_srcs:
            any_unresolved_occurrence = True
            allow_clear_remaining = False
            continue

        if eff_key not in sources_by_cited:
            if len(sources_by_cited) >= MAX_QUERY_CITED_PATHS:
                continue
            sources_by_cited[eff_key] = list(resolved_srcs)
            source_sets_by_cited[eff_key] = set(resolved_srcs)
        else:
            existing_set = source_sets_by_cited[eff_key]
            for src in resolved_srcs:
                if src not in existing_set:
                    existing_set.add(src)
                    sources_by_cited[eff_key].append(src)

        if is_caseless_bare and eff_key not in upgraded_non_caseless_bare:
            caseless_bare.add(eff_key)
        else:
            upgraded_non_caseless_bare.add(eff_key)
            caseless_bare.discard(eff_key)

        if occ.line_range is not None:
            pin_id = (eff_key, "line", occ.line_range)
            if pin_id not in seen_pins and total_pins < MAX_QUERY_CITED_PINS:
                seen_pins.add(pin_id)
                pins_by_cited.setdefault(eff_key, []).append((pin_ord, "line", occ.line_range))
                pin_ord += 1
                total_pins += 1
        if occ.sym_parts:
            sym_id = (eff_key, "sym", occ.sym_parts)
            if sym_id not in seen_pins and total_pins < MAX_QUERY_CITED_PINS:
                seen_pins.add(sym_id)
                pins_by_cited.setdefault(eff_key, []).append((pin_ord, "sym", occ.sym_parts))
                pin_ord += 1
                total_pins += 1

    clear_remaining = False
    if (
        allow_clear_remaining
        and not any_unresolved_occurrence
        and spaced_prefix_tokens
        and cited_remaining_query
        and bool(sources_by_cited)
    ):
        rem_pool = [t.casefold() for t in cited_remaining_query.split()]
        for ptok in spaced_prefix_tokens:
            folded_ptok = ptok.casefold()
            if folded_ptok in rem_pool:
                rem_pool.remove(folded_ptok)
        if not rem_pool:
            clear_remaining = True

    return _ResolvedCitedSources(
        sources_by_cited=sources_by_cited,
        caseless_bare_cited=frozenset(caseless_bare),
        clear_remaining_query=clear_remaining,
        pins_by_cited=pins_by_cited,
    )


def _append_unique_rows(
    target: list,
    seen_ids: set,
    incoming: Sequence,
    *,
    id_pos: int,
    limit: int,
) -> bool:
    """Append unseen rows from *incoming* to *target* up to *limit*."""
    if len(target) >= limit:
        return False
    added = False
    for row in incoming:
        cid = row[id_pos]
        if cid not in seen_ids:
            seen_ids.add(cid)
            target.append(row)
            added = True
            if len(target) >= limit:
                break
    return added


_SYNTHETIC_PATH_BASE_SCORE = 0.05
_SYM_DEF_KEYWORDS = (
    r"(?:async\s+def|def|class|async\s+function|function|interface|type|enum"
    r"|struct|trait|impl|fn|sub|proc|func|const|let|var)"
)


def _strip_row_overlap(body: str, ob_raw: object, oa_raw: object) -> str:
    """Strip borrowed ``overlap_before`` / ``overlap_after`` prefix/suffix from a stored chunk body."""
    if not body:
        return ""
    ob = (
        int(ob_raw)
        if isinstance(ob_raw, int) and not isinstance(ob_raw, bool) and ob_raw > 0
        else 0
    )
    oa = (
        int(oa_raw)
        if isinstance(oa_raw, int) and not isinstance(oa_raw, bool) and oa_raw > 0
        else 0
    )
    if ob <= 0 and oa <= 0:
        return body
    total = len(body)
    start = min(ob, total)
    end = max(start, total - oa)
    if ob > 0:
        while start < end and body[start] in ("\r", "\n"):
            start += 1
    if oa > 0:
        while end > start and body[end - 1] in ("\r", "\n"):
            end -= 1
    return body[start:end]


def _rank_symbol_candidates(
    rows: Sequence[tuple],
    sym_parts: tuple[str, ...],
    *,
    content_pos: int,
    heading_pos: int,
    ctx_pos: int,
    scope_pos: int,
    id_pos: int,
    ob_pos: int = 16,
    oa_pos: int = 17,
) -> tuple[list[tuple], bool]:
    """Order FTS symbol hits so exact definitions and exact identifiers beat prefix siblings.

    Strips borrowed ``overlap_before`` / ``overlap_after`` regions before
    evaluating definition and identifier matches so an adjacent chunk that
    borrowed ``def target(`` via overlap cannot outrank the owning chunk.

    Returns ``(ordered_rows, order_changed)`` so callers know when native BM25
    rank order was overridden and monotonic rescoring is required.
    """
    if len(rows) <= 1 or not sym_parts:
        return list(rows), False
    leaf = sym_parts[-1]
    def_re = re.compile(
        rf"(?:^|[;\n{{])\s*(?:export\s+(?:default\s+)?)?"
        rf"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?"
        rf"{_SYM_DEF_KEYWORDS}\s+{re.escape(leaf)}(?![A-Za-z0-9_])"
    )
    part_res = tuple(
        re.compile(rf"(?<![A-Za-z0-9_]){re.escape(part)}(?![A-Za-z0-9_])") for part in sym_parts
    )
    leaf_re = part_res[-1]

    scored: list[tuple[tuple[int, float, int, object], int, tuple]] = []
    for orig_idx, row in enumerate(rows):
        raw_body = str(row[content_pos] or "")
        row_col_limit = len(row) - 1
        ob_val = row[ob_pos] if 0 <= ob_pos < row_col_limit else 0
        oa_val = row[oa_pos] if 0 <= oa_pos < row_col_limit else 0
        body = _strip_row_overlap(raw_body, ob_val, oa_val)
        heading = str(row[heading_pos] or "")
        ctx = str(row[ctx_pos] or "")
        full = f"{ctx}\n{heading}\n{body}" if (ctx or heading) else body
        is_def = def_re.search(body) is not None
        leaf_exact = leaf_re.search(body) is not None or leaf_re.search(full) is not None
        all_exact = leaf_exact and all(rx.search(full) is not None for rx in part_res[:-1])
        if is_def and all_exact:
            tier = 0
        elif is_def and leaf_exact:
            tier = 1
        elif all_exact:
            tier = 2
        elif leaf_exact:
            tier = 3
        else:
            tier = 4
        sort_key = (tier, float(row[-1]), scope_sort_priority(row[scope_pos]), row[id_pos])
        scored.append((sort_key, orig_idx, row))

    scored.sort(key=lambda item: item[0])
    reordered = any(item[1] != idx for idx, item in enumerate(scored))
    return [item[2] for item in scored], reordered


class _RescoredRank(float):
    """Negative monotonic ordering rank retaining its pre-rescoring ``raw_score``."""

    __slots__ = ("raw_score",)
    raw_score: float

    def __new__(cls, neg_score: float, raw_score: float) -> _RescoredRank:
        obj = super().__new__(cls, neg_score)
        obj.raw_score = raw_score
        return obj


def _rescore_monotonic(rows: Sequence) -> list:
    """Rewrite trailing rank column so ``abs(row[-1])`` strictly decreases within real score bounds.

    Uses suffix maxima capped by ``prev / 1.05`` without a ``1.0`` floor and
    preserves each row's pre-rescoring FTS magnitude on ``_RescoredRank.raw_score``
    (``0.0`` for synthetic path/line-pin rows) so threshold gates calibrated
    against raw FTS5 BM25 scores never promote synthetic rows.
    """
    if not rows:
        return []
    orig_raws = [float(getattr(r[-1], "raw_score", abs(float(r[-1])))) for r in rows]
    real_scores = [val for val in orig_raws if val != 0.0]
    syn_score = (
        min(_SYNTHETIC_PATH_BASE_SCORE, min(real_scores) * 0.95)
        if real_scores
        else _SYNTHETIC_PATH_BASE_SCORE
    )
    mags = [val if val != 0.0 else syn_score for val in orig_raws]
    suffix_max = list(mags)
    for idx in range(len(suffix_max) - 2, -1, -1):
        if suffix_max[idx + 1] > suffix_max[idx]:
            suffix_max[idx] = suffix_max[idx + 1]
    rescored: list = []
    prev = 0.0
    for idx, (row, bound, orig_raw) in enumerate(zip(rows, suffix_max, orig_raws)):
        score = bound if idx == 0 else min(bound, prev / 1.05)
        prev = score
        rescored.append((*row[:-1], _RescoredRank(-score, orig_raw)))
    return rescored


def _merge_cited_queues(
    ranked_queues: Sequence[tuple[int, int, list]],
    *,
    id_pos: int,
    limit: int,
) -> list:
    """Sort per-file queues by ``(tier, cited_index)`` and merge them round-robin."""
    if not ranked_queues or limit <= 0:
        return []
    ordered = sorted(ranked_queues, key=lambda item: (item[0], item[1]))
    queues = [item[2] for item in ordered]
    cursors = [0] * len(queues)
    seen_ids: set = set()
    merged: list = []
    while len(merged) < limit:
        progressed = False
        for q_idx, q_rows in enumerate(queues):
            while cursors[q_idx] < len(q_rows) and q_rows[cursors[q_idx]][id_pos] in seen_ids:
                cursors[q_idx] += 1
            if cursors[q_idx] < len(q_rows):
                chosen = q_rows[cursors[q_idx]]
                cursors[q_idx] += 1
                seen_ids.add(chosen[id_pos])
                merged.append(chosen)
                progressed = True
                if len(merged) >= limit:
                    break
        if not progressed:
            break
    return merged


def _has_score_inversion(rows: Sequence) -> bool:
    """True when adjacent rows carry strictly increasing score magnitudes."""
    return any(
        abs(float(rows[idx][-1])) < abs(float(rows[idx + 1][-1])) for idx in range(len(rows) - 1)
    )


def _combine_cited_legs(
    file_rows: Sequence,
    content_rows: Sequence,
    *,
    id_pos: int,
    limit: int,
    content_first: bool = False,
    rescore_file_only: bool = False,
    rescore_content_only: bool = False,
) -> list:
    """Combine cited-file rows and content rows with monotonic descending scores."""
    capped = max(0, limit)
    if file_rows and content_rows:
        seen_ids: set = set()
        merged: list = []
        if content_first:
            if capped >= 2:
                _append_unique_rows(merged, seen_ids, content_rows, id_pos=id_pos, limit=capped - 1)
                if any(frow[id_pos] in seen_ids for frow in file_rows):
                    _append_unique_rows(merged, seen_ids, content_rows, id_pos=id_pos, limit=capped)
                _append_unique_rows(merged, seen_ids, file_rows, id_pos=id_pos, limit=capped)
            else:
                _append_unique_rows(merged, seen_ids, content_rows, id_pos=id_pos, limit=capped)
                _append_unique_rows(merged, seen_ids, file_rows, id_pos=id_pos, limit=capped)
            return _rescore_monotonic(merged)
        fi = 0
        ci = 0
        while len(merged) < capped and (fi < len(file_rows) or ci < len(content_rows)):
            while fi < len(file_rows) and file_rows[fi][id_pos] in seen_ids:
                fi += 1
            if fi < len(file_rows):
                frow = file_rows[fi]
                seen_ids.add(frow[id_pos])
                merged.append(frow)
                fi += 1
                if len(merged) >= capped:
                    break
            while ci < len(content_rows) and content_rows[ci][id_pos] in seen_ids:
                ci += 1
            if ci < len(content_rows):
                crow = content_rows[ci]
                seen_ids.add(crow[id_pos])
                merged.append(crow)
                ci += 1
        return _rescore_monotonic(merged)
    if file_rows:
        return (
            _rescore_monotonic(file_rows)
            if (rescore_file_only or _has_score_inversion(file_rows))
            else list(file_rows)
        )
    if content_rows:
        return (
            _rescore_monotonic(content_rows)
            if (rescore_content_only or _has_score_inversion(content_rows))
            else list(content_rows)
        )
    return []


def _fts_bodies(text: str, *, tokenizer: str) -> list[str]:
    """Return ``[and_body]`` or ``[and_body, or_body]`` for *text* (``[]`` when empty)."""
    if not text:
        return []
    and_body = _fts.tokenize_for_fts(text, for_query=True, tokenizer=tokenizer)
    if not and_body:
        return []
    or_body = _fts.tokenize_for_fts(text, for_query=True, use_or=True, tokenizer=tokenizer)
    return [and_body] if not or_body or or_body == and_body else [and_body, or_body]


def _query_cited_candidate_sources(
    conn: sqlite3.Connection,
    cited_paths: Sequence[str],
    *,
    filter_clauses: str,
    filter_params: list[object],
) -> list[str]:
    """Fetch distinct visible ``source_file`` strings matching *cited_paths*.

    Probes ``idx_chunks_source_stem_cf`` using Unicode D145 canonical caseless
    filename stems (unioned with ``source_stem_cf IS NULL`` for mixed-version
    rows) so non-ASCII parent directories (e.g. Korean workspace paths) never
    widen candidate selection while ``Straße.py`` <-> ``STRASSE.py`` and NFC/NFD
    stems resolve in $O(\\log N)$.
    """
    from memtomem.storage.sqlite_helpers import cited_source_stem_key

    stem_keys = list(dict.fromkeys(s for p in cited_paths if (s := cited_source_stem_key(p))))
    if stem_keys:
        ph = placeholders(len(stem_keys))
        stem_sql = f"""SELECT DISTINCT c.source_file
               FROM chunks c
               WHERE c.source_stem_cf IN ({ph}) {filter_clauses}
               UNION
               SELECT DISTINCT c.source_file
               FROM chunks c
               WHERE c.source_stem_cf IS NULL {filter_clauses}"""
        return [
            r[0]
            for r in conn.execute(
                stem_sql,
                stem_keys + filter_params + filter_params,
            ).fetchall()
        ]
    all_sources_sql = f"""SELECT DISTINCT c.source_file
           FROM chunks c
           WHERE 1=1 {filter_clauses}"""
    return [r[0] for r in conn.execute(all_sources_sql, filter_params).fetchall()]


def _query_cited_content_leg(
    conn: sqlite3.Connection,
    *,
    bodies: Sequence[str],
    content_fallback_bodies: Sequence[str],
    excluded_sources: Sequence[str],
    skip_content_or: bool,
    filter_clauses: str,
    tie_break: str,
    filter_params: list[object],
    id_pos: int,
    top_k: int,
) -> tuple[list, int]:
    """Execute the cited-query content leg and return ``(content_rows, queries_with_hits)``."""
    content_exclude_clause = (
        "AND c.source_file NOT IN (SELECT value FROM json_each(?))" if excluded_sources else ""
    )
    content_exclude_params: list[object] = (
        [json.dumps(list(excluded_sources))] if excluded_sources else []
    )
    content_sql = f"""SELECT c.*, fts.rank
           FROM chunks_fts fts
           JOIN chunks c ON c.rowid = fts.rowid
           WHERE chunks_fts MATCH ? {content_exclude_clause} {filter_clauses}
           ORDER BY fts.rank, {tie_break}, c.id
           LIMIT ?"""

    content_rows: list = []
    content_seen: set = set()
    content_queries_with_hits = 0
    and_candidates: list[str] = []
    if bodies:
        and_candidates.append(bodies[0])
    if content_fallback_bodies and content_fallback_bodies[0] not in and_candidates:
        and_candidates.append(content_fallback_bodies[0])
    for cbody in and_candidates:
        if len(content_rows) >= top_k:
            break
        and_hits = conn.execute(
            content_sql,
            [_restrict_to_column(_FTS_CONTENT_COLUMN, cbody)]
            + content_exclude_params
            + filter_params
            + [top_k],
        ).fetchall()
        if _append_unique_rows(content_rows, content_seen, and_hits, id_pos=id_pos, limit=top_k):
            content_queries_with_hits += 1

    if not content_rows and not skip_content_or:
        or_parts: list[str] = []
        if len(bodies) > 1 and bodies[1] not in and_candidates:
            or_parts.append(bodies[1])
        if content_fallback_bodies:
            fb_or = content_fallback_bodies[-1]
            if fb_or not in and_candidates and fb_or not in or_parts:
                or_parts.append(fb_or)
        if or_parts:
            combined_or = (
                or_parts[0] if len(or_parts) == 1 else " OR ".join(f"({part})" for part in or_parts)
            )
            or_hits = conn.execute(
                content_sql,
                [_restrict_to_column(_FTS_CONTENT_COLUMN, combined_or)]
                + content_exclude_params
                + filter_params
                + [top_k],
            ).fetchall()
            if _append_unique_rows(content_rows, content_seen, or_hits, id_pos=id_pos, limit=top_k):
                content_queries_with_hits += 1

    return content_rows, content_queries_with_hits


def _query_cited_file_queues(
    conn: sqlite3.Connection,
    *,
    active_cited: Sequence[str],
    sources_by_cited: dict[str, list[str]],
    caseless_bare_cited: frozenset[str],
    pins_by_cited: dict[str, list[tuple[int, str, object]]],
    sym_ladder_by_parts: dict[tuple[str, ...], list[str]],
    effective_rem_bodies: Sequence[str],
    filter_clauses: str,
    tie_break: str,
    filter_params: list[object],
    id_pos: int,
    content_pos: int,
    src_pos: int,
    heading_pos: int,
    start_pos: int,
    scope_pos: int,
    ctx_pos: int,
    ob_pos: int = 16,
    oa_pos: int = 17,
    top_k: int = 20,
) -> tuple[list[tuple[int, int, list]], bool]:
    """Build per-citation ranked queues ``(tier, p_idx, rows)`` and ``any_queue_multi_source``."""
    fts_by_cited: dict[str, list] = {p: [] for p in active_cited}
    fts_seen_by_cited: dict[str, set] = {p: set() for p in active_cited}
    if effective_rem_bodies:
        for pass_idx, rem_body in enumerate(effective_rem_bodies):
            pending_cited = (
                list(active_cited)
                if pass_idx == 0
                else [p for p in active_cited if not fts_by_cited[p]]
            )
            while pending_cited:
                target_sources = list(
                    dict.fromkeys(src for p in pending_cited for src in sources_by_cited[p])
                )
                target_batches = [
                    target_sources[i : i + 400] for i in range(0, len(target_sources), 400)
                ]
                union_fts_limit = (
                    top_k if len(pending_cited) == 1 else max(top_k * len(pending_cited) * 16, 1024)
                )
                target_sets = {p: set(sources_by_cited[p]) for p in pending_cited}
                union_hits: list = []
                union_saturated = False
                for ubatch in target_batches:
                    src_ph = placeholders(len(ubatch))
                    cited_in_fts_sql = f"""SELECT c.*, fts.rank
                           FROM chunks_fts fts
                           JOIN chunks c ON c.rowid = fts.rowid
                           WHERE chunks_fts MATCH ? AND c.source_file IN ({src_ph}) {filter_clauses}
                           ORDER BY fts.rank, {tie_break}, c.id
                           LIMIT ?"""
                    batch_hits = conn.execute(
                        cited_in_fts_sql,
                        [_restrict_to_column(_FTS_CONTENT_COLUMN, rem_body)]
                        + ubatch
                        + filter_params
                        + [union_fts_limit],
                    ).fetchall()
                    if len(batch_hits) >= union_fts_limit:
                        union_saturated = True
                    union_hits.extend(batch_hits)
                progressed_sources = False
                if union_hits:
                    if len(target_batches) > 1:
                        union_hits.sort(
                            key=lambda r: (
                                r[-1],
                                scope_sort_priority(r[scope_pos]),
                                r[id_pos],
                            )
                        )
                    for frow in union_hits:
                        fsrc = frow[src_pos]
                        cid = frow[id_pos]
                        for p in pending_cited:
                            if (
                                fsrc in target_sets[p]
                                and len(fts_by_cited[p]) < top_k
                                and cid not in fts_seen_by_cited[p]
                            ):
                                fts_seen_by_cited[p].add(cid)
                                fts_by_cited[p].append(frow)
                                progressed_sources = True
                if not union_saturated or not progressed_sources:
                    break
                underfilled = [p for p in pending_cited if len(fts_by_cited[p]) < top_k]
                if len(underfilled) >= len(pending_cited):
                    break
                pending_cited = underfilled

    ranked_queues: list[tuple[int, int, list]] = []
    any_queue_multi_source = False
    for p_idx, p in enumerate(active_cited):
        p_srcs = sources_by_cited[p]
        p_batches = [p_srcs[i : i + 400] for i in range(0, len(p_srcs), 400)]
        p_queue: list = []
        p_seen: set = set()
        has_pin_or_fts = False
        p_sources_used = 0

        best_fts_neg_by_id: dict[object, float] = {
            frow[id_pos]: float(frow[-1]) for frow in fts_by_cited[p] if frow[-1] != 0.0
        }

        p_pins = pins_by_cited.get(p, [])
        p_line_entries: list[tuple[int, tuple[int, int]]] = [
            (pin_ord, rng)  # type: ignore[misc]
            for pin_ord, kind, rng in p_pins
            if kind == "line"
        ]
        p_sym_entries: list[tuple[int, tuple[str, ...]]] = [
            (pin_ord, sparts)  # type: ignore[misc]
            for pin_ord, kind, sparts in p_pins
            if kind == "sym"
        ]

        pin_subqueues: list[tuple[int, int, list]] = []
        any_sym_reordered = False

        if p_line_entries:
            ranges_json = json.dumps([rng for _, rng in p_line_entries])
            raw_pin_hits: list[tuple] = []
            for sbatch in p_batches:
                src_ph = placeholders(len(sbatch))
                pinned_line_sql = f"""SELECT *
                       FROM (
                           SELECT c.*,
                                  0.0 AS _pin_rank,
                                  CAST(rng.key AS INTEGER) AS _rng_idx,
                                  ROW_NUMBER() OVER (
                                      PARTITION BY rng.key
                                      ORDER BY {tie_break}, c.start_line, c.id
                                  ) AS _rng_ord
                           FROM json_each(?) AS rng
                           JOIN chunks c
                             ON c.source_file IN ({src_ph})
                            AND c.start_line <= json_extract(rng.value, '$[1]')
                            AND json_extract(rng.value, '$[0]') <= c.end_line
                           WHERE 1=1 {filter_clauses}
                       )
                       WHERE _rng_ord <= ?
                       ORDER BY _rng_ord, _rng_idx"""
                raw_pin_hits.extend(
                    conn.execute(
                        pinned_line_sql,
                        [ranges_json] + sbatch + filter_params + [top_k],
                    ).fetchall()
                )
            if raw_pin_hits:
                by_rng: dict[int, list] = {}
                for r in raw_pin_hits:
                    by_rng.setdefault(int(r[-2]), []).append(r[:-2])
                for rng_idx in sorted(by_rng):
                    rows_for_rng = by_rng[rng_idx]
                    if len(p_batches) > 1:
                        rows_for_rng.sort(
                            key=lambda row: (
                                scope_sort_priority(row[scope_pos]),
                                row[start_pos],
                                row[id_pos],
                            )
                        )
                    pin_subqueues.append((0, p_line_entries[rng_idx][0], rows_for_rng[:top_k]))

        if p_sym_entries:
            resolved_sym_entries = [
                (pin_ord, sparts, sym_ladder_by_parts[sparts])
                for pin_ord, sparts in p_sym_entries
                if sparts in sym_ladder_by_parts
            ]
            active_sym_batches = p_batches
            if len(resolved_sym_entries) > 1:
                union_sym_or = " OR ".join(
                    f"({ladder[-1]})" for _, _, ladder in resolved_sym_entries
                )
                active_sym_batches = []
                for sbatch in p_batches:
                    src_ph = placeholders(len(sbatch))
                    pinned_sym_probe_sql = f"""SELECT 1
                           FROM chunks_fts fts
                           JOIN chunks c ON c.rowid = fts.rowid
                           WHERE chunks_fts MATCH ? AND c.source_file IN ({src_ph}) {filter_clauses}
                           LIMIT 1"""
                    if conn.execute(
                        pinned_sym_probe_sql,
                        [_restrict_to_column(_FTS_CONTENT_COLUMN, union_sym_or)]
                        + sbatch
                        + filter_params,
                    ).fetchone():
                        active_sym_batches.append(sbatch)
            if active_sym_batches:
                sym_fetch_limit = max(top_k * 32, 2048)
                for pin_ord, sym_parts, sym_body_ladder in resolved_sym_entries:
                    for sym_body in sym_body_ladder:
                        sym_hits: list = []
                        for sbatch in active_sym_batches:
                            src_ph = placeholders(len(sbatch))
                            pinned_sym_sql = f"""SELECT c.*, fts.rank
                                   FROM chunks_fts fts
                                   JOIN chunks c ON c.rowid = fts.rowid
                                   WHERE chunks_fts MATCH ? AND c.source_file IN ({src_ph}) {filter_clauses}
                                   ORDER BY fts.rank, {tie_break}, c.id
                                   LIMIT ?"""
                            sym_hits.extend(
                                conn.execute(
                                    pinned_sym_sql,
                                    [_restrict_to_column(_FTS_CONTENT_COLUMN, sym_body)]
                                    + sbatch
                                    + filter_params
                                    + [sym_fetch_limit],
                                ).fetchall()
                            )
                        if sym_hits:
                            for srow in sym_hits:
                                scid = srow[id_pos]
                                sneg = float(srow[-1])
                                if sneg != 0.0 and (
                                    scid not in best_fts_neg_by_id
                                    or sneg < best_fts_neg_by_id[scid]
                                ):
                                    best_fts_neg_by_id[scid] = sneg
                            ranked_sym, reordered = _rank_symbol_candidates(
                                sym_hits,
                                sym_parts,
                                content_pos=content_pos,
                                heading_pos=heading_pos,
                                ctx_pos=ctx_pos,
                                scope_pos=scope_pos,
                                id_pos=id_pos,
                                ob_pos=ob_pos,
                                oa_pos=oa_pos,
                            )
                            if reordered:
                                any_sym_reordered = True
                            pin_subqueues.append((0, pin_ord, ranked_sym[:top_k]))
                            break

        if pin_subqueues:
            merged_pins = (
                pin_subqueues[0][2]
                if len(pin_subqueues) == 1
                else _merge_cited_queues(pin_subqueues, id_pos=id_pos, limit=top_k)
            )
            any_line_pin_reordered = False
            if best_fts_neg_by_id:
                merged_pins = [
                    (*prow[:-1], best_fts_neg_by_id[prow[id_pos]])
                    if prow[-1] == 0.0 and prow[id_pos] in best_fts_neg_by_id
                    else prow
                    for prow in merged_pins
                ]
                if p_line_entries and len(merged_pins) > 1:
                    native_bm25_order = sorted(
                        merged_pins,
                        key=lambda r: (
                            float(r[-1]),
                            scope_sort_priority(r[scope_pos]),
                            r[id_pos],
                        ),
                    )
                    if [r[id_pos] for r in merged_pins] != [r[id_pos] for r in native_bm25_order]:
                        any_line_pin_reordered = True
            if _append_unique_rows(p_queue, p_seen, merged_pins, id_pos=id_pos, limit=top_k):
                has_pin_or_fts = True
                p_sources_used += (
                    2
                    if (any_sym_reordered or any_line_pin_reordered or len(pin_subqueues) > 1)
                    else 1
                )

        if _append_unique_rows(p_queue, p_seen, fts_by_cited[p], id_pos=id_pos, limit=top_k):
            has_pin_or_fts = True
            p_sources_used += 1

        if len(p_queue) < top_k:
            path_hits: list = []
            for sbatch in p_batches:
                if len(p_batches) == 1 and len(p_queue) >= top_k:
                    break
                src_ph = placeholders(len(sbatch))
                cited_in_path_sql = f"""SELECT c.*, 0.0
                       FROM chunks c
                       WHERE c.source_file IN ({src_ph}) {filter_clauses}
                       ORDER BY {tie_break}, c.start_line, c.id
                       LIMIT ?"""
                path_hits.extend(
                    conn.execute(
                        cited_in_path_sql,
                        sbatch + filter_params + [top_k],
                    ).fetchall()
                )
            if len(p_batches) > 1:
                path_hits.sort(
                    key=lambda r: (
                        scope_sort_priority(r[scope_pos]),
                        r[start_pos],
                        r[id_pos],
                    )
                )
            if _append_unique_rows(p_queue, p_seen, path_hits, id_pos=id_pos, limit=top_k):
                p_sources_used += 1

        if p_sources_used > 1:
            any_queue_multi_source = True

        if p_queue:
            tier = 0 if has_pin_or_fts else (2 if p in caseless_bare_cited else 1)
            ranked_queues.append((tier, p_idx, p_queue))

    return ranked_queues, any_queue_multi_source


class SearchOpsMixin:
    """Search, recall, context-window, and audit read operations for SqliteBackend."""

    _fts_tokenizer: str  # set by ``SqliteBackend.__init__``
    _bm25_path_fallback: bool  # set by ``SqliteBackend.__init__``

    async def bm25_search(
        self,
        query: str,
        top_k: int = 20,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        source_filter: str | None = None,
        *,
        probe_namespace: bool = False,
        deadline: float | None = None,
    ) -> list[SearchResult]:
        """``deadline`` bounds only the wait for a read connection (``_lease_read_db``).

        ``probe_namespace`` first asks whether the namespace *namespace_filter*
        names holds any row this caller can see, and returns ``[]`` without
        matching when it holds none. FTS5 finds every match in the store before
        the namespace predicate applies, so a long query does most of
        that work even when the namespace is empty (#3331). It is for lookups the
        caller did not ask for: a skipped query is not parsed either, so one
        FTS5 would reject returns ``[]`` instead of raising. A row committed
        after the probe is seen by the next call.
        """
        async with self._lease_read_db(deadline=deadline) as db:
            ns_clause = ""
            ns_params: list = []
            if namespace_filter:
                frag, ns_params = namespace_sql(namespace_filter)
                if frag:
                    ns_clause = f"AND c.{frag}"

            from memtomem.storage import sqlite_backend as _sb

            # ADR-0011 §6: scope-context filter is ALWAYS appended even
            # when the caller does not pass an explicit scope_filter,
            # so cross-project leak is impossible by construction.
            scope_frag, scope_params = scope_context_sql(
                scope_filter, project_context_root, column_alias="c."
            )
            scope_clause = f"AND ({scope_frag})"
            probe_frag = ""
            probe_params: list = []
            if probe_namespace and namespace_filter is not None:
                if namespace_filter.namespaces or namespace_filter.pattern:
                    probe_frag, probe_params = namespace_sql(namespace_filter, column_alias="n.")
            tie_break = scope_sort_priority_case("c.")
            metadata_frag, metadata_params = _sb._metadata_filter_sql(
                metadata_filter, column_alias="c."
            )
            metadata_clause = f"AND ({metadata_frag})" if metadata_frag else ""
            source_clause = (
                "AND memtomem_source_match(?, c.source_file) = 1" if source_filter else ""
            )
            source_params = [source_filter] if source_filter else []

            # Content first, path only as a fallback (#2224). ``chunks_fts`` is
            # ``fts5(content, source_file)`` and an unqualified MATCH searches
            # both, so a term appearing only in a chunk's *path* used to
            # retrieve it and — every column weighted 1.0 in the default
            # ``rank`` — score as a relevance signal. ``source_file`` then held
            # the raw path, so unicode61 split it into components and every
            # directory and filename word became a searchable term: on a real
            # 6,995-chunk store, 71 of the top 100 hits for ``plans`` were
            # chunks about something else, surfaced because they live under
            # ``.claude/plans/``.
            #
            # Column-qualifying the MATCH is what makes path a non-signal, and
            # zero-weighting it is not: RRF fuses on a result's *ordinal rank*
            # (``search/fusion.py`` — ``w / (k + rank)``), so a path-only row
            # scored 0.0 still occupies a BM25 slot and still contributes
            # positive fused relevance downstream. It has to not be retrieved.
            #
            # For ordinary queries without an explicit file/path citation, the
            # ``source_file`` FTS fallback keeps bare stem lookup working —
            # typing a file's stem still finds that file's chunks — only once
            # nothing in any chunk's *content* matches, so a stem match never
            # outranks prose. When a query explicitly cites a file with a
            # recognized extension (see the cited-path two-leg block below),
            # ``bm25_path_fallback=True`` instead resolves visible
            # ``chunks.source_file`` paths on segment boundaries and interleaves
            # cited-file chunks 1:1 with citing content hits (ranking content
            # hits ahead of weak caseless bare-filename path-only rows).
            # The FTS column holds only the stem (``fts_source_text``): with the
            # whole path, a word of the memory dir's root, or the extension,
            # matched every chunk under it and returned them all (#3208).
            # No weights are needed either way: under a column-qualified MATCH
            # ``bm25(chunks_fts, 1.0, 0.0)`` and the bare ``rank`` score
            # identically, because the excluded column contributes nothing to
            # a query that never touched it.
            # AND first (FTS5's default), then OR, within each column in turn.
            # Written as one flat loop rather than a helper because
            # ``test_mixin_commit_guard`` resolves the SQL keyword of every
            # ``db.execute`` from the literal its first argument is bound to,
            # and a closure hides that binding — which is the exact shape #2207
            # added the "unknowable statement" rule for.
            #
            # The OR pass is skipped when it would repeat the AND one, decided
            # by comparing the two *tokenized* bodies rather than by looking for
            # a space in the raw query. Whitespace is the wrong test under a
            # morphological tokenizer: kiwipiepy expands one space-free Korean
            # word into several terms, so a query like ``했습니다`` has an OR
            # form that differs from its AND form and was losing the fallback
            # entirely.
            #
            # The bodies are tokenized once each and then wrapped per column —
            # two analyses per search at most, whatever the ladder does. Asking
            # for the four ``(column, form)`` expressions directly would analyse
            # the query once per expression, which for a morphological backend
            # is the expensive half of the call.
            tokenizer = self._fts_tokenizer
            bodies = _fts_bodies(query, tokenizer=tokenizer)
            # A backend built with ``bm25_path_fallback=False`` never reaches
            # the path column or cited-path matching. Its rows' file names are
            # the owner's bookkeeping, not names a user types, but one can
            # still spell a word (langchain-memtomem's key ``V`` encodes to
            # ``sky``), and path matching would return that row for it (#3205).
            columns = (
                (_FTS_CONTENT_COLUMN, _FTS_SOURCE_COLUMN)
                if self._bm25_path_fallback
                else (_FTS_CONTENT_COLUMN,)
            )
            cited_paths: tuple[str, ...] = ()
            cited_occurrences: tuple[CitedOccurrence, ...] = ()
            cited_remaining_query = ""
            sym_ladder_by_parts: dict[tuple[str, ...], list[str]] = {}
            rem_bodies: list[str] = []
            content_fallback_bodies: list[str] = []
            if self._bm25_path_fallback:
                cited, cited_occurrences = parse_query_citation_occurrences(query)
                cited_paths = cited.paths
                if cited_paths:
                    cited_remaining_query = cited.remaining_query
                    if cited_remaining_query:
                        rem_bodies = _fts_bodies(cited_remaining_query, tokenizer=tokenizer)
                    if cited.content_query:
                        content_fallback_bodies = _fts_bodies(
                            cited.content_query, tokenizer=tokenizer
                        )
                    for occ in cited_occurrences:
                        if occ.sym_parts and occ.sym_parts not in sym_ladder_by_parts:
                            exact_sym_body = " ".join(
                                '"' + part.replace('"', '""') + '"' for part in occ.sym_parts
                            )
                            sym_b = _fts_bodies(" ".join(occ.sym_parts), tokenizer=tokenizer)
                            ladder = list(dict.fromkeys(b for b in (exact_sym_body, *sym_b) if b))
                            if ladder:
                                sym_ladder_by_parts[occ.sym_parts] = ladder
            col_pos = getattr(self, "_chunk_column_positions", {})
            id_pos = col_pos.get("id", 0)
            content_pos = col_pos.get("content", 1)
            src_pos = col_pos.get("source_file", 3)
            heading_pos = col_pos.get("heading_hierarchy", 4)
            start_pos = col_pos.get("start_line", 6)
            ob_pos = col_pos.get("overlap_before", 16)
            oa_pos = col_pos.get("overlap_after", 17)
            scope_pos = col_pos.get("scope", 21)
            ctx_pos = col_pos.get("retrieval_context", 25)

            def _query(conn: sqlite3.Connection) -> list:
                if probe_frag:
                    # CROSS JOIN keeps the namespace test in the outer loop. As
                    # one table SQLite chose the scope index and read nearly
                    # every row: 40 ms instead of 4 on a 48k-chunk store.
                    probe_sql = f"""SELECT 1
                           FROM chunks n CROSS JOIN chunks c ON c.rowid = n.rowid
                           WHERE {probe_frag} {scope_clause} {_VISIBLE_SOURCE_C}
                           LIMIT 1"""
                    if conn.execute(probe_sql, probe_params + scope_params).fetchone() is None:
                        return []
                # ADR-0011 §6 + PR-D review #2: filter must run *inside* the
                # FTS candidate selection, not after a post-LIMIT join. With
                # the previous shape (``LIMIT k`` on chunks_fts MATCH, then
                # filter), the global top-k could come entirely from another
                # project's chunks; the current project's matches sat just
                # below the cutoff and were dropped. Joining chunks first
                # and applying the namespace/scope predicates inside the
                # same query lets SQLite/FTS5 lazy-iterate matches and stop
                # once ``top_k`` filter-passing rows accumulate.
                #
                # ``c.*`` carries the full chunks-row layout into
                # ``_row_to_chunk`` so all defensive guards (overlap,
                # importance, validity) activate. Score sits at the
                # trailing position after the chunk columns — see
                # ``_chunks_table_column_count`` consumer below.
                # Trailing ``c.id`` is the unique final tiebreak (#516): equal
                # ``fts.rank`` rows within the same scope priority would otherwise
                # take arbitrary SQLite order, so repeated queries / reopened
                # connections could reorder them and destabilize replay diffs.
                sql = f"""SELECT c.*, fts.rank
                       FROM chunks_fts fts
                       JOIN chunks c ON c.rowid = fts.rowid
                       WHERE chunks_fts MATCH ? {ns_clause} {scope_clause} {metadata_clause} {source_clause} {_VISIBLE_SOURCE_C}
                       ORDER BY fts.rank, {tie_break}, c.id
                       LIMIT ?"""
                filter_params = ns_params + scope_params + metadata_params + source_params
                if not cited_paths:
                    rows: list = []
                    for column in columns:
                        for body in bodies:
                            rows = conn.execute(
                                sql,
                                [_restrict_to_column(column, body)] + filter_params + [top_k],
                            ).fetchall()
                            if rows:
                                break
                        if rows:
                            break
                    return rows

                # Cited-path two-leg retrieval (gated on ``_bm25_path_fallback``):
                # 1. Resolve each cited path against distinct *visible, filter-passing*
                #    stored ``source_file`` values (exact case first, falling back to
                #    caseless comparison and ``/``-aligned spaced directory/filename
                #    suffixes when no visible exact-case source matches). Out-of-scope
                #    or held files never shadow visible ones, and when no visible file
                #    matches, all cited-file queries are skipped outright.
                # 2. Content leg finds notes/code mentioning the query terms (plus the
                #    coordinate/postposition-stripped ``content_query`` fallback).
                # 3. Build an ordered candidate queue per cited path (paired ``:line`` /
                #    ``#Lstart-end`` chunks -> paired ``::Symbol`` chunks -> remaining-term
                #    FTS chunks -> path-only chunks across all 400-source batches) and
                #    merge queues round-robin so every cited path gets at least one slot
                #    before any single wide range or large file consumes ``top_k``.
                # 4. When both legs hit (or multiple queries merge on one leg), emit
                #    strictly descending rank-ordered scores so downstream boost stages
                #    never invert BM25 rank order.
                filter_clauses = (
                    f"{ns_clause} {scope_clause} {metadata_clause} "
                    f"{source_clause} {_VISIBLE_SOURCE_C}"
                )
                candidate_sources = _query_cited_candidate_sources(
                    conn,
                    cited_paths,
                    filter_clauses=filter_clauses,
                    filter_params=filter_params,
                )
                resolved = _resolve_cited_sources(
                    cited_paths,
                    candidate_sources,
                    query,
                    cited_remaining_query,
                    occurrences=cited_occurrences,
                )
                sources_by_cited = resolved.sources_by_cited
                effective_rem_bodies = [] if resolved.clear_remaining_query else rem_bodies
                excluded_content_sources = list(
                    dict.fromkeys(
                        src
                        for p, srcs in sources_by_cited.items()
                        if p not in resolved.caseless_bare_cited or not effective_rem_bodies
                        for src in srcs
                    )
                )
                content_rows, content_queries_with_hits = _query_cited_content_leg(
                    conn,
                    bodies=bodies,
                    content_fallback_bodies=content_fallback_bodies,
                    excluded_sources=excluded_content_sources,
                    skip_content_or=resolved.clear_remaining_query,
                    filter_clauses=filter_clauses,
                    tie_break=tie_break,
                    filter_params=filter_params,
                    id_pos=id_pos,
                    top_k=top_k,
                )

                active_cited = list(sources_by_cited)
                file_rows: list = []
                ranked_queues: list[tuple[int, int, list]] = []
                any_queue_multi_source = False
                if active_cited and top_k > 0:
                    ranked_queues, any_queue_multi_source = _query_cited_file_queues(
                        conn,
                        active_cited=active_cited,
                        sources_by_cited=sources_by_cited,
                        caseless_bare_cited=resolved.caseless_bare_cited,
                        pins_by_cited=resolved.pins_by_cited,
                        sym_ladder_by_parts=sym_ladder_by_parts,
                        effective_rem_bodies=effective_rem_bodies,
                        filter_clauses=filter_clauses,
                        tie_break=tie_break,
                        filter_params=filter_params,
                        id_pos=id_pos,
                        content_pos=content_pos,
                        src_pos=src_pos,
                        heading_pos=heading_pos,
                        start_pos=start_pos,
                        scope_pos=scope_pos,
                        ctx_pos=ctx_pos,
                        ob_pos=ob_pos,
                        oa_pos=oa_pos,
                        top_k=top_k,
                    )
                    file_rows = _merge_cited_queues(ranked_queues, id_pos=id_pos, limit=top_k)

                if file_rows or content_rows:
                    return _combine_cited_legs(
                        file_rows,
                        content_rows,
                        id_pos=id_pos,
                        limit=top_k,
                        content_first=(
                            bool(effective_rem_bodies)
                            and bool(ranked_queues)
                            and all(item[0] == 2 for item in ranked_queues)
                        ),
                        rescore_file_only=(
                            len(ranked_queues) > 1
                            or any_queue_multi_source
                            or any(r[-1] == 0.0 for r in file_rows)
                        ),
                        rescore_content_only=content_queries_with_hits > 1,
                    )

                fallback_rows: list = []
                for body in bodies:
                    fallback_rows = conn.execute(
                        sql,
                        [_restrict_to_column(_FTS_SOURCE_COLUMN, body)] + filter_params + [top_k],
                    ).fetchall()
                    if fallback_rows:
                        break
                return fallback_rows

            rows = await self._run_read_in_thread(db, _query)

        results: list[SearchResult] = []
        for rank_idx, row in enumerate(rows):
            tail = row[-1]
            final_score = abs(float(tail))
            orig_raw = getattr(tail, "raw_score", None)
            results.append(
                SearchResult(
                    chunk=self._row_to_chunk(row[:-1]),
                    score=final_score,
                    rank=rank_idx + 1,
                    source="bm25",
                    raw_score=(
                        float(orig_raw)
                        if (orig_raw is not None and float(orig_raw) != final_score)
                        else None
                    ),
                )
            )
        return results

    @property
    def dense_enabled(self) -> bool:
        """Whether this store can answer a dense search at all.

        False in bm25-only mode (dimension 0), where ``dense_search``
        legitimately returns ``[]``. Callers that report a lookup's outcome to
        a human need this to tell "configured without vectors" apart from
        "searched and found nothing" — the two are the same empty list.
        """
        return self._has_vec_table

    async def dense_search(
        self,
        embedding: list[float],
        top_k: int = 20,
        namespace_filter: NamespaceFilter | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        source_filter: str | None = None,
        *,
        exhaustive: bool = False,
        escalate: bool = True,
        path_visibility: bool = False,
        deadline: float | None = None,
        probe_identity: EmbeddingIdentity | None = None,
    ) -> list[SearchResult]:
        """``escalate=False`` keeps a non-exhaustive search to its first KNN pass.

        ``deadline`` bounds only the wait for a read connection (``_lease_read_db``).

        For a best-effort caller (query expansion's heading probe) a selective
        filter would otherwise drive the larger attempts, up to a full-table
        pass, for a handful of rows; it gets fewer than ``top_k`` instead.
        ``exhaustive`` is one full pass already and ignores it.

        ``probe_identity`` is the identity *embedding* was made under
        (``embedder_identity``). Pass it for a vector fresh from an embedder:
        ``StaleQueryEmbeddingError`` is raised when the store has another one.
        Leave it out for a vector read from the store.
        """
        # bm25-only mode (dimension=0) — no chunks_vec table to query. Return
        # early instead of raising OperationalError that the search pipeline
        # would log as a misleading "Dense search unavailable" warning.
        if not self._has_vec_table:
            return []

        async with (
            self._lease_read_db(deadline=deadline) as db,
            self._verified_probe(db, probe_identity),
        ):
            # Validate the query width HERE, not by sniffing sqlite-vec's error on
            # the first MATCH. ``chunks_vec`` is legitimately empty while chunks
            # survive — ``reset_embedding_meta`` drops and recreates the vector
            # table pending a re-index — and in that window an early ``return []``
            # would turn a wrong-width embedder into "no similar chunks" for
            # ``mem_dedup_scan`` and the similar-chunks endpoint, and into a search
            # with no ``dense_error`` at all (Codex review, #2120). Kept below the
            # BM25-only guard above: dimension-0 stores accept any width by design.
            if len(embedding) != self._dimension:
                raise QueryEmbeddingDimensionError.vetted(
                    f"Embedding dimension mismatch: query has {len(embedding)}d "
                    f"but DB expects {self._dimension}d. "
                    f"Check MEMTOMEM_EMBEDDING__MODEL / "
                    f"MEMTOMEM_EMBEDDING__DIMENSION."
                )

            ns_clause = ""
            ns_fallback_clause = ""
            ns_params: list = []
            if namespace_filter:
                frag, ns_params = namespace_sql(namespace_filter, column_alias="c.")
                if frag:
                    ns_clause = f"AND ({frag})"
                    ns_fallback_clause = f"AND (CASE WHEN ({frag}) THEN 1 ELSE 0 END = 1)"

            # ADR-0011 §6: always-on scope-context fragment.
            scope_frag, scope_params = scope_context_sql(
                scope_filter, project_context_root, column_alias="c."
            )
            scope_clause = f"AND ({scope_frag})"
            scope_fallback_clause = f"AND (CASE WHEN ({scope_frag}) THEN 1 ELSE 0 END = 1)"
            tie_break = scope_sort_priority_case("c.")
            # ``tags_any`` and the public ``source_filter`` are honored, but never
            # in SQL here (#2191/#2221). Either selective predicate in the outer
            # join below would leave the result short of ``top_k``, so the adaptive
            # loop would keep retrying with a larger inner K and eventually scan
            # the full vector table. Filter the bounded KNN result in Python
            # instead: the contract still holds (callers get only matching rows),
            # at the cost of not seeing a match outside the KNN pool.
            required_tags = set(metadata_filter.tags_any) if metadata_filter is not None else set()
            required_source_filter = source_filter
            # The hold gate belongs in the outer SQL result. It preserves the
            # adaptive KNN retry when hidden rows fill the inner pool, while only
            # visible rows are decoded into Python Chunk objects.
            # Dedup neighbours follow the same whole-path rule as the scan pool.
            visibility = visible_path_sql("c.source_file") if path_visibility else VISIBLE_SOURCE_C
            sql_metadata_filter = (
                dataclass_replace(metadata_filter, tags_any=())
                if metadata_filter is not None and metadata_filter.tags_any
                else metadata_filter
            )
            from memtomem.storage import sqlite_backend as _sb

            metadata_frag, metadata_params = _sb._metadata_filter_sql(
                sql_metadata_filter, column_alias="c."
            )
            metadata_clause = f"AND ({metadata_frag})" if metadata_frag else ""

            vec_max_knn_k = _sb.VEC_MAX_KNN_K
            exact_fallback_max_candidates = _sb.EXACT_FALLBACK_MAX_CANDIDATES

            def _query(conn: sqlite3.Connection) -> list:
                # ADR-0011 §6 + PR-D review (round 2): sqlite-vec's
                # ``embedding MATCH ?`` uses the inner ``LIMIT`` as the KNN
                # ``K`` — the namespace / scope filter must run outside that
                # subquery, so the inner K decides how many candidates the
                # outer filter is allowed to see. A *fixed* over-fetch (e.g.
                # ``top_k * 5``) silently drops valid scoped matches when
                # cross-project / cross-namespace skew exceeds that factor.
                #
                # Adaptive over-fetch: try a small K first (fast for the
                # common case where filter passes nearly everything), and if
                # the post-filter result is short of ``top_k`` AND the inner
                # K did not exhaust ``chunks_vec`` (i.e. there could still be
                # filter-passing matches beyond the cutoff), retry with a
                # larger K. Cap retries at the table size so the worst case
                # is "scan every embedding once," which matches the semantics
                # the caller would expect from "find me the nearest scoped
                # row."
                sql = f"""SELECT c.*, sub.distance
                       FROM (
                           SELECT rowid, distance
                           FROM chunks_vec
                           WHERE embedding MATCH ?
                           ORDER BY distance
                           LIMIT ?
                       ) sub
                       JOIN chunks c ON c.rowid = sub.rowid
                       WHERE {visibility} {ns_clause} {scope_clause} {metadata_clause}
                       ORDER BY sub.distance, {tie_break}, c.id
                       LIMIT ?"""
                # Trailing ``c.id`` gives the outer ordering a unique final tiebreak
                # (#516). Note this only stabilizes rows the inner KNN actually
                # returned; sqlite-vec 0.1.9 prunes to the inner ``LIMIT`` with an
                # unstable distance-only sort, so equal-distance rows straddling that
                # inner cutoff are a separate concern handled by the exhaustive
                # evaluation path (see ``dense_search`` replay mode).

                # Total embedding rows — the upper bound for a meaningful KNN K.
                # ``chunks_vec`` is a vec0 *virtual* table, so ``COUNT(*)`` is a
                # full vtab scan on every call, not a stats lookup — memoized per
                # connection behind ``PRAGMA data_version`` instead.
                total_vec_rows = self._cached_vec_row_count(conn)

                # Nothing to search. Returning early also keeps the schedule below
                # monotonic — with a zero row count the clamp would otherwise produce
                # ``[100, 1000, 1]`` and spend three round-trips proving the table is
                # empty (Codex review, #2120).
                if not total_vec_rows:
                    return []

                # The largest inner K this engine will actually accept: never more
                # embeddings than exist, and never more than sqlite-vec's cap (#2119).
                knn_ceiling = min(total_vec_rows, vec_max_knn_k)

                # ``exhaustive`` (deterministic evaluation mode, #1802): sqlite-vec
                # 0.1.9 prunes to the inner ``LIMIT`` with an unstable distance-only
                # sort, so equal-distance rows straddling an adaptive cutoff are
                # selected nondeterministically — a replay diff cannot tolerate that.
                # Scanning every embedding once removes the inner cutoff entirely, so
                # the outer stable ``ORDER BY sub.distance, ..., c.id`` fully
                # determines selection. Costs one full-table KNN pass; acceptable
                # because replay runs off the interactive hot path.
                #
                # That guarantee is simply not purchasable above ``VEC_MAX_KNN_K``:
                # the cutoff cannot be removed, so a clamped "exhaustive" pass would
                # be an ordinary truncated KNN wearing the determinism label, and a
                # replay diff would compare against a silently partial scan. Refuse
                # instead — fail-closed beats a result that lies about its own shape.
                if exhaustive and total_vec_rows > vec_max_knn_k:
                    raise ExhaustiveDenseSearchLimitError.vetted(
                        f"Exhaustive dense search needs to scan all {total_vec_rows} embeddings, "
                        f"but sqlite-vec caps a KNN query at {vec_max_knn_k}. Deterministic "
                        f"replay/evaluation is unavailable on a store this large — run it "
                        f"against a smaller evaluation store, or use ordinary "
                        f"(non-exhaustive) search, whose adaptive over-fetch is clamped and "
                        f"therefore still returns results here."
                    )

                # Schedule: start at the previous fixed factor for the
                # common case, then jump to "essentially unbounded" before
                # giving up. Stop early when an attempt either returned
                # ``top_k`` rows OR already reached the ceiling (no larger K is
                # available, so retrying cannot find more). Clamped and de-duplicated
                # so a large ``top_k`` cannot spend three identical round-trips.
                attempts: list[int] = []
                if exhaustive:
                    schedule = [total_vec_rows or 1]
                elif escalate:
                    schedule = [max(top_k * 5, 100), max(top_k * 50, 1000), total_vec_rows]
                else:
                    schedule = [max(top_k * 5, 100)]
                for raw_k in schedule:
                    clamped = max(1, min(raw_k, knn_ceiling))
                    if clamped not in attempts:
                        attempts.append(clamped)

                rows: list = []
                for inner_k in attempts:
                    try:
                        # With a Python-side tag/source filter the outer ``LIMIT``
                        # must not be ``top_k``: truncating here would drop a matching
                        # row sitting at rank ``top_k + 1`` of the unfiltered order.
                        # Take the whole bounded candidate set and truncate after
                        # filtering. ``inner_k`` still bounds it, and the escalation
                        # check below still counts *unfiltered* rows, so a selective
                        # filter cannot drive another KNN attempt.
                        outer_limit = inner_k if required_tags or required_source_filter else top_k
                        rows = conn.execute(
                            sql,
                            [serialize_f32(embedding), inner_k]
                            + ns_params
                            + scope_params
                            + metadata_params
                            + [outer_limit],
                        ).fetchall()
                    except sqlite3.OperationalError as exc:
                        if "Dimension mismatch" in str(exc):
                            raise QueryEmbeddingDimensionError.vetted(
                                f"Embedding dimension mismatch: query has {len(embedding)}d "
                                f"but DB expects {self._dimension}d. "
                                f"Check MEMTOMEM_EMBEDDING__MODEL / "
                                f"MEMTOMEM_EMBEDDING__DIMENSION."
                            ) from exc
                        # An escalation attempt that hits the engine's k cap must not
                        # throw away what a smaller attempt already returned: the caller
                        # treats ANY exception here as "dense search unavailable" and
                        # drops the whole leg (#2119). Degrade to the candidates in hand
                        # — but ONLY for that one recognized error. A corrupt page or a
                        # failed read is not a recall problem, and answering it with
                        # stale partial rows would hide a broken store (Codex review).
                        if rows and _VEC_K_TOO_LARGE in str(exc):
                            logger.warning(
                                "Dense KNN escalation to k=%d failed (%s); keeping the %d "
                                "candidate(s) from the previous attempt",
                                inner_k,
                                exc,
                                len(rows),
                            )
                            break
                        raise
                    # Done if we hit the requested top_k OR if this attempt already
                    # used the largest K the engine will accept (cannot do better by
                    # retrying).
                    # Held rows are already excluded by SQL. Tag and source filters
                    # remain bounded by the unfiltered candidate count.
                    if len(rows) >= top_k or inner_k >= knn_ceiling:
                        break
                # Indexed rowid-lookup fallback for selective ``SearchMetadataFilter``
                # SQL predicates on stores exceeding ``VEC_MAX_KNN_K``: when adaptive
                # KNN hit the 4,096 ceiling and still returned fewer than ``top_k``
                # rows, count matching visible ``chunks`` rows (using the ``chunks``
                # B-tree indexes, without joining ``chunks_vec``) capped at
                # ``exact_cap + 1`` (up to ``EXACT_FALLBACK_MAX_CANDIDATES = 1024``).
                # Neither ``scope_clause``, ``ns_clause``, nor Python post-filters
                # (``tags_any`` / ``source_filter``) can trigger this probe on their
                # own. When ``0 < candidate_count <= exact_cap``, ``CROSS JOIN``
                # forces SQLite to drive from the indexed ``chunks`` rows into O(1)
                # ``chunks_vec`` rowid point lookups instead of a full ``vec0`` scan.
                has_python_post_filter = bool(required_tags or required_source_filter)
                exact_cap = min(exact_fallback_max_candidates, knn_ceiling)
                need_exact_fallback = (
                    escalate
                    and not exhaustive
                    and total_vec_rows > knn_ceiling
                    and exact_cap > 0
                    and bool(metadata_clause)
                    and len(rows) < top_k
                )
                if need_exact_fallback:
                    # Wrap ``ns_frag`` and ``scope_frag`` in ``CASE WHEN`` so
                    # SQLite cannot pick ``idx_chunks_scope`` or
                    # ``idx_chunks_namespace`` over the selective
                    # ``SearchMetadataFilter`` index (``idx_chunks_language``,
                    # ``idx_chunks_chunk_type``, ``idx_chunks_source``,
                    # ``idx_chunks_created_at``).
                    probe_count_sql = f"""SELECT COUNT(*) FROM (
                           SELECT 1
                           FROM chunks c
                           WHERE {visibility} {ns_fallback_clause} {scope_fallback_clause} {metadata_clause}
                           LIMIT ?
                       )"""
                    candidate_count = conn.execute(
                        probe_count_sql,
                        ns_params + scope_params + metadata_params + [exact_cap + 1],
                    ).fetchone()[0]
                    if 0 < candidate_count <= exact_cap:
                        exact_outer_limit = exact_cap if has_python_post_filter else top_k
                        exact_sql = f"""SELECT c.*, vec_distance_L2(v.embedding, ?) AS distance
                               FROM chunks c
                               CROSS JOIN chunks_vec v ON v.rowid = c.rowid
                               WHERE {visibility} {ns_fallback_clause} {scope_fallback_clause} {metadata_clause}
                               ORDER BY distance, {tie_break}, c.id
                               LIMIT ?"""
                        rows = conn.execute(
                            exact_sql,
                            [serialize_f32(embedding)]
                            + ns_params
                            + scope_params
                            + metadata_params
                            + [exact_outer_limit],
                        ).fetchall()
                return rows

            rows = await self._run_read_in_thread(db, _query)

        # Selective tag/source filtering happens here rather than in the SQL
        # above: the escalation loop must judge attempts on the unfiltered row
        # count, or a rare match reintroduces the full-scan escalation this
        # bounded pass avoids. ``top_k`` is applied after the filters and ranks
        # are assigned last so the returned list stays 1..n contiguous.
        chunks = [(self._row_to_chunk(row[:-1]), row[-1]) for row in rows]
        if required_tags:
            chunks = [pair for pair in chunks if required_tags & set(pair[0].metadata.tags)]
        if required_source_filter:
            chunks = [
                pair
                for pair in chunks
                if match_source_filter_value(
                    required_source_filter, str(pair[0].metadata.source_file)
                )
            ]
        if required_tags or required_source_filter:
            chunks = chunks[:top_k]
        return [
            SearchResult(
                chunk=chunk,
                score=1.0 / (1.0 + distance),
                rank=rank_idx + 1,
                source="dense",
            )
            for rank_idx, (chunk, distance) in enumerate(chunks)
        ]

    async def get_context_windows(
        self,
        source_file: Path,
        anchor_ids: Sequence[UUID],
        window: int,
        *,
        ns_filter: NamespaceFilter | None,
        system_prefixes: Sequence[str],
        scope_filter: ScopeFilter | None,
        project_context_root: Path | None,
        as_of_unix: int | None,
        hide_unavailable: bool,
        deadline: float | None = None,
    ) -> dict[UUID, ContextWindowRows | None]:
        """Physical neighbours plus visible ordinal/total, without listing the file.

        Two shapes of query, and the split is deliberate. The counts come from
        one pass per *file* — a running ``SUM`` over the visibility predicate,
        read off at each anchor's row — so several hits in one file do not
        rescan it, and nothing is deserialised to count it. The neighbours are
        a bounded seek per anchor on ``(start_line, rowid)``: at most
        ``window`` rows each side, whatever the file's length. Neither grows
        with the file, which is the whole point of #2237.

        The counts exclude the anchor row itself (see
        :class:`ContextWindowRows`), so the caller's unconditional ``+ 1``
        carries the #2236 carve-out without either side second-guessing the
        other about whether the anchor is visible.

        A row withheld by a redaction hold (#2777) is neither counted nor
        returned as a neighbour, and each statement judges that in its own
        snapshot, so no neighbour is returned that was withheld when read.
        With ``hide_unavailable`` the same goes for a row ranked search hides
        for any other source hold or a pending check (#3114), with the same
        per-statement judgement; see the protocol for which caller passes it.
        """
        if not anchor_ids:
            return {}

        from memtomem.storage import sqlite_backend as _sb

        norm_source = _sb.norm_path(source_file)
        vis_sql, vis_params = neighbor_visibility_sql(
            ns_filter=ns_filter,
            system_prefixes=system_prefixes,
            scope_filter=scope_filter,
            project_context_root=project_context_root,
            as_of_unix=as_of_unix,
        )
        screen = _row_screen(hide_unavailable)
        # One pass per file. ``ROWS BETWEEN UNBOUNDED PRECEDING AND 1
        # PRECEDING`` is the "strictly before" the ordinal is defined on, and
        # ``SUM(vis) OVER ()`` the file's visible total; subtracting the
        # anchor's own ``vis`` is what leaves the count anchor-free. The
        # ordering matches ``list_chunks_by_source`` exactly, ``rowid``
        # tie-break included — chunks of a virtual source share a
        # ``start_line``, and an ordinal that disagreed with the listing would
        # be a different kind of wrong answer.
        # Nested subqueries rather than a CTE: ``test_mixin_commit_guard``
        # reads a leading ``WITH`` as a possible write, on the grounds that a
        # CTE can end in an INSERT and it should not have to parse one to find
        # out. This spelling is the same plan and is visibly a read.
        wanted = [str(a) for a in anchor_ids]
        # ``deadline`` (a search's ``deadline_ms``) bounds only the wait for a
        # read connection; the reads themselves run to completion.
        async with self._lease_read_db(deadline=deadline) as db:
            rows = db.execute(
                f"""
                SELECT id, start_line, rid, vis, COALESCE(visible_before, 0), visible_all
                FROM (
                    SELECT id, start_line, rid, vis,
                           SUM(vis) OVER (
                               ORDER BY start_line, rid
                               ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                           ) AS visible_before,
                           SUM(vis) OVER () AS visible_all
                    FROM (
                        SELECT id, start_line, rowid AS rid,
                               CASE WHEN ({vis_sql}) AND {screen}
                                    THEN 1 ELSE 0 END AS vis
                        FROM chunks WHERE source_file=?
                    )
                )
                WHERE id IN ({placeholders(len(wanted))})
                """,
                (*vis_params, norm_source, *wanted),
            ).fetchall()

            located = {row[0]: row for row in rows}
            result: dict[UUID, ContextWindowRows | None] = {}
            for anchor_id in anchor_ids:
                row = located.get(str(anchor_id))
                if row is None:
                    # Not a row of this file: deleted, or re-indexed onto another
                    # source between retrieval and here. Callers render it as "no
                    # context", which is now the only way that answer happens.
                    result[anchor_id] = None
                    continue
                _, start_line, rid, vis, visible_before, visible_all = row
                key = (start_line, rid, str(anchor_id))
                result[anchor_id] = ContextWindowRows(
                    before=self._neighbor_rows(
                        db, norm_source, key, window, before=True, screen=screen
                    ),
                    after=self._neighbor_rows(
                        db, norm_source, key, window, before=False, screen=screen
                    ),
                    visible_before=int(visible_before),
                    visible_total_excluding_anchor=int(visible_all or 0) - int(vis),
                )
            return result

    def _neighbor_rows(
        self,
        db: sqlite3.Connection,
        norm_source: str,
        anchor: tuple[int, int, str],
        window: int,
        *,
        before: bool,
        screen: str,
    ) -> list[Chunk]:
        """The ``window`` rows physically adjacent to the anchor.

        Row-value comparison against the composite key so the seek uses
        ``idx_chunks_source_start`` instead of ordering the file. The
        predecessors come back descending — nearest first, which is what the
        ``LIMIT`` has to bound — and are reversed into reading order here.

        The anchor is excluded by id as well as by position. Position alone
        would not do it: this seek reads a later snapshot than the one that
        placed the anchor, and ``upsert_chunks`` updates a row's
        ``start_line`` in place, keeping its ``rowid``. A re-index landing in
        between would move the anchor past its own key and hand it back as one
        of its neighbours — the match rendered as its own context.

        The physical window is chosen first and the rows ``screen`` rejects
        are dropped from it after, in the same statement: filtering before the
        ``LIMIT`` would reach past a withheld row for a more distant one and
        present it as adjacent (#2777).
        """
        if window <= 0:
            return []
        start_line, rid, anchor_id = anchor
        op, direction = ("<", "DESC") if before else (">", "ASC")
        rows = db.execute(
            "SELECT * FROM chunks WHERE rowid IN ("
            f"SELECT rowid FROM chunks WHERE source_file=? AND (start_line, rowid) {op} (?, ?) "
            f"AND id <> ? ORDER BY start_line {direction}, rowid {direction} LIMIT ?"
            f") AND {screen} "  # nosec B608
            f"ORDER BY start_line {direction}, rowid {direction}",
            (norm_source, start_line, rid, anchor_id, window),
        ).fetchall()
        chunks = [self._row_to_chunk(row) for row in rows]
        return list(reversed(chunks)) if before else chunks

    async def recall_chunks(
        self,
        since=None,
        until=None,
        source_filter: str | None = None,
        limit: int = 20,
        namespace_filter: NamespaceFilter | None = None,
        tag_filter: str | None = None,
        scope_filter: ScopeFilter | None = None,
        project_context_root: Path | None = None,
        metadata_filter: SearchMetadataFilter | None = None,
        chunk_ids: Sequence[UUID] | None = None,
    ) -> list[Chunk]:
        conditions: list[str] = [_VISIBLE_SOURCE]
        params: list[object] = []

        if chunk_ids is not None:
            conditions.append(_chunk_ids_sql())
            params.append(_chunk_ids_param(chunk_ids))
        if since is not None:
            conditions.append("created_at >= ?")
            params.append(utc_bound(since))
        if until is not None:
            conditions.append("created_at < ?")
            params.append(utc_bound(until))
        if source_filter is not None:
            conditions.append("source_file LIKE ? ESCAPE '\\'")
            params.append(f"%{escape_like(source_filter)}%")
        if namespace_filter is not None:
            frag, ns_params = namespace_sql(namespace_filter)
            if frag:
                conditions.append(frag)
                params.extend(ns_params)
        if tag_filter is not None:
            # Comma-separated tags = OR matching, the same semantics
            # ``SearchPipeline.search`` now pushes into BM25 (#750, #2191) so
            # the tag-only path ranks the set the keyword path retrieves.
            # Emitted as its own conjunct rather than folded into
            # ``metadata_filter``: a caller may pass both, and the two
            # constraints AND together like every other pair of filters.
            tags = parse_tag_filter(tag_filter)
            if tags:
                conditions.append(f"({_tags_any_sql('chunks.')})")
                params.append(_tags_any_param(tags))

        from memtomem.storage import sqlite_backend as _sb

        metadata_frag, metadata_params = _sb._metadata_filter_sql(metadata_filter)
        if metadata_frag:
            conditions.append(metadata_frag)
            params.extend(metadata_params)

        # ADR-0011 §6: always-on scope-context fragment.
        scope_frag, scope_params = scope_context_sql(scope_filter, project_context_root)
        conditions.append(scope_frag)
        params.extend(scope_params)

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)

        # ``id DESC`` is the final, total tie-break. ``created_at`` is stored at
        # microsecond precision, so distinct writes almost never tie on the
        # first key; rows migrated from the old second-precision format (or
        # written in the same microsecond) still need the page boundary
        # decided, not left to whatever order SQLite chose (#516). Mixed
        # precisions compare correctly: both are UTC ISO-8601 strings and the
        # fractional part only extends the prefix.
        sql = (
            f"SELECT * FROM chunks {where} "
            f"ORDER BY created_at DESC, {scope_sort_priority_case()}, id DESC LIMIT ?"
        )
        async with self._lease_read_db() as db:
            rows = await self._run_read_in_thread(
                db, lambda conn: conn.execute(sql, params).fetchall()
            )
        return [self._row_to_chunk(row) for row in rows]

    async def get_timeline_created_at(
        self,
        *,
        since: datetime | None = None,
        namespace_filter: NamespaceFilter | None = None,
        project_context_root: Path | None = None,
    ) -> list[str]:
        """Return ``created_at`` timestamps for visible chunks since *since*.

        Reuses the same visibility, namespace, and ADR-0011 scope rules as
        :meth:`recall_chunks` so ``GET /api/timeline/activity`` counts the
        exact corpus the timeline and Home surfaces display.
        """
        conditions: list[str] = [_VISIBLE_SOURCE]
        params: list[object] = []
        if since is not None:
            conditions.append("created_at >= ?")
            params.append(utc_bound(since))
        if namespace_filter is not None:
            frag, ns_params = namespace_sql(namespace_filter)
            if frag:
                conditions.append(frag)
                params.extend(ns_params)
        scope_frag, scope_params = scope_context_sql(None, project_context_root)
        conditions.append(scope_frag)
        params.extend(scope_params)
        sql = f"SELECT created_at FROM chunks WHERE {' AND '.join(conditions)}"  # nosec B608
        async with self._lease_read_db() as db:
            rows = db.execute(sql, params).fetchall()
        return [str(row[0]) for row in rows if row[0]]

    async def sum_chunk_content_chars(
        self,
        chunk_ids: Sequence[UUID],
        project_context_root: Path | None = None,
    ) -> tuple[int, int]:
        """Return ``(count, total_content_chars)`` without materializing rows.

        Applies the same id filter and always-on ADR-0011 scope fragment
        ``recall_chunks`` would, so the count agrees with what a recall of
        the same ids under the same project context would return.

        The character total is not a bound on the prompt a caller will
        eventually build: headers, source paths, and separators push the
        formatted length higher, while stripping leading/trailing whitespace
        can pull it lower by an arbitrary amount. The unit is characters
        (SQLite ``LENGTH()`` counts characters on TEXT, not UTF-8 bytes), but
        callers must apply any hard size limit to the assembled body.
        """
        conditions = [_chunk_ids_sql(), _VISIBLE_SOURCE]
        params: list[object] = [_chunk_ids_param(chunk_ids)]
        scope_frag, scope_params = scope_context_sql(None, project_context_root)
        conditions.append(scope_frag)
        params.extend(scope_params)
        async with self._lease_read_db() as db:
            row = db.execute(
                f"SELECT COUNT(*), COALESCE(SUM(LENGTH(content)), 0) FROM chunks "
                f"WHERE {' AND '.join(conditions)}",
                params,
            ).fetchone()
        return int(row[0]), int(row[1])

    async def search_source_files_by_content(self, query: str, limit: int = 10000) -> list[Path]:
        term = query.strip()
        if not term:
            return []
        escaped_term = f"%{escape_like(term)}%"
        escaped_json_term = f"%{escape_like(json.dumps(term, ensure_ascii=True)[1:-1])}%"
        sql = (
            "SELECT source_file FROM chunks "
            f"WHERE {_VISIBLE_SOURCE} AND (content LIKE ? ESCAPE '\\' "
            "   OR heading_hierarchy LIKE ? ESCAPE '\\' "
            "   OR heading_hierarchy LIKE ? ESCAPE '\\') "
            "GROUP BY source_file "
            "ORDER BY MAX(updated_at) DESC, source_file "
            "LIMIT ?"
        )
        sql_params = (escaped_term, escaped_term, escaped_json_term, limit)
        async with self._lease_read_db() as db:
            rows = await self._run_read_in_thread(
                db, lambda conn: conn.execute(sql, sql_params).fetchall()
            )
        return [Path(row[0]) for row in rows]

    async def get_source_files_page(
        self,
        *,
        after: str | None,
        limit: int,
        source_filter: str | None = None,
        namespace: str | None = None,
        system_prefixes: Sequence[str] = (),
    ) -> tuple[list[tuple[Path, int, str | None, str | None, int, int, int]], str | None]:
        """One page of :meth:`get_source_files_with_counts`, filtered before ``LIMIT``.

        Rows come in ``source_file`` order, starting strictly after ``after``;
        held, pending and policy-derived hidden files, files ``source_filter``
        rejects and files :func:`source_namespaces_admit` drops never take a slot.
        Returns ``(rows, next_cursor)``. ``next_cursor`` is the stored
        ``source_file`` of the last row when more follow, else ``None``; it is the
        raw key, because the ``Path`` in a row can spell it differently (a POSIX
        path read on Windows) and would resume at the wrong place.

        One statement, so the page and its aggregates come from one snapshot. A
        traversal of a changing store never repeats a file, but misses files
        added before its cursor and reports each page as of its own read.

        ``namespace="!system"`` lists what an omitted namespace lists: this
        listing has no ambient namespace to override, and both the prefilter
        and ``memtomem_list_admit`` would otherwise read it as a namespace name.
        """
        if namespace == NON_SYSTEM_NAMESPACES:
            namespace = None
        where = ["chunks.source_file > ?"]
        params: list[object] = [after or ""]
        if namespace:
            # A superset of token membership (a token is a substring of the
            # value it came from); ``memtomem_list_admit`` stays the authority.
            where.append("instr(chunks.namespace, ?) > 0")
            params.append(namespace)
        having: list[str] = []
        if source_filter:
            having.append("memtomem_source_match(?, chunks.source_file)")
            params.append(source_filter)
        having.append("memtomem_list_admit(GROUP_CONCAT(DISTINCT chunks.namespace), ?, ?)")
        params += [namespace, json.dumps(list(system_prefixes))]
        having.append(VISIBLE_SOURCE_PATH)
        params.append(limit + 1)
        async with self._lease_read_db() as db:
            rows = db.execute(
                "SELECT c.source_file, COUNT(*), MAX(c.updated_at), GROUP_CONCAT(DISTINCT c.namespace),"
                " CAST(AVG(LENGTH(c.content)/3) AS INTEGER),"
                " MIN(LENGTH(c.content)/3),"
                " MAX(LENGTH(c.content)/3)"
                " FROM (SELECT chunks.source_file FROM chunks"  # nosec B608 — fixed fragments, values bound
                f" WHERE {' AND '.join(where)}"
                f" GROUP BY chunks.source_file HAVING {' AND '.join(having)}"
                " ORDER BY chunks.source_file LIMIT ?) AS page"
                " JOIN chunks c ON c.source_file = page.source_file"
                " GROUP BY c.source_file ORDER BY c.source_file",
                params,
            ).fetchall()
        next_cursor = rows[limit - 1][0] if len(rows) > limit else None
        return [
            (Path(row[0]), row[1], row[2], row[3], row[4] or 0, row[5] or 0, row[6] or 0)
            for row in rows[:limit]
        ], next_cursor

    async def get_source_summaries(
        self, *, paths: Sequence[str] | None = None
    ) -> dict[str, tuple[list[str], str]]:
        """Return ``{source_file_path_str: (heading_hierarchy, first_chunk_content)}``.

        The "first chunk" is the section with the smallest ``start_line`` per
        source. Powers the Source tab's heuristic preview (first heading +
        first paragraph) — drives the fallback shown when no AI summary has
        been generated yet, or when the LLM is disabled. Pure read-side
        aggregation; no LLM, no extra storage column. Hidden sources are
        left out at read time: each SQL statement (and each batch when
        ``paths`` exceeds the parameter ceiling) sees the holds committed
        before it, not holds committed later.

        When ``paths`` is provided, only those ``source_file`` values are
        queried (chunked to stay below SQLite's parameter ceiling).
        """
        unique_paths: list[str] | None = None
        if paths is not None:
            unique_paths = list(dict.fromkeys(paths))
            if not unique_paths:
                return {}

        visibility_sql = visible_path_sql("f.source_file")

        def _fetch_all(conn: sqlite3.Connection) -> list[tuple[str, str | None, str | None]]:
            if unique_paths is None:
                sql = (
                    "SELECT f.source_file, f.content, f.heading_hierarchy FROM ("
                    "  SELECT source_file, content, heading_hierarchy,"
                    "         ROW_NUMBER() OVER ("
                    "           PARTITION BY source_file ORDER BY start_line, rowid"
                    "         ) AS rn"
                    "  FROM chunks"
                    f") AS f WHERE f.rn = 1 AND {visibility_sql}"  # nosec B608
                )
                return conn.execute(sql).fetchall()

            collected: list[tuple[str, str | None, str | None]] = []
            batch_size = 500
            for i in range(0, len(unique_paths), batch_size):
                batch = unique_paths[i : i + batch_size]
                marks = placeholders(len(batch))
                sql = (
                    "SELECT f.source_file, f.content, f.heading_hierarchy FROM ("
                    "  SELECT source_file, content, heading_hierarchy,"
                    "         ROW_NUMBER() OVER ("
                    "           PARTITION BY source_file ORDER BY start_line, rowid"
                    "         ) AS rn"
                    "  FROM chunks"
                    f"  WHERE source_file IN ({marks})"  # nosec B608
                    f") AS f WHERE f.rn = 1 AND {visibility_sql}"  # nosec B608
                )
                collected.extend(conn.execute(sql, batch).fetchall())
            return collected

        async with self._lease_read_db() as db:
            # The screen is path-level, so it runs on the one row kept per file.
            rows = await self._run_read_in_thread(db, _fetch_all)
        result: dict[str, tuple[list[str], str]] = {}
        for source, content, hh_json in rows:
            try:
                hh = list(json.loads(hh_json)) if hh_json else []
            except (json.JSONDecodeError, TypeError):
                hh = []
            result[source] = (hh, content or "")
        return result

    async def iter_chunks_for_audit(
        self,
        *,
        scope: str,
        source_exact: Path | None = None,
        source_prefix: Path | None = None,
        project_root: Path | None = None,
        batch_size: int = 500,
    ) -> AsyncIterator[ChunkAuditRow]:
        """Stream chunks in ``scope`` for a privacy audit walk.

        Independent of search / recall: no embedding lookup, no tag
        decode, no UI-side ordering. Uses ``ORDER BY id`` (PK) with a
        keyset cursor so pagination stays stable even if rows mutate
        between batches (the audit is read-only by contract, but cursor
        stability is cheaper to guarantee than to debug).

        ``source_exact`` and ``source_prefix`` are mutually exclusive
        contracts owned by the caller (CLI ``--source`` resolver). Both
        are normalised via :func:`norm_path` before the query, mirroring
        the storage layer's existing source-path equality contract used
        by :meth:`list_chunks_by_source` and friends.

        ``project_root`` is the ADR-0011 / ADR-0016 / issue #934 cross-
        project isolation gate. When ``scope`` is a project tier
        (``project_shared`` / ``project_local``) and multiple project
        roots share the same SQLite DB, the caller passes the current
        project root so the audit only walks rows owned by that root.
        ``None`` (the default) means "no project filter" — the
        ``--scope=user`` path always passes ``None`` because the user
        tier is global by design. Mixing ``scope='user'`` with a
        non-None ``project_root`` is a caller bug and is rejected up
        front; user-tier rows have ``project_root IS NULL`` in the
        chunks table so the filter would silently elide every user row.
        """
        if source_exact is not None and source_prefix is not None:
            raise ValueError(
                "iter_chunks_for_audit: source_exact and source_prefix are mutually exclusive"
            )
        if scope == "user" and project_root is not None:
            raise ValueError(
                "iter_chunks_for_audit: project_root must be None when scope='user' "
                "(user-tier rows have project_root IS NULL by contract)"
            )

        from memtomem.storage import sqlite_backend as _sb

        where_parts = ["COALESCE(scope, 'user') = ?"]
        params: list[object] = [scope]
        if project_root is not None:
            # ADR-0011 / issue #934 cross-project isolation. ``project_root``
            # in the chunks table is the string returned by ``norm_path``
            # at write time, so we apply the same normalisation here to
            # keep the equality contract byte-exact across platforms (the
            # source-path normalisation pattern above).
            where_parts.append("project_root = ?")
            params.append(_sb.norm_path(project_root))
        if source_exact is not None:
            where_parts.append("source_file = ?")
            params.append(_sb.norm_path(source_exact))
        elif source_prefix is not None:
            prefix = _sb.norm_path(source_prefix)
            # Component-aware prefix: anchor on ``<prefix><sep>`` so a request
            # for ``docs`` does not match ``docsuite``. ``norm_path`` already
            # resolves symlinks and folds the Unicode form (macOS) so the prefix and stored
            # paths share the same canonical form.
            #
            # ``substr(...) = ?`` instead of ``LIKE``: SQLite's built-in LIKE
            # is case-insensitive for ASCII by default, and COLLATE BINARY
            # does not override LIKE — so ``LIKE 'docs/%'`` would also match
            # ``DOCS/foo.md`` on a case-sensitive filesystem and turn an
            # audit ``--source docs`` into a false-positive over an unrelated
            # tree (Codex review on #905 P2-a). ``substr`` equality is a
            # binary string compare, case-sensitive, and avoids the LIKE /
            # GLOB metacharacter escape contract entirely.
            #
            # Separator is platform-native: stored paths come from
            # ``norm_path`` → ``Path.resolve()`` which emits ``\`` on Windows
            # and ``/`` on POSIX. Hardcoding ``/`` would build a prefix like
            # ``C:\repo\docs/`` on Windows and silently match no rows under
            # ``C:\repo\docs\...`` (Codex P2-b). Strip both separator forms
            # from the input so a caller passing a POSIX-style filter on
            # Windows (e.g. ``--source docs/sub``) still anchors correctly.
            anchored = prefix.rstrip("/\\") + os.sep
            where_parts.append("substr(source_file, 1, ?) = ?")
            params.append(len(anchored))
            params.append(anchored)

        where_sql = " AND ".join(where_parts)

        last_id: str | None = None
        while True:
            if last_id is None:
                query = (
                    "SELECT id, source_file, content, COALESCE(scope, 'user'), "
                    "project_root FROM chunks "
                    f"WHERE {where_sql} ORDER BY id LIMIT ?"
                )
                batch_params = (*params, batch_size)
            else:
                query = (
                    "SELECT id, source_file, content, COALESCE(scope, 'user'), "
                    "project_root FROM chunks "
                    f"WHERE {where_sql} AND id > ? ORDER BY id LIMIT ?"
                )
                batch_params = (*params, last_id, batch_size)

            async with self._lease_read_db() as db:
                rows = db.execute(query, batch_params).fetchall()
            if not rows:
                return

            for row in rows:
                chunk_id, source_file, content, row_scope, row_project_root = row
                yield ChunkAuditRow(
                    chunk_id=str(chunk_id),
                    source=Path(source_file),
                    content=str(content),
                    scope=str(row_scope),
                    project_root=Path(row_project_root) if row_project_root else None,
                )
            last_id = str(rows[-1][0])
            if len(rows) < batch_size:
                return
