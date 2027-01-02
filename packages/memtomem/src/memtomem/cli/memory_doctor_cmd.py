"""CLI: ``mm memory doctor`` — hygiene report (+ narrow ``--fix``) for memory stores.

Tier 1 of the ``mm memory doctor`` plan: surface 3-way drift between what's
on disk, what the agent-managed index file (e.g. Claude Code's ``MEMORY.md``)
points at, and what's actually indexed in the searchable DB. The default
command is report-only — no writes to disk, the DB, or config.

Tier 2 adds an opt-in ``--fix`` (ADR-0020): a *subtractive-only* curation that
deletes index-file pointer lines the doctor classifies as ``broken_link`` with
link-class ``missing_target`` (a ``- [title](target)`` whose target resolves
inside the memory root but points at a file that no longer exists). It never
adds, reorders, reformats, or budget-trims, and never touches the DB —
removing a provably-dead pointer is the one curation move that cannot conflict
with the agent's own intent. ``--fix`` is dry-run by default; ``--apply``
writes. See :func:`_run_fix` for the write contract.

Why this exists: a ``memory_dir`` can be *registered* yet barely indexed (the
fs watcher only reacts to live events, so files that landed while the server
was down stay invisible until a forced re-walk), and the index/TOC file can
drift from the files on disk. ``mem_search`` silently can't find the
un-indexed files; this command makes that visible.

Checks (per configured ``memory_dir``):

* **db_coverage** — indexable files on disk that have zero chunks in the DB
  ("indexed N/M"). The headline signal. Files ``mm index`` skips before chunking
  (size limit, binary, non-regular) are split out to ``db_coverage_skipped``.
* **db_coverage_skipped** — files on disk with zero chunks in the DB that
  ``mm index`` skips before chunking (over the size limit, binary, or not a
  regular file). Split out from ``db_coverage`` because advising
  ``mm index <dir>`` cannot clear them (#4435).
* **stale_index** — indexed files whose chunks, as the file gives them now,
  differ from the stored ones, so ``mem_search`` may answer from older text
  or retrieval metadata and nothing says so (#2078). The file is re-chunked
  through ``IndexEngine.chunk_content`` and diffed by content hash with the
  indexer's differ, so a ``touch`` or an identical re-save is not drift, and
  a real edit is drift no matter what the timestamps say. Deliberately *not* mtime-vs-``updated_at``: that
  comparison is wrong in both directions, since chunk ``updated_at`` advances
  on metadata-only writes (a tag rename) yet stays put through a no-op
  re-index.

  Drift means content *or position*: a chunk whose bytes match but whose line
  range moved is reported too, because a re-index rewrites that range and
  retrieval depends on it (context-window expansion orders a source's chunks
  by ``start_line``, so stale ranges return the wrong neighbours). Reordering
  two sections is the pure case — same bytes, same hashes, different answer.
  The check hands the stored rows to the indexer's differ (``compute_diff``),
  which is why every gap found so far was closed in the differ rather than
  here: collapsing two byte-identical chunks into one now
  deletes the orphan rows (#2123), and the columns a search reads that a chunk's
  text cannot speak for — a section's ``> tags: [...]`` blockquote (#2124) and
  the file-level frontmatter validity window (#2140), and deterministic
  ``retrieval_context`` cues — are metadata-only updates the diff reports.
  Anything the differ still cannot see, this report cannot see either. Two
  narrow exceptions apply to ``retrieval_context``: pre-2026-09-08 read-only
  stores lacking the column omit that comparison, and when LLM chunk
  description enrichment is active, generated ``Description:`` suffixes are
  stripped and both sides are compared under ``indexing/chunk_context.py``'s
  deterministic structural token budget.

  The stored side can be the one that moved. Tags changed in the index
  (``mm tags``, auto-tagging, the Web UI) leave the file as it was. While a
  chunk's stored tags are then a different set from the file's, the diff
  reads that as drift and the file is reported here or, if the guard refuses
  it, under ``stale_index_blocked``; a change that was since undone is not
  drift. The check does not tell which side moved, so the ``stale_index``
  summary gives a file edit and an index-side tag change as examples, and
  both staleness summaries carry ``_REINDEX_TAG_NOTE``.
* **stale_index_blocked** — the same drift on a file the redaction guard
  would refuse. Split out because ``mm index`` *skips* such a file (the case
  #2076 measured): it lists the file as blocked, indexes the rest and exits 1,
  so the chunks stay as they were and "run `mm index`" would be advice
  that cannot work; the remediation names the audited bypass
  (``--force-unsafe``, itself hard-refused for ``project_shared``) alongside
  removing the matched text, and — when at least one listed file is Markdown —
  the per-file frontmatter declaration ``redaction: documents-patterns``
  (#2076). Matching a pattern is no longer the same as being refused: a file
  whose declaration the guard honours re-indexes normally and is reported as
  ordinary ``stale_index`` instead, which is why the routing asks
  ``IndexEngine.preview_redaction_decision`` rather than scanning here. The
  report counts and lists the affected files; matched bytes are never shown.
* **rebuild_namespace** — indexed files whose stored namespace is not the one an
  index pass into an empty database would give them (a namespace moved in the
  database, or named by the caller). The engine answers that
  (``IndexEngine.rebuild_namespace_for``). A file such a pass would write no
  rows for is not listed. Informational.
* **db_only_state** — store-wide counts of working state no file holds
  (``_DB_ONLY_STATE``), printed as a ``(database)`` note. Informational.
* **stale_source** — DB chunks whose ``source_file`` is gone from disk and
  have not yet entered a visibility hold.
* **archived_source** — DB chunks whose ``source_file`` is gone from disk
  under ``indexing.retain_missing_dirs``, kept searchable on purpose. Info.
* **held_source** — sources whose chunks are retained but hidden while
  availability or reindexing is unresolved, including present files that
  cannot be indexed. Advisory; repair and reindex wanted files, or explicitly
  purge confirmed deletions with ``mm gc orphan-sources --apply``.
* **unchecked_path** — paths the OS refused a ``stat`` of (no search
  permission on a directory above them, mostly): a file of the dir, a stored
  source, a link target, or the dir itself. A refusal is not an absence, so
  such a path is not reported as gone, stale or broken, and ``--fix`` leaves
  its pointer (#4438). Such a pointer is no evidence of a listing either: the
  file it may name can still be an ``index_orphan``. Advisory.
* **convention_violation** — an index/meta file (``MEMORY.md`` / ``README.md``
  for a ``claude-memory`` dir) indexed as searchable content despite the
  provider convention.
* **broken_link** — links in the index file that don't resolve:
  ``missing_target`` (file gone) or ``outside_root`` (escapes the memory
  root). ``url`` and ``anchor`` links are classified and *not* reported.
* **dangling_wikilink** — a ``[[name]]`` on an index line naming no
  ``name.md`` inside the memory root, or one outside it (#1762). Each item
  names its class (``missing_target`` / ``outside_root``). Informational,
  never an error: the doctor cannot tell a forward reference (allowed by the
  agent memory convention) from a stale link to a deleted memo. Wikilinks are
  never pointer entries, so they don't feed ``broken_link``, ``index_orphan``
  or ``--fix``.
* **index_orphan** — files on disk that the index file (``MEMORY.md``) does
  not list. Distinct from ``db_coverage``: "not in the TOC" ≠ "not indexed".
* **ambiguous_index_line** — a pointer line naming something we won't resolve
  on a guess: a link target that isn't a plain relative path (it carries a
  query, a percent-escape, a scheme or whitespace, or starts with ``~``),
  link syntax that resolved to no link at all, or a wholly-bracketed link
  label the raw source cannot attribute (a same-named genuine wikilink and
  escaped pointer sharing a line, #1774). Left unclassified rather than guessed at, so the line is
  reported for a human instead of being link-checked, counted as listed, or
  offered to ``--fix``.
* **budget** — the index file exceeds its UTF-16-unit / line / per-line-char budget
  (the hot cache loaded into the agent's context each session), or is larger than
  this command accepts (``_INDEX_READ_LIMIT_BYTES``), in which case its content was
  not checked at all.
* **cold_candidate** — indexed files never accessed since indexing
  (``access_count`` sum 0 and ``last_accessed_at`` NULL). Informational.
* **copied_chunks** — chunks of this dir whose content hash is also stored
  under another source file, with the dirs that hold the other copies. Counted
  over chunks of 200 or more characters under visible sources, policy summaries
  left out. Present only when its one read succeeded: a store the statement
  cannot run on gets no finding, which is not a count of zero. Informational.
* **frontmatter_invalid** — Markdown files whose leading frontmatter block is not
  valid YAML, or whose root is not a mapping (#2719). memtomem reads frontmatter
  line by line, so unquoted prose that breaks the YAML still indexes, while a
  YAML reader of the same file gets no keys. The block is composed, never
  constructed (see :func:`_inspect_frontmatter`).
* **frontmatter_truncated** — the effective top-level ``name`` / ``description``
  is a plain scalar that a ``#`` comment directly follows, so a YAML reader may
  see less than was meant. A block that uses an alias is not judged.
  Informational.

Output: human glyphs by default, ``--json`` for a structured payload. Exit
``1`` when any *error*-severity finding exists (``stale_source``,
``convention_violation``, ``broken_link``), else ``0``. Held sources, coverage
gaps, stale indexes, orphans, dangling wikilinks, budget and cold candidates are advisory (a
partially-indexed dir is
a legitimate steady state) so they warn without failing the exit code —
mirrors ``mm sync-doctor`` (warns don't fail) while exposing a JSON + exit
code for CI like ``mm context settings-doctor``.

Read-only contract: config is read via ``build_fresh_config(migrate=False)``
so the diagnostic never triggers the legacy ``auto_discover`` config rewrite
(see PR #838 / #873). The DB is opened through a bare ``sqlite3`` connection
in URI ``mode=ro`` — never the full ``SqliteBackend``, which on
``initialize()`` would create the file/parent dir, run schema migration, and
checkpoint the WAL on close. ``mode=ro`` still surfaces committed rows in a
live writer's WAL (unlike ``immutable=1``); a missing or too-old DB degrades
to disk/index-only checks instead of being created. Discovery reuses the
engine's own ``discover_indexable_files`` and ``chunk_content`` (via a
storage-less, model-less engine) so neither the "should be indexed" set nor the
"which chunks would this produce" verdict can drift from what the real indexer
does.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import click
import yaml
from markdown_it import MarkdownIt
from markdown_it.token import Token

from memtomem.models import CONSOLIDATED_SUFFIX, ORIGIN_CONSOLIDATION_POLICY
from memtomem.storage.sqlite_helpers import sqlite_file_uri

if TYPE_CHECKING:
    from memtomem.config import Mem2MemConfig
    from memtomem.models import Chunk

# ── Index-file budget ───────────────────────────────────────────────
# Hot-cache ceiling for an agent-managed index file (``MEMORY.md``). The
# TOC is loaded into the agent's context every session, so it has a budget
# the curation process targets. These live here, not in
# ``ProviderIndexConvention``, because Tier 1 is the only consumer; the
# write-contract ADR promotes them to config when ``--fix`` needs to enforce
# them. The file total is measured in UTF-16 code units of the text trimmed the
# way JavaScript ``trim()`` does — what Claude Code compares with its 25,000
# cap — so CJK prose isn't double-counted as UTF-8 bytes (24,400 leaves a
# 600-unit margin). The line cap is Claude Code's too, and counts the lines of
# that trimmed text. The per-line cap is this command's own target: Claude Code
# loads a longer line whole. It is measured in characters.
_INDEX_MAX_UNITS = 24_400
_INDEX_MAX_LINES = 200
_INDEX_MAX_LINE_CHARS = 200
# The largest index file this command accepts. The time goes into parsing and
# link checks, and ``--fix`` compares every dead line with every entry, so a
# limit on the read is what bounds them. It is no part of the budget: text inside
# the unit cap is 73,200 bytes at most (three a unit), but blank ends are not
# counted there and do count here.
_INDEX_READ_LIMIT_BYTES = 256 * 1024

Severity = Literal["error", "warn", "info"]

_GLYPH: dict[Severity, str] = {"error": "✗", "warn": "!", "info": "·"}
_COLOR: dict[Severity, str | None] = {"error": "red", "warn": "yellow", "info": None}

# The exit code flips to 1 when any finding carries ``severity="error"`` (see
# ``memory_doctor``). Today that's ``stale_source`` / ``convention_violation``
# / ``broken_link``; severity is assigned per-finding so the exit logic needs
# no separate check allowlist to stay in sync.

# Max sample items echoed per finding in human output (JSON carries all).
_SAMPLE_LIMIT = 8

# Carried by the two staleness summaries, whose remedies end in a re-index of a
# file that already has rows. The indexer reads the file, so tags that exist
# only in the ``tags`` column go back to the file's. "Can", not "will": not
# every change in the index leaves tags the differ reads as different from the
# file's.
_REINDEX_TAG_NOTE = (
    "a re-index that succeeds can replace tags changed only in the index "
    "(by `mm tags`, auto-tagging or the Web UI) with the file's tags"
)


# ── Pure: index-file parsing ────────────────────────────────────────

# The closed set of doubts an entry can carry (see :class:`IndexEntry`). The
# value is both the discriminant and the exact bracket tag the
# ``ambiguous_index_line`` item prints; a Literal keeps a typo'd third doubt
# from slipping in as a plain string.
UnreadableReason = Literal["unreadable target", "contested wikilink label"]


@dataclass(frozen=True)
class IndexEntry:
    """One ``[title](target)`` link occurrence on a pointer line.

    The harness contract is one entry per line, but an index that packs several
    onto a line is parsed faithfully rather than silently truncated: every link
    on a bullet line becomes an entry, so entries may share a ``line_no`` and
    ``raw`` (which is always the whole line, never the link's slice of it).

    ``unreadable_reason`` marks a link this command won't resolve on a guess,
    and names which doubt it is: an ``unreadable target`` (URI machinery that
    may name a file other than its literal text does, see
    :func:`_target_is_unreadable`) or a ``contested wikilink label`` (a
    wholly-bracketed label the raw source cannot attribute, see
    :func:`_settle_wikilink_labels`). The reason is the exact bracket tag the
    ``ambiguous_index_line`` item prints, so the report says what it knows
    instead of calling a perfectly readable path "unreadable". It is per
    *entry*, not per line: one odd link says nothing about the pointer next to
    it, and suppressing a sibling's broken-link verdict on its neighbour's
    account would put back the blind spot this all started with.
    """

    line_no: int  # 1-based
    title: str
    target: str
    raw: str
    unreadable_reason: UnreadableReason | None = None

    @property
    def unreadable(self) -> bool:
        """Whether this entry is left for a human — see ``unreadable_reason``."""
        return self.unreadable_reason is not None


@dataclass(frozen=True)
class ParsedIndex:
    """Parsed index file: pointer entries plus every other (preserved) line.

    ``other_lines`` keeps prose / comments / blanks with their line numbers,
    without their terminators, so the file cannot be rebuilt from them
    (:func:`_splice_lines`).

    ``unresolved_syntax_lines`` holds the 1-based numbers of lines that meant a
    pointer the parser could not resolve to a link (an unclosed ``[B](b.md``).
    It is kept apart from the entries because that is the whole problem with
    such a line: it has none. Two different doubts — "this target may not be the
    path it reads as" (an entry, flagged ``unreadable``) and "this text meant a
    link and isn't one" (no entry at all) — must not share a set, or reporting
    one has to guess at the other.

    ``multiline_lines`` holds the first line of any list item that runs past it
    (a lazy continuation). Their links are read and checked like any other —
    only ``--fix`` cares, because deleting the item's first line would strand
    the rest of it as loose prose.

    ``wikilinks`` holds ``(line_no, target)`` for every ``[[target]]`` /
    ``[[target|alias]]`` on a list-item line. Deliberately *not* entries: a
    wikilink is a cross-reference, not a TOC pointer — it never feeds
    ``broken_link``, the listed set, or ``--fix`` eligibility (#1761 pinned
    that). It only feeds the info-severity ``dangling_wikilink`` check (#1762).
    """

    entries: tuple[IndexEntry, ...]
    other_lines: tuple[tuple[int, str], ...]
    unresolved_syntax_lines: frozenset[int] = frozenset()
    multiline_lines: frozenset[int] = frozenset()
    wikilinks: tuple[tuple[int, str], ...] = ()

    @property
    def ambiguous_lines(self) -> frozenset[int]:
        """Lines ``--fix`` must not splice: something on them could not be read.

        Line-level because deletion is — the doubt is about the line as a whole.
        Reporting stays per entry (:attr:`IndexEntry.unreadable`) and per
        unresolved line, so a readable pointer is still checked where it shares
        a line with an unreadable one.
        """
        return self.unresolved_syntax_lines | {e.line_no for e in self.entries if e.unreadable}


# Link syntax surviving as literal text: the line meant a pointer the parser
# could not resolve (an unclosed ``- [B](b.md``). Only ever applied to text the
# parser handed back as text — a code span holding ``[x](y)`` is quoting, not
# pointing, and the parser tells the two apart for us.
#
# The lookbehind spares wikilinks. ``[[memo]](note)`` closes with ``]](``, and
# when the note holds a space CommonMark won't read it as a link at all — so the
# whole thing stays text, and without the lookbehind its ``](`` reads as a
# pointer someone failed to close. Same wikilink-vs-CommonMark collision as
# :data:`_WIKILINK_LABEL_RE`, reached down the text path instead of the link
# path. A genuinely unclosed link has something other than ``]`` before its
# ``](``.
_UNRESOLVED_LINK_SYNTAX_RE = re.compile(r"(?<!\])\]\(")

# What a path-resolved destination must look like for the doctor to act on it:
# a plain relative path. CommonMark hands back the destination the file
# declares, so this is not about *reading* the link — it is about what we are
# willing to treat as a filename. A destination carrying URI machinery (``?``
# query, ``%`` escape, ``:`` scheme) may name a different file than its literal
# text does, and the index convention is plain relative filenames anyway, so
# anything else is left for a human rather than resolved on a guess. A leading
# ``~`` is a home directory to a shell and a plain character to Markdown.
# ``url`` and ``anchor`` targets never reach this test — they are not
# path-resolved. For ``fullmatch``: ``$`` would let a final newline through.
_PLAIN_RELATIVE_TARGET_RE = re.compile(r"(?!~)[^\s?%:]+")

# A link label that is itself a whole ``[[wikilink]]``. CommonMark has no
# wikilinks, so it reads ``[[note]](미커밋)`` as an ordinary link — label
# ``[note]``, destination ``미커밋`` — and the destination is prose, not a path.
# memtomem *does* have wikilinks (``chunking/markdown.py:_WIKILINK_RE``, and the
# agent memory convention writes ``[[other-memo]]``), so reading that shape as a
# pointer isn't a judgement call about ambiguous markdown; it is this command
# failing to know its own system's link syntax. The label is the tell: a title
# CommonMark reports as ``[note]`` can only have come from ``[[note]]`` in the
# source. Bracketed *parts* of a title (``[draft] Title``, ``Title [note]``)
# don't match, and are pointers as before. The label is read from the *rendered*
# title, so it is only ever a hint: ``[\[memo\]](gone.md)`` and
# ``[&#91;memo&#93;](gone.md)`` render the same ``[memo]`` from source that never
# wrote a wikilink, and demoting those would lose an ordinary pointer. Every
# match is therefore settled against the raw source — per label name, not per
# inline (:func:`_settle_wikilink_labels`) — before it is treated as a wikilink.
_WIKILINK_LABEL_RE = re.compile(r"^\[[^\[\]]*\]$")

# A ``[[target]]`` / ``[[target|alias]]`` wikilink in literal text. Mirrors
# ``chunking/markdown.py:_WIKILINK_RE`` (kept as this command's own copy, like
# the other index-reading patterns here, rather than importing chunking
# internals). Wikilinks are never pointer *entries* — ``--fix`` must not act on
# them — but they do name memory files, so the doctor collects them for the
# info-severity ``dangling_wikilink`` check (#1762). Group 1 is the target; an
# alias never names the file. Unlike the chunker's copy, it lets a newline
# through: a text token here holds one only when a character reference
# (``&#10;``) decoded to it, and refusing that match changes what
# :func:`_settle_wikilink_labels` makes of a ``[[memo]](note)`` label on the
# same line.
#
# The grammar :func:`_wikilink_spans` implements. It is not run with ``sub`` or
# ``finditer``: on a run of unclosed ``[[`` openers the regex rescans the rest of
# the token from each one, quadratic in the token's length (#3634). The spans
# give the same matches in one pass, and a test holds them equal to this regex.
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_WIKILINK_TARGET_END = re.compile(r"[\]|]")
_WIKILINK_ALIAS_END = re.compile(r"\]")


def _wikilink_spans(text: str) -> list[tuple[int, int, str]]:
    """``(start, end, target)`` of each match ``_WIKILINK_RE.finditer(text)`` yields.

    In time linear in *text*. A target runs from ``[[`` to the first ``]`` or
    ``|`` and can end nowhere else, since a shorter one would leave a character
    neither ``|`` nor ``]]`` can start with; the same holds for an alias,
    ending at the first ``]``. So each opener is decided at the first such
    character after it. The openers are visited left to right, so the position
    of that character is found once and reused until an opener passes it.
    """
    spans: list[tuple[int, int, str]] = []
    if "[[" not in text:
        return spans
    size = len(text)
    target_end = alias_end = -1

    def first(pattern: re.Pattern[str], pos: int, known: int) -> int:
        # ``known`` is the first match at or after an earlier position: while it
        # is not behind ``pos`` it is also the first at or after ``pos``.
        if known >= pos:
            return known
        m = pattern.search(text, pos)
        return m.start() if m else size

    i = text.find("[[")
    while i != -1:
        start = i + 2
        target_end = first(_WIKILINK_TARGET_END, start, target_end)
        end = -1
        if target_end > start:
            if text.startswith("]]", target_end):
                end = target_end + 2
            elif text.startswith("|", target_end):
                alias = target_end + 1
                alias_end = first(_WIKILINK_ALIAS_END, alias, alias_end)
                if alias_end > alias and text.startswith("]]", alias_end):
                    end = alias_end + 2
        if end == -1:
            i = text.find("[[", i + 1)
            continue
        spans.append((i, end, text[start:target_end]))
        i = text.find("[[", end)
    return spans


def _scrub_wikilinks(text: str, spans: list[tuple[int, int, str]]) -> str:
    """*text* with *spans* removed: ``_WIKILINK_RE.sub("", text)`` for its spans."""
    parts: list[str] = []
    copied = 0
    for start, end, _target in spans:
        parts.append(text[copied:start])
        copied = end
    parts.append(text[copied:])
    return "".join(parts)


def _wikilink_in(raw: str, inner: str) -> bool:
    """Whether *raw* (an inline's **source**) literally writes ``[[inner]]``.

    The text route to a wikilink reads text markdown-it has already decoded,
    and decoding is exactly where a wikilink can be conjured from source that
    wrote none: ``\\[\\[future]]`` and ``&#91;[future]]`` both *render*
    ``[[future]]``. Escaping brackets is how an author says "not a wikilink";
    honouring that keeps escaped prose out of ``dangling_wikilink``.

    The check only ever *subtracts*: the token walk has already established the
    match came from literal text rather than a code span, so this can never
    re-admit quoted syntax.

    Membership is inline-wide, so two residual shapes stay imprecise, both
    accepted: escaped prose beside a code span quoting *the same name* raises
    an advisory ``dangling_wikilink``, and a target carrying an entity
    (``[[memo&amp;x]]``) is decoded in the text but not in *raw*, so it is not
    collected. Both are contrived, neither is an error, and closing them means
    hand-rolling CommonMark's code-span and escape rules over the raw source —
    the parsing-by-pattern this module exists to avoid. The label route, where
    a wrong call costs a pointer its link-check and ``--fix`` its safety
    proof, does not use this membership test at all — it gets the stricter
    per-name census in :func:`_settle_wikilink_labels`.
    """
    return f"[[{inner}]]" in raw


# The inline child token types the wikilink census knows how to account for.
# A *whitelist*, deliberately: the enumerate-the-bad-shapes direction was tried
# over successive review rounds and kept missing the next shape (an ``image``
# carries the needle in its own syntax, ``html_inline`` in an attribute, a
# reference link splits it across its neighbours). Anything not listed here —
# including whatever a future markdown-it adds — makes the inline opaque to the
# census, which fails *closed* (contested → warn), never open (demote).
_CENSUS_SAFE_TYPES = frozenset(
    {
        "text",
        "code_inline",
        "html_inline",
        "link_open",
        "link_close",
        "softbreak",
        "hardbreak",
        "em_open",
        "em_close",
        "strong_open",
        "strong_close",
        "s_open",  # strikethrough — GFM only, never emitted by the "commonmark"
        "s_close",  # preset; listed so enabling it later can't widen the census
    }
)


def _settle_wikilink_labels(
    raw: str,
    events: list[tuple[str, str, str]],
    claim_sources: list[str],
    opaque: bool,
) -> tuple[list[tuple[str, str, bool]], list[str]]:
    """Decide, per label name, which wikilink-shaped links are wikilinks.

    A completed link whose title is wholly bracketed (``[memo]``) *may* have
    been a ``[[memo]](note)`` wikilink — or an escaped ``[\\[memo\\]](file.md)``
    pointer that decodes to the same title. Demoting the wrong one costs a live
    pointer its link-check and, worse, its voice in ``--fix``'s all-links-dead
    test: the line it sits on can then be deleted with the live pointer still
    on it (#1774). So a demotion is never granted on the label alone; it must
    be paid for by the raw source, occurrence for occurrence.

    Per label name, three verdicts (fail closed on ambiguity):

    * **No raw ``[[name]](`` at all** → every same-named label was escaped or
      encoded; all stay pointers.
    * **Every raw occurrence is attributable** — the inline is not opaque, and
      the raw occurrences minus those a *claim source* accounts for still
      cover every same-named label → all are wikilinks; demote all.
    * **Anything else** → the parse cannot say which occurrence is which.
      Every same-named label-shaped link stays an entry, flagged
      ``contested`` — surfaced as ``ambiguous_index_line`` (warn), neither
      link-checked nor counted as listed, and its line ineligible for
      ``--fix``. A contested *label occurrence* collects no wikilink either —
      what the census declined to attribute must not raise
      ``dangling_wikilink`` on a guess. (A text-route ``[[name]]`` the walk
      confirmed independently is not a guess, and passes through even beside
      a contested label.)

    *Claim sources* are the places a raw needle can sit *whole* without being
    a wikilink: a code span's content, an ``html_inline``'s verbatim text, a
    link destination or title attribute (each held between raw delimiters —
    backticks, ``<…>``, the link's own ``](…)`` — that a needle cannot span),
    and out-of-link text itself (a spaced ``[[memo]](PR#42 merged)`` that
    stayed prose carries its needle inside one token: no other token's raw
    starts with ``(``, so a text-resident ``[[name]]`` can only complete its
    needle in that same text). Decoding can make a claim with no raw
    counterpart; that only over-subtracts, which lands in contested — the
    error every path here is allowed to make.

    *opaque* is the census's account of everything else (built during the
    token walk): a child token type outside :data:`_CENSUS_SAFE_TYPES`, or
    bracket characters nothing accounts for — left in out-of-link text after
    every whole ``[[…]]`` is scrubbed, or anywhere in the label of a link
    that is *not* wholly bracketed. A needle split across token boundaries (a
    reference link consuming its middle) necessarily strands bracket
    *fragments* — ``[other][``, ``](x)`` — that no scrub matches, so
    unaccounted brackets mean unattributable needles. Labels get the stricter
    unscrubbed test because a label's own ``](`` can complete a needle a
    scrub would hide (``[[[a]]](x)``); the one bracket use the census itself
    accounts for — a label-shaped link's own decoded ``[inner]`` — is exempt.
    The cost of this rigor is warn-only noise on contrived lines (a genuine
    wikilink beside an image, or beside bracketed prose, goes contested); the
    alternative was hand-rolling CommonMark's escape rules over the raw
    source, which this module exists to avoid.
    """
    label_counts = Counter(
        title[1:-1]
        for kind, title, _ in events
        if kind == "link" and _WIKILINK_LABEL_RE.match(title)
    )
    verdicts: dict[str, str] = {}
    for inner, label_count in label_counts.items():
        needle = f"[[{inner}]]("
        raw_count = raw.count(needle)
        claimed = sum(source.count(needle) for source in claim_sources)
        if raw_count == 0:
            verdicts[inner] = "pointer"
        elif not opaque and raw_count - claimed >= label_count:
            verdicts[inner] = "wikilink"
        else:
            verdicts[inner] = "contested"

    links: list[tuple[str, str, bool]] = []
    wikilinks: list[str] = []
    for kind, title, dest in events:
        if kind == "wiki":
            wikilinks.append(title)  # the name rides in the title slot
            continue
        label_inner: str | None = title[1:-1] if _WIKILINK_LABEL_RE.match(title) else None
        if label_inner is not None and verdicts[label_inner] == "wikilink":
            # CommonMark reports the label as ``[memo]``; settled against the
            # source, it can only have come from ``[[memo]]`` — recover the
            # target (dropping an ``|alias`` part, which never names the file).
            wikilinks.append(label_inner.split("|", 1)[0])
        else:
            links.append(
                (
                    title,
                    dest,
                    label_inner is not None and verdicts[label_inner] == "contested",
                )
            )
    return links, wikilinks


def _markdown_parser() -> MarkdownIt:
    """A CommonMark parser that reports destinations as the file declares them.

    ``normalizeLink`` percent-encodes for the web (``한글노트.md`` becomes
    ``%ED%95%9C…``), which is the wrong shape for a filesystem lookup; the
    escapes and character references we *do* need resolved are handled during
    inline parsing, before normalization. ``validateLink`` is opened up so an
    unusual scheme surfaces as a destination we can judge, rather than being
    silently dropped into a non-link.
    """
    md = MarkdownIt("commonmark")
    setattr(md, "normalizeLink", lambda url: url)
    setattr(md, "validateLink", lambda url: True)
    return md


def _read_inline(token: Token) -> tuple[list[tuple[str, str, bool]], list[str], bool]:
    """An inline token's ``(title, destination, contested)`` links, its
    wikilink targets, plus whether it also holds link syntax that resolved to
    no link at all.

    Reading an index means reading Markdown as Markdown. A destination can be
    escaped (``notes_\\(v2.md``), entity-encoded (``notes_&amp;v2.md``) or
    angle-bracketed (``<x y.md>``); a label can nest brackets; a link's
    destination can be defined on a different line entirely. In every case the
    literal text differs from the link the file declares, and ``--fix`` deletes
    lines on the strength of that read. A pattern would have to enumerate those
    differences — tried over three review rounds, it kept missing the next one —
    so the parser resolves them instead.

    The third return value catches what the first cannot say: an unclosed
    ``[B](b.md`` yields no link, and without it the line would read as ordinary
    prose. Only literal **text** counts toward it — a code span quoting link
    syntax is quoting, not pointing, and the parser hands those back as
    ``code_inline``.

    Nested links can't occur in CommonMark (a link inside a link label is
    demoted to text), so each ``link_open`` starts a new entry.

    A ``[[wikilink]](note)`` is not read as a pointer — see
    :data:`_WIKILINK_LABEL_RE`. CommonMark has no wikilinks; memtomem does.
    Wikilinks are instead returned as their own list, in source order: both
    the bare/text forms (``[[memo]]``, ``[[memo|alias]]``) and the label
    recovered from that dropped-link shape. Only literal text is scanned — a
    code span quoting ``[[x]]`` is quoting, not linking — and every match is
    checked against the inline's raw source, because the text the parser hands
    back is decoded and a decoded ``[[x]]`` may have been escaped in the file:
    text-route matches by membership (:func:`_wikilink_in`), label-shaped
    links by the per-name census (:func:`_settle_wikilink_labels`), whose
    contested verdict this function passes through per link. The walk here
    only gathers what the census needs — completed links and text-route hits
    in source order, the claim sources, and the two opacity signals (a child
    type outside :data:`_CENSUS_SAFE_TYPES`; brackets left in decoded text
    outside a label-shaped label).
    """
    raw = token.content
    events: list[tuple[str, str, str]] = []
    claim_sources: list[str] = []
    opaque = False
    unresolved = False
    title_parts: list[str] = []
    href = ""
    in_link = False
    for child in token.children or []:
        if child.type not in _CENSUS_SAFE_TYPES:
            opaque = True  # a shape the census can't account for (e.g. ``image``)
        if child.type == "link_open":
            in_link = True
            title_parts = []
            href = str(child.attrGet("href") or "")
            # Attributes never surface as child content, but their raw spans
            # sit between the link's own delimiters — claimable, not spannable.
            claim_sources.extend((href, str(child.attrGet("title") or "")))
        elif child.type == "link_close" and in_link:
            title = "".join(title_parts).strip()
            # markdown-it always pairs link_open/link_close, so recording the
            # completed link at close (rather than a placeholder at open) is
            # unobservable — and leaves nothing half-built to misread.
            events.append(("link", title, href))
            if not _WIKILINK_LABEL_RE.match(title) and ("[" in title or "]" in title):
                opaque = True  # brackets in a label the census doesn't account for
            in_link = False
        elif child.type in ("code_inline", "html_inline"):
            claim_sources.append(child.content)
            if in_link:
                title_parts.append(child.content)
        elif in_link:
            title_parts.append(child.content)
        elif child.type == "text":
            # A needle *resident* in the text is claimable as-is; only the
            # brackets no whole ``[[…]]`` accounts for — the strands a needle
            # split across token boundaries always leaves — force opacity.
            claim_sources.append(child.content)
            spans = _wikilink_spans(child.content)
            scrubbed = _scrub_wikilinks(child.content, spans)
            if "[" in scrubbed or "]" in scrubbed:
                opaque = True  # stranded brackets: split or escaped syntax
            if _UNRESOLVED_LINK_SYNTAX_RE.search(child.content):
                unresolved = True
            events.extend(
                ("wiki", target, "")
                for start, end, target in spans
                if _wikilink_in(raw, child.content[start + 2 : end - 2])
            )
    links, wikilinks = _settle_wikilink_labels(raw, events, claim_sources, opaque)
    return links, wikilinks, unresolved


def _list_item_body(tokens: list[Token], open_index: int) -> list[Token]:
    """The tokens between ``tokens[open_index]`` (a ``list_item_open``) and its
    matching close, nested items included."""
    depth = 0
    for j in range(open_index, len(tokens)):
        if tokens[j].type == "list_item_open":
            depth += 1
        elif tokens[j].type == "list_item_close":
            depth -= 1
            if depth == 0:
                return tokens[open_index + 1 : j]
    return tokens[open_index + 1 :]  # unclosed item: treat the rest as its body


def _own_inlines(body: list[Token]) -> list[Token]:
    """The item's *own* inlines — never one belonging to a nested item.

    ``_list_item_body`` slices the whole item, children included, because the
    structural check needs to see them. Reading pointers out of that slice
    naively lets a parent with no text of its own (``-`` on a line by itself, or
    one opening with a fence) adopt its child's inline: the child's pointer gets
    recorded twice, once against each item, which double-reports the link and
    hangs the parent's unfixable-item verdict on the child's line — skipping a
    fix that is safe.

    Every own inline is read, not just the first: an item can put its pointer in
    a second paragraph, and skipping those would drop a real pointer from the
    report. Each entry keeps its own inline's line number; the item is not
    one-line, so ``--fix`` stands down for all of them.
    """
    inlines: list[Token] = []
    depth = 0
    for token in body:
        if token.type == "list_item_open":
            depth += 1
        elif token.type == "list_item_close":
            depth -= 1
        elif depth == 0 and token.type == "inline" and token.map is not None:
            inlines.append(token)
    return inlines


# What markdown-it ends a source line at: its normalize step folds these to
# ``\n`` and the source map counts nothing else.
_INDEX_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+")


def _index_lines(text: str, *, keepends: bool = False) -> list[str]:
    """Split *text* into the lines a parser ``line_no`` counts.

    ``str.splitlines`` also ends a line at U+2028, U+0085, ``\\x0c`` and five
    other characters, so after one of those every number named an earlier line,
    and ``--fix --apply`` removed a live pointer (#4469).
    ``chunking.base.split_source_lines`` does not fit either: it does not end a
    line at a lone ``\\r``, which the parser does.
    """
    lines = _INDEX_LINE_RE.findall(text)
    return lines if keepends else [line.rstrip("\r\n") for line in lines]


def _item_is_one_line(body: list[Token], inline: Token) -> bool:
    """Whether a list item is exactly the one line its pointer sits on.

    ``--fix`` splices whole lines, so an item that is more than its first line
    can't be deleted by deleting that line — the remainder would be reparented
    as top-level markdown. Two ways an item outgrows its line, and the item's
    source map catches neither cleanly (a *loose* list's item map swallows the
    blank line after it, so measuring the map would flag every entry before a
    paragraph break):

    * **Its paragraph wraps** — a lazy continuation, which shows up as the
      inline's own map spanning more than one line.
    * **It holds more than that paragraph** — a second paragraph, a child fence,
      a nested list. Structure says so: a one-line item's body is exactly
      ``paragraph_open, inline, paragraph_close``.
    """
    if inline.map is not None and inline.map[1] - inline.map[0] > 1:
        return False
    return len(body) == 3 and body[0].type == "paragraph_open"


def _target_is_unreadable(target: str) -> bool:
    """Whether *target* will be path-resolved but may not be the path it reads as.

    *target* is what the parser gave. Whitespace at its edges is part of the name
    there (``<live.md >``), so it is only ignored to tell an anchor or a url:
    without it another path was probed, and ``--fix`` removed a live pointer
    (#4537).
    """
    t = target.strip()
    if not t or t.startswith("#") or _is_url(t):
        return False  # anchor / url — never resolved against the filesystem
    return _PLAIN_RELATIVE_TARGET_RE.fullmatch(target) is None


def _shown_target(target: str) -> str:
    """*target* for a report item, quoted when printing it would hide or break something."""
    return target if target == target.strip() and target.isprintable() else repr(target)


def parse_memory_index(text: str) -> ParsedIndex:
    """Parse an index file into pointer entries + preserved other lines.

    The whole document is parsed once, and only the inline content of genuine
    **list items** is read for pointers. Block context is the reason: a bullet
    inside a fenced or indented code block is an *example* of an index line, not
    an index line, and a reader that works line by line cannot tell the
    difference — it would offer the example's dead target to ``--fix``, which
    would then edit the code block. The token stream answers structurally what
    no amount of squinting at a line can.

    Line numbers come from each item's source map, so an entry still carries the
    line ``--fix`` splices by (ADR-0020 §2), and reference definitions resolve
    because the document is read as one.
    """
    lines = _index_lines(text)
    entries: list[IndexEntry] = []
    unresolved_syntax: set[int] = set()
    multiline: set[int] = set()
    pointer_lines: set[int] = set()
    wikilinks: list[tuple[int, str]] = []

    tokens = _markdown_parser().parse(text, {})
    for i, token in enumerate(tokens):
        if token.type != "list_item_open":
            continue
        body = _list_item_body(tokens, i)
        for inline in _own_inlines(body):
            if inline.map is None:
                continue
            line_no = inline.map[0] + 1
            links, inline_wikilinks, unresolved = _read_inline(inline)
            wikilinks.extend((line_no, target) for target in inline_wikilinks)
            # Link syntax that resolved to no link (``- [B](b.md``) would
            # otherwise pass as ordinary prose — an unread pointer reported as
            # nothing at all. It has no entry to carry it, so the line is
            # recorded, whether or not a *readable* pointer shares it.
            if unresolved:
                unresolved_syntax.add(line_no)
            if not links:
                continue
            pointer_lines.add(line_no)
            if not _item_is_one_line(body, inline):
                multiline.add(line_no)
            entries.extend(
                IndexEntry(
                    line_no=line_no,
                    title=title,
                    target=target,
                    raw=lines[line_no - 1],
                    # Target-shape doubt wins the wording when both hold: a
                    # target we can't resolve is the stronger claim, and
                    # either way the entry is left for a human.
                    unreadable_reason=(
                        "unreadable target"
                        if _target_is_unreadable(target)
                        else "contested wikilink label"
                        if contested
                        else None
                    ),
                )
                for title, target, contested in links
            )

    other = [(i, line) for i, line in enumerate(lines, start=1) if i not in pointer_lines]
    return ParsedIndex(
        entries=tuple(entries),
        other_lines=tuple(other),
        unresolved_syntax_lines=frozenset(unresolved_syntax),
        multiline_lines=frozenset(multiline),
        wikilinks=tuple(wikilinks),
    )


# ── Pure: link classification ───────────────────────────────────────

LinkClass = Literal["ok", "missing_target", "outside_root", "url", "anchor", "unchecked_target"]

_PathState = Literal["file", "dir", "other", "absent", "unchecked"]


def _probe(path: Path) -> tuple[_PathState, str | None]:
    """What *path* is, following links, and the error class when that is unknown.

    The one question this command asks of a memory path, in place of
    ``Path.exists()`` / ``is_file()`` / ``is_dir()``. For a ``stat`` that is
    denied those raise on Python 3.12 and 3.13 and answer ``False`` on 3.14, so
    the first ended the whole report and the second called a live file deleted
    (#4438). ``absent`` keeps the verdicts those paths had; ``unchecked`` is
    evidence of nothing (``indexing.dir_stats.stat_kind``).
    """
    from memtomem.indexing.dir_stats import stat_kind

    return stat_kind(path)


def _probe_memory_dir(configured: Path) -> tuple[_PathState, str | None]:
    """What a memory dir is: a refusal of either spelling, else the resolved one's answer.

    A refusal of the dir as configured comes first, because a non-strict
    resolution drops a component it cannot read, and what is left can be
    another directory. Everything else is asked of the resolved path, which is
    the one the walk reads: ``gone/../notes`` is ``notes`` to it, and nothing
    at all to the OS.
    """
    from memtomem.storage.sqlite_helpers import resolve_path

    state, error = _probe(configured)
    resolved = resolve_path(configured)
    if state == "unchecked" or resolved == configured:
        return state, error
    return _probe(resolved)


# A URL needs an explicit ``scheme://`` (so a Windows drive ``C:\…`` isn't
# misread as a scheme) plus the ``mailto:`` special case.
_URL_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")


def _is_url(target: str) -> bool:
    return bool(_URL_RE.match(target)) or target.startswith("mailto:")


def classify_link(target: str, *, root: Path, source_dir: Path) -> LinkClass:
    """Classify a link target relative to the memory dir (:func:`_classify_link`)."""
    return _classify_link(target, root=root, source_dir=source_dir)[0]


def _classify_link(target: str, *, root: Path, source_dir: Path) -> tuple[LinkClass, str | None]:
    """Classify an index/markdown link target.

    The second value is the error class behind an ``unchecked_target``.

    ``root`` is the memory dir (links may not escape it); ``source_dir`` is
    the directory of the file the link lives in (for resolving relatives).
    Resolution is path-only — ``Path.resolve()`` is strict=False so a missing
    target still resolves and is then existence-checked, separating
    ``missing_target`` from ``outside_root``.
    """
    t = target.strip()
    if not t or t.startswith("#"):
        return "anchor", None  # in-page anchor or empty — not a file reference
    if _is_url(t):
        return "url", None
    path_part = t.split("#", 1)[0]  # strip ``file.md#section`` anchor suffix
    if not path_part:
        return "anchor", None
    # Not ``expanduser``: a name is relative to the memory dir, and it raises for
    # ``~name`` when there is no such user, which ended the whole report.
    raw = Path(path_part)
    base = raw if raw.is_absolute() else (source_dir / raw)
    # A refusal is looked for on the target as written, which the OS follows
    # itself: the non-strict resolution below drops a component it cannot
    # read, so behind a denied directory ``resolved`` can name a path that was
    # never the target. It only ever adds ``unchecked_target``. Every other
    # answer is the one the resolved path gives, as before: ``gone/../ok.md``
    # is ``ok.md`` to ``resolve()`` and nothing at all to the OS.
    written, written_error = _probe(base)
    try:
        resolved = base.resolve()
        root_resolved = root.resolve()
    except (OSError, RuntimeError):
        if written == "unchecked":
            return "unchecked_target", written_error
        return "missing_target", None
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        return "outside_root", None
    if written == "unchecked":
        return "unchecked_target", written_error
    state, error = _probe(resolved)
    if state == "unchecked":
        return "unchecked_target", error
    return ("missing_target" if state == "absent" else "ok"), None


# ── Pure: budget measurement ────────────────────────────────────────


@dataclass(frozen=True)
class BudgetMeasure:
    utf16_units: int
    line_count: int
    # 1-based numbers of the file's lines exceeding the char cap. Not limited by
    # ``line_count``, which leaves out blank lines at either end.
    overlong_lines: tuple[int, ...]

    @property
    def over_budget(self) -> bool:
        return (
            self.utf16_units > _INDEX_MAX_UNITS
            or self.line_count > _INDEX_MAX_LINES
            or bool(self.overlong_lines)
        )


# ECMAScript WhiteSpace + LineTerminator — the characters ``String.prototype.trim``
# removes. Python's bare ``str.strip()`` differs (it strips ``\x1c-\x1f`` and
# ``\x85`` and keeps U+FEFF), which can flip the verdict at the threshold.
_JS_TRIM_CHARS = "".join(
    chr(cp)
    for cp in (
        *(0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680),
        *range(0x2000, 0x200B),  # U+2000..U+200A
        *(0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF),
    )
)


def measure_budget(text: str) -> BudgetMeasure:
    """Measure an index file against the hot-cache budget.

    ``text`` is the file as decoded, with its newlines intact (Claude Code does
    not fold CRLF before measuring). The total is the UTF-16 code-unit length of
    the JS-trimmed text.

    ``line_count`` is the number Claude Code compares with its cap: the lines of
    the trimmed text, ended by LF only (measured on 2.1.354, #4538). An empty
    text has none. Claude Code first leaves out a leading ``---`` block and HTML
    comments; both are still counted here, in the total too (#4563).

    ``overlong_lines`` names lines of the file as every other finding does
    (:func:`_index_lines`), from the text as it is. Length is character count
    (``len``) so a CJK line isn't penalised for its multi-byte encoding.
    """
    overlong = tuple(
        i for i, line in enumerate(_index_lines(text), start=1) if len(line) > _INDEX_MAX_LINE_CHARS
    )
    trimmed = text.strip(_JS_TRIM_CHARS)
    return BudgetMeasure(
        utf16_units=len(trimmed.encode("utf-16-le", errors="surrogatepass")) // 2,
        line_count=trimmed.count("\n") + 1 if trimmed else 0,
        overlong_lines=overlong,
    )


# ── Finding + report model ──────────────────────────────────────────


@dataclass
class Finding:
    check: str
    severity: Severity
    summary: str
    items: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.items)

    def to_json(self) -> dict[str, object]:
        return {
            "check": self.check,
            "severity": self.severity,
            "count": self.count,
            "summary": self.summary,
            "items": self.items,
        }


@dataclass
class DirReport:
    path: str
    category: str
    index_file: str | None
    exists: bool
    disk_indexable: int
    db_covered: int
    findings: list[Finding] = field(default_factory=list)
    # The dir could not be read at all, which ``exists=False`` alone would
    # print as "missing". Not part of the JSON: the finding carries it there.
    unreadable: bool = False

    def to_json(self) -> dict[str, object]:
        return {
            "path": self.path,
            "category": self.category,
            "index_file": self.index_file,
            "exists": self.exists,
            "disk_indexable": self.disk_indexable,
            "db_covered": self.db_covered,
            "findings": [f.to_json() for f in self.findings],
        }


def _read_error_message(exc: Exception) -> str:
    """Render a read failure for a report — never empty.

    ``str(OSError())`` is ``""``, so interpolating the exception directly can
    leave a message that trails off (``"could not read MEMORY.md: "``) or, in
    Tier 2, one that vanishes under a truthiness check and turns a real failure
    back into "clean" (#1769). Both read paths route through here: the message
    falls back to the exception class name, and Tier 2's presence check stays
    ``error is not None`` regardless.
    """
    return str(exc) or type(exc).__name__


# ── Read-only config + engine plumbing ──────────────────────────────


def _load_config_read_only() -> Mem2MemConfig:
    """Load config through the canonical builder, without any config write.

    A read-only diagnostic must not rewrite ``config.json`` as a side effect
    (``migrate=False``). The canonical builder matters for staleness: chunk caps
    are derived from the embedding profile after every file layer is applied,
    so a hand-built stack that stops before that step re-chunks E5 files with
    the generic caps and reports every multi-chunk file as stale (#2665).
    ``validate_profile=False`` fills the same derived values without raising on
    an invalid budget, which would otherwise abort the checks that never chunk;
    ``strict_overrides=False`` keeps a malformed ``config.json`` a logged
    warning, as before.
    """
    from memtomem.config_signature import build_fresh_config

    return build_fresh_config(
        migrate=False, strict_overrides=False, quiet=True, validate_profile=False
    )


def _build_discovery_engine(config: Mem2MemConfig) -> object:
    """Build an ``IndexEngine`` purely for its discovery and chunking methods.

    ``discover_indexable_files`` and ``chunk_content`` read only ``config``
    (supported extensions, index roots, exclude rules, chunk sizing) — neither
    touches storage or the embedder — so both are passed as inert stand-ins
    (``None`` storage, a model-less ``NoopEmbedder``). Reusing the engine's own
    code is deliberate: the doctor's "should be indexed" set and its "would
    this file produce different chunks" verdict are then guaranteed identical
    to what the real indexer produces, so coverage / orphan / staleness counts
    can't drift from reality.
    """
    from memtomem.embedding.noop import NoopEmbedder
    from memtomem.indexing.engine import IndexEngine

    return IndexEngine(
        storage=None,  # type: ignore[arg-type]
        embedder=NoopEmbedder(),  # type: ignore[arg-type]
        config=config.indexing,
        namespace_config=config.namespace,
    )


# Per-source aggregate the cold-candidate / coverage checks consume.
# ``MAX(last_accessed_at)`` over ISO-8601 text sorts chronologically and
# SQLite's ``MAX`` ignores NULL, so a never-accessed multi-chunk file reports
# ``(…, None, 0, …)``. ``COALESCE`` guards an all-NULL importance column.
_SOURCE_SIGNALS_SQL = (
    "SELECT source_file, COUNT(*), MAX(last_accessed_at),"
    " COALESCE(SUM(access_count), 0),"
    " COALESCE(MAX(importance_score), 0.0),"
    " COALESCE(AVG(importance_score), 0.0)"
    " FROM chunks c WHERE c.origin IS NULL OR c.origin <> ? OR NOT EXISTS ("
    "SELECT 1 FROM chunks parent WHERE parent.source_file="
    "substr(c.source_file, 1, length(c.source_file) - length(?)) "
    "AND (parent.origin IS NULL OR parent.origin <> ?))"
    " GROUP BY c.source_file ORDER BY c.source_file"
)


def _store_file_present(db: Path) -> bool:
    """Whether the store file is there to open; one that cannot be checked is not."""
    return _probe(db)[0] not in ("absent", "unchecked")


def _read_source_signals(
    db_path: Path,
) -> list[tuple[Path, int, str | None, int, float, float]] | None:
    """Read per-source signal rows from an *existing* DB, strictly read-only.

    Opens the SQLite file with ``mode=ro`` (URI) so the doctor can never
    create the file, run a schema migration, or checkpoint the WAL — the
    report-only contract. Unlike ``immutable=1``, ``mode=ro`` still surfaces
    committed rows sitting in an active writer's WAL (e.g. while ``mm web`` is
    up), so the report reflects live state. Returns ``None`` — not an empty
    list — when the DB is absent, its schema predates the aggregate's columns
    (a fresh or very old install), or the file is corrupt / not a database;
    the caller then degrades to disk/index-only checks rather than crashing or
    creating the DB. ``sqlite3.DatabaseError`` is the parent of
    ``OperationalError`` (missing table/column) and also covers the
    "file is not a database" / malformed-image cases, so one except clause
    handles every "can't read this DB" path.
    """
    db = db_path.expanduser()
    if not db.is_absolute():
        db = db.absolute()
    if not _store_file_present(db):
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(sqlite_file_uri(db, mode="ro"), uri=True, timeout=5)
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            _SOURCE_SIGNALS_SQL,
            (ORIGIN_CONSOLIDATION_POLICY, CONSOLIDATED_SUFFIX, ORIGIN_CONSOLIDATION_POLICY),
        ).fetchall()
    except sqlite3.DatabaseError:
        return None  # missing/old-schema/corrupt — degrade to disk-only checks
    finally:
        if conn is not None:
            conn.close()
    return [(Path(r[0]), int(r[1]), r[2], int(r[3]), float(r[4]), float(r[5])) for r in rows]


def _read_held_source_paths(db_path: Path) -> set[str]:
    """Read persisted visibility holds without opening a writing backend."""
    db = db_path.expanduser().absolute()
    if not _store_file_present(db):
        return set()
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(sqlite_file_uri(db, mode="ro"), uri=True, timeout=5)
        conn.execute("PRAGMA query_only=ON")
        rows = conn.execute(
            "SELECT source_file FROM held_sources UNION SELECT source_file FROM pending_source_checks"
        ).fetchall()
        return {row[0] for row in rows}
    except sqlite3.DatabaseError:
        return set()
    finally:
        if conn is not None:
            conn.close()


# ── Staleness: has a file changed since its chunks were written? ────


def _open_readonly_db(db_path: Path) -> sqlite3.Connection | None:
    """Open ``db_path`` read-only, or ``None`` if it can't be read.

    Same contract as :func:`_read_source_signals` (``mode=ro`` + ``query_only``
    so the doctor can never create, migrate, or checkpoint the DB); factored
    out because the staleness check needs a second query.
    """
    db = db_path.expanduser()
    if not db.is_absolute():
        db = db.absolute()
    if not _store_file_present(db):
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(sqlite_file_uri(db, mode="ro"), uri=True, timeout=5)
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.DatabaseError:
        if conn is not None:
            conn.close()
        return None
    return conn


# The file-level validity window as stored: ``(valid_from_unix, valid_to_unix)``,
# either bound possibly ``None`` for "unbounded". Read alongside tags because a
# search filters on both and neither is derivable from the chunk's text.
_Validity = tuple[int | None, int | None]


def _coerce_validity(valid_from: object, valid_to: object) -> _Validity:
    """Read the two validity columns, treating junk as unbounded.

    A corrupt bound is not evidence that the file changed, so it degrades to
    ``None`` — the same value an absent frontmatter window produces — rather
    than to a sentinel that would report every such row as drift forever.
    """

    def one(value: object) -> int | None:
        if value is None:
            return None
        try:
            return int(value)  # type: ignore[call-overload]
        except (TypeError, ValueError):
            return None

    return one(valid_from), one(valid_to)


_ChunkDoctorState = tuple[
    str,
    tuple[str, ...],
    int,
    int,
    tuple[str, ...],
    _Validity,
    str,
    str,
    str,
    int,
    int,
    str,
    int | None,
]


def _read_chunk_states(
    db_path: Path, dir_key: str
) -> dict[str, dict[str, _ChunkDoctorState]] | None:
    """Per-source ``{chunk_id: (hash, hierarchy, start, end, tags, validity, chunk_type, language, retrieval_context)}``.

    A batched, read-only superset of ``SqliteBackend.get_chunk_index_state``:
    one prefix-scoped query per dir rather than one per file. Hash, hierarchy,
    tags, validity and ``retrieval_context`` are exactly what the indexer's
    differ consumes; the line range comes along because a re-index refreshes it
    for hash-matched chunks, and it is load-bearing for retrieval — context-
    window expansion orders a source's chunks by ``start_line``. ``None`` means
    "couldn't read", which the caller reports as no finding rather than as
    drift.

    Retrieval metadata is appended after the line range so the existing
    positional reads keep their meaning.
    """
    from memtomem.indexing.engine import norm_dir_prefix

    conn = _open_readonly_db(db_path)
    if conn is None:
        return None
    prefix = norm_dir_prefix(Path(dir_key))
    try:
        col_names = {r[1] for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
        rc_expr = "retrieval_context" if "retrieval_context" in col_names else "''"
        ob_expr = "overlap_before" if "overlap_before" in col_names else "0"
        oa_expr = "overlap_after" if "overlap_after" in col_names else "0"
        of_expr = "open_code_fence" if "open_code_fence" in col_names else "''"
        ss_expr = "section_start_line" if "section_start_line" in col_names else "NULL"
        rows = conn.execute(
            "SELECT source_file, id, content_hash, heading_hierarchy, start_line, end_line,"
            f" tags, valid_from_unix, valid_to_unix, chunk_type, language, {rc_expr},"
            f" {ob_expr}, {oa_expr}, {of_expr}, {ss_expr}"  # nosec B608 - literals chosen above
            " FROM chunks WHERE substr(source_file, 1, ?) = ?",
            (len(prefix), prefix),
        ).fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        conn.close()
    states: dict[str, dict[str, _ChunkDoctorState]] = {}
    unreadable: set[str] = set()
    for (
        source_file,
        chunk_id,
        content_hash,
        heading_json,
        start_line,
        end_line,
        tags_json,
        valid_from,
        valid_to,
        chunk_type,
        language,
        retrieval_context,
        overlap_before,
        overlap_after,
        open_code_fence,
        section_start_line,
    ) in rows:
        try:
            hierarchy = tuple(json.loads(heading_json))
        except (json.JSONDecodeError, TypeError):
            hierarchy = ()
        try:
            tags = tuple(json.loads(tags_json))
        except (json.JSONDecodeError, TypeError):
            # Unreadable tags are not evidence of drift: the differ is told
            # nothing rather than told "no tags", which would report every such
            # row as stale on a file that never changed.
            tags = ()
        try:
            span = (int(start_line or 0), int(end_line or 0))
            ob_val = int(overlap_before or 0)
            oa_val = int(overlap_after or 0)
        except (TypeError, ValueError):
            # A structurally valid row can still hold junk in a numeric column.
            # Drop the whole source rather than half of it: a missing row reads
            # as a deleted chunk and would invent drift. Reporting nothing for
            # this file is the honest degradation, matching how an unreadable
            # DB degrades store-wide.
            unreadable.add(source_file)
            continue
        states.setdefault(source_file, {})[chunk_id] = (
            content_hash,
            hierarchy,
            *span,
            tags,
            _coerce_validity(valid_from, valid_to),
            str(chunk_type or ""),
            str(language or ""),
            str(retrieval_context or ""),
            ob_val,
            oa_val,
            str(open_code_fence or ""),
            section_start_line if isinstance(section_start_line, int) else None,
        )
    for source_file in unreadable:
        states.pop(source_file, None)
    return states


def _db_has_retrieval_context_column(db_path: Path) -> bool:
    """Return True when the read-only ``chunks`` table carries ``retrieval_context``."""
    conn = _open_readonly_db(db_path)
    if conn is None:
        return True
    try:
        col_names = {r[1] for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
        return "retrieval_context" in col_names
    except sqlite3.DatabaseError:
        return True
    finally:
        conn.close()


def _read_source_or_refusal(path: Path) -> tuple[str | None, str | None, str | None]:
    """Read ``path`` under the indexer's read limits.

    Returns ``(content, refusal_reason, unchecked_error)``:
    - Readable indexable text: ``(content, None, None)``
    - Refused before chunking (size limit, binary, non-regular): ``(None, reason, None)``
    - OS read error (other than absence): ``(None, None, exc_type_name)``
    - Missing file: ``(None, None, None)``
    """
    from memtomem.indexing import engine as engine_mod
    from memtomem.indexing.dir_stats import stat_error_means_absent
    from memtomem.indexing.engine import (
        _read_source_bytes,
        _SourceNotRegular,
        _SourceTooLarge,
    )
    from memtomem.indexing.redaction_exemption import indexer_text

    try:
        data = _read_source_bytes(path)
    except _SourceTooLarge:
        limit = engine_mod._MAX_INDEX_FILE_BYTES
        limit_label = f"{limit // (1024 * 1024)}MB" if limit >= 1024 * 1024 else f"{limit}B"
        return None, f"over the {limit_label} size limit", None
    except _SourceNotRegular:
        return None, "not a regular file", None
    except OSError as exc:
        if stat_error_means_absent(exc):
            return None, None, None
        return None, None, type(exc).__name__
    content = indexer_text(data, errors="replace")
    if "\x00" in content[:8192]:
        return None, "binary", None
    return content, None, None


def _is_retired(path: Path, content: str, config: Mem2MemConfig) -> bool:
    """Whether the index leaves ``path`` out as a replaced or deleted entry file.

    Not when its tier cannot be told: ``mm index`` then refuses the file and names the cause.
    """
    from memtomem.config import classify_scope
    from memtomem.errors import ProjectDirUnavailable
    from memtomem.memory_scope import holds_retired_line, is_retired_entry
    from memtomem.storage.sqlite_helpers import resolve_path

    if not holds_retired_line(content):
        return False
    source = resolve_path(path)
    try:
        scope, _ = classify_scope(source, config.indexing.project_memory_dirs, resolved=True)
    except ProjectDirUnavailable:
        return False
    return is_retired_entry(source, scope, content)


def _read_indexable_content(path: Path) -> str | None:
    """The text of ``path`` under the indexer's read limits, or ``None``.

    The same reader as ``IndexEngine._index_file``: regular files only, opened
    without waiting on a pipe, no more than one byte past the size limit read,
    and the same decoding. A file the indexer would decline for its type, size
    or null bytes is one the doctor declines too: reporting a file as stale
    that ``mm index`` would never rewrite is a remediation that cannot work.

    Opened by path, with no earlier ``stat`` to compare: a link that moves to
    another regular file before the open is read as that file.
    """
    content, _reason, _err = _read_source_or_refusal(path)
    return content


def _read_source_state(db_path: Path, source_file: str) -> dict[str, _ChunkDoctorState] | None:
    """Re-read one source's chunk state, fresh. See :func:`_confirm_stale`.

    Same shape as :func:`_read_chunk_states` — including the trailing retrieval
    metadata, which the differ needs to see a ``> tags: [...]`` edit (#2124) or a
    frontmatter validity-window edit (#2140). The two readers must stay in step:
    this one re-confirms what that one reported, so a field missing here would
    quietly un-report the drift it was checking.
    """
    from memtomem.storage.sqlite_helpers import norm_path

    conn = _open_readonly_db(db_path)
    if conn is None:
        return None
    try:
        col_names = {r[1] for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
        rc_expr = "retrieval_context" if "retrieval_context" in col_names else "''"
        ob_expr = "overlap_before" if "overlap_before" in col_names else "0"
        oa_expr = "overlap_after" if "overlap_after" in col_names else "0"
        of_expr = "open_code_fence" if "open_code_fence" in col_names else "''"
        ss_expr = "section_start_line" if "section_start_line" in col_names else "NULL"
        rows = conn.execute(
            "SELECT id, content_hash, heading_hierarchy, start_line, end_line, tags,"
            f" valid_from_unix, valid_to_unix, chunk_type, language, {rc_expr},"
            f" {ob_expr}, {oa_expr}, {of_expr}, {ss_expr}"  # nosec B608 - literals chosen above
            " FROM chunks WHERE source_file = ?",
            (norm_path(Path(source_file)),),
        ).fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        conn.close()
    state: dict[str, _ChunkDoctorState] = {}
    for (
        chunk_id,
        content_hash,
        heading_json,
        start_line,
        end_line,
        tags_json,
        valid_from,
        valid_to,
        chunk_type,
        language,
        retrieval_context,
        overlap_before,
        overlap_after,
        open_code_fence,
        section_start_line,
    ) in rows:
        try:
            hierarchy = tuple(json.loads(heading_json))
        except (json.JSONDecodeError, TypeError):
            hierarchy = ()
        try:
            span = (int(start_line or 0), int(end_line or 0))
            ob_val = int(overlap_before or 0)
            oa_val = int(overlap_after or 0)
        except (TypeError, ValueError):
            return None
        try:
            tags = tuple(json.loads(tags_json))
        except (json.JSONDecodeError, TypeError):
            tags = ()
        state[chunk_id] = (
            content_hash,
            hierarchy,
            *span,
            tags,
            _coerce_validity(valid_from, valid_to),
            str(chunk_type or ""),
            str(language or ""),
            str(retrieval_context or ""),
            ob_val,
            oa_val,
            str(open_code_fence or ""),
            section_start_line if isinstance(section_start_line, int) else None,
        )
    return state


@dataclass(frozen=True)
class _Rechunked:
    """What the file gives now. See :func:`_rechunk`."""

    chunks: list[Chunk] | None  # ``None``: could not be read or chunked
    decision: str

    @property
    def writes_rows(self) -> bool:
        """Whether an ordinary index pass over the file stores any chunk."""
        return bool(self.chunks) and self.decision in ("pass", "exempted")


def _rechunk(engine: object, path: Path) -> _Rechunked:
    """Run the indexer's own guard preview and chunk pipeline over ``path``.

    Returns the chunks and the *guard's* decision for the content
    (``"pass"`` / ``"blocked"`` / ``"blocked_project_shared"`` / ``"exempted"``).
    The chunks stay inside this module's checks; no report quotes them.

    The decision comes from ``IndexEngine.preview_redaction_decision`` rather
    than a bare ``privacy.scan`` here (#2076): the question this report needs
    answered is "would a re-index write anything", and since the guard grew a
    per-file frontmatter exemption, matching a pattern and being refused are
    no longer the same thing. Asking the engine keeps the report's routing and
    the indexer's behaviour from drifting apart — a second copy of the
    judgement would send an exempt file to a remedy it does not need.

    The scan runs *before* any chunker sees the text, and hit-carrying content
    is chunked with logging muted. The indexer gets this for free: it refuses a
    blocked file before chunking it, so no chunker ever sees un-adjudicated
    bytes. The doctor has to chunk in order to diff, and a chunker that fails
    to parse malformed input logs the exception at DEBUG with ``exc_info=True``
    (``chunking/structured.py``) — PyYAML quotes the offending source line in
    the exception, so a secret sitting on a malformed line would land in the
    log. Muting that one call is the narrowest way to keep the indexer's
    property.
    """
    import logging as _logging

    from memtomem import privacy
    from memtomem.errors import ProjectDirUnavailable

    content = _read_indexable_content(path)
    if content is None:
        # Unreadable: there is no content to adjudicate. Every caller looks at
        # the missing chunks first, so pair them with the guard's no-hit answer
        # rather than inventing a fifth label the routing would have to know.
        return _Rechunked(None, "pass")
    try:
        decision = engine.preview_redaction_decision(path, content)  # type: ignore[attr-defined]
    except ProjectDirUnavailable:
        # The file's scope cannot be told, so neither can the guard's answer.
        # An index pass refuses the file; one such file must not end the report.
        return _Rechunked(None, "pass")
    # The mute below is keyed on the *scan*, not the decision: an exempted
    # file still carries hit-shaped bytes, and a chunker that fails to parse
    # it would quote the offending line into the log all the same.
    # The guard's own scan: a key it reads through an escape is quoted as well.
    has_redaction_hits = bool(privacy.scan_with_escape_views(content))
    # A file the guard admits verbatim must be chunked verbatim, or the hashes
    # the staleness diff compares are the masked projection's and every declared-
    # exemption file reads as permanently stale. ``force_unsafe`` is not
    # knowable from here — it is a per-run valve, not a property of the file —
    # so a file last indexed through that valve can still read as stale.
    exempt = decision == "exempted"
    try:
        if has_redaction_hits:
            previously_disabled = _logging.root.manager.disable
            _logging.disable(_logging.CRITICAL)
            try:
                new_chunks = engine.chunk_content(  # type: ignore[attr-defined]
                    path, content, exempt=exempt
                )
            finally:
                _logging.disable(previously_disabled)
        else:
            new_chunks = engine.chunk_content(  # type: ignore[attr-defined]
                path, content, exempt=exempt
            )
    except Exception:  # pragma: no cover - defensive: a chunker crash is not a finding
        return _Rechunked(None, decision)
    return _Rechunked(new_chunks, decision)


def _llm_enriched_context_matches(
    stored_ctx: str,
    raw_structural: str,
    structural_trim: Callable[[str], str],
    *,
    chunk: Chunk | None = None,
) -> bool:
    """True when *stored_ctx* matches *raw_structural* with or without an LLM description.

    ``indexing/chunk_context.py`` writes ``describe(chunk, trim(raw_structural,
    budget // 2) + "\\nDescription: " + description)`` when LLM generation
    succeeds, and retains the full untrimmed *raw_structural* when generation
    fails or raises ``ValueError`` under an extreme sub-character token ceiling.
    Comparing against *raw_structural* and the budget-capped prefix avoids
    cutting on ``"Description:"`` lines inside code docstrings, handles tiny
    ``chunk_context_tokens`` budgets that truncate inside ``"\\nDescription: "``,
    and still detects edits in the second half of an undescribed fallback row.
    """
    if stored_ctx == raw_structural:
        return True
    try:
        trimmed_s = structural_trim(raw_structural)
        expected_prefix = trimmed_s + "\nDescription: "
        cap_fn = getattr(structural_trim, "_cap_prefix", None)
        if callable(cap_fn):
            expected_prefix = cap_fn(expected_prefix, chunk)
    except ValueError:
        return False
    return bool(expected_prefix) and stored_ctx.startswith(expected_prefix)


def _structural_context_trimmer(config: Mem2MemConfig) -> Callable[[str], str] | None:
    """Return the deterministic structural-context trimmer used during LLM enrichment."""
    from dataclasses import replace as _dc_replace

    from memtomem.chunking.bounded import TokenBudget

    try:
        budget = TokenBudget(config.indexing)
    except Exception:
        return None
    half_limit = max(1, config.indexing.chunk_context_tokens // 2)

    def _trim(text: str) -> str:
        return budget.trim(text, half_limit)

    def _cap_prefix(prefix: str, chunk: Chunk | None) -> str:
        if chunk is not None:
            return budget.describe(_dc_replace(chunk), prefix).metadata.retrieval_context
        return budget.trim(prefix, budget.context)

    _trim._cap_prefix = _cap_prefix  # type: ignore[attr-defined]
    return _trim


def _confirm_stale(
    state: dict[str, _ChunkDoctorState],
    rechunked: _Rechunked,
    *,
    compare_retrieval_context: bool = True,
    structural_trim: Callable[[str], str] | None = None,
) -> Literal["stale", "fresh", "skip"]:
    """Do this file's stored chunks still describe what is on disk?

    Diffs the chunks the file gives now (:func:`_rechunk`) as ``index_file``
    does — on content hash, heading hierarchy and ``retrieval_context``, plus
    the line ranges a re-index refreshes for hash-matched chunks.
    Deciding on the *diff* rather than on timestamps is what makes the finding
    actionable in both directions: a file whose bytes moved but whose chunks
    still match (a ``touch``, an identical re-save) is not reported, because
    re-indexing it would be a no-op; and a genuinely changed file is reported
    no matter what its timestamps say.
    """
    from memtomem.indexing.differ import ChunkState, compute_diff

    new_chunks = rechunked.chunks
    if new_chunks is None:
        return "skip"
    use_diff_ctx = compare_retrieval_context and structural_trim is None
    try:
        diff_state: dict[str, ChunkState] = {
            cid: (
                (st[0], st[1], st[4], st[5][0], st[5][1], st[8])
                if use_diff_ctx and len(st) >= 9
                else (st[0], st[1], st[4], st[5][0], st[5][1])
            )
            for cid, st in state.items()
        }
        diff = compute_diff(diff_state, new_chunks)
    except (ValueError, TypeError):
        # A chunk id that isn't a UUID is corrupt storage state, which other
        # tooling owns; a read-only diagnostic must not crash on it, and
        # "can't tell" is the honest verdict rather than a false finding.
        return "skip"
    if diff.to_upsert or diff.to_delete or diff.metadata_only:
        # ``metadata_only`` is drift a re-index does clear: the chunk text is
        # identical but a column the search reads moved — its ``> tags: [...]``
        # blockquote (#2124) or the file's frontmatter validity window (#2140),
        # both stamped on from outside the text the hash covers.
        return "stale"
    # Hash-matched chunks whose *position* moved are drift too. ``compute_diff``
    # calls them unchanged (it matches on content), but a re-index writes their
    # refreshed ranges via ``update_chunk_line_ranges``, and retrieval reads
    # them: a source's chunks are ordered by ``start_line`` when a search
    # expands its context window, so stale ranges hand back the wrong
    # neighbours. Reordering two sections is the pure case — same bytes, same
    # hashes, different answer.
    for chunk in diff.unchanged:
        persisted = state.get(str(chunk.id))
        if persisted is None:
            continue
        if (persisted[2], persisted[3]) != (chunk.metadata.start_line, chunk.metadata.end_line):
            return "stale"
        if len(persisted) >= 8 and (persisted[6], persisted[7]) != (
            chunk.metadata.chunk_type.value,
            chunk.metadata.language,
        ):
            return "stale"
        if len(persisted) >= 12 and (
            persisted[9],
            persisted[10],
            persisted[11],
        ) != (
            chunk.metadata.overlap_before,
            chunk.metadata.overlap_after,
            chunk.metadata.open_code_fence,
        ):
            return "stale"
        # NULL is a row no pass has filled since schema 5, which is every
        # Markdown row right after the upgrade. The next index pass fills it, and
        # no reader takes it for a position, so it is not drift to report.
        if (
            len(persisted) >= 13
            and persisted[12] is not None
            and persisted[12] != chunk.metadata.section_start_line
        ):
            return "stale"
        if (
            compare_retrieval_context
            and structural_trim is not None
            and len(persisted) >= 9
            and not _llm_enriched_context_matches(
                persisted[8],
                chunk.metadata.retrieval_context,
                structural_trim,
                chunk=chunk,
            )
        ):
            return "stale"
    return "fresh"


# ── What a rebuild would not bring back ─────────────────────────────


def _read_dir_namespaces(db_path: Path, dir_key: str) -> dict[str, set[str]] | None:
    """``{source_file: stored namespaces}`` under one dir; ``None`` if unreadable."""
    from memtomem.indexing.engine import norm_dir_prefix

    conn = _open_readonly_db(db_path)
    if conn is None:
        return None
    prefix = norm_dir_prefix(Path(dir_key))
    try:
        rows = conn.execute(
            "SELECT DISTINCT source_file, namespace FROM chunks WHERE substr(source_file, 1, ?) = ?",
            (len(prefix), prefix),
        ).fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        conn.close()
    namespaces: dict[str, set[str]] = {}
    for source_file, namespace in rows:
        namespaces.setdefault(source_file, set()).add(namespace)
    return namespaces


class _TargetUnchecked(Exception):
    """The file a link resolves to could not be checked, so no namespace is claimed for it.

    Not the ``None`` of :func:`_rebuild_namespace`, which says the rebuild
    writes no row: that is an answer, and this is the lack of one.
    """


def _rebuild_namespace(
    engine: object,
    path: Path,
    source_key: str,
    writes_rows: bool,
    resolved_roots: frozenset[Path],
) -> str | None:
    """The namespace a rebuild gives ``path``, or ``None`` if it writes no row for it.

    Judged on the resolved file, as the indexer does: a ``.md`` link to an
    excluded file, or to one with a suffix no chunker takes, gets no rows.
    ``writes_rows`` is the answer for ``path`` as discovered
    (:class:`_Rechunked`) and holds when that is the same path.
    """
    from memtomem.indexing.engine import _decision_path
    from memtomem.storage.sqlite_helpers import fold_path_form, same_resolution

    target = _decision_path(path)
    if fold_path_form(str(target)) != source_key:
        return None  # relinked since discovery: the rows are another file's
    if not same_resolution(target, path):
        unchecked: list[tuple[Path, str]] = []
        found = engine.discover_indexable_files(  # type: ignore[attr-defined]
            target, unchecked=unchecked
        )
        if unchecked:
            raise _TargetUnchecked
        if not found:
            return None
        writes_rows = _rechunk(engine, target).writes_rows
    if not writes_rows:
        return None
    namespace: str = engine.rebuild_namespace_for(  # type: ignore[attr-defined]
        target, resolved_roots=resolved_roots
    )
    return namespace


# What ``db_only_state`` counts: stored facts, not who wrote them. A chosen
# list, not every database-only table. A query gives one count, or one per
# kind, which the JSON item breaks down. ``reference.md`` ("What a rebuild
# restores") uses the same labels.
_DB_ONLY_STATE: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("chunks with access counts", "SELECT COUNT(*) FROM chunks WHERE access_count > 0", ()),
    ("chunks with use counts", "SELECT COUNT(*) FROM chunks WHERE use_count > 0", ()),
    (
        "chunks with importance scores",
        "SELECT COUNT(*) FROM chunks WHERE importance_score != 0.0",
        (),
    ),
    (
        "cross-reference edges",
        "SELECT relation_type, COUNT(*) FROM chunk_relations"
        " GROUP BY relation_type ORDER BY relation_type",
        (),
    ),
    (
        "policy summaries",
        "SELECT COUNT(*) FROM chunks WHERE origin = ?",
        (ORIGIN_CONSOLIDATION_POLICY,),
    ),
    ("sessions", "SELECT COUNT(*) FROM sessions", ()),
    ("schedules", "SELECT COUNT(*) FROM schedules", ()),
    ("memory policies", "SELECT COUNT(*) FROM memory_policies", ()),
)


def _read_db_only_state(db_path: Path) -> tuple[list[tuple[str, int, str]], list[str]]:
    """``(non-zero counts with their breakdown, labels that could not be read)``, from one snapshot.

    A table or column an older store lacks is named, not counted as zero.
    """
    conn = _open_readonly_db(db_path)
    if conn is None:
        return [], [label for label, _, _ in _DB_ONLY_STATE]
    counts: list[tuple[str, int, str]] = []
    unread: list[str] = []
    try:
        conn.execute("BEGIN")
        for label, sql, params in _DB_ONLY_STATE:
            try:
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.DatabaseError:
                unread.append(label)
                continue
            count = sum(int(row[-1]) for row in rows)
            if count:
                kinds = ", ".join(f"{row[0]}: {row[1]}" for row in rows if len(row) > 1)
                counts.append((label, count, f" ({kinds})" if kinds else ""))
    finally:
        conn.close()
    return counts, unread


# ── copied_chunks: is this dir's text also stored under another source? ──

# Shorter identical text is not the same fact: a bare code-fence line is
# shared by unrelated files (ADR-0041's measurement). The ADR fixes no value;
# 200 is this check's.
_COPY_MIN_CHARS = 200


@dataclass
class _CopiedChunks:
    """One owning dir's rows, counted in chunks and not in hashes."""

    eligible: int = 0
    copies: int = 0
    # Rows with a different source holding their hash, per partner: another
    # owner's key, this owner's own key (another file here), or ``None`` (a
    # source under no configured dir). A row counts once per partner however
    # many sources there hold it, and can count under several partners.
    partners: Counter[str | None] = field(default_factory=Counter)


def _read_copy_groups(db_path: Path) -> list[tuple[str, str, int]] | None:
    """``(content_hash, source_file, rows)`` for each hash under each visible source.

    One statement on one connection, so the holds and the chunks are one
    snapshot. ``None`` when the DB cannot be opened or the statement cannot
    run (a store without the hold tables): the caller then reports nothing,
    which is a different answer from an empty list.
    """
    from memtomem.storage.sqlite_visibility import VISIBLE_SOURCE_C

    conn = _open_readonly_db(db_path)
    if conn is None:
        return None
    try:
        # SQLite's ``length`` stops at the first NUL, which a chunk may contain.
        conn.create_function("char_count", 1, len)
        rows = conn.execute(
            "SELECT c.content_hash, c.source_file, COUNT(*) FROM chunks c"
            " WHERE char_count(c.content) >= ? AND (c.origin IS NULL OR c.origin <> ?)"
            " AND " + VISIBLE_SOURCE_C + " GROUP BY c.content_hash, c.source_file",  # nosec B608
            (_COPY_MIN_CHARS, ORIGIN_CONSOLIDATION_POLICY),
        ).fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        conn.close()
    return [(str(row[0]), str(row[1]), int(row[2])) for row in rows]


def _copied_chunks_by_owner(
    groups: Sequence[tuple[str, str, int]],
    owner_of: Callable[[str], str | None],
    wanted: Collection[str] | None = None,
) -> dict[str, _CopiedChunks]:
    """Count each owning dir's rows that another source also holds.

    A source is one stored ``source_file`` string, compared as stored, and
    ``groups`` holds each (hash, source) once. ``owner_of`` gives the key of
    the dir that owns a source, or ``None``. ``wanted`` limits which owners
    get a result; their partners are still looked for among all of them.
    """
    # Per hash and owner: how many sources hold it, and how many rows. The
    # second pass goes owner by owner, so a hash that thousands of files share
    # costs its number of owners squared and not its number of files.
    sources: dict[str, Counter[str | None]] = {}
    weights: dict[str, Counter[str | None]] = {}
    for content_hash, source, rows in groups:
        owner = owner_of(source)
        sources.setdefault(content_hash, Counter())[owner] += 1
        weights.setdefault(content_hash, Counter())[owner] += rows
    by_owner: dict[str, _CopiedChunks] = {}
    for content_hash, holders in sources.items():
        copied = holders.total() > 1
        for owner, rows in weights[content_hash].items():
            if owner is None or (wanted is not None and owner not in wanted):
                continue
            entry = by_owner.setdefault(owner, _CopiedChunks())
            entry.eligible += rows
            if not copied:
                continue
            entry.copies += rows
            for partner, held in holders.items():
                # An owner is its own partner only through a second source.
                if partner != owner or held > 1:
                    entry.partners[partner] += rows
    return by_owner


def _copied_chunks_finding(
    copied: _CopiedChunks, dir_key: str, labels: dict[str, str]
) -> Finding | None:
    if not copied.copies:
        return None
    items: list[tuple[int, str]] = []
    for partner, rows in copied.partners.items():
        if partner is None:
            where = "under no configured directory"
        elif partner == dir_key:
            where = "in another file of this directory"
        else:
            where = f"under {labels.get(partner, partner)}"
        items.append((rows, f"{rows} also {where}"))
    items.sort(key=lambda item: (-item[0], item[1]))
    return Finding(
        check="copied_chunks",
        severity="info",
        summary=(
            f"{copied.copies} of {copied.eligible} chunk(s) of {_COPY_MIN_CHARS}+ characters "
            "have the same content hash as a chunk stored under another source file"
        ),
        items=[text for _, text in items],
    )


# ── Frontmatter: can a YAML reader read it? ─────────────────────────

# The line that ends a block: three hyphens followed by a space, a tab or the end
# of the line, which is where YAML itself sees a document marker.
_CLOSING_LINE_RE = re.compile(r"\n---(?=[ \t\n]|$)")
# What may follow those hyphens for the line to close the block.
_CLOSING_REST_RE = re.compile(r"[ \t]*(?:\n|$)")
# What makes the rest of a plain scalar's line a comment.
_TRAILING_COMMENT_RE = re.compile(r"[ \t]+#")


@dataclass(frozen=True)
class _FrontmatterCheck:
    """What :func:`_inspect_frontmatter` found. Lines are 1-based file lines.

    Neither field carries source text: ``problem`` is an exception class name or
    a fixed phrase, and a ``truncated`` key is one of two known names.
    """

    problem: tuple[int | None, str] | None = None
    truncated: tuple[tuple[int, str], ...] = ()


def _inspect_frontmatter(content: str) -> _FrontmatterCheck:
    """Check the leading frontmatter block of *content* as YAML.

    The block runs from the opening ``---`` to the first :data:`_CLOSING_LINE_RE`
    line of the decoded text. If that line holds more than spaces or tabs after
    the hyphens there is no block. Unlike the chunker's
    ``_FRONT_MATTER_RE``, a line such as ``----: x`` does not end the search,
    and two adjacent fences are an empty block.

    It is composed into nodes and never constructed into values, as
    ``_frontmatter.flat_yaml`` does. Construction costs more than the text on
    some input (merge aliases, long base-60 integers) and can raise errors whose
    message is a source value. So an error only construction would raise (an
    unknown tag, an impossible date) is not found here.

    A parser failure is reported by class name only: PyYAML's message and
    ``problem`` string quote the source.

    A block that uses an alias gets no truncation check: a composed alias is its
    anchor's node, position included, so the line its comment sits on would be
    another entry's.
    """
    if not content.startswith("---\n"):
        return _FrontmatterCheck()
    # From 3, so that the opener's own newline can start the closing line.
    close = _CLOSING_LINE_RE.search(content, 3)
    if close is None or not _CLOSING_REST_RE.match(content, close.end()):
        return _FrontmatterCheck()
    block = content[4 : close.start()]

    def line_of(index: int) -> int:
        # Counted in "\n" only: PyYAML's own line numbers also break on U+2028.
        return block.count("\n", 0, index) + 2

    try:
        root = yaml.compose(block, Loader=yaml.SafeLoader)
    except Exception as exc:  # RecursionError and ReaderError are not MarkedYAMLError
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        index = mark.index if mark is not None else getattr(exc, "position", None)
        line = None if index is None else line_of(index)
        return _FrontmatterCheck(problem=(line, type(exc).__name__))
    if root is None:  # empty or comment-only: there is no value to lose
        return _FrontmatterCheck()
    if not isinstance(root, yaml.MappingNode):
        return _FrontmatterCheck(problem=(line_of(root.start_mark.index), "not a mapping"))

    # The tags are what a reader goes by: a ``!!set`` root gives ``name`` no
    # value, and a ``!!null name:`` key is not the ``name`` key.
    if root.tag != "tag:yaml.org,2002:map" or any(
        isinstance(t, yaml.AliasToken) for t in yaml.scan(block, Loader=yaml.SafeLoader)
    ):
        return _FrontmatterCheck()
    effective = {
        key.value: value
        for key, value in root.value
        if key.tag == "tag:yaml.org,2002:str" and key.value in ("name", "description")
    }
    truncated: list[tuple[int, str]] = []
    for name, value in effective.items():
        if not isinstance(value, yaml.ScalarNode) or value.style is not None:
            continue
        if _TRAILING_COMMENT_RE.match(block, value.end_mark.index):
            truncated.append((line_of(value.end_mark.index), name))
    return _FrontmatterCheck(truncated=tuple(sorted(truncated)))


def _check_frontmatter(report: DirReport, root: Path, files: Sequence[Path]) -> None:
    """Add the two frontmatter findings for the Markdown *files* of one dir."""
    invalid: list[str] = []
    truncated: list[str] = []
    for path in sorted(files):
        content = _read_indexable_content(path)
        if content is None:
            continue
        check = _inspect_frontmatter(content)
        try:
            label = str(path.relative_to(root))
        except ValueError:  # pragma: no cover - ownership already checked
            label = path.name
        if check.problem is not None:
            line, problem = check.problem
            where = label if line is None else f"{label}:{line}"
            invalid.append(f"{where} ({problem})")
        truncated.extend(f"{label}:{line} ({key})" for line, key in check.truncated)
    if invalid:
        report.findings.append(
            Finding(
                check="frontmatter_invalid",
                severity="warn",
                summary=(
                    f"{len(invalid)} file(s) have frontmatter PyYAML cannot read as a mapping — "
                    "a reader like it gets no `name` / `description` (quote a free-text value "
                    "as a double-quoted YAML string; a block needs `key: value` lines)"
                ),
                items=invalid,
            )
        )
    if truncated:
        report.findings.append(
            Finding(
                check="frontmatter_truncated",
                severity="info",
                summary=(
                    f"{len(truncated)} frontmatter value(s) may be cut at a `#` — YAML reads the "
                    "rest of the line as a comment (if the `#` is meant literally, quote the "
                    "value as a double-quoted YAML string)"
                ),
                items=truncated,
            )
        )


# ── Analysis ────────────────────────────────────────────────────────


def _label(path: Path, root: Path) -> str:
    """Name a file the way its remediation has to be typed.

    A bare basename is ambiguous under a recursive root holding ``a/note.md``
    and ``b/note.md``, and the findings hand the reader a per-file command to
    run.
    """
    try:
        return str(path.relative_to(root))
    except ValueError:  # pragma: no cover - ownership already checked
        return path.name


def _unchecked_finding(unchecked: dict[str, str]) -> Finding:
    """The ``unchecked_path`` finding for *unchecked*, a label -> error class map."""
    return Finding(
        check="unchecked_path",
        severity="warn",
        summary=(
            f"{len(unchecked)} path(s) could not be checked — the operating system "
            "refused the look, which says nothing about whether they exist, so they "
            "are not reported as missing, stale or broken (restore read and search "
            "permission on the path and its parent directories, then run this again)"
        ),
        items=[f"{label} [{error}]" for label, error in sorted(unchecked.items())],
    )


def _analyze_dir(
    *,
    dir_path: Path,
    config: Mem2MemConfig,
    engine: object,
    db_rows: list[tuple[Path, int, str | None, int, float, float]],
    memory_dirs: list[Path],
    held_sources: set[str] | None = None,
    copied: _CopiedChunks | None = None,
    copy_labels: dict[str, str] | None = None,
) -> DirReport:
    """Run every check for one configured ``memory_dir``. Pure given inputs.

    ``memory_dirs`` is the full set of configured roots — needed to attribute
    each discovered disk file to its *most-specific* owning root, the same
    longest-prefix rule the DB rows are bucketed by. Without that, a recursive
    walk of a parent root would pull in files that belong to a nested child
    root (whose DB rows are bucketed to the child), making the parent falsely
    report the child's already-indexed files as uncovered.
    """
    from memtomem.chunking.markdown import MARKDOWN_EXTENSIONS
    from memtomem.config import (
        categorize_memory_dir,
        index_excluded_filenames,
        provider_index_file,
    )
    from memtomem.indexing.engine import resolve_owning_memory_dir
    from memtomem.storage.sqlite_helpers import norm_path, resolve_path

    configured = dir_path.expanduser()
    resolved_dir = resolve_path(configured)
    # What could not be checked, by path, with the error class. Every entry is
    # named in ``unchecked_path`` at the end.
    unchecked: dict[str, str] = {}
    # Asked before the resolved path is used for anything: behind a refused look
    # it can be another directory, which is not ours to report on.
    dir_state, dir_error = _probe_memory_dir(configured)
    if dir_state == "unchecked":
        category = categorize_memory_dir(dir_path)
        return DirReport(
            path=str(configured),
            category=category,
            index_file=provider_index_file(category),
            exists=False,
            disk_indexable=0,
            db_covered=0,
            unreadable=True,
            findings=[
                _unchecked_finding({f"{configured} (the directory itself)": dir_error or "OSError"})
            ],
        )
    exists = dir_state == "dir"
    unlisted = False
    if exists:
        # A directory can be searched and not listed (mode 0111): what it holds
        # by name still answers, and what it holds that nothing names is unseen.
        try:
            os.scandir(resolved_dir).close()
        except OSError as exc:
            unlisted = True
            unchecked[f"{resolved_dir} (could not be listed, so files in it are not seen)"] = type(
                exc
            ).__name__
    category = categorize_memory_dir(dir_path)
    index_file_name = provider_index_file(category)
    excluded = index_excluded_filenames(category)
    dir_key = norm_path(dir_path.expanduser())

    # Disk side: files the engine would index (post-exclusion, recursive —
    # faithful to the real indexer), keeping only the files this dir is the
    # most-specific owner of (symmetry with the DB bucketing in
    # ``_gather_reports`` — a nested child root owns its own subtree).
    walk_unchecked: list[tuple[Path, str]] = []
    disk_files = engine.discover_indexable_files(  # type: ignore[attr-defined]
        resolved_dir, unchecked=walk_unchecked
    )
    for entry, error in walk_unchecked:
        if entry != resolved_dir:
            # Named by the root that owns the entry where it sits, without
            # resolving it: where it leads is what could not be read. An entry
            # whose owner cannot be told stays here. By full path, as a stored
            # source is named, so a file that is both shows once.
            owning = resolve_owning_memory_dir(entry, memory_dirs, resolved=True)
            if owning is None or norm_path(owning) == dir_key:
                unchecked[str(entry)] = error
        elif not unlisted:
            unlisted = True
            unchecked[f"{resolved_dir} (the walk stopped early, so files in it are not seen)"] = (
                error
            )
    disk_norm: dict[str, Path] = {}
    # Kept apart from ``disk_norm``, whose keys are resolved paths: a ``z.py``
    # symlink to ``a.md`` takes that note's slot there.
    markdown_norm: dict[str, Path] = {}
    for p in disk_files:
        owning = resolve_owning_memory_dir(p, memory_dirs)
        if owning is not None and norm_path(owning) == dir_key:
            disk_norm[norm_path(p)] = p
            if p.suffix in MARKDOWN_EXTENSIONS:
                markdown_norm[norm_path(p)] = p

    # DB side: source-file signal rows already bucketed to this dir.
    db_norm: dict[str, tuple[Path, int, str | None, int, float, float]] = {
        norm_path(row[0]): row for row in db_rows
    }

    report = DirReport(
        path=str(resolved_dir),
        category=category,
        index_file=index_file_name,
        exists=exists,
        disk_indexable=len(disk_norm),
        db_covered=len(disk_norm.keys() & db_norm.keys()),
    )

    # 1. stale_index / stale_index_blocked — indexed, but the stored chunks are
    # not what the file gives now: re-chunk each covered file with the engine's
    # chunker and diff the result against the stored rows. A timestamp
    # comparison was the obvious cheaper design and is
    # wrong in both directions — chunk ``updated_at`` advances on metadata
    # writes (a tag rename) and *doesn't* advance on a no-op re-index, so it
    # would both hide real drift and flag `touch`ed files forever. Re-chunking
    # a whole memory dir costs ~0.5 ms/file, which a diagnostic that already
    # walks the tree can afford (#2078).
    covered = sorted((disk_norm[k], k) for k in disk_norm.keys() & db_norm.keys())
    drifted: dict[str, tuple[str, bool]] = {}  # key: (label, whether the guard refuses it)
    # Sources the re-confirm found emptied while we ran: no longer stale, but
    # no longer covered either, so the coverage check below has to hear about
    # them. Reporting neither would leave the run silent about a file that lost
    # every chunk mid-report.
    emptied: set[str] = set()
    moved: list[str] = []
    not_compared = 0
    if covered:
        db_path = Path(config.storage.sqlite_path)
        states = _read_chunk_states(db_path, dir_key) or {}
        # When LLM chunk description enrichment is active, ``index_file``
        # trims deterministic structural context to ``chunk_context_tokens // 2``
        # and appends ``Description: ...``. Strip generated descriptions and
        # compare under that same structural budget so deterministic drift
        # (such as toggling ``enrich_markdown_code_fences``) stays visible.
        has_rc_col = _db_has_retrieval_context_column(db_path)
        llm_enrich_active = bool(config.indexing.enrich_chunk_context and config.llm.enabled)
        structural_trim = (
            _structural_context_trimmer(config) if (has_rc_col and llm_enrich_active) else None
        )
        compare_ctx = has_rc_col and (not llm_enrich_active or structural_trim is not None)
        writes_rows: dict[str, bool] = {}
        for candidate_path, key in covered:
            state = states.get(key)
            rechunked = _rechunk(engine, candidate_path)
            writes_rows[key] = rechunked.writes_rows
            if (
                not state
                or _confirm_stale(
                    state,
                    rechunked,
                    compare_retrieval_context=compare_ctx,
                    structural_trim=structural_trim,
                )
                != "stale"
            ):
                continue
            # The per-dir snapshot above was taken before this file was
            # read, and the fs watcher indexes in the background: a re-index
            # landing in between would make a now-fresh file look stale.
            # Re-read this one source and re-decide against it. Only stale
            # files pay for this, and reporting drift that a running server
            # already fixed is the one failure a report-only tool can't
            # explain away.
            fresh_state = _read_source_state(db_path, key)
            if fresh_state is not None and not fresh_state:
                # The source lost every chunk while we ran. It is not stale
                # any more, it is uncovered — hand it to ``db_coverage``.
                emptied.add(key)
                continue
            if fresh_state is not None and fresh_state != state:
                rechunked = _rechunk(engine, candidate_path)
                writes_rows[key] = rechunked.writes_rows
                if (
                    _confirm_stale(
                        fresh_state,
                        rechunked,
                        compare_retrieval_context=compare_ctx,
                        structural_trim=structural_trim,
                    )
                    != "stale"
                ):
                    continue
            # ``fresh_state is None`` means the re-read itself failed
            # (transient lock, DB yanked). The confirmed verdict above
            # stands: a failed second look is not evidence of freshness,
            # and dropping the finding would hide real drift behind a blip.
            # A file the redaction guard would refuse is stale *and*
            # unfixable by `mm index` — it gets skipped again — so it
            # needs its own remediation, not advice that cannot work.
            # ``exempted`` belongs with the ordinary stale files: the file
            # declares an exemption the guard honours, so a plain
            # ``mm index <file>`` does clear it.
            blocked = rechunked.decision in ("blocked", "blocked_project_shared")
            drifted[key] = (_label(candidate_path, resolved_dir), blocked)

        # 1b. rebuild_namespace. The namespaces are read once, after the loop,
        # so each is compared with the last look at its file. A source either
        # read found emptied is left to ``db_coverage``.
        namespaces = _read_dir_namespaces(db_path, dir_key)
        resolved_roots = frozenset(
            resolve_path(Path(d).expanduser()) for d in config.indexing.all_index_roots()
        )
        for candidate_path, key in covered:
            # Rows under an older spelling of the key are not in that read.
            if namespaces is None or str(db_norm[key][0]) != key:
                not_compared += key not in emptied
                continue
            stored = namespaces.get(key)
            if not stored or key in emptied:
                emptied.add(key)
                continue
            try:
                rebuilt = _rebuild_namespace(
                    engine, candidate_path, key, writes_rows[key], resolved_roots
                )
            except _TargetUnchecked:
                not_compared += 1
                continue
            if rebuilt is not None and stored != {rebuilt}:
                names = ", ".join(sorted(stored))
                moved.append(f"{_label(candidate_path, resolved_dir)}: {names} -> {rebuilt}")
    still_drifted = [entry for key, entry in drifted.items() if key not in emptied]
    stale_ok = [label for label, blocked in still_drifted if not blocked]
    stale_blocked = [label for label, blocked in still_drifted if blocked]
    if stale_ok:
        report.findings.append(
            Finding(
                check="stale_index",
                severity="warn",
                summary=(
                    f"{len(stale_ok)} indexed file(s) differ from their stored chunks — for "
                    "example the file was edited, or its chunks' tags were changed in the "
                    "index — so `mem_search` may answer from older content or retrieval "
                    f"metadata (run `mm index <file>`; {_REINDEX_TAG_NOTE})"
                ),
                items=stale_ok,
            )
        )
    if stale_blocked:
        # #2076: the frontmatter declaration is a real third remedy, but only
        # for Markdown — a ``.yaml`` / ``.json`` / ``.rst`` source has no
        # frontmatter block to declare it in. Naming it unconditionally would
        # put advice that cannot work in front of exactly the readers who
        # cannot use it, so it is gated on the items actually listed.
        declarable = any(label.lower().endswith((".md", ".markdown")) for label in stale_blocked)
        declaration_hint = (
            ", or, for a Markdown note that documents the patterns, declare "
            "`redaction: documents-patterns` in its frontmatter"
            if declarable
            else ""
        )
        report.findings.append(
            Finding(
                check="stale_index_blocked",
                severity="warn",
                summary=(
                    f"{len(stale_blocked)} file(s) that differ from their stored chunks match "
                    "a redaction pattern — `mm index` skips them, so their chunks stay stale "
                    "(remove the matched text, or re-index with `mm index --force-unsafe <file>`"
                    f"{declaration_hint}; both bypasses are audit-logged and refused "
                    f"for project_shared files; {_REINDEX_TAG_NOTE})"
                ),
                items=stale_blocked,
            )
        )

    if moved or not_compared:
        # Said even when nothing moved: silence would read as "all compared".
        gap = f"; {not_compared} indexed file(s) could not be compared" if not_compared else ""
        report.findings.append(
            Finding(
                check="rebuild_namespace",
                severity="info",
                summary=(
                    f"{len(moved)} file(s) hold a namespace a rebuild would not give "
                    "them — `mm index <dir>` into an empty database, with the current "
                    f"configuration, takes it from the file's name or the path rules{gap}"
                ),
                items=moved,
            )
        )

    # 2. db_coverage / db_coverage_skipped — on disk, no chunks (including
    # any the staleness re-confirm just found emptied). Files the indexer
    # refuses before chunking (over the size limit, binary, non-regular) are
    # split out so we don't advise ``mm index <dir>`` for them (#4435). A replaced
    # or deleted entry file has no chunks by design (ADR-0051), so it is not counted.
    uncovered_all = sorted(p for k, p in disk_norm.items() if k not in db_norm or k in emptied)
    uncovered: list[Path] = []
    skipped_uncovered: list[tuple[Path, str]] = []
    not_counted = 0  # could not be read, gone since the walk listed it, or retired
    for p in uncovered_all:
        content, reason, err = _read_source_or_refusal(p)
        if err is not None:
            unchecked[str(p)] = err
            not_counted += 1
        elif reason is not None:
            skipped_uncovered.append((p, reason))
        elif content is None or _is_retired(p, content, config):
            not_counted += 1
        else:
            uncovered.append(p)
    report.disk_indexable = len(disk_norm) - len(skipped_uncovered) - not_counted
    report.db_covered = len(disk_norm) - len(uncovered_all)
    if uncovered:
        report.findings.append(
            Finding(
                check="db_coverage",
                severity="warn",
                summary=(
                    f"{len(uncovered)}/{report.disk_indexable} indexable file(s) have no DB "
                    "chunks — `mem_search` can't find them (run `mm index <dir>`)"
                ),
                items=[p.name for p in uncovered],
            )
        )
    if skipped_uncovered:
        report.findings.append(
            Finding(
                check="db_coverage_skipped",
                severity="warn",
                summary=(
                    f"{len(skipped_uncovered)} file(s) on disk cannot be indexed — "
                    "`mm index` skips them, so `mem_search` can't find them "
                    "(split or shrink files over the size limit, or add unwanted "
                    "paths to `indexing.exclude_patterns`)"
                ),
                items=[f"{p.name} ({reason})" for p, reason in skipped_uncovered],
            )
        )

    # 3/4. DB-only sources — split into stale (deleted), convention violation
    # (meta file indexed), and an unexpected residue.
    from memtomem.storage.orphan_detect import RetainRule, source_state

    retain = RetainRule.prepare(config.indexing)
    stale: list[str] = []
    archived: list[str] = []
    held_missing: list[str] = []
    held = held_sources or set()
    # One look per stored source that either check below asks about. A source
    # that could not be checked is in neither: not gone, not held, not extra.
    absent_sources: set[str] = set()
    for k, row in db_norm.items():
        if k in disk_norm and k not in held:
            continue
        probe_state, probe_error = _probe(Path(row[0]))
        if probe_state == "unchecked":
            unchecked[str(row[0])] = probe_error or "OSError"
        elif probe_state == "absent":
            absent_sources.add(k)
    unchecked_sources = {k for k, row in db_norm.items() if str(row[0]) in unchecked}
    held_present = [
        str(row[0])
        for k, row in db_norm.items()
        if k in held and k not in absent_sources and k not in unchecked_sources
    ]
    violations: list[str] = []
    unexpected: list[str] = []
    for k, row in db_norm.items():
        if k in disk_norm or k in unchecked_sources:
            continue
        src = row[0]
        if k in absent_sources:
            if k in (held_sources or set()):
                held_missing.append(str(src))
            # ``absent`` also covers errors such as a symlink loop; only a
            # confirmed absence makes a retained source an archive.
            elif retain.retains_key(str(src)) and source_state(Path(src)) == "missing":
                archived.append(str(src))
            else:
                stale.append(str(src))
        elif Path(src).name in excluded:
            violations.append(str(src))
        else:
            unexpected.append(str(src))
    if stale:
        report.findings.append(
            Finding(
                check="stale_source",
                severity="error",
                summary=(
                    f"{len(stale)} DB source file(s) no longer exist on disk — "
                    "chunks linger after the file was deleted "
                    "(review with `mm gc orphan-sources`, then use `--apply` after confirming deletion)"
                ),
                items=sorted(stale),
            )
        )
    if archived:
        report.findings.append(
            Finding(
                check="archived_source",
                severity="info",
                summary=(
                    f"{len(archived)} source(s) are missing on disk and kept searchable "
                    "by `indexing.retain_missing_dirs` — their chunks are the only copy"
                ),
                items=sorted(archived),
            )
        )
    if held_missing or held_present:
        report.findings.append(
            Finding(
                check="held_source",
                severity="warn",
                summary=(
                    f"{len(held_missing) + len(held_present)} source(s) are held and hidden "
                    f"from search ({len(held_missing)} missing, {len(held_present)} present); "
                    "repair and run `mm index <file>`, or explicitly purge unwanted chunks"
                ),
                items=sorted([*held_missing, *held_present]),
            )
        )
    if violations:
        report.findings.append(
            Finding(
                check="convention_violation",
                severity="error",
                summary=(
                    f"{len(violations)} index/meta file(s) indexed as content despite the "
                    f"{category} convention (run `mm purge --matching-excluded --apply`)"
                ),
                items=sorted(violations),
            )
        )
    # "Outside the indexable set" is a statement about a walk that saw the dir.
    if unexpected and not unlisted:
        report.findings.append(
            Finding(
                check="db_extra",
                severity="warn",
                summary=(
                    f"{len(unexpected)} DB source file(s) exist on disk but fall outside the "
                    "current indexable set (unsupported extension or excluded path)"
                ),
                items=sorted(unexpected),
            )
        )

    # 5. cold_candidate — covered files never accessed since indexing.
    cold = [
        (row[0], row[1])  # (path, chunk_count)
        for k, row in db_norm.items()
        if k in disk_norm
        and k not in emptied
        and k not in (held_sources or set())
        and row[3] == 0
        and row[2] is None
    ]
    if cold:
        cold.sort(key=lambda pc: (-pc[1], str(pc[0])))
        report.findings.append(
            Finding(
                check="cold_candidate",
                severity="info",
                summary=(
                    f"{len(cold)} indexed file(s) never accessed since indexing "
                    "(access_count 0, last_accessed_at unset)"
                ),
                items=[f"{p.name} ({c} chunk{'s' if c != 1 else ''})" for p, c in cold],
            )
        )

    # copied_chunks — rows of this dir that another source also holds.
    if copied is not None:
        copy_finding = _copied_chunks_finding(copied, dir_key, copy_labels or {})
        if copy_finding is not None:
            report.findings.append(copy_finding)

    _check_frontmatter(report, resolved_dir, list(markdown_norm.values()))

    # 5/6/7. Index-file checks (only for providers with a TOC convention).
    if index_file_name:
        _analyze_index_file(
            report=report,
            root=resolved_dir,
            index_file_name=index_file_name,
            disk_norm=disk_norm,
            norm_path=norm_path,
            unchecked=unchecked,
        )

    report.unreadable = unlisted
    if unchecked:
        report.findings.append(_unchecked_finding(unchecked))

    return report


def _analyze_index_file(
    *,
    report: DirReport,
    root: Path,
    index_file_name: str,
    disk_norm: dict[str, Path],
    norm_path: object,
    unchecked: dict[str, str],
) -> None:
    """Broken-link, dangling-wikilink, index-orphan and budget checks against
    the TOC file."""
    index_path = root / index_file_name
    try:
        # The budget must see the file the way Claude Code does, with CRLF
        # intact. ``text`` below is the universal-newline view every other check
        # has always used.
        raw = _read_index_text(index_path)
        text = raw.replace("\r\n", "\n").replace("\r", "\n")
    except FileNotFoundError:
        report.findings.append(
            Finding(
                check="index_missing",
                severity="warn",
                summary=f"index file {index_file_name} not found in {root}",
            )
        )
        return
    except _IndexTooLarge as exc:
        # Says only what was seen: the size. The budget's own units were not
        # measured, and no other index-file check ran.
        report.findings.append(
            Finding(
                check="budget",
                severity="warn",
                summary=(
                    f"{index_file_name} is too large to check: {exc} — its links, wikilinks, "
                    "unlisted files and line budget were not checked"
                ),
            )
        )
        return
    except _IndexUnreadable as exc:
        report.findings.append(
            Finding(
                check="index_missing",
                severity="warn",
                summary=f"could not read {index_file_name}: {exc}",
            )
        )
        return

    parsed = parse_memory_index(text)

    # broken_link — classify every pointer target; report only the broken
    # classes. ``listed_norm`` collects the resolvable targets for the orphan
    # check below.
    #
    # An unreadable target is evidence of nothing: the text read as a path may
    # not be the path Markdown resolves. Such an entry is reported on its own and
    # feeds *neither* conclusion — not a ``broken_link`` error (which would fail
    # a run over a healthy index) and not a ``listed`` entry (which would mark a
    # file indexed on a guess). The file it may have meant can therefore also
    # surface as an ``index_orphan``; that is the honest read.
    #
    # This is per entry, not per line. Doubt about one destination says nothing
    # about the pointer beside it, and letting it suppress that sibling's verdict
    # would put back the very blind spot this parser exists to close.
    broken: list[str] = []
    ambiguous_items: list[str] = []
    ambiguous_line_nos: set[int] = set()
    listed_norm: set[str] = set()
    for entry in parsed.entries:
        if entry.unreadable:
            ambiguous_items.append(
                f"L{entry.line_no} [{entry.unreadable_reason}] {_shown_target(entry.target)}"
            )
            ambiguous_line_nos.add(entry.line_no)
            continue
        cls, error = _classify_link(entry.target, root=root, source_dir=root)
        if cls in ("missing_target", "outside_root"):
            broken.append(f"L{entry.line_no} [{cls}] {entry.target}")
        elif cls == "ok":
            resolved = (root / entry.target.split("#", 1)[0]).resolve()
            listed_norm.add(norm_path(resolved))  # type: ignore[operator]
        elif cls == "unchecked_target":
            # Not counted as listed: which file the pointer names is the thing
            # that could not be read, and a guess could hide another file's
            # ``index_orphan``.
            unchecked[f"{index_file_name} L{entry.line_no} → {entry.target}"] = error or "OSError"
    # A line that meant a pointer the parser could not resolve has no entry to
    # speak for it, so it is reported from the source text. It is reported
    # whether or not a readable pointer shares the line: an unread ``[B](b.md``
    # beside a live ``[A](a.md)`` is the same pointer-hiding-behind-its-company
    # shape as above, and the line yields no --fix candidate to surface it
    # either.
    raw_lines = _index_lines(text)
    for line_no in sorted(parsed.unresolved_syntax_lines):
        ambiguous_items.append(f"L{line_no} [unreadable link syntax] {raw_lines[line_no - 1]}")
        ambiguous_line_nos.add(line_no)
    ambiguous_items.sort(key=lambda item: int(item.split(None, 1)[0][1:]))
    if broken:
        report.findings.append(
            Finding(
                check="broken_link",
                severity="error",
                summary=f"{len(broken)} broken link(s) in {index_file_name}",
                items=broken,
            )
        )
    if ambiguous_items:
        report.findings.append(
            Finding(
                check="ambiguous_index_line",
                severity="warn",
                summary=(
                    f"{len(ambiguous_line_nos)} line(s) in {index_file_name} name a target this "
                    "command will not resolve on a guess (it carries a query, percent-escape, "
                    "scheme or whitespace, or starts with ~), hold link syntax that resolved to "
                    "no link, or carry a wikilink-shaped label the raw source cannot attribute "
                    "— those links are neither checked nor counted as listed, and --fix will "
                    "not touch their lines; "
                    "rewrite the target as a plain relative filename, or rename the wholly "
                    "bracketed label if the link is a pointer (un-escaping it makes it a "
                    "wikilink instead)"
                ),
                items=ambiguous_items,
            )
        )

    # dangling_wikilink — a ``[[name]]`` on an index line whose memory file
    # doesn't exist (#1762). Info-severity by decision: the doctor cannot tell
    # a forward reference (blessed by the agent memory convention — a name
    # worth writing later) from a stale link left by a deleted memo, so this
    # never gates the exit code, and wikilinks stay out of entries / the
    # listed set / ``--fix`` eligibility.
    #
    # Resolution is this command's own rule, close to the importers'
    # (``indexing/importers.py``: ``[[name]]`` → ``name.md``) but deliberately
    # more lenient where they part: an author who writes the suffix means the
    # file, so ``[[name.md]]`` resolves to ``name.md`` rather than the
    # importers' ``name.md.md``. A target outside the root is reported too —
    # it may well exist, so the item names its class rather than claiming the
    # file is missing.
    dangling: list[str] = []
    for line_no, target in parsed.wikilinks:
        name = target.strip().split("#", 1)[0]  # drop an Obsidian ``#section``
        if not name:
            continue
        candidate = name if name.endswith(".md") else name + ".md"
        cls, error = _classify_link(candidate, root=root, source_dir=root)
        if cls in ("missing_target", "outside_root"):
            dangling.append(f"L{line_no} [{cls}] [[{target}]] → {candidate}")
        elif cls == "unchecked_target":
            unchecked[f"{index_file_name} L{line_no} → [[{target}]]"] = error or "OSError"
    if dangling:
        report.findings.append(
            Finding(
                check="dangling_wikilink",
                severity="info",
                summary=(
                    f"{len(dangling)} wikilink(s) in {index_file_name} naming no memory file "
                    "inside the memory root (missing_target), or one outside it "
                    "(outside_root) — a forward reference (fine: it marks a memory worth "
                    "writing later), a stale link to a deleted memo, or a name to correct"
                ),
                items=dangling,
            )
        )

    # index_orphan — discovered files on disk the TOC doesn't point at. The
    # index file itself / excluded meta files are not in ``disk_norm`` (the
    # engine excludes them), so they're never flagged here.
    orphans = sorted(p for k, p in disk_norm.items() if k not in listed_norm)
    if orphans:
        report.findings.append(
            Finding(
                check="index_orphan",
                severity="warn",
                summary=(
                    f"{len(orphans)} file(s) on disk not listed in {index_file_name} "
                    "(index orphans — present on disk but absent from the TOC)"
                ),
                items=[p.name for p in orphans],
            )
        )

    # budget — hot-cache size.
    budget = measure_budget(raw)
    if budget.over_budget:
        parts = [f"{budget.utf16_units} UTF-16 units (cap {_INDEX_MAX_UNITS})"]
        parts.append(
            f"{budget.line_count} lines without blank ones at either end (cap {_INDEX_MAX_LINES})"
        )
        if budget.overlong_lines:
            shown = ", ".join(f"L{n}" for n in budget.overlong_lines[:_SAMPLE_LIMIT])
            parts.append(
                f"{len(budget.overlong_lines)} line(s) over {_INDEX_MAX_LINE_CHARS} chars "
                f"(in the file: {shown})"
            )
        report.findings.append(
            Finding(
                check="budget",
                severity="warn",
                summary=f"{index_file_name} over budget: " + "; ".join(parts),
                items=[f"L{n}" for n in budget.overlong_lines],
            )
        )


def _gather_reports(
    *,
    config: Mem2MemConfig,
    inspect_dirs: list[Path],
) -> list[DirReport]:
    """Read DB signals read-only, bucket by owning dir, analyze each inspected dir.

    Fully synchronous, and read-only throughout: the store-wide aggregate in
    :func:`_read_source_signals`, the ``db_only_state`` counts, and the per-dir
    chunk-state and namespace queries, all over ``mode=ro`` connections.
    Discovery is a sync disk walk — no embedder, no async storage backend, no
    writes.
    """
    from collections import defaultdict

    from memtomem.indexing.engine import resolve_owning_memory_dir
    from memtomem.storage.sqlite_helpers import norm_dir_prefix, norm_path, resolve_path

    raw_signals = _read_source_signals(Path(config.storage.sqlite_path))
    db_unreadable = raw_signals is None
    signals = raw_signals or []
    held_sources = _read_held_source_paths(Path(config.storage.sqlite_path))
    memory_dirs = config.indexing.all_index_roots()

    # Bucket every DB source row to the configured dir that owns it
    # (longest-prefix), keyed by the resolved dir string so it matches the
    # per-dir loop below. Unowned rows are surfaced separately.
    by_dir: dict[str, list[tuple[Path, int, str | None, int, float, float]]] = defaultdict(list)
    unowned = 0
    for row in signals:
        owning = resolve_owning_memory_dir(row[0], memory_dirs)
        if owning is None:
            unowned += 1
        else:
            by_dir[norm_path(owning)].append(row)

    engine = _build_discovery_engine(config)

    # The partners of a dir are anywhere in the store, so this is read once and
    # owners come from every configured root, whatever PATH narrowed the report
    # to. Not read when the signals were not (``db_unavailable`` is the answer
    # then) or when no dir is inspected.
    copied: dict[str, _CopiedChunks] = {}
    copy_labels: dict[str, str] = {}
    copy_groups = None
    if inspect_dirs and not db_unreadable:
        copy_groups = _read_copy_groups(Path(config.storage.sqlite_path))
    if copy_groups:
        root_prefixes = [norm_dir_prefix(root) for root in memory_dirs]
        owners: dict[str, str | None] = {}

        def owner_of(source: str) -> str | None:
            if source not in owners:
                owning = resolve_owning_memory_dir(source, memory_dirs, root_prefixes=root_prefixes)
                owners[source] = None if owning is None else norm_path(owning)
            return owners[source]

        inspected = {norm_path(d.expanduser()) for d in inspect_dirs}
        copied = _copied_chunks_by_owner(copy_groups, owner_of, inspected)
        partner_keys = {key for entry in copied.values() for key in entry.partners}
        copy_labels = {
            key: str(resolve_path(root.expanduser()))
            for root in memory_dirs
            if (key := norm_path(root.expanduser())) in partner_keys
        }

    reports: list[DirReport] = []
    for d in inspect_dirs:
        key = norm_path(d.expanduser())
        reports.append(
            _analyze_dir(
                dir_path=d,
                config=config,
                engine=engine,
                db_rows=by_dir.get(key, []),
                memory_dirs=memory_dirs,
                held_sources=held_sources,
                copied=copied.get(key),
                copy_labels=copy_labels,
            )
        )

    if db_unreadable:
        # Top-level note: no readable DB, so coverage/stale/cold are unknown
        # and every disk file shows as uncovered. Info — never fails the exit.
        db_report = _note_report("(database)")
        db_report.findings.append(
            Finding(
                check="db_unavailable",
                severity="info",
                summary=(
                    f"no readable memtomem DB at {Path(config.storage.sqlite_path).expanduser()} "
                    "— reporting disk/index-only checks (run `mm index` to build it)"
                ),
            )
        )
        reports.append(db_report)
    else:
        counts, unread = _read_db_only_state(Path(config.storage.sqlite_path))
        if counts or unread:
            # The human output prints a note's summary only, so the counts go there.
            entries = [f"{label}: {count}" for label, count, _ in counts]
            not_read = f" (not read: {', '.join(unread)})" if unread else ""
            state_report = _note_report("(database)")
            state_report.findings.append(
                Finding(
                    check="db_only_state",
                    severity="info",
                    summary=(
                        "working state that is in no file, so a rebuild starts it over — "
                        f"{', '.join(entries) or 'none counted'}{not_read}"
                    ),
                    items=[f"{label}: {count}{kinds}" for label, count, kinds in counts],
                )
            )
            reports.append(state_report)

    if unowned:
        # Top-level info: chunks attributed to no configured memory_dir
        # (e.g. a dir was removed from config, or content added elsewhere).
        # Never affects the exit code.
        unowned_report = _note_report("(unowned)")
        unowned_report.findings.append(
            Finding(
                check="unowned_chunks",
                severity="info",
                summary=(
                    f"{unowned} DB source file(s) under no configured memory_dir "
                    "(removed dir, or content added outside the registry)"
                ),
            )
        )
        reports.append(unowned_report)

    return reports


# ── Rendering ───────────────────────────────────────────────────────


# A "note" report is a synthetic top-level entry (not a real ``memory_dir``):
# its parenthesized path is the sentinel. Carries only top-level findings.
def _note_report(label: str) -> DirReport:
    return DirReport(
        path=label, category="", index_file=None, exists=False, disk_indexable=0, db_covered=0
    )


def _is_note(report: DirReport) -> bool:
    return report.path.startswith("(")


def _severity_totals(reports: list[DirReport]) -> dict[str, int]:
    totals = {"error": 0, "warn": 0, "info": 0}
    for r in reports:
        for f in r.findings:
            totals[f.severity] += 1
    return totals


def _emit_human(reports: list[DirReport]) -> None:
    from memtomem._runtime_paths import scrub_text

    for r in reports:
        if _is_note(r):
            for f in r.findings:
                click.secho(f"{_GLYPH[f.severity]} {f.summary}", fg=_COLOR[f.severity])
            continue
        header = f"{r.path}"
        suffix = []
        if r.unreadable:
            suffix.append("unreadable")
        elif not r.exists:
            suffix.append("missing")
        if r.index_file:
            suffix.append(f"index={r.index_file}")
        suffix.append(f"indexed {r.db_covered}/{r.disk_indexable}")
        click.secho(f"\n■ {header}", bold=True)
        click.echo(f"  {r.category} · " + " · ".join(suffix))
        if not r.findings:
            click.secho("  ✓ no issues", fg="green")
            continue
        for f in r.findings:
            click.secho(f"  {_GLYPH[f.severity]} {f.summary}", fg=_COLOR[f.severity])
            for item in f.items[:_SAMPLE_LIMIT]:
                click.echo(f"      - {scrub_text(item)}")
            if f.count > _SAMPLE_LIMIT:
                click.echo(f"      … and {f.count - _SAMPLE_LIMIT} more")

    totals = _severity_totals(reports)
    click.echo(f"\nSummary: {totals['error']} error, {totals['warn']} warn, {totals['info']} info.")


def _emit_json(reports: list[DirReport]) -> None:
    totals = _severity_totals(reports)
    payload = {
        "status": "issues" if totals["error"] or totals["warn"] else "ok",
        "dirs": [r.to_json() for r in reports],
        "summary": totals,
    }
    click.echo(json.dumps(payload, indent=2, ensure_ascii=False))


# ── Tier 2: subtractive --fix (ADR-0020) ────────────────────────────
#
# ``--fix`` deletes index-file pointer lines whose link-class is
# ``missing_target`` and nothing else. The contract (ADR-0020):
#   §1 subtractive-only, missing_target-only (outside_root et al. excluded);
#   §2 byte-exact preservation of every surviving line via a line *splice*
#      (keepends) of the ORIGINAL text — never a reconstruction from parsed
#      fields, which would lose CRLF / trailing-newline state;
#   §4 dry-run by default, ``--apply`` to write;
#   §5 atomic write (mode-preserving) under the sidecar lock, re-validating
#      each candidate against fresh content so concurrent agent edits survive.


class _IndexUnreadable(Exception):
    """An index file could not be read; the message says why and is never empty.

    The report turns it into a finding and ``--fix`` into a per-file error,
    instead of letting the traceback corrupt the ``--json`` payload.
    Deliberately narrow: only the read raises this — lock, ``stat`` and write
    failures keep propagating, so an exception after the atomic replace can
    never be misreported as ``removed=[]`` (ADR-0020 §5, every removed line is
    auditable).
    """


class _IndexTooLarge(_IndexUnreadable):
    """An index file holds more than ``_INDEX_READ_LIMIT_BYTES``."""


def _read_index_text(index_path: Path) -> str:
    """The index file's text, verbatim: CRLF is kept, which the budget and the splice need.

    Regular files only, opened without waiting on a pipe, and no more than one
    byte past ``_INDEX_READ_LIMIT_BYTES`` read (#4434). A missing file raises
    ``FileNotFoundError``, which the report words differently from the rest;
    every other failure is an :class:`_IndexUnreadable`.
    """
    from memtomem.indexing.engine import (
        _read_source_bytes,
        _SourceNotRegular,
        _SourceTooLarge,
    )

    try:
        return _read_source_bytes(index_path, limit=_INDEX_READ_LIMIT_BYTES).decode("utf-8")
    except FileNotFoundError:
        raise
    except _SourceNotRegular as exc:
        raise _IndexUnreadable("not a regular file") from exc
    except _SourceTooLarge as exc:
        raise _IndexTooLarge(
            f"it holds at least {exc.size:,} bytes, and this command accepts at most "
            f"{_INDEX_READ_LIMIT_BYTES:,}"
        ) from exc
    except (OSError, UnicodeDecodeError) as exc:
        # UnicodeDecodeError is a ValueError, not an OSError — without it an
        # undecodable index takes the whole command down (#1769). Bare
        # ValueError stays uncaught: other bugs must not masquerade as an
        # unreadable file.
        raise _IndexUnreadable(_read_error_message(exc)) from exc


@dataclass
class FixFileResult:
    """Per-index-file outcome of a ``--fix`` run (preview or applied)."""

    path: str  # the resolved memory_dir
    index_file: str  # the index filename (e.g. MEMORY.md)
    applied: bool
    removed: list[tuple[int, str]]  # (1-based line_no, raw line text)
    # Candidates --fix found but will not remove: (line_no, raw, why). ADR-0020
    # §1 — a skipped candidate is a dead pointer left behind, so it is part of
    # the report, never a silent omission.
    skipped: list[tuple[int, str, str]] = field(default_factory=list)
    # The index could not be read: nothing about this file is verified, so the
    # run must not read as clean (#1769). Presence checks compare against None,
    # never truthiness — the message itself is never empty (see
    # _read_error_message), but "" would still be a real failure.
    error: str | None = None

    def to_json(self) -> dict[str, object]:
        return {
            "path": self.path,
            "index_file": self.index_file,
            "removed": [{"line": n, "text": t} for n, t in self.removed],
            "skipped": [{"line": n, "text": t, "reason": w} for n, t, w in self.skipped],
            "error": self.error,
        }


def _missing_target_entries(
    text: str, *, root: Path, parsed: ParsedIndex | None = None
) -> list[IndexEntry]:
    """Pointer entries in *text* whose target classifies as ``missing_target``.

    The single link-class ``--fix`` removes (ADR-0020 §1): a pointer that
    resolves *inside* the memory root but points at a file that does not exist.
    ``outside_root`` / ``url`` / ``anchor`` / ``ok`` are all left untouched —
    only a provably-dead in-root reference is safe to delete subtractively.

    An **unreadable** target is excluded here, at the candidate stage, the same
    way Tier 1 excludes it from ``broken_link``: a destination carrying URI
    machinery may name a file other than its literal text does, so its literal
    miss is not proof of death — it is an ``ambiguous_index_line`` for a human
    to read, not a candidate. The distinction matters because a line whose only
    links are unreadable must not surface as a *skipped candidate* either: it
    is not a `--fix` concern at all (ADR-0020 §1), and reporting it as a
    pointer `--fix` declined to remove would misfile Tier 1's warning as Tier
    2 business. A line mixing a dead link with an unreadable one *is* a
    candidate, and the ambiguity is then caught per line by
    :func:`_line_skip_reason`.

    Pass *parsed* to reuse a read of the same *text* the caller already has.
    """
    entries = (parsed if parsed is not None else parse_memory_index(text)).entries
    return [
        e
        for e in entries
        if not e.unreadable
        and classify_link(e.target, root=root, source_dir=root) == "missing_target"
    ]


# ADR-0020 §1's strict grammar starts at the marker: a single-line ``-``/``*``
# bullet. An ordered (``1.``) or ``+`` item is read by the parser and reported,
# but stays out of the write path — the shape the ``MEMORY.md`` contract
# specifies is the only one whose whole-line deletion is a curation no-op.
_BULLET_MARKER_RE = re.compile(r"^\s*[-*]\s")


def _line_skip_reason(line_no: int, *, parsed: ParsedIndex, root: Path) -> str | None:
    """Why the line at *line_no* is not eligible for deletion, or ``None``.

    ADR-0020 §1's two-part test, asked of a *candidate* line (one carrying at
    least one ``missing_target`` link). Both parts fail closed:

    * **Strict grammar — the parse must account for the whole line.** A
      single-line ``-``/``*`` bullet of links plus inert prose. A line that is
      not that bullet, an item that runs past its first line (deleting it would
      strand the continuation as loose prose), link syntax that resolved to no
      link (the line meant a pointer the grammar could not read), or a link
      this command will not resolve on a guess (URI machinery may name a file
      other than its literal text does, or a wikilink-shaped label the raw
      source cannot attribute) — none is eligible.
    * **All links dead.** Every link on the line must classify
      ``missing_target``. One live, out-of-root, or otherwise not-provably-dead
      sibling spares the whole line: splicing it would delete a pointer
      memtomem cannot prove dead, and carving the dead entry out of the line is
      the span surgery ADR-0020 rejects.

    Judged per *line*, not per entry, because the line is the unit of deletion.
    Judged against *parsed*, so it can be re-asked of a fresh read under the
    lock — the index is a live file, and a line eligible at analysis time need
    not still be (§5).

    *line_no* must name a pointer line of *parsed*; every reason below is a
    statement about the links on it, so a line with none has no answer here —
    only a caller bug can ask, and it fails loudly rather than dressing a
    non-candidate up as a skipped one.
    """
    line_entries = [e for e in parsed.entries if e.line_no == line_no]
    if _BULLET_MARKER_RE.match(line_entries[0].raw) is None:
        return "is not a `-`/`*` bullet entry"
    if line_no in parsed.multiline_lines:
        return "is a list item that continues past this line"
    if line_no in parsed.unresolved_syntax_lines:
        return "also holds link syntax that resolved to no link"
    if any(e.unreadable for e in line_entries):
        return "holds a link this command will not resolve on a guess"
    if any(
        classify_link(e.target, root=root, source_dir=root) != "missing_target"
        for e in line_entries
    ):
        return "carries a link that is not provably dead"
    return None


def _partition_candidates(
    candidates: list[IndexEntry], *, parsed: ParsedIndex, root: Path
) -> tuple[list[tuple[int, str]], list[tuple[int, str, str]]]:
    """Split candidate lines into the eligible and the skipped (ADR-0020 §1).

    *candidates* are entries; the unit of the answer is the **line**, so they
    are collapsed by line number first — a line carrying two dead links is one
    candidate, judged once. Returns ``(eligible, skipped)``, each in file
    order: ``eligible`` as ``(line_no, raw)``, ``skipped`` as
    ``(line_no, raw, reason)``. Rendering belongs to the caller.
    """
    lines: dict[int, str] = {}
    for e in candidates:
        lines.setdefault(e.line_no, e.raw)
    eligible: list[tuple[int, str]] = []
    skipped: list[tuple[int, str, str]] = []
    for line_no in sorted(lines):
        why = _line_skip_reason(line_no, parsed=parsed, root=root)
        if why is None:
            eligible.append((line_no, lines[line_no]))
        else:
            skipped.append((line_no, lines[line_no], why))
    return eligible, skipped


@dataclass(frozen=True)
class _AnalysisSnapshot:
    """What the analysis read (T1) tells the locked apply (T2) about the file.

    The apply re-derives everything else from its own fresh read (ADR-0020 §5) —
    this carries only what a *later* read cannot recover: what the file looked
    like when the report was made.
    """

    eligible: tuple[tuple[int, str], ...]  # (line_no, raw) of the lines §1 cleared
    candidate_raws: frozenset[str]  # raws of every candidate line, cleared or skipped
    occurrences: Counter[str]  # pointer lines carrying each raw

    @classmethod
    def of(
        cls, parsed: ParsedIndex, *, candidates: list[IndexEntry], eligible: list[tuple[int, str]]
    ) -> _AnalysisSnapshot:
        return cls(
            eligible=tuple(eligible),
            candidate_raws=frozenset(e.raw for e in candidates),
            occurrences=Counter(_pointer_lines(parsed).values()),
        )


def _pointer_lines(parsed: ParsedIndex) -> dict[int, str]:
    """Every physical line carrying a pointer, as ``{line_no: raw}``.

    The population §5's multiplicity guard counts, on both the analysis and the
    fresh side: a line's entries collapsed by line number, so a line with two
    links is one occurrence. Counting the two sides over *different* populations
    is how a guard starts reporting a change that never happened.
    """
    lines: dict[int, str] = {}
    for e in parsed.entries:
        lines.setdefault(e.line_no, e.raw)
    return lines


def _splice_lines(original_text: str, remove_line_nos: set[int]) -> str:
    """Return *original_text* with the given 1-based lines removed, byte-exact.

    ADR-0020 §2: every surviving line keeps its exact end-of-line terminator
    (LF vs CRLF), so the file ends as its last surviving line did. The
    mechanism is a *splice* of the original text — :func:`_index_lines` ends a
    line where the parser does, so a parser ``line_no`` maps directly to an
    index here — NOT a reconstruction from ``IndexEntry.raw`` / ``other_lines``
    (which are terminator-stripped and could not round-trip CRLF or the EOF
    newline).
    """
    return "".join(
        line
        for i, line in enumerate(_index_lines(original_text, keepends=True), start=1)
        if i not in remove_line_nos
    )


def _apply_fix(
    index_path: Path,
    root: Path,
    analysis: _AnalysisSnapshot,
) -> tuple[list[tuple[int, str]], list[tuple[int, str, str]]]:
    """Under the sidecar lock, splice still-eligible candidate lines out of *index_path*.

    Implements ADR-0020 §5's concurrency-aware write. All work happens while
    holding the ``_file_lock`` sidecar lock so a concurrent *memtomem* writer is
    serialized; the agent (the memory hook) does not honor the lock, so a
    residual sub-``os.replace`` race remains and is accepted as bounded — see
    the ADR.

    1. **Fresh, newline-preserving re-read** (:func:`_read_index_text` — NOT
       ``Path.read_text``, which would normalize CRLF→LF before the splice could
       preserve it).
    2. **Re-validate** each candidate against the fresh content + current disk,
       on two axes.

       *Multiplicity.* Matching is count-bounded on the raw line text, counted
       in **physical line occurrences** on both sides — an all-dead line
       carrying two links is one occurrence, not two. A raw whose fresh count
       differs from its analysis-time count is skipped **entirely**: the count
       says how many copies should survive but nothing about *which*, and
       byte-identical lines can sit in different sections, so picking one to
       remove could delete the copy the agent meant to keep. The mismatch fails
       closed and is reported. A count *match* means the agent neither added nor
       removed a copy, so removing them is the net the analysis promised; a
       distinct line the agent added is never a match at all, and an agent
       *edit* to a candidate spares it (its raw stops matching, so the count
       drops and the mismatch skips it).

       *Eligibility.* §1 is re-asked of the **fresh parse**, not carried over —
       it is not a one-time admission check. A resurrected target, or a
       reference definition the agent added that turns an all-dead line into one
       with a live sibling, drops the line here. Drops are reported, not
       silently absent (§1).
    3. **Splice** the still-eligible lines out of the fresh text, carrying
       through everything the agent added before the lock.
    4. **Atomically replace**, preserving the file's existing mode (``mkstemp``
       defaults to ``0o600``, which would silently downgrade a ``0o644`` TOC).

    **The report describes the file this call leaves on disk.** It is built from
    the fresh partition alone; the analysis snapshot contributes only the count
    bound. Every dead pointer still in the file — skipped by §1, dropped by the
    guards above, or written by the agent since analysis — is named, and nothing
    else is. Two properties follow, and both are the point:

    * *No stale coordinates.* A candidate the agent deleted or rewrote between
      the two reads is not reported: it is not in the file, so there is nothing
      to repair and no line to name. The snapshot's line numbers describe a file
      the agent may have rewritten, so a report merged from both can name a line
      that moved — or, when eligibility swaps between byte-identical copies,
      call the same line removed *and* skipped.
    * *"Clean" means clean.* A dead pointer the agent wrote since analysis is
      not removable here (no analysis-time count bounds it) but it is *there*,
      so the run reports it rather than calling the file clean. Re-running
      ``--fix`` clears it, now that an analysis has seen it.

    Returns ``(removed, skipped)`` — the removed lines as ``(line_no, raw)`` for
    the audit report, and the apply-time drops as ``(line_no, raw, why)``.
    """
    import stat

    from memtomem.context._atomic import atomic_write_text, writable_memory_file_lock

    removed: list[tuple[int, str]] = []
    with writable_memory_file_lock(index_path):
        # §5.1 — fresh, newline-preserving read.
        try:
            fresh_text = _read_index_text(index_path)
        except FileNotFoundError as exc:
            # Only the read is wrapped: nothing has been written yet, so the
            # caller can report error + removed=[] without hiding a write.
            # Failures past this point (stat, atomic replace, lock teardown)
            # keep propagating — converting those would let a post-commit
            # exception erase removed lines from the audit report (#1769).
            raise _IndexUnreadable(_read_error_message(exc)) from exc
        fresh = parse_memory_index(fresh_text)
        # §5.2 — re-ask §1 of the FRESH read, and report from it. The analysis
        # snapshot contributes only the count bound: its line numbers and
        # verdicts describe a file that may no longer exist, so reporting from it
        # can name a line the agent moved — or contradict this run's own removal.
        fresh_candidates = _missing_target_entries(fresh_text, root=root, parsed=fresh)
        fresh_eligible, skipped = _partition_candidates(fresh_candidates, parsed=fresh, root=root)
        fresh_eligible_by_raw: dict[str, list[int]] = {}
        for line_no, raw in fresh_eligible:
            fresh_eligible_by_raw.setdefault(raw, []).append(line_no)
        fresh_count = Counter(_pointer_lines(fresh).values())
        eligible_count: Counter[str] = Counter(raw for _, raw in analysis.eligible)

        for raw, line_nos in fresh_eligible_by_raw.items():
            if raw not in analysis.candidate_raws:
                # A dead line analysis never saw — the agent added or rewrote it
                # since. Removing it is not this run's to do (no analysis-time
                # count bounds it, and it may precede a file the agent is about
                # to create), but it is a dead pointer sitting in the file, so
                # the report names it rather than passing the file off as clean.
                why = "added since analysis — re-run --fix to remove it"
            elif raw not in eligible_count:
                # Analysis saw this line and skipped it; it is eligible now, so
                # there is no analysis-time count to bound a removal by.
                why = "changed in eligibility since analysis — will not guess which copy to remove"
            elif fresh_count[raw] != analysis.occurrences[raw]:
                why = "changed in number since analysis — will not guess which copy to remove"
            elif len(line_nos) != eligible_count[raw]:
                why = "changed in eligibility since analysis — will not guess which copy to remove"
            else:
                removed.extend((n, raw) for n in line_nos)
                continue
            # Fail closed on every copy: the counts say how many copies should go
            # but nothing about which, and byte-identical lines can sit in
            # different sections. One skip per physical line, so the report names
            # them all (§1) — a raw-level record would undercount duplicates.
            skipped.extend((n, raw, why) for n in line_nos)
        if not removed:
            return [], sorted(skipped)
        # §5.3 — splice out of the FRESH text (agent additions carried through).
        new_text = _splice_lines(fresh_text, {n for n, _ in removed})
        # §5.4 — atomic replace, preserving the original file mode.
        original_mode = stat.S_IMODE(index_path.stat().st_mode)
        atomic_write_text(index_path, new_text, mode=original_mode)
    return sorted(removed), sorted(skipped)


def _collect_fixable(
    inspect_dirs: list[Path], read_only_roots: Sequence[Path] = ()
) -> tuple[list[tuple[Path, Path, str]], list[Path]]:
    """Split inspected dirs into fixable ``(dir, index_path, name)`` and refused.

    Only providers with a TOC convention (``provider_index_file``) and something
    at the index file's path are fixable; everything else is skipped silently
    (there is nothing for a subtractive fix to act on). What is there need not
    be readable: a pipe, a directory or a path whose ``stat`` was refused is
    kept, and the read in :func:`_run_fix` decides, so a file the run could not
    look at is reported instead of passing for a clean one (#4434). A dir that
    is itself a symlink loop holds no file: it is a dir that does not exist
    (#2843), and is skipped like one. That is asked of the path as configured,
    before it is resolved: a non-strict resolution can cancel the looping part
    against a later ``..`` and name another dir, whose index is not ours to edit.

    A dir under ``indexing.read_only_memory_dirs`` is refused instead, and
    returned rather than dropped: ``--fix`` rewrites the provider's index file
    (``atomic_write_text`` in :func:`_apply_fix`), which is exactly the write
    those roots exist to prevent. They stay *inspectable* — the read-only
    contract is about writes — so the refusal belongs here, where fixing is
    decided, and not in the report gathering. Returned rather than skipped
    silently because the user asked for a repair that will not happen.
    """
    from memtomem.config import categorize_memory_dir, provider_index_file
    from memtomem.storage.sqlite_helpers import is_link_loop, is_under_any_root, resolve_path

    out: list[tuple[Path, Path, str]] = []
    refused: list[Path] = []
    for d in inspect_dirs:
        if is_link_loop(d.expanduser()):
            continue
        resolved = resolve_path(d.expanduser())
        index_file_name = provider_index_file(categorize_memory_dir(d))
        if not index_file_name:
            continue
        index_path = resolved / index_file_name
        try:
            index_path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue  # absent, or a link to nothing
        except OSError:
            pass
        if is_under_any_root(index_path, read_only_roots):
            refused.append(resolved)
            continue
        out.append((resolved, index_path, index_file_name))
    return out, refused


def _run_fix(
    *,
    inspect_dirs: list[Path],
    apply: bool,
    json_out: bool,
    read_only_roots: Sequence[Path] = (),
) -> None:
    """Drive ``--fix`` over every inspected dir's index file (preview or apply).

    Per file the analysis-time read (T1) collects the ``missing_target``
    candidate lines and partitions them (ADR-0020 §1): the eligible ones are
    previewed or handed to :func:`_apply_fix`, which re-reads fresh under the
    lock (T2) and re-validates before writing; the rest are skipped and
    reported for manual repair, while the eligible lines in the same file are
    still fixed. Every removed line is reported too (§5 — even on ``--apply``,
    the removal must be auditable).

    Skipping is a per-*line* partition, not a whole-run refusal: one
    non-conforming line no longer blocks fixing the rest of the file.
    """
    from memtomem.config import categorize_memory_dir, provider_index_file

    results: list[FixFileResult] = []
    checked_dirs: list[Path] = []
    for d in inspect_dirs:
        # Asked before the dir is resolved, as the report does: behind a refused
        # look the resolved path can be another directory, and its index is not
        # ours to edit (#4438). An error, not a skip: the repair was asked for.
        state, error = _probe_memory_dir(d.expanduser())
        toc = provider_index_file(categorize_memory_dir(d))
        if state == "unchecked" and toc:
            results.append(
                FixFileResult(
                    str(d.expanduser()),
                    toc,
                    applied=apply,
                    removed=[],
                    error=f"the directory could not be checked ({error})",
                )
            )
        else:
            checked_dirs.append(d)
    fixable, read_only_refused = _collect_fixable(checked_dirs, read_only_roots)
    for resolved, index_path, index_file_name in fixable:
        try:
            # T1 (analysis snapshot). Terminator-stripped ``raw`` is CRLF-agnostic,
            # so this read need not be newline-preserving — only the apply splice is.
            text = _read_index_text(index_path)
        except (FileNotFoundError, _IndexUnreadable) as exc:
            # An unread index supports no claim — dropping it here made the run
            # report "clean" about a file it never opened (#1769). Report it as
            # a per-file error instead; the other dirs still get their report.
            results.append(
                FixFileResult(
                    str(resolved),
                    index_file_name,
                    applied=apply,
                    removed=[],
                    error=_read_error_message(exc),
                )
            )
            continue
        parsed = parse_memory_index(text)
        candidates = _missing_target_entries(text, root=resolved, parsed=parsed)
        eligible, skipped = _partition_candidates(candidates, parsed=parsed, root=resolved)
        if apply:
            # Run even with nothing to do: ``--apply``'s report describes the
            # file it leaves on disk, and only the locked fresh read knows what
            # that is — an index clean at T1 may have gained a dead pointer by
            # the time the lock is taken, and reporting it clean would be a claim
            # this run never checked.
            #
            # ``_apply_fix`` re-partitions that fresh read and reports from *it*,
            # so its skips replace these rather than joining them: the analysis
            # snapshot's verdicts describe a file the agent may have edited
            # since, and merging the two can report a line as both removed and
            # skipped.
            try:
                removed, skipped = _apply_fix(
                    index_path,
                    resolved,
                    _AnalysisSnapshot.of(parsed, candidates=candidates, eligible=eligible),
                )
            except _IndexUnreadable as exc:
                # The file was read at T1 but not under the lock: it changed
                # or went away in between. Same accounting as the
                # T1 read failure: nothing was written (only the fresh read
                # raises this), so error + removed=[] is the truth.
                results.append(
                    FixFileResult(
                        str(resolved),
                        index_file_name,
                        applied=apply,
                        removed=[],
                        error=str(exc),
                    )
                )
                continue
        elif not candidates:
            results.append(FixFileResult(str(resolved), index_file_name, applied=apply, removed=[]))
            continue
        else:
            removed = eligible
        results.append(
            FixFileResult(
                str(resolved), index_file_name, applied=apply, removed=removed, skipped=skipped
            )
        )

    if json_out:
        _emit_fix_json(results, applied=apply, read_only_refused=read_only_refused)
    else:
        _emit_fix_human(results, applied=apply, read_only_refused=read_only_refused)

    # A dead pointer left behind is not success, and neither is an index this
    # run could not read. Exit non-zero so a script cannot read a
    # partially-fixed — or unread — index as a clean one (ADR-0020 §1, #1769).
    # A read-only root counts the same way: its dead pointers are still there,
    # and a caller that asked to fix them did not get that.
    if (
        any(r.skipped for r in results)
        or any(r.error is not None for r in results)
        or read_only_refused
    ):
        raise click.exceptions.Exit(1)


def _emit_fix_human(
    results: list[FixFileResult],
    *,
    applied: bool,
    read_only_refused: Sequence[Path] = (),
) -> None:
    total = sum(len(r.removed) for r in results)
    skipped_total = sum(len(r.skipped) for r in results)
    error_total = sum(1 for r in results if r.error is not None)
    for root in read_only_refused:
        # Named before the results: the user asked to repair this dir and it was
        # not repaired, which a summary line alone would bury.
        click.secho(
            f"\n■ {root} · skipped: under a read-only index root (indexing.read_only_memory_dirs)",
            fg="yellow",
            bold=True,
        )
        click.echo(
            "  --fix rewrites the provider index file. Remove the root from "
            "read_only_memory_dirs to repair it here, or edit the file with the "
            "tool that owns it."
        )
    if total == 0 and skipped_total == 0 and error_total == 0:
        if not read_only_refused:
            click.secho("No missing_target links to remove.", fg="green")
        return
    verb = "Removed" if applied else "Would remove"
    for r in results:
        if not r.removed and not r.skipped and r.error is None:
            continue
        click.secho(f"\n■ {r.path} · {r.index_file}", bold=True)
        if r.error is not None:
            # "Couldn't even look" is louder than "looked and skipped" (red vs
            # yellow): nothing in this file is verified.
            click.secho(f"  Could not read {r.index_file}: {r.error}", fg="red")
            click.echo("  Nothing removed or verified here — repair the file and re-run --fix.")
            continue
        if r.removed:
            # Lines, not links: an all-dead line may carry several.
            click.echo(f"  {verb} {len(r.removed)} dead pointer line(s):")
            for line_no, raw in r.removed:
                click.echo(f"      - L{line_no}: {raw}")
        if r.skipped:
            click.secho(
                f"  Skipped {len(r.skipped)} line(s) --fix will not remove (repair by hand):",
                fg="yellow",
            )
            for line_no, raw, why in r.skipped:
                click.echo(f"      - L{line_no}: {raw}\n        ({why})")
    n_files = sum(1 for r in results if r.removed)
    if total == 0 and skipped_total == 0:
        # Error-only run (the all-clean case returned above): a "--apply to
        # write" hint would imply there is something to write.
        click.secho(f"\n{error_total} index file(s) could not be read.", fg="red")
        return
    if applied:
        summary = f"\n{total} line(s) removed across {n_files} file(s)."
    else:
        summary = f"\n{total} line(s) across {n_files} file(s). Run with --apply to write."
    if skipped_total:
        # Not a clean run: dead pointers remain, and only a human can clear them.
        summary += f" {skipped_total} line(s) skipped."
    if error_total:
        summary += f" {error_total} index file(s) could not be read."
        click.secho(summary, fg="red")
    elif skipped_total:
        click.secho(summary, fg="yellow")
    elif applied:
        click.secho(summary, fg="green")
    else:
        click.echo(summary)


def _emit_fix_json(
    results: list[FixFileResult],
    *,
    applied: bool,
    read_only_refused: Sequence[Path] = (),
) -> None:
    total = sum(len(r.removed) for r in results)
    skipped_total = sum(len(r.skipped) for r in results)
    error_total = sum(1 for r in results if r.error is not None)
    # The outcomes stay distinguishable (ADR-0020 §1): nothing to do, every
    # candidate handled, some candidate left behind, some index never read. A
    # run that skipped a line is never "clean" and never plain "fixed"; a run
    # that could not read an index is "error" no matter what the readable files
    # yielded — a skip is a complete account of what remains, an unread file is
    # no account at all (#1769). One word for dry-run and apply alike: not
    # reading the file is a condition, not an action, and `applied` already
    # carries the run mode.
    if error_total:
        status = "error"
    elif skipped_total:
        status = "partial" if applied else "would-partial"
    elif read_only_refused:
        # Ranked with "skipped", not with "clean": a refused root's dead
        # pointers are still on disk, so the run is an incomplete account of
        # what was asked for.
        status = "partial" if applied else "would-partial"
    elif total == 0:
        status = "clean"
    else:
        status = "fixed" if applied else "would-fix"

    def _reportable(r: FixFileResult) -> bool:
        return bool(r.removed or r.skipped) or r.error is not None

    payload = {
        "status": status,
        "applied": applied,
        "files": [r.to_json() for r in results if _reportable(r)],
        "summary": {
            "files": sum(1 for r in results if _reportable(r)),
            "lines": total,
            "skipped": skipped_total,
            "errors": error_total,
            "read_only_refused": len(read_only_refused),
        },
        "read_only_refused": [str(r) for r in read_only_refused],
    }
    click.echo(json.dumps(payload, indent=2, ensure_ascii=False))


# ── Click entry point ───────────────────────────────────────────────


@click.group("memory")
def memory() -> None:
    """Memory-store hygiene: inspect index/DB/disk consistency."""


@memory.command("doctor")
@click.argument("path", required=False, type=click.Path())
@click.option(
    "--json",
    "json_out",
    is_flag=True,
    default=False,
    help="Emit a structured JSON result instead of human-readable output.",
)
@click.option(
    "--fix",
    "fix",
    is_flag=True,
    default=False,
    help=(
        "Subtractively remove broken `missing_target` links from the index file "
        "(ADR-0020). Dry-run unless --apply. Other findings are left untouched. "
        "A dead link on a line --fix cannot safely splice is skipped and reported "
        "(exit 1), while the rest of the file is still fixed. An index file it "
        "cannot read is reported as an error (exit 1) instead of being skipped."
    ),
)
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    default=False,
    help="With --fix, actually rewrite the index file. Without it, --fix is a dry-run.",
)
def memory_doctor(path: str | None, json_out: bool, fix: bool, apply_: bool) -> None:
    """Report drift between disk, the index file, and the searchable DB (read-only).

    With no PATH, inspects every configured ``memory_dir``. Pass a PATH to
    scope the report to one configured dir.

    Exit codes: ``0`` clean (or advisory-only findings), ``1`` when any
    error-severity finding exists (stale DB sources, convention violations,
    or broken index links).

    ``--fix`` switches to a subtractive curation mode: it removes index-file
    pointer lines whose target is missing on disk (``broken_link`` /
    ``missing_target``) and nothing else (ADR-0020). It is a dry-run preview
    unless ``--apply`` is also passed. A dead link on a line ``--fix`` cannot
    safely delete whole (it carries a link that is not provably dead, or is not
    a single-line bullet the parse accounts for) is skipped, reported for manual
    repair, and exits ``1``; the eligible lines in the same file are still
    fixed. The default report is read-only and unchanged.
    """
    if apply_ and not fix:
        raise click.UsageError("--apply only applies with --fix. See: mm memory doctor --help")

    config = _load_config_read_only()
    memory_dirs = config.indexing.all_index_roots()

    if path is not None:
        from memtomem.storage.sqlite_helpers import resolve_path

        target = resolve_path(Path(path).expanduser())
        inspect_dirs = [d for d in memory_dirs if resolve_path(d.expanduser()) == target]
        if not inspect_dirs:
            raise click.ClickException(
                f"{path} is not a configured memory_dir. Run without PATH to inspect all, "
                "or `mm config` to see the configured dirs."
            )
    else:
        inspect_dirs = list(memory_dirs)

    if not inspect_dirs:
        # Under --json, stdout carries the document in every outcome: the hint
        # goes to stderr and the run continues over no dirs, which still
        # reports the store-wide notes (unreadable DB, unowned chunks).
        click.secho("No memory_dirs configured. Run `mm init`.", fg="yellow", err=json_out)
        if not json_out:
            return

    if fix:
        _run_fix(
            inspect_dirs=inspect_dirs,
            apply=apply_,
            json_out=json_out,
            read_only_roots=config.indexing.read_only_memory_dirs,
        )
        return

    reports = _gather_reports(config=config, inspect_dirs=inspect_dirs)

    if json_out:
        _emit_json(reports)
    else:
        _emit_human(reports)

    if _severity_totals(reports)["error"] > 0:
        raise click.exceptions.Exit(1)


def _register_shared_subcommands() -> None:
    from memtomem.cli.mem_cmd import init_cmd, migrate_headers_cmd, rescan_cmd, rescan_files_cmd
    from memtomem.cli.memory_verify_cmd import memory_verify

    memory.add_command(memory_verify, "verify")
    memory.add_command(init_cmd, "init")
    memory.add_command(migrate_headers_cmd, "migrate-headers")
    memory.add_command(rescan_cmd, "rescan")
    memory.add_command(rescan_files_cmd, "rescan-files")


_register_shared_subcommands()
