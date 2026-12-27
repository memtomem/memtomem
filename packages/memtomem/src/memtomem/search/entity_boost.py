"""Entity-match scoring — boost chunks whose extracted entities match the query.

Stage 7b of the keyword search path. Entities are extracted from the *query*
with the regex extractor (:mod:`memtomem.tools.entity_extraction`, never the
LLM path — search latency) and matched against ``chunk_entities`` rows written
by ``mem_entity_scan``.

The boost is **presence-only**: stored ``confidence`` mixes two uncalibrated
scales (hardcoded per-pattern regex values vs model-supplied LLM values), so it
gates candidate rows via ``min_confidence`` but never shapes the factor.
Coverage is sparse by construction — rows exist only for chunks a scan has
visited — so a chunk with no matching entities keeps its score exactly
(factor 1.0). This stage only ever promotes; it never penalizes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace as dataclass_replace
import re

from memtomem.models import CODE_CHUNK_TYPES, Chunk, ChunkType, SearchResult
from memtomem.search.access import boosted_score

# Deterministic cap on the query-side entity set. Bounds both the SQL OR-clause
# and the coverage denominator; not a config knob because it exists to keep the
# query bounded, not to tune ranking.
_MAX_QUERY_ENTITIES = 8


def entity_boost_factor(matched: int, total: int, max_boost: float = 1.5) -> float:
    """Coverage-based boost factor.

    matched=0            → 1.0        (no boost)
    matched=total        → max_boost  (every query entity present)
    matched=total/2      → midpoint

    ``total <= 0`` (no entities in the query) yields 1.0 — the caller should
    skip the stage entirely in that case.
    """
    if total <= 0 or matched <= 0:
        return 1.0
    coverage = min(matched, total) / total
    return 1.0 + (max_boost - 1.0) * coverage


def extract_query_entities(
    query: str,
    entity_types: Sequence[str],
    max_entities: int = _MAX_QUERY_ENTITIES,
) -> list[tuple[str, str]]:
    """Extract match keys ``(entity_type, lowercased value)`` from a query.

    Wraps the regex extractor. Two query-side adjustments over raw extraction:

    - ``technology`` hits are re-checked with a word-boundary match. The
      extractor's known-tech scan applies the same boundary, so this no longer
      drops anything; it stays because in a 3-word query one phantom hit
      ("git" inside "digit") would be a third of the coverage denominator.
    - The result is capped deterministically by ``(position, type, value)`` so
      the same query always yields the same key set — the boost has to be
      reproducible for cached and replayed searches.

    Values are folded with :func:`~memtomem.tools.entity_extraction.fold_entity_value`
    (ASCII-only, matching the SQLite collation that does the actual comparison)
    rather than ``str.lower()``, so the keys this returns mean exactly what the
    storage lookup will match.
    """
    if not query or not entity_types:
        return []

    from memtomem.tools.entity_extraction import extract_entities, fold_entity_value

    extracted = extract_entities(query, list(entity_types))
    if not extracted:
        return []

    ordered = sorted(
        extracted, key=lambda e: (e.position, e.entity_type, fold_entity_value(e.entity_value))
    )

    keys: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for e in ordered:
        value = fold_entity_value(e.entity_value)
        if e.entity_type == "technology" and not _is_word_boundary_match(query, value):
            continue
        key = (e.entity_type, value)
        if key in seen:
            continue
        seen.add(key)
        keys.append(key)
        if len(keys) >= max_entities:
            break
    return keys


def _is_word_boundary_match(query: str, value: str) -> bool:
    """Whether ``value`` appears in ``query`` as a whole word.

    A neighbouring word character blocks the match ("git" in "digit", "rest" in
    "resté"), except a Hangul, kana or Han one: those scripts attach particles
    and words to a Latin term with no space ("sqlite를", "redisで", "用python"),
    and treating them as part of the word dropped the entity from every query
    written that way, while the chunk side still records it. The class is the
    extractor's own, so the chunk-side patterns cut words at the same places.
    """
    from memtomem.tools.entity_extraction import _NON_CJK_WORD_CHAR as blocked

    pattern = rf"(?<!{blocked}){re.escape(value)}(?!{blocked})"
    return re.search(pattern, query, re.IGNORECASE) is not None


def apply_entity_boost(
    results: list[SearchResult],
    matches: dict[str, set[tuple[str, str]]],
    total_query_entities: int,
    max_boost: float = 1.5,
) -> list[SearchResult]:
    """Apply entity-match boost to search results and re-sort.

    Args:
        results: Search results to boost.
        matches: Mapping of chunk_id (str) → set of matched ``(type, value)``
            keys. Chunks absent from the mapping are left at factor 1.0.
        total_query_entities: Size of the query entity set (the coverage
            denominator).
        max_boost: Maximum multiplier for a chunk matching every query entity.

    Returns:
        Re-sorted results with boosted scores.
    """
    if not results or total_query_entities <= 0:
        return results

    boosted = []
    for r in results:
        matched = len(matches.get(str(r.chunk.id), ()))
        factor = entity_boost_factor(matched, total_query_entities, max_boost)
        boosted.append(dataclass_replace(r, score=boosted_score(r.score, factor)))

    boosted.sort(key=lambda r: r.score, reverse=True)

    return [dataclass_replace(r, score=r.score, rank=i + 1) for i, r in enumerate(boosted)]


_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
_QUALIFIED_DOUBLE_COLON_RE = re.compile(
    r"(?:[A-Za-z0-9_./\\-]+\.[A-Za-z0-9]+|[A-Za-z_][A-Za-z0-9_]*)(?:::[A-Za-z_][A-Za-z0-9_]*)+"
)
_DOTTED_IDENT_RE = re.compile(
    r"(?<![/\w.\\])([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+)(?![/\w])"
)
_EMPTY_CALL_IDENT_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)\(\)")
_ASCII_IDENT_RE = re.compile(r"(?<![A-Za-z0-9_.])([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_])")
_CODE_DEF_LINE_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?"
    r"(?:def|class|function|interface|enum|type|struct|trait|fn|func|sub)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_JS_CONST_FN_DEF_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=",
    re.MULTILINE,
)

# Common file/domain suffixes excluded when deciding whether ``A.b`` is a code
# member reference (``CodeVerifier.check``) versus a filename or domain
# (``pipeline.py``, ``example.com``).
_NON_SYMBOL_DOT_TAILS: frozenset[str] = frozenset(
    {
        "bak",
        "bash",
        "c",
        "cc",
        "cfg",
        "cjs",
        "com",
        "conf",
        "cpp",
        "cs",
        "css",
        "cts",
        "cxx",
        "db",
        "dev",
        "env",
        "go",
        "h",
        "hh",
        "hpp",
        "htm",
        "html",
        "hxx",
        "ini",
        "io",
        "java",
        "js",
        "json",
        "jsx",
        "kt",
        "kts",
        "lock",
        "log",
        "lua",
        "markdown",
        "md",
        "mjs",
        "mts",
        "net",
        "org",
        "php",
        "pl",
        "proto",
        "ps1",
        "py",
        "pyi",
        "r",
        "rb",
        "rs",
        "rst",
        "scala",
        "scss",
        "sh",
        "sql",
        "svg",
        "swift",
        "tmp",
        "toml",
        "ts",
        "tsx",
        "txt",
        "vue",
        "xml",
        "yaml",
        "yml",
        "zsh",
    }
)

_PROSE_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "catch",
        "do",
        "elif",
        "else",
        "for",
        "from",
        "how",
        "if",
        "in",
        "into",
        "is",
        "it",
        "no",
        "not",
        "of",
        "on",
        "or",
        "return",
        "switch",
        "the",
        "this",
        "to",
        "use",
        "using",
        "what",
        "when",
        "where",
        "while",
        "why",
        "with",
    }
)


def _is_compound_code_identifier(ident: str) -> bool:
    """True when *ident* has unambiguous code-identifier structure.

    Accepts ``snake_case`` / ``_private`` / ``SCREAMING_SNAKE`` (contains ``_``
    plus at least one ASCII letter) and multi-segment ``camelCase`` /
    ``PascalCase`` / ``ACRONYMCase`` (2+ segments under ``extract_camel_subtokens``).
    Plain single-word prose tokens (``"How"``, ``"Fix"``, ``"memory"``) return
    ``False`` so natural-language prose queries never trigger false symbol boosts.
    """
    if len(ident) < 2 or not any(ch.isalpha() for ch in ident):
        return False
    if "_" in ident:
        return True
    from memtomem.storage.fts_tokenizer import extract_camel_subtokens

    return bool(extract_camel_subtokens(ident))


def extract_query_code_symbols(
    query: str,
    max_symbols: int = _MAX_QUERY_ENTITIES,
) -> list[str]:
    """Extract deterministic ASCII-lowercased code symbol names from *query*.

    Recognizes four unambiguous code-symbol forms without firing on plain prose:
    1. ``::``-qualified symbol suffixes (``path.py::Class::method``, ``Mod::sym``).
    2. Backticked code identifiers / calls / member accesses (```` `retry` ````,
       ```` `store.get()` ````).
    3. Call-syntax identifiers (``retry()``) and dotted member identifiers
       (``CodeVerifier.check``, excluding file extensions and domain suffixes).
    4. Compound identifiers anywhere in the query (``snake_case``, ``_private``,
       ``SCREAMING_SNAKE_CASE``, ``camelCase``, ``PascalCase``, ``ACRONYMCase``).
    """
    if not query or max_symbols <= 0:
        return []

    from memtomem.storage.sqlite_helpers import (
        QUERY_CITATION_EXTENSIONS,
        _QUERY_CITATION_RE,
        _QUERY_FILE_PREFIX_RE,
        _QUERY_MD_EMPH_RE,
    )

    scrubbed = _URL_RE.sub(lambda m: " " * len(m.group(0)), query)
    citation_probe = _QUERY_MD_EMPH_RE.sub(
        lambda m: " " * len(m[1]) + m[2] + " " * len(m[1]),
        scrubbed,
    )
    citation_probe = _QUERY_FILE_PREFIX_RE.sub(lambda m: " " * len(m[0]), citation_probe)
    known_exts = QUERY_CITATION_EXTENSIONS | _NON_SYMBOL_DOT_TAILS

    candidates: list[tuple[int, str]] = []
    masked_spans: list[tuple[int, int]] = []

    def _record(pos: int, raw: str, *, allow_simple: bool) -> None:
        cleaned = raw.strip("_")
        if not cleaned or not any(ch.isalpha() for ch in raw):
            return
        folded = raw.lower()
        if not allow_simple and not _is_compound_code_identifier(raw):
            return
        if allow_simple and (len(raw) < 2 or folded in _PROSE_STOPWORDS):
            return
        candidates.append((pos, folded))

    def _in_masked(pos: int, end_pos: int | None = None) -> bool:
        stop = pos + 1 if end_pos is None else end_pos
        return any(start < stop and pos < end for start, end in masked_spans)

    def _extend_past_pytest_param(end_idx: int) -> int:
        if end_idx < len(scrubbed) and scrubbed[end_idx] == "[":
            close_bracket = scrubbed.find("]", end_idx + 1)
            if close_bracket != -1 and "\n" not in scrubbed[end_idx : close_bracket + 1]:
                return close_bracket + 1
        return end_idx

    # 0. Whole file/path citations (POSIX ``/``, Windows ``\``, ``@``, ``~/``,
    # ``file:``, ``:line``, ``#L10``, Korean postpositions like ``code_refs.py를``):
    # mask the entire path+coordinate span and record only ``::Symbol`` segments.
    for m in _QUERY_CITATION_RE.finditer(citation_probe):
        if m["ext"].lower() not in known_exts:
            continue
        span_start = m.start()
        if (
            span_start >= 5
            and scrubbed[span_start - 5 : span_start].lower() == "file:"
            and citation_probe[span_start - 5 : span_start] == "     "
        ):
            span_start -= 5
        span_end = _extend_past_pytest_param(m.end())
        masked_spans.append((span_start, span_end))
        sym_raw = m["symbol"]
        if sym_raw:
            sym_offset = m.start("symbol")
            for seg in re.split(r"(?:::|\.)", sym_raw):
                if seg:
                    _record(sym_offset, seg, allow_simple=True)
                    sym_offset += len(seg) + 1

    # 1. Remaining ``Namespace::Symbol`` qualifiers without a file extension.
    for m in _QUALIFIED_DOUBLE_COLON_RE.finditer(scrubbed):
        if _in_masked(m.start(), m.end()):
            continue
        full = m.group(0)
        masked_spans.append((m.start(), _extend_past_pytest_param(m.end())))
        parts = full.split("::")
        offset = m.start()
        for idx, part in enumerate(parts):
            if idx == 0:
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) and _is_compound_code_identifier(
                    part
                ):
                    _record(offset, part, allow_simple=False)
            else:
                _record(offset, part, allow_simple=True)
            offset += len(part) + 2

    # 2. Backticked code spans: `` `retry` ``, `` `CodeVerifier.check()` ``.
    for m in _BACKTICK_SPAN_RE.finditer(scrubbed):
        raw_inner = m.group(1)
        lead_ws = len(raw_inner) - len(raw_inner.lstrip())
        inner = raw_inner.strip()
        inner_offset = m.start() + 1 + lead_ws
        if "/" not in inner and "\\" not in inner:
            for sub in re.finditer(r"[A-Za-z_][A-Za-z0-9_]*", inner):
                abs_start = inner_offset + sub.start()
                abs_end = inner_offset + sub.end()
                if _in_masked(abs_start, abs_end):
                    continue
                _record(abs_start, sub.group(0), allow_simple=True)
        masked_spans.append((m.start(), m.end()))

    # 3a. Empty-parens call-syntax identifiers: ``retry()``, ``get_user()``.
    # Unquoted non-empty ``word(...)`` is deliberately excluded here so English
    # prose plurals/parentheticals (``file(s)``, ``error(s)``, ``item(1)``)
    # never become simple symbols; compound calls like ``get_user(req)`` are
    # picked up in Step 4 and backticked `` `retry(req)` `` in Step 2.
    for m in _EMPTY_CALL_IDENT_RE.finditer(scrubbed):
        if not _in_masked(m.start(1), m.end(1)):
            _record(m.start(1), m.group(1), allow_simple=True)

    # 3b. Dotted member identifiers: ``CodeVerifier.check``, ``self._check_symbol``.
    for m in _DOTTED_IDENT_RE.finditer(scrubbed):
        if _in_masked(m.start(1), m.end(1)):
            continue
        dotted = m.group(1)
        segs = dotted.split(".")
        if segs[-1].lower() in known_exts:
            masked_spans.append((m.start(1), m.end(1)))
            continue
        offset = m.start(1)
        for idx, seg in enumerate(segs):
            if seg.lower() not in {"self", "cls", "this", "super"}:
                _record(offset, seg, allow_simple=(idx > 0))
            offset += len(seg) + 1

    # 4. Compound identifiers anywhere else in the query.
    for m in _ASCII_IDENT_RE.finditer(scrubbed):
        if _in_masked(m.start(1), m.end(1)):
            continue
        _record(m.start(1), m.group(1), allow_simple=False)

    if not candidates:
        return []

    candidates.sort(key=lambda item: item)
    result: list[str] = []
    seen: set[str] = set()
    for _pos, sym in candidates:
        if sym in seen:
            continue
        seen.add(sym)
        result.append(sym)
        if len(result) >= max_symbols:
            break
    return result


def _owned_chunk_content(chunk: Chunk) -> str:
    """Return *chunk*'s body with borrowed ``overlap_before`` / ``overlap_after`` stripped."""
    content = chunk.content
    if not content:
        return ""
    meta = chunk.metadata
    if meta.overlap_before <= 0 and meta.overlap_after <= 0:
        return content
    if chunk.line_map is not None:
        from memtomem.chunking.base import split_source_lines

        lines = split_source_lines(content)
        if len(lines) == len(chunk.line_map):
            owned_lines = [ln for ln, line_no in zip(lines, chunk.line_map) if line_no > 0]
            if owned_lines:
                return "\n".join(owned_lines)
    total = len(content)
    start = max(0, min(meta.overlap_before, total))
    end = max(start, total - max(0, meta.overlap_after))
    if meta.overlap_before > 0:
        while start < end and content[start] in ("\r", "\n"):
            start += 1
    if meta.overlap_after > 0:
        while end > start and content[end - 1] in ("\r", "\n"):
            end -= 1
    return content[start:end]


def _extract_markdown_fenced_bodies(
    owned_content: str,
    *,
    retrieval_context: str,
    source_read_only: bool,
    has_fence_cue: bool,
) -> list[str]:
    """Extract fenced code bodies from a ``MARKDOWN_SECTION`` chunk's owned text.

    Handles ``bound_chunks`` continuation fragments that begin *inside* an
    already-open code fence and close it mid-fragment before trailing prose
    (with or without ``enrich_markdown_code_fences`` enabled): when the first
    fence delimiter in a continuation fragment has no info string and no
    matching bare closer of its own in the remainder of the fragment, the lines
    before that delimiter are treated as fenced code and the lines after it are
    parsed normally so trailing prose stays untouched.
    """
    if not owned_content:
        return []
    if "```" not in owned_content and "~~~" not in owned_content:
        return [owned_content] if has_fence_cue else []

    from memtomem.chunking.base import split_source_lines
    from memtomem.chunking.markdown import _FENCE_OPEN_RE, _fence_spans

    ctx_lines = [ln.strip() for ln in retrieval_context.splitlines()] if retrieval_context else []
    frag_lines = [ln for ln in ctx_lines if ln.startswith("Fragment ")]
    if frag_lines:
        is_continuation = not any(ln.startswith("Fragment 1/") for ln in frag_lines)
    else:
        is_continuation = source_read_only

    lines = split_source_lines(owned_content)
    if is_continuation:
        first_fence_idx = next(
            (idx for idx, ln in enumerate(lines) if _FENCE_OPEN_RE.match(ln) is not None),
            -1,
        )
        if first_fence_idx >= 0:
            first_m = _FENCE_OPEN_RE.match(lines[first_fence_idx])
            if first_m is not None and not first_m.group(2).strip():
                tail_lines = lines[first_fence_idx + 1 :]
                tail_spans = _fence_spans(tail_lines)
                has_unpaired_bare_tail = any(
                    not sp.closed
                    and (
                        (tm := _FENCE_OPEN_RE.match(tail_lines[sp.start])) is None
                        or not tm.group(2).strip()
                    )
                    for sp in tail_spans
                )
                if not has_unpaired_bare_tail:
                    bodies: list[str] = []
                    if first_fence_idx > 0:
                        head_code = "\n".join(lines[:first_fence_idx])
                        if head_code.strip():
                            bodies.append(head_code)
                    for sp in tail_spans:
                        inner_end = sp.end if sp.closed else sp.end + 1
                        if sp.start + 1 < inner_end:
                            bodies.append("\n".join(tail_lines[sp.start + 1 : inner_end]))
                    return bodies

    bodies = []
    for span in _fence_spans(lines):
        inner_end = span.end if span.closed else span.end + 1
        if span.start + 1 < inner_end:
            bodies.append("\n".join(lines[span.start + 1 : inner_end]))
    return bodies


def _chunk_code_symbol_weights(chunk: Chunk) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(defined_symbols, referenced_symbols)`` lowercased for *chunk*.

    - ``defined_symbols`` (weight 1.0): symbol names owned by a code chunk's
      ``heading_hierarchy[1:]``, ``Symbols:`` metadata lines (homogeneous code
      merges and declared Markdown fence symbols), or declaration headers inside
      code / fenced code blocks.
    - ``referenced_symbols`` (weight 0.5): ``Identifiers:`` metadata lines from
      Markdown fence enrichment plus identifier tokens inside a code chunk's
      body or inside Markdown fenced code blocks. Plain prose outside code
      fences contributes 0.0 so casual prose mentions never receive a
      code-symbol boost.
    """
    from memtomem.chunking.code_languages import ALL_CODE_EXTENSIONS

    meta = chunk.metadata
    is_code = (
        meta.chunk_type in CODE_CHUNK_TYPES
        or meta.source_file.suffix.lower() in ALL_CODE_EXTENSIONS
    )
    defined: set[str] = set()
    referenced: set[str] = set()
    has_fence_cue = False

    if is_code and len(meta.heading_hierarchy) >= 2:
        for entry in meta.heading_hierarchy[1:]:
            for sub in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", entry):
                defined.add(sub.lower())

    if meta.retrieval_context:
        for raw_line in meta.retrieval_context.splitlines():
            for segment in raw_line.split("|"):
                stripped = segment.strip()
                if stripped.startswith("Code fences:"):
                    has_fence_cue = True
                elif stripped.startswith("Symbols:"):
                    has_fence_cue = True
                    for sub in re.findall(
                        r"[A-Za-z_][A-Za-z0-9_]*", stripped.removeprefix("Symbols:")
                    ):
                        defined.add(sub.lower())
                elif stripped.startswith("Identifiers:"):
                    has_fence_cue = True
                    for sub in re.findall(
                        r"[A-Za-z_][A-Za-z0-9_]*", stripped.removeprefix("Identifiers:")
                    ):
                        referenced.add(sub.lower())

    from memtomem.chunking.markdown import extract_sql_declared_symbols

    owned_content = _owned_chunk_content(chunk)
    code_bodies: list[str] = []
    if is_code:
        code_bodies.append(owned_content)
    elif meta.chunk_type == ChunkType.MARKDOWN_SECTION:
        code_bodies.extend(
            _extract_markdown_fenced_bodies(
                owned_content,
                retrieval_context=meta.retrieval_context,
                source_read_only=meta.source_read_only,
                has_fence_cue=has_fence_cue,
            )
        )

    for body in code_bodies:
        for m in _CODE_DEF_LINE_RE.finditer(body):
            defined.add(m.group(1).lower())
        for m in _JS_CONST_FN_DEF_RE.finditer(body):
            defined.add(m.group(1).lower())
        for sql_sym in extract_sql_declared_symbols(body):
            defined.add(sql_sym.lower())
        for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", body):
            referenced.add(tok.lower())

    return frozenset(defined), frozenset(referenced)


def apply_symbol_boost(
    results: list[SearchResult],
    query_symbols: Sequence[str],
    max_boost: float = 1.35,
) -> list[SearchResult]:
    """Boost code and fenced-code chunks matching *query_symbols* and re-sort.

    Definitions / owned symbol hierarchies count at full weight (``1.0`` per
    query symbol) while in-code identifier references count at half weight
    (``0.5`` per query symbol). Plain prose chunks without code fences receive
    factor ``1.0`` (never penalized).
    """
    if not results or not query_symbols or max_boost <= 1.0:
        return results

    unique_symbols = list(dict.fromkeys(s.lower() for s in query_symbols if s))
    total = len(unique_symbols)
    if total <= 0:
        return results

    boosted: list[SearchResult] = []
    for r in results:
        defined, referenced = _chunk_code_symbol_weights(r.chunk)
        matched_weight = 0.0
        for sym in unique_symbols:
            if sym in defined:
                matched_weight += 1.0
            elif sym in referenced:
                matched_weight += 0.5
        coverage = min(matched_weight, float(total)) / float(total)
        factor = 1.0 + (max_boost - 1.0) * coverage if coverage > 0.0 else 1.0
        boosted.append(
            dataclass_replace(
                r,
                score=boosted_score(r.score, factor),
            )
        )

    boosted.sort(key=lambda r: r.score, reverse=True)
    return [dataclass_replace(r, score=r.score, rank=i + 1) for i, r in enumerate(boosted)]
