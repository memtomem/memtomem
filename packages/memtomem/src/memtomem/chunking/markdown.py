"""Markdown chunker: splits by heading hierarchy, preserving context."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import bisect
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memtomem._frontmatter import flat_yaml
from memtomem.chunking.base import split_source_lines
from memtomem.models import Chunk, ChunkMetadata, ChunkType

if TYPE_CHECKING:
    from memtomem.config import IndexingConfig


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)
_FRONT_MATTER_RE = re.compile(r"^---\n(.*?)\n---\n?", re.DOTALL)
_FRONT_MATTER_CLOSE_REST_RE = re.compile(r"[ \t]*(?:\n|\Z)")
# A wikilink lies on one line. Resolution drops an aliased link's target, so a
# target spanning a newline would take that newline with it and number every
# later line of the file one too early; padding the newline back instead would
# push the text after ``]]`` to the start of a line, where it can read as a
# heading, a code fence or a metadata blockquote. A match crossing a newline is
# left as written (#2696).
#
# The grammar :func:`resolve_wikilinks` implements. It is not run with ``sub``:
# on a line of unmatched ``[[`` openers the regex rescans the rest of the line
# from each one, quadratic in the line's length (#3618). The resolver gives the
# same result in one pass, and a test holds it equal to ``_WIKILINK_RE.sub``.
_WIKILINK_RE = re.compile(r"\[\[([^\]|\n]+)(?:\|([^\]\n]+))?\]\]")
_WIKILINK_TARGET_END = re.compile(r"[\]|\n]")
_WIKILINK_ALIAS_END = re.compile(r"[\]\n]")
# Temporal-validity frontmatter formats (RFC: temporal-validity).
# Date-only ``YYYY-MM-DD`` and quarter ``YYYY-QN`` (N in 1-4). Anything else
# parses to ``None`` and the bound is treated as unset (no exception raised —
# the chunker stays liberal so a typo doesn't break indexing).
_VALIDITY_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_VALIDITY_QUARTER_RE = re.compile(r"^(\d{4})-Q([1-4])$")
# Code fence opener/closer: up to 3 leading spaces, then ``` or ~~~ (length is
# the matched run). Language tag after opener is allowed; closer must be the
# same character and at least as long (CommonMark §4.5).
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")


def _parse_validity_bound(value: str, *, upper: bool) -> int | None:
    """Parse a ``valid_from`` / ``valid_to`` value to a unix-second bound.

    ``upper`` selects which edge of the calendar unit to return:
    - ``upper=False`` (lower bound): start of day / start of quarter (00:00:00 UTC).
    - ``upper=True`` (upper bound): end of day / end of quarter (23:59:59 UTC of
      the unit's last day) — inclusive, per RFC §Frontmatter shape.

    Returns ``None`` for malformed input (e.g. ``2025-13-45``, ``2025-Q5``) so
    one bad bound does not prevent the other from being used and indexing is
    not aborted by a single typo.
    """
    m = _VALIDITY_DATE_RE.match(value)
    if m:
        try:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            start = datetime(year, month, day, 0, 0, 0, tzinfo=timezone.utc)
        except ValueError:
            return None
        if not upper:
            return int(start.timestamp())
        end = start + timedelta(days=1) - timedelta(seconds=1)
        return int(end.timestamp())

    m = _VALIDITY_QUARTER_RE.match(value)
    if m:
        year, quarter = int(m.group(1)), int(m.group(2))
        first_month = (quarter - 1) * 3 + 1  # Q1=1, Q2=4, Q3=7, Q4=10
        try:
            q_start = datetime(year, first_month, 1, 0, 0, 0, tzinfo=timezone.utc)
        except ValueError:
            return None
        if not upper:
            return int(q_start.timestamp())
        # End of quarter = (start of next quarter) - 1 second.
        if first_month == 10:
            next_q_start = datetime(year + 1, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        else:
            next_q_start = datetime(year, first_month + 3, 1, 0, 0, 0, tzinfo=timezone.utc)
        return int((next_q_start - timedelta(seconds=1)).timestamp())

    return None


_TOKEN_CHAR_RATIO = 4  # rough chars-per-token estimate (English-oriented)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")
# Line starting with a bold label (``**Label:**``, ``**Q:**``, ``**Added:**`` etc.).
# Used as a soft split boundary when paragraph splitting did not produce enough
# granularity — common in FAQ, changelog, and structured-note formats.
_BOLD_LABEL_RE = re.compile(r"^[ \t]*\*\*[^*\n]+\*\*", re.MULTILINE)


@dataclass(frozen=True)
class _FenceSpan:
    """One code fence: its 0-indexed opener and last line, and its opening run."""

    start: int
    end: int
    run: str
    closed: bool


def _fence_spans(lines: list[str]) -> list[_FenceSpan]:
    """The code fences in ``lines``, in order.

    A fence closes at the next line holding a run of the same character, at
    least as long, with nothing after it. One that never closes runs to the
    last line (``closed`` is False), which is how Markdown reads it.
    """
    spans: list[_FenceSpan] = []
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN_RE.match(lines[i])
        if not m:
            i += 1
            continue
        run = m.group(1)
        fence_char = run[0]
        min_len = len(run)
        j = i + 1
        while j < len(lines):
            m2 = _FENCE_OPEN_RE.match(lines[j])
            if m2:
                run2 = m2.group(1)
                if run2[0] == fence_char and len(run2) >= min_len and not m2.group(2).strip():
                    break
            j += 1
        closed = j < len(lines)
        end = j if closed else len(lines) - 1
        spans.append(_FenceSpan(start=i, end=end, run=run, closed=closed))
        i = end + 1
    return spans


def _fence_line_set(text: str) -> frozenset[int]:
    """Return 1-indexed line numbers covered by a code fence, opener and closer
    lines included.

    Including the marker lines keeps a ``# heading``-shaped fence-marker
    metadata row from being treated as a true markdown heading.

    Handles unclosed fences at EOF by treating the rest of the file as fenced.
    """
    inside: set[int] = set()
    for span in _fence_spans(split_source_lines(text)):
        inside.update(range(span.start + 1, span.end + 2))  # 1-indexed
    return frozenset(inside)


def unclosed_fence(text: str) -> str | None:
    """The opening run of the fence ``text`` ends inside, or ``None``.

    The same reading :func:`_fence_line_set` gives the chunker, so a writer can
    ask whether the next text appended after ``text`` would be read as code.
    Only the run is returned (````` ``` `````, ``~~~~``), never the opener's
    info string. ``text`` is taken as the chunker reads it: a caller holding
    text before wikilink resolution or newline translation resolves it first.
    """
    opener = unclosed_fence_opener(text)
    return None if opener is None else opener[0]


def unclosed_fence_opener(text: str) -> tuple[str, int] | None:
    """The run and 1-indexed opener line of the fence ``text`` ends inside, or ``None``.

    :func:`unclosed_fence`'s reading, with the line that opened the fence, so a
    writer can point at it (#3632). The line is counted in ``text`` as given.
    """
    spans = _fence_spans(split_source_lines(text))
    if spans and not spans[-1].closed:
        return spans[-1].run, spans[-1].start + 1
    return None


def fences_after_edit(before: str, after: str, tail_lines: int) -> str | None:
    """The run of a fence an edit opens over the text after it, or ``None`` (#3633).

    ``before`` and ``after`` are a whole file before and after an edit of one
    span, both as the chunker reads them; their last ``tail_lines`` lines are
    the text after the span, the same lines in both. The edit is refused when
    it puts a non-blank line of that tail inside a fence that was outside one,
    or makes the file end inside a fence it did not end inside: the next entry
    appended would be read as code. The end state alone is not enough, since a
    fence the edit opens can run to a closer or an open fence further down and
    swallow every heading on the way. A blank line newly covered is ignored,
    and tail lines that leave a fence (a repair) are allowed.
    """
    old_lines = split_source_lines(before)
    new_lines = split_source_lines(after)
    old_spans = _fence_spans(old_lines)
    new_spans = _fence_spans(new_lines)
    if tail_lines > 0:
        # A tail line at ``index`` in ``after`` is at ``index - shift`` in
        # ``before``; the old fences are compared as intervals, not line sets.
        shift = len(new_lines) - len(old_lines)
        old_starts = [span.start for span in old_spans]
        tail_start = len(new_lines) - tail_lines
        for span in new_spans:
            for index in range(max(span.start, tail_start), span.end + 1):
                if new_lines[index].strip() and not _in_spans(old_spans, old_starts, index - shift):
                    return span.run
    if new_spans and not new_spans[-1].closed and not (old_spans and not old_spans[-1].closed):
        return new_spans[-1].run
    return None


def _in_spans(spans: list[_FenceSpan], starts: list[int], index: int) -> bool:
    """Whether line ``index`` lies in one of ``spans`` (ordered, disjoint; ``starts`` theirs)."""
    at = bisect.bisect_right(starts, index) - 1
    return at >= 0 and index <= spans[at].end


def _split_paragraphs_fence_aware(text: str) -> list[str]:
    """Split *text* on blank lines, but keep each code fence as one atomic block.

    Equivalent to ``text.split("\\n\\n")`` when no fences are present. When a
    fence spans blank lines (e.g. code with empty lines inside), the entire
    fenced region — opener through closer — is emitted as a single part so the
    downstream merger cannot cut a code block in half.

    Unclosed fences at EOF absorb the rest of the text, matching the protective
    convention used by ``_fence_line_set``.
    """
    lines = split_source_lines(text, keepends=True)
    parts: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN_RE.match(lines[i].rstrip("\n"))
        if m:
            # Flush current paragraph before the fence.
            if buf:
                joined = "".join(buf).strip("\n")
                if joined:
                    parts.append(joined)
                buf = []
            run = m.group(1)
            fence_char = run[0]
            min_len = len(run)
            start = i
            j = i + 1
            while j < len(lines):
                m2 = _FENCE_OPEN_RE.match(lines[j].rstrip("\n"))
                if (
                    m2
                    and m2.group(1)[0] == fence_char
                    and len(m2.group(1)) >= min_len
                    and not m2.group(2).strip()
                ):
                    break
                j += 1
            end = j if j < len(lines) else len(lines) - 1
            fence_text = "".join(lines[start : end + 1]).rstrip("\n")
            if fence_text:
                parts.append(fence_text)
            i = end + 1
            continue
        if lines[i].strip() == "":
            if buf:
                joined = "".join(buf).strip("\n")
                if joined:
                    parts.append(joined)
                buf = []
            i += 1
            continue
        buf.append(lines[i])
        i += 1
    if buf:
        joined = "".join(buf).strip("\n")
        if joined:
            parts.append(joined)
    return parts if parts else [text]


def _split_on_bold_labels(text: str) -> list[str]:
    """Split *text* before each bold-label line, returning a list of parts.

    Returns ``[text]`` unchanged when fewer than two bold-label boundaries
    are present, so single-label docs (e.g. one ``**Note:**`` in a prose
    section) stay intact.
    """
    positions = [m.start() for m in _BOLD_LABEL_RE.finditer(text)]
    if len(positions) < 2:
        return [text]
    parts: list[str] = []
    prev = 0
    for pos in positions:
        if pos <= prev:
            continue
        segment = text[prev:pos].rstrip()
        if segment:
            parts.append(segment)
        prev = pos
    tail = text[prev:].rstrip()
    if tail:
        parts.append(tail)
    return parts or [text]


@dataclass(frozen=True)
class _TextSpan:
    text: str
    start: int
    end: int


def _is_atomic_markdown_part(text: str) -> bool:
    """Return whether *text* must stay intact because it contains a fence or table."""
    lines = split_source_lines(text)
    nonempty_lines = [line for line in lines if line.strip()]
    return any(_FENCE_OPEN_RE.match(line) for line in lines) or (
        bool(nonempty_lines) and all(line.lstrip().startswith("|") for line in nonempty_lines)
    )


def _locate_text_spans(text: str, parts: list[str]) -> list[_TextSpan]:
    spans: list[_TextSpan] = []
    cursor = 0
    for part in parts:
        if not part:
            continue
        start = text.find(part, cursor)
        if start < 0:
            return [_TextSpan(text, 0, len(text))]
        end = start + len(part)
        spans.append(_TextSpan(part, start, end))
        cursor = end
    return spans or [_TextSpan(text, 0, len(text))]


def _split_oversized_part(text: str, max_chars: int) -> list[_TextSpan]:
    """Split an oversized prose part while keeping fences and pipe tables atomic.

    Exact source spans preserve separators and file-line accounting during merging.
    """
    whole = _TextSpan(text, 0, len(text))
    if len(text) <= max_chars or _is_atomic_markdown_part(text):
        return [whole]

    lines = split_source_lines(text)
    if len(lines) > 1:
        natural_boundaries = [index + 1 for index, char in enumerate(text) if char == "\n"]
    else:
        natural_boundaries = [match.end() for match in _SENTENCE_RE.finditer(text)]

    result: list[_TextSpan] = []
    start = 0
    while len(text) - start > max_chars:
        limit = start + max_chars
        cut = max(
            (boundary for boundary in natural_boundaries if start < boundary <= limit),
            default=0,
        )
        if cut == 0:
            cut = limit
            while cut > start and not text[cut - 1].isspace():
                cut -= 1
            if cut == start:
                cut = limit
        if text[start:cut].strip():
            result.append(_TextSpan(text[start:cut], start, cut))
        start = cut
    if text[start:].strip():
        result.append(_TextSpan(text[start:], start, len(text)))
    return result or [whole]


MARKDOWN_EXTENSIONS = frozenset({".md", ".markdown"})

_FENCE_LANG_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_+.#-]*$")
_FENCE_DECL_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?"
    r"(?:def|class|function|interface|enum|type|struct|trait|fn|func|sub)\s+"
    r"([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_FENCE_CONST_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=",
    re.MULTILINE,
)
FENCE_SQL_SYMBOL_RE = re.compile(
    r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?(?:UNIQUE\s+)?(?:VIRTUAL\s+)?"
    r"(?:MATERIALIZED\s+)?"
    r"(?:TABLE|VIEW|INDEX|FUNCTION|PROCEDURE|TRIGGER)\s+"
    r"(?:CONCURRENTLY\s+)?"
    r"(?:IF\s+NOT\s+EXISTS\s+)?"
    r"(?:(?:\"[A-Za-z_][A-Za-z0-9_]*\"|[A-Za-z_][A-Za-z0-9_]*)\s*\.\s*)*"
    r"(?:\"([A-Za-z_][A-Za-z0-9_]*)\"|([A-Za-z_][A-Za-z0-9_]*))",
    re.IGNORECASE,
)
_SQL_RESERVED_NON_NAMES: frozenset[str] = frozenset({"concurrently", "exists", "if", "not"})
_FENCE_IDENT_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)(?![A-Za-z0-9_])")


def extract_sql_declared_symbols(text: str) -> list[str]:
    """Extract leaf table/view/index/function/trigger names from SQL ``CREATE`` statements."""
    found: list[str] = []
    for m in FENCE_SQL_SYMBOL_RE.finditer(text):
        sym = m.group(1) or m.group(2) or ""
        if sym and sym.lower() not in _SQL_RESERVED_NON_NAMES:
            found.append(sym)
    return found


_FENCE_LANGUAGE_ALIASES: dict[str, str] = {
    "c#": "csharp",
    "c++": "cpp",
    "cjs": "javascript",
    "console": "bash",
    "cs": "csharp",
    "cts": "typescript",
    "cxx": "cpp",
    "golang": "go",
    "js": "javascript",
    "jsx": "javascript",
    "kt": "kotlin",
    "kts": "kotlin",
    "md": "markdown",
    "mjs": "javascript",
    "mts": "typescript",
    "postgres": "sql",
    "postgresql": "sql",
    "py": "python",
    "py3": "python",
    "pyi": "python",
    "rb": "ruby",
    "rs": "rust",
    "sh": "bash",
    "shell": "bash",
    "sqlite": "sql",
    "ts": "typescript",
    "tsx": "typescript",
    "yml": "yaml",
    "zsh": "bash",
}


def _normalize_fence_language(info: str) -> str:
    """Extract and normalize the leading language token from a fence info string."""
    cleaned = info.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("{"):
        cleaned = cleaned.lstrip("{").lstrip(".").strip()
    token = re.split(r"[\s{}:,\"'`]+", cleaned, maxsplit=1)[0].strip().lower()
    if not token or not _FENCE_LANG_TOKEN_RE.fullmatch(token):
        return ""
    if token in _FENCE_LANGUAGE_ALIASES:
        return _FENCE_LANGUAGE_ALIASES[token]
    from memtomem.chunking.code_languages import language_for_extension

    return language_for_extension(f".{token}")


def _is_compound_fence_identifier(ident: str) -> bool:
    if len(ident) < 3 or not any(ch.isalpha() for ch in ident):
        return False
    if ident.startswith("__") and ident.endswith("__"):
        return False
    if "_" in ident and ident.strip("_"):
        return True
    from memtomem.storage.fts_tokenizer import extract_camel_subtokens

    return bool(extract_camel_subtokens(ident))


_INHERITED_FENCE_RE = re.compile(r"^(`{3,}|~{3,})([a-z0-9_+#.-]*)$")


def normalize_inherited_fence(spec: object) -> str:
    """Validate and canonicalize an inherited Markdown fence spec (or return ``""``)."""
    if not isinstance(spec, str) or not spec:
        return ""
    cleaned = spec.strip()
    if not cleaned or _INHERITED_FENCE_RE.fullmatch(cleaned) is None:
        return ""
    return cleaned


def parse_inherited_fence(spec: str) -> tuple[str, str]:
    """Split a canonical inherited fence spec into ``(delimiter_run, language)``."""
    if not spec:
        return ("", "")
    m = _INHERITED_FENCE_RE.fullmatch(spec.strip())
    if m is None:
        return ("", "")
    return m.group(1), m.group(2)


@dataclass(frozen=True)
class _LocatedFence:
    lang: str
    opener_char_start: int
    opener_char_end: int
    inner_char_start: int
    inner_char_end: int
    closer_char_end: int = 0
    run: str = "```"

    @property
    def inherited_spec(self) -> str:
        return f"{self.run}{self.lang}"


def _locate_fences(text: str) -> list[_LocatedFence]:
    """Locate fenced code blocks with exact character offsets in *text*."""
    if "```" not in text and "~~~" not in text:
        return []
    raw_lines = split_source_lines(text, keepends=True)
    plain_lines = [ln.rstrip("\r\n") for ln in raw_lines]
    spans = _fence_spans(plain_lines)
    if not spans:
        return []

    line_offsets = [0]
    for raw in raw_lines:
        line_offsets.append(line_offsets[-1] + len(raw))

    located: list[_LocatedFence] = []
    total_lines = len(plain_lines)
    for span in spans:
        opener_match = _FENCE_OPEN_RE.match(plain_lines[span.start])
        run = opener_match.group(1) if opener_match else span.run
        lang = _normalize_fence_language(opener_match.group(2)) if opener_match else ""
        opener_char_start = line_offsets[span.start]
        opener_char_end = line_offsets[min(span.start + 1, total_lines)]
        inner_end_line = span.end if span.closed else span.end + 1
        inner_char_start = line_offsets[min(span.start + 1, total_lines)]
        inner_char_end = line_offsets[min(inner_end_line, total_lines)]
        closer_char_end = line_offsets[min(span.end + 1, total_lines)]
        located.append(
            _LocatedFence(
                lang=lang,
                opener_char_start=opener_char_start,
                opener_char_end=opener_char_end,
                inner_char_start=inner_char_start,
                inner_char_end=inner_char_end,
                closer_char_end=closer_char_end,
                run=run,
            )
        )
    return located


def inherited_fence_at_offset(
    text: str,
    fences: Sequence[_LocatedFence],
    start: int,
    end: int,
) -> str:
    """Return the inherited fence spec active at ``text[start:end]``, or ``""``.

    Preserves the opener's exact delimiter character/length and normalized
    language inside fenced bodies, and emits a bare closing run when ``start``
    lands right on (or inside) a closing fence line so downstream parsing closes
    the fence immediately at offset 0 rather than misreading the closer as an
    opener for trailing prose.
    """
    if start >= end:
        return ""
    for f in fences:
        if end <= f.opener_char_start:
            break
        closer_end = (
            f.closer_char_end if f.closer_char_end >= f.inner_char_end else f.inner_char_end
        )
        if start >= closer_end:
            continue
        if f.opener_char_start < f.opener_char_end and start <= f.opener_char_start:
            return ""
        if f.opener_char_start < start < f.opener_char_end:
            opener_tail = text[start : min(end, f.opener_char_end)].rstrip("\r\n")
            m = _FENCE_OPEN_RE.match(opener_tail)
            if m is not None and m.group(1) == f.run:
                return ""
            return f.inherited_spec
        if f.inner_char_start <= start < f.inner_char_end:
            return f.inherited_spec
        if f.inner_char_end <= start < closer_end:
            closer_tail = text[start : min(end, closer_end)].rstrip("\r\n")
            m = _FENCE_OPEN_RE.match(closer_tail)
            if m is not None and not m.group(2).strip():
                return m.group(1)
            return ""
    return ""


def locate_markdown_fences_with_continuation(
    text: str,
    *,
    inherited_fence: str = "",
) -> list[_LocatedFence]:
    """Locate fenced code blocks in *text*, honoring an inherited open fence spec at offset 0."""
    if not text:
        return []
    run, lang = parse_inherited_fence(inherited_fence)
    if not run:
        return _locate_fences(text)
    if "```" not in text and "~~~" not in text:
        return [
            _LocatedFence(
                lang=lang,
                opener_char_start=0,
                opener_char_end=0,
                inner_char_start=0,
                inner_char_end=len(text),
                closer_char_end=len(text),
                run=run,
            )
        ]

    prefix = f"{run}{lang}\n"
    prefix_len = len(prefix)
    shifted: list[_LocatedFence] = []
    for idx, tf in enumerate(_locate_fences(prefix + text)):
        is_inherited = idx == 0 and tf.opener_char_start == 0
        shifted.append(
            _LocatedFence(
                lang=lang if is_inherited else tf.lang,
                opener_char_start=max(0, tf.opener_char_start - prefix_len),
                opener_char_end=max(0, tf.opener_char_end - prefix_len),
                inner_char_start=max(0, tf.inner_char_start - prefix_len),
                inner_char_end=max(0, tf.inner_char_end - prefix_len),
                closer_char_end=max(0, tf.closer_char_end - prefix_len),
                run=run if is_inherited else tf.run,
            )
        )
    return shifted


def is_markdown_fence_cue_line(line: str) -> bool:
    """True when *line* is a fence-enrichment cue line emitted by :func:`build_markdown_fence_retrieval_context`."""
    stripped = line.strip()
    return (
        stripped.startswith("Code fences:")
        or stripped.startswith("Symbols:")
        or stripped.startswith("Identifiers:")
    )


def build_markdown_fence_retrieval_context(
    text: str,
    hierarchy: Sequence[str],
    *,
    max_symbols: int = 12,
    slice_span: tuple[int, int] | None = None,
    precomputed_fences: Sequence[_LocatedFence] | None = None,
) -> str:
    """Build breadcrumb-preserving ``retrieval_context`` for Markdown code fences.

    Returns ``""`` when *text* (or *slice_span* within *text*) covers no fenced
    code block or yields neither a fence language tag nor code symbol cues.
    Declared symbols inside fences are emitted under ``Symbols:`` (definition
    provenance) while compound identifier references are emitted under
    ``Identifiers:`` (reference provenance), so downstream symbol boosting
    preserves full vs half weights. When *slice_span* ``(start, end)`` is
    provided, fence spans are parsed once on the full *text* (or reused via
    *precomputed_fences*) and intersected with ``[start, end)`` so continuation
    fragments retain their enclosing fence language and closing delimiters never
    masquerade as openers for trailing prose.
    """
    fences = list(precomputed_fences) if precomputed_fences is not None else _locate_fences(text)
    if not fences:
        return ""

    win_start, win_end = slice_span if slice_span is not None else (0, len(text))
    budget = max(0, max_symbols)
    languages: list[str] = []
    inner_slices: list[str] = []

    for fence in fences:
        ov_start = max(win_start, fence.inner_char_start)
        ov_end = min(win_end, fence.inner_char_end)
        inner_slice = text[ov_start:ov_end] if ov_start < ov_end else ""
        has_empty_fence_opener = fence.inner_char_start == fence.inner_char_end and max(
            win_start, fence.opener_char_start
        ) < min(win_end, fence.opener_char_end)
        if not inner_slice.strip() and not has_empty_fence_opener:
            continue
        if fence.lang and fence.lang not in languages:
            languages.append(fence.lang)
        if inner_slice:
            inner_slices.append(inner_slice)

    declared_symbols: list[str] = []
    declared_set: set[str] = set()
    if budget > 0:
        for inner_slice in inner_slices:
            for pattern in (_FENCE_DECL_SYMBOL_RE, _FENCE_CONST_SYMBOL_RE):
                for m in pattern.finditer(inner_slice):
                    sym = m.group(1)
                    if sym not in declared_set:
                        declared_set.add(sym)
                        declared_symbols.append(sym)
                        if len(declared_symbols) >= budget:
                            break
                if len(declared_symbols) >= budget:
                    break
            if len(declared_symbols) < budget:
                for sym in extract_sql_declared_symbols(inner_slice):
                    if sym not in declared_set:
                        declared_set.add(sym)
                        declared_symbols.append(sym)
                        if len(declared_symbols) >= budget:
                            break
            if len(declared_symbols) >= budget:
                break

    rem_budget = max(0, budget - len(declared_symbols))
    referenced_identifiers: list[str] = []
    if rem_budget > 0:
        referenced_set: set[str] = set()
        for inner_slice in inner_slices:
            for m in _FENCE_IDENT_RE.finditer(inner_slice):
                ident = m.group(1)
                if (
                    ident not in declared_set
                    and ident not in referenced_set
                    and _is_compound_fence_identifier(ident)
                ):
                    referenced_set.add(ident)
                    referenced_identifiers.append(ident)
                    if len(referenced_identifiers) >= rem_budget:
                        break
            if len(referenced_identifiers) >= rem_budget:
                break

    kept_declared = declared_symbols
    kept_identifiers = referenced_identifiers

    parts: list[str] = []
    if languages:
        parts.append(f"Code fences: {', '.join(languages)}")
    if kept_declared:
        parts.append(f"Symbols: {', '.join(kept_declared)}")
    if kept_identifiers:
        parts.append(f"Identifiers: {', '.join(kept_identifiers)}")
    if not parts:
        return ""

    cue_line = " | ".join(parts)
    breadcrumb = " > ".join(h for h in hierarchy if h)
    return f"{breadcrumb}\n{cue_line}" if breadcrumb else cue_line


def resolve_wikilinks(text: str) -> str:
    """The text ``chunk_file`` splits: ``[[target|alias]]`` → alias, ``[[target]]`` → target.

    Exactly ``_WIKILINK_RE.sub(lambda m: m.group(2) or m.group(1), text)``, in
    time linear in ``text``. A target runs from ``[[`` to the first ``]``,
    ``|`` or newline and can end nowhere else, since a shorter one would leave
    a character neither ``|`` nor ``]]`` can start with; the same holds for an
    alias, ending at the first ``]`` or newline. So each opener is decided at
    the first such character after it. The openers are visited left to right,
    so the position of that character is found once and reused until an opener
    passes it.
    """
    if "[[" not in text:
        return text
    size = len(text)
    target_end = alias_end = -1

    def first(pattern: re.Pattern[str], pos: int, known: int) -> int:
        # ``known`` is the first match at or after an earlier position: while it
        # is not behind ``pos`` it is also the first at or after ``pos``.
        if known >= pos:
            return known
        m = pattern.search(text, pos)
        return m.start() if m else size

    parts: list[str] = []
    copied = 0
    i = text.find("[[")
    while i != -1:
        start = i + 2
        target_end = first(_WIKILINK_TARGET_END, start, target_end)
        end, shown = -1, ""
        if target_end > start:
            if text.startswith("]]", target_end):
                end, shown = target_end + 2, text[start:target_end]
            elif text.startswith("|", target_end):
                alias = target_end + 1
                alias_end = first(_WIKILINK_ALIAS_END, alias, alias_end)
                if alias_end > alias and text.startswith("]]", alias_end):
                    end, shown = alias_end + 2, text[alias:alias_end]
        if end == -1:
            i = text.find("[[", i + 1)
            continue
        parts.append(text[copied:i])
        parts.append(shown)
        copied = end
        i = text.find("[[", end)
    parts.append(text[copied:])
    return "".join(parts)


def leading_frontmatter(text: str) -> str | None:
    """The frontmatter span at the head of the text ``chunk_file`` stores, or None.

    *text* is a whole file as the engine reads it. ``_FRONT_MATTER_RE`` finds
    the first closing candidate on the wikilink-resolved text. The span
    includes trailing spaces or tabs on that line and its newline if present.
    Any other suffix on the candidate, such as ``----`` or ``--- x``, rejects
    the block.
    """
    resolved = resolve_wikilinks(text)
    match = _FRONT_MATTER_RE.match(resolved)
    if match is None:
        return None
    span = match.group(0)
    if span.endswith("\n"):
        return span
    rest = _FRONT_MATTER_CLOSE_REST_RE.match(resolved, match.end())
    return resolved[: rest.end()] if rest is not None else None


def _frontmatter_line_set(text: str) -> frozenset[int]:
    """Return 1-indexed line numbers covered by leading YAML frontmatter,
    opener and closer lines included.

    Treating frontmatter lines as non-headings prevents a ``# comment`` or
    other heading-shaped line inside frontmatter from splitting the block
    and entering the document outline (#3096).
    """
    span = leading_frontmatter(text)
    if not span:
        return frozenset()
    count = len(split_source_lines(span))
    return frozenset(range(1, count + 1))


class MarkdownChunker:
    def __init__(
        self,
        indexing_config: IndexingConfig | None = None,
        *,
        config_provider: Callable[[], IndexingConfig] | None = None,
    ) -> None:
        self._max_tokens = 512
        self._overlap_tokens = 0
        self._para_threshold = 800
        self._enrich_code_fences = False
        self._config_provider = config_provider
        if indexing_config is not None:
            self._apply_config(indexing_config)

    def _apply_config(self, indexing_config: Any) -> None:
        self._max_tokens = indexing_config.max_chunk_tokens
        self._overlap_tokens = indexing_config.chunk_overlap_tokens
        self._para_threshold = getattr(indexing_config, "paragraph_split_threshold", 800)
        self._enrich_code_fences = bool(
            getattr(indexing_config, "enrich_markdown_code_fences", False)
        )

    def bind_config_provider(self, provider: Callable[[], IndexingConfig]) -> None:
        """Bind a live ``IndexingConfig`` provider for runtime config updates."""
        self._config_provider = provider

    def supported_extensions(self) -> frozenset[str]:
        return MARKDOWN_EXTENSIONS

    def chunk_file(self, file_path: Path, content: str) -> list[Chunk]:
        if self._config_provider is not None:
            self._apply_config(self._config_provider())
        if not content.strip():
            return []

        # Extract tags from YAML frontmatter
        fm_tags = self._extract_frontmatter_tags(content)

        # Extract validity window from frontmatter (RFC: temporal-validity).
        # The window is file-level — every chunk produced from this file
        # carries the same (valid_from_unix, valid_to_unix) pair.
        valid_from_unix, valid_to_unix = self._extract_validity_window(content)

        content = resolve_wikilinks(content)

        sections = self._split_by_headings(content)
        chunks: list[Chunk] = []

        # Build file context: filename + all headings
        all_headings = [h for s in sections for h in s["hierarchy"]]
        file_ctx = f"{file_path.name}"
        if all_headings:
            unique = dict.fromkeys(all_headings)  # preserve order, dedup
            file_ctx += " > " + " | ".join(unique)

        # Blockquote tags open a scope at their section's heading level that
        # covers the sub-sections nested under it, so an entry written as
        # ``## title`` + header + ``### parts`` tags its parts too. The stack
        # holds ``(level, tags)`` for each open scope.
        scope_tags: list[tuple[int, list[str]]] = []
        # The entry's ``> created:`` time scopes the same way (ADR-0043 §5):
        # an entry's ``### parts`` were written when the entry was.
        scope_created: list[tuple[int, datetime]] = []

        for section in sections:
            # Close scopes before the empty-text skips below: a heading-only
            # or blank section still ends every scope at its level or deeper.
            for level in section["heading_levels"]:
                while scope_tags and scope_tags[-1][0] >= level:
                    scope_tags.pop()
                while scope_created and scope_created[-1][0] >= level:
                    scope_created.pop()

            raw_section_text = section["text"]
            text = raw_section_text.strip()
            if not text:
                continue

            # Track lines stripped from the front of section content while
            # reaching the body. Used by ``_split_section`` so an oversized
            # section's sub-chunks 2..N report ``start_line`` aligned with
            # the actual file lines they cover, instead of pointing K lines
            # too early (where K is the heading + blockquote header span).
            leading_strip_lines = raw_section_text[
                : len(raw_section_text) - len(raw_section_text.lstrip())
            ].count("\n")

            # Per-entry metadata blockquote (``> created: ...`` / ``> tags:
            # [...]``) is promoted to ``metadata.tags`` and stripped from
            # the chunk content so it doesn't leak into BM25/embedding.
            # Read before the strip below, which only removes a group that
            # holds tags; a ``> created:``-only group stays in the content.
            section_created = self._section_created_at(text)
            section_tags, text, blockquote_strip_lines = self._extract_section_blockquote_tags(text)
            inherited_tags = {tag for _, tags in scope_tags for tag in tags}
            entry_created = section_created or (scope_created[-1][1] if scope_created else None)
            # Pushed before the skip below, which an entry whose header is its
            # section's only text takes. A preamble's tags stay its own.
            if section_tags and section["heading_levels"]:
                scope_tags.append((section["heading_levels"][-1], section_tags))
            if section_created is not None and section["heading_levels"]:
                scope_created.append((section["heading_levels"][-1], section_created))
            if not text.strip():
                continue
            combined_tags = tuple(sorted(set(fm_tags) | set(section_tags) | inherited_tags))

            hierarchy = section["hierarchy"]
            est_tokens = len(text) // _TOKEN_CHAR_RATIO

            # Parent context: parent heading text (if depth >= 2)
            parent_ctx = hierarchy[-2] if len(hierarchy) >= 2 else ""

            # Body offset from the section's first line: the heading
            # itself (when the section has one — headingless sections
            # start directly at content, so counting a phantom heading
            # would shift every sub-chunk range one line down, #1807) +
            # blank lines stripped by .strip() before the blockquote +
            # blockquote group + trailing blanks.
            heading_line = 1 if section["hierarchy"] else 0
            body_offset = heading_line + leading_strip_lines + blockquote_strip_lines

            if est_tokens <= self._max_tokens:
                body_line = section["start_line"] + body_offset
                retrieval_ctx = (
                    build_markdown_fence_retrieval_context(text, hierarchy)
                    if self._enrich_code_fences
                    else ""
                )
                chunks.append(
                    Chunk(
                        content=text,
                        # ``start_line`` stays on the heading; the body starts below it.
                        line_map=tuple(range(body_line, body_line + text.count("\n") + 1)),
                        metadata=ChunkMetadata(
                            source_file=file_path,
                            heading_hierarchy=tuple(hierarchy),
                            section_start_line=section["start_line"],
                            chunk_type=ChunkType.MARKDOWN_SECTION,
                            start_line=section["start_line"],
                            end_line=section["end_line"],
                            tags=combined_tags,
                            parent_context=parent_ctx,
                            file_context=file_ctx,
                            retrieval_context=retrieval_ctx,
                            valid_from_unix=valid_from_unix,
                            valid_to_unix=valid_to_unix,
                            entry_created_at=entry_created,
                        ),
                    )
                )
            else:
                # ``_split_section`` uses the body offset to seed its internal
                # line counter so sub-chunk boundaries map back to file lines.
                sub_chunks = self._split_section(text, section, body_offset=body_offset)
                section_fences = _locate_fences(text)
                for sc in sub_chunks:
                    sc_text = sc["text"]
                    span_start = sc.get("span_start", 0)
                    span_end = sc.get("span_end", len(text))
                    open_fence = inherited_fence_at_offset(
                        text, section_fences, span_start, span_end
                    )
                    retrieval_ctx = (
                        build_markdown_fence_retrieval_context(
                            text,
                            hierarchy,
                            slice_span=(span_start, span_end),
                            precomputed_fences=section_fences,
                        )
                        if self._enrich_code_fences and section_fences
                        else ""
                    )
                    chunks.append(
                        Chunk(
                            content=sc_text,
                            line_map=sc["line_map"],
                            metadata=ChunkMetadata(
                                source_file=file_path,
                                heading_hierarchy=tuple(hierarchy),
                                section_start_line=section["start_line"],
                                chunk_type=ChunkType.MARKDOWN_SECTION,
                                start_line=sc["start_line"],
                                end_line=sc["end_line"],
                                overlap_before=sc.get("overlap_before", 0),
                                overlap_after=sc.get("overlap_after", 0),
                                tags=combined_tags,
                                parent_context=parent_ctx,
                                retrieval_context=retrieval_ctx,
                                valid_from_unix=valid_from_unix,
                                valid_to_unix=valid_to_unix,
                                file_context=file_ctx,
                                entry_created_at=entry_created,
                                open_code_fence=open_fence,
                            ),
                        )
                    )

        return chunks

    @staticmethod
    def _parse_tags_value(value: str, trailing_lines: list[str]) -> list[str]:
        """Parse a ``tags:`` value across the four shapes we accept.

        - Inline list: ``["a", "b"]`` / ``['a', 'b']`` / ``[a, b]``
        - Single bare value: ``mytag``
        - Block list: empty ``value`` followed by ``- item`` lines in
          ``trailing_lines`` (any leading ``> `` should already have been
          stripped by the caller).

        Returns ``[]`` when nothing parses.
        """
        # memory_writer emits JSON arrays with literal Unicode. Decode those
        # first: YAML folds a literal NEL inside a quoted scalar into a space.
        try:
            json_tags = json.loads(value)
        except (ValueError, TypeError):
            json_tags = None
        if isinstance(json_tags, list) and all(isinstance(t, str) for t in json_tags):
            return [t.strip() for t in json_tags if t.strip()]
        # This blockquote-value grammar is separate from document frontmatter.
        list_lines = []
        if not value.strip():
            for line in trailing_lines:
                stripped = line.strip()
                if stripped.startswith("- "):
                    list_lines.append("  " + stripped)
                elif stripped and not stripped.startswith("#"):
                    break
        parsed = flat_yaml("tags: " + value + "\n" + "\n".join(list_lines))
        if parsed is not None:
            decoded_tags = parsed.get("tags")
            if isinstance(decoded_tags, list):
                return [t.strip() for t in decoded_tags if t.strip()]
            if isinstance(decoded_tags, str):
                return [decoded_tags.strip()] if decoded_tags.strip() else []
            return []
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            # Keep the historical syntax-error fallback, reusing the JSON
            # decode above before hand-splitting non-JSON list shapes.
            if isinstance(json_tags, list):
                return [str(t).strip() for t in json_tags if str(t).strip()]
            return [t.strip().strip("'\"") for t in value[1:-1].split(",") if t.strip()]
        if value:
            return [value.strip("'\"")]
        # Block list shape — walk trailing lines until a non-``- `` line.
        tags: list[str] = []
        for raw in trailing_lines:
            ns = raw.strip()
            if ns.startswith("- "):
                tags.append(ns[2:].strip().strip("'\""))
            elif ns and not ns.startswith("#"):
                break
        return tags

    @classmethod
    def _extract_frontmatter_tags(cls, content: str) -> list[str]:
        """Extract tags from YAML frontmatter if present."""
        match = _FRONT_MATTER_RE.match(content)
        if not match:
            return []
        parsed = flat_yaml(match.group(1))
        if parsed is not None:
            tags = parsed.get("tags")
            if isinstance(tags, list):
                return [t.strip() for t in tags if t.strip()]
            return [tags.strip()] if isinstance(tags, str) and tags.strip() else []
        fm_lines = match.group(1).splitlines()
        for idx, line in enumerate(fm_lines):
            stripped = line.strip()
            if line.startswith("tags:"):
                return cls._parse_tags_value(stripped[5:], fm_lines[idx + 1 :])
        return []

    @classmethod
    def _extract_validity_window(cls, content: str) -> tuple[int | None, int | None]:
        """Extract ``(valid_from_unix, valid_to_unix)`` from YAML frontmatter.

        Each field is independent — either, both, or neither may be present.
        Missing or malformed values return ``None`` for that side, leaving the
        bound unset (semantically: that side of the window is unbounded).

        Accepted formats per side: ``YYYY-MM-DD`` (date) or ``YYYY-QN`` with
        ``N`` in 1–4 (quarter). Lower bound uses the unit's start (00:00:00
        UTC); upper bound uses the unit's last day end (23:59:59 UTC). See
        ``_parse_validity_bound`` for the per-format specifics.
        """
        match = _FRONT_MATTER_RE.match(content)
        if not match:
            return None, None
        parsed = flat_yaml(match.group(1))
        if parsed is not None:
            low, high = parsed.get("valid_from"), parsed.get("valid_to")
            return (
                _parse_validity_bound(low, upper=False) if isinstance(low, str) else None,
                _parse_validity_bound(high, upper=True) if isinstance(high, str) else None,
            )
        from_value: str | None = None
        to_value: str | None = None
        for line in match.group(1).splitlines():
            stripped = line.strip()
            if line.startswith("valid_from:"):
                from_value = stripped[len("valid_from:") :].strip().strip("'\"")
            elif line.startswith("valid_to:"):
                to_value = stripped[len("valid_to:") :].strip().strip("'\"")
        vfrom = _parse_validity_bound(from_value, upper=False) if from_value else None
        vto = _parse_validity_bound(to_value, upper=True) if to_value else None
        return vfrom, vto

    @classmethod
    def _extract_section_blockquote_tags(cls, text: str) -> tuple[list[str], str, int]:
        """Detect a section-leading blockquote group, extract ``tags:`` from it.

        ``mem_add`` writes per-entry metadata as a blockquote header
        (``> created: ...`` plus an optional ``tags:`` line). The chunker
        promotes that ``tags:`` value into ``ChunkMetadata.tags`` so
        ``mem_search(tag_filter=...)`` can match. The header itself is
        stripped from the returned text so it does not leak into BM25 or
        embedding inputs.

        Section-leading only: the blockquote must be the first non-blank
        block in *text*. Blockquotes that appear mid-section (a quoted
        paragraph in body prose) are left untouched, even if they happen
        to contain a ``tags:`` line.

        Recognises both shapes the writer has emitted:
        - Canonical: every line starts with ``> `` (post-RFC writer).
        - Legacy lazy-continuation: a ``> created:`` line followed by a
          bare ``tags: [...]`` line (CommonMark glues them into one
          blockquote at render time, and the ``tags`` line carries no
          ``> `` prefix on disk).

        Returns a triple ``(tags, text_after_strip, lines_consumed)``:

        - On a no-hit case (no leading blockquote, or the blockquote
          contains no ``tags:`` key) → ``([], text, 0)``: input unchanged.
        - On a hit → ``(tags, stripped_text, n)`` where *n* is the count
          of input lines that were stripped from the front of *text* to
          reach *stripped_text* (blockquote group + trailing blank
          lines). Callers that track file-line offsets — notably
          ``chunk_file`` calling ``_split_section`` for an oversized
          section — use *n* to keep sub-chunk ``start_line`` /
          ``end_line`` aligned with the source file after the strip.
        """
        lines = split_source_lines(text)
        group = cls._leading_blockquote_group(lines)
        if group is None:
            return [], text, 0
        block_inner, i = group

        # Find a ``tags:`` key inside the block (case-sensitive).
        tags: list[str] = []
        for idx, inner in enumerate(block_inner):
            inner_stripped = inner.strip()
            if inner_stripped.startswith("tags:"):
                tags = cls._parse_tags_value(inner_stripped[5:], block_inner[idx + 1 :])
                break

        if not tags:
            return [], text, 0

        # Strip the blockquote group plus immediately-trailing blank lines.
        rest_start = i
        while rest_start < len(lines) and not lines[rest_start].strip():
            rest_start += 1
        return tags, "\n".join(lines[rest_start:]), rest_start

    @staticmethod
    def _leading_blockquote_group(lines: list[str]) -> tuple[list[str], int] | None:
        """The section-leading blockquote group's inner lines, and the index past it.

        ``None`` when the first non-blank line is not a blockquote. Includes
        lazy-continuation lines: a non-blank, non-``>``-prefixed line that
        immediately follows a ``>``-prefixed line without a blank between.
        """
        # Skip leading blank lines (text is usually .strip()ed already, but
        # be defensive — _split_section can pass non-stripped chunks).
        i = 0
        while i < len(lines) and not lines[i].strip():
            i += 1
        if i == len(lines) or not lines[i].lstrip().startswith(">"):
            return None
        block_inner: list[str] = []
        while i < len(lines):
            stripped = lines[i].lstrip()
            if not stripped:
                break
            if stripped.startswith(">"):
                # Strip leading ``>`` and one optional space.
                inner = stripped[1:]
                if inner.startswith(" "):
                    inner = inner[1:]
                block_inner.append(inner)
                i += 1
                continue
            # Non-blank, non-``>``: lazy continuation only if we already
            # collected at least one ``>`` line. Otherwise this is body text
            # that just happens to start the section, not a blockquote.
            if block_inner:
                block_inner.append(stripped)
                i += 1
                continue
            break
        return block_inner, i

    @classmethod
    def _section_created_at(cls, text: str) -> datetime | None:
        """The ``created:`` time in a section-leading blockquote group (ADR-0043 §5).

        Read whether or not the group also holds tags, and without stripping
        anything: a group without tags stays in the chunk content, as it
        always has, so no existing chunk's hash changes. A value that does not
        parse as an ISO 8601 time is ignored; one without an offset is UTC,
        which is what the writer emits.
        """
        group = cls._leading_blockquote_group(split_source_lines(text))
        if group is None:
            return None
        for inner in group[0]:
            inner_stripped = inner.strip()
            if inner_stripped.startswith("created:"):
                try:
                    parsed = datetime.fromisoformat(inner_stripped[len("created:") :].strip())
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    # Inside the guard: a time at either end of the range parses
                    # but overflows when moved to UTC, and one bad header must not
                    # fail the file.
                    return parsed.astimezone(timezone.utc)
                except (ValueError, OverflowError):
                    return None
        return None

    def _split_section(self, text: str, section: dict, *, body_offset: int = 0) -> list[dict]:
        """Split an oversized section by paragraphs or sentences.

        ``body_offset`` is the number of file lines between
        ``section["start_line"]`` (the heading) and the first line of
        ``text``. Callers that strip a header (``> created:`` /
        ``> tags:`` blockquote) from *text* before calling here pass the
        stripped line count so ``start_line`` / ``end_line`` on the
        emitted sub-chunks line up with the file. With ``body_offset=0``
        the math reduces to the pre-strip behaviour.
        """
        max_chars = self._max_tokens * _TOKEN_CHAR_RATIO
        overlap_chars = self._overlap_tokens * _TOKEN_CHAR_RATIO
        base_line = section["start_line"]

        # Try paragraph-level splitting first. Fence-aware so code blocks
        # (including ones with blank lines inside) stay atomic — otherwise the
        # size-based merger below could slice a ``` block mid-code.
        est_tokens = len(text) // _TOKEN_CHAR_RATIO
        if est_tokens >= self._para_threshold:
            parts = _split_paragraphs_fence_aware(text)
        else:
            parts = [text]

        # Bold-label soft boundary: ``**Label:**``-prefixed lines mark
        # pseudo-headings (FAQ, changelog entries, structured notes).
        # Try this before falling through to sentence split so the
        # natural structure survives.
        if len(parts) == 1 and len(parts[0]) > max_chars:
            bold_parts = _split_on_bold_labels(text)
            if len(bold_parts) > 1:
                parts = bold_parts

        # Last resort: split by sentences. Skipped entirely when the whole
        # section is inside one fenced block — sentence splitting a code
        # block would mangle it. The block is accepted as oversize instead.
        if len(parts) == 1 and len(parts[0]) > max_chars and not _is_atomic_markdown_part(parts[0]):
            parts = _SENTENCE_RE.split(text)

        # Paragraph splitting can produce several parts while one individual
        # part is still oversized (for example, a long bullet list with no
        # blank lines). Refine each such part before the size-based merge while
        # retaining exact character spans in the original section text.
        located_parts = _locate_text_spans(text, parts)
        text_parts: list[_TextSpan] = []
        for part in located_parts:
            # Preserve blank-separated single-line paragraphs; refine multiline
            # structures or the sole part when no higher boundary split it.
            should_refine = len(located_parts) == 1 or "\n" in part.text
            pieces = (
                _split_oversized_part(part.text, max_chars)
                if should_refine
                else [_TextSpan(part.text, 0, len(part.text))]
            )
            text_parts.extend(
                _TextSpan(piece.text, part.start + piece.start, part.start + piece.end)
                for piece in pieces
            )

        # Merge small parts into chunks respecting max_chars
        result: list[dict] = []
        current = ""
        current_start = 0
        current_end = 0
        current_overlap_before = 0

        def line_of(pos: int) -> int:
            return base_line + body_offset + text.count("\n", 0, pos)

        def own_lines(start: int, part_text: str) -> tuple[int, ...]:
            first = line_of(start)
            return tuple(range(first, first + part_text.count("\n") + 1))

        def chunk_record(
            chunk_text: str,
            chunk_map: tuple[int, ...],
            span_start: int,
            span_end: int,
            borrowed_chars: int,
        ) -> dict:
            source_segment = text[span_start:span_end]
            leading_chars = len(source_segment) - len(source_segment.lstrip())
            trimmed_start = span_start + leading_chars
            trimmed_end = span_start + len(source_segment.rstrip())
            last_char = max(trimmed_start, trimmed_end - 1)
            source_start_line = line_of(trimmed_start)
            source_end_line = line_of(last_char)
            stripped = chunk_text.strip()
            left_trim = len(chunk_text) - len(chunk_text.lstrip())
            skip = chunk_text.count("\n", 0, left_trim)
            return {
                "text": stripped,
                # Keep the first sub-chunk anchored to its heading for mem_edit.
                "start_line": base_line if not result else source_start_line,
                "end_line": source_end_line,
                "span_start": trimmed_start,
                "span_end": trimmed_end,
                "line_map": chunk_map[skip : skip + stripped.count("\n") + 1],
                "overlap_before": max(0, min(borrowed_chars, len(chunk_text.rstrip())) - left_trim),
                # Only a prefix is borrowed here; no next-chunk text is appended.
                "overlap_after": 0,
            }

        # ``current_map`` follows ``current`` line for line (see ``Chunk.line_map``).
        current_map: tuple[int, ...] = ()
        for part in text_parts:
            separator = text[current_end : part.start] if current else ""
            if current and len(current) + len(separator) + len(part.text) > max_chars:
                result.append(
                    chunk_record(
                        current, current_map, current_start, current_end, current_overlap_before
                    )
                )
                # Apply overlap
                if overlap_chars > 0:
                    overlap_text = current[-overlap_chars:]
                    current_overlap_before = len(overlap_text)
                    first = current.count("\n", 0, len(current) - len(overlap_text))
                    borrowed = tuple(-abs(n) for n in current_map[first:])
                    current = overlap_text + "\n\n" + part.text
                    current_map = borrowed + (0,) + own_lines(part.start, part.text)
                else:
                    current_overlap_before = 0
                    current = part.text
                    current_map = own_lines(part.start, part.text)
                current_start = part.start
                current_end = part.end
            else:
                if current:
                    appended = separator + part.text
                    current += appended
                    last = line_of(current_end)
                    current_map += tuple(range(last + 1, last + 1 + appended.count("\n")))
                    current_end = part.end
                else:
                    current = part.text
                    current_map = own_lines(part.start, part.text)
                    current_start = part.start
                    current_end = part.end

        if current.strip():
            result.append(
                chunk_record(
                    current, current_map, current_start, current_end, current_overlap_before
                )
            )

        return (
            result
            if result
            else [
                {
                    "text": text,
                    "start_line": section["start_line"],
                    "end_line": section["end_line"],
                    "span_start": 0,
                    "span_end": len(text),
                }
            ]
        )

    def _split_by_headings(self, content: str) -> list[dict]:
        lines = split_source_lines(content)
        fence_lines = _fence_line_set(content)
        frontmatter_lines = _frontmatter_line_set(content)
        ignored_lines = fence_lines | frontmatter_lines
        sections: list[dict] = []
        current_hierarchy: list[str] = []
        current_lines: list[str] = []
        current_start = 1
        # Levels of every heading passed since the last emitted section. A
        # heading directly followed by another emits no section of its own,
        # but it still closes the tag scopes ``chunk_file`` tracks, so each
        # section carries the boundaries it was reached through, its own
        # heading last. Headings after the last emitted section are dropped.
        pending_levels: list[int] = []

        for i, line in enumerate(lines, 1):
            match = _HEADING_RE.match(line) if i not in ignored_lines else None
            if match:
                # Flush previous section
                if current_lines:
                    sections.append(
                        {
                            "hierarchy": list(current_hierarchy),
                            "text": "\n".join(current_lines),
                            "start_line": current_start,
                            "end_line": i - 1,
                            "heading_levels": pending_levels,
                        }
                    )
                    pending_levels = []

                level = len(match.group(1))
                pending_levels.append(level)
                heading_text = match.group(2).strip()
                heading_full = f"{'#' * level} {heading_text}"

                # Update hierarchy: trim to current level, then append
                current_hierarchy = [
                    h for h in current_hierarchy if len(h.split(" ", 1)[0]) < level
                ]
                current_hierarchy.append(heading_full)

                current_lines = []
                current_start = i
            else:
                current_lines.append(line)

        # Flush last section
        if current_lines:
            sections.append(
                {
                    "hierarchy": list(current_hierarchy),
                    "text": "\n".join(current_lines),
                    "start_line": current_start,
                    "end_line": len(lines),
                    "heading_levels": pending_levels,
                }
            )

        # If no headings found, return the whole content as one chunk
        if not sections and content.strip():
            sections.append(
                {
                    "hierarchy": [],
                    "text": content,
                    "start_line": 1,
                    "end_line": len(lines),
                    "heading_levels": [],
                }
            )

        return sections
