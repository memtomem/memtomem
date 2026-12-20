"""Opt-in migration for pre-#2762 entries whose header sits above their ``## `` heading (#3067).

Before #2762, appending an entry whose content opened with its own ``## ``
heading emitted the ``> created:`` / ``> tags:`` blockquote *above* that
heading. On every index pass, that placed the header in the preceding chunk's
text (or file preamble) and left the ``## `` entry and its sub-headings without
tags or ``entry_created_at``.

This module detects only that exact writer shape and rewrites it into the
current layout (header directly under the ``## `` heading), using the same
descriptor-bound reads, locks, identity checks, rollback, and re-indexing as
other in-place memory rewrites.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from memtomem._frontmatter import flat_yaml
from memtomem.chunking.base import split_source_lines
from memtomem.chunking.markdown import (
    _HEADING_RE,
    MARKDOWN_EXTENSIONS,
    _fence_line_set,
    _frontmatter_line_set,
)
from memtomem.context._atomic import _CRUD_SIDECAR_LOCK_BUDGET_S, async_memory_file_lock
from memtomem.errors import StorageError
from memtomem.source_provenance import (
    EXCLUDED_AFTER_APPEND_NOTICE,
    READ_ONLY_TARGET_DETAIL,
    UNMANAGED_SOURCE_DETAIL,
    ExcludedSourceError,
    ReadOnlySourceError,
    RewriteRefusedError,
    SourceMissingError,
    UnmanagedSourceError,
    UnsupportedSourceError,
    relinked_after_write_notice,
)
from memtomem.storage.sqlite_helpers import fold_path_form, resolve_path
from memtomem.tools.memory_mutation import mutate_source_and_reindex
from memtomem.tools.memory_writer import (
    NonLfLineBreakError,
    Rewrite,
    SourceChangedError,
    SourcePathChangedError,
    _rewrite_in_place,
    non_lf_line_break_refusal,
    read_bound_pre_image,
    require_lf_line_breaks,
)

if TYPE_CHECKING:
    from memtomem.indexing.engine import IndexEngine
    from memtomem.indexing.privacy_gate import RemedySurface

_CREATED_LINE_RE = re.compile(r"^> created:[ \t]+(\S.*)$")
_ISO_8601_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?$"
)
_TAGS_LINE_RE = re.compile(r"^> tags:[ \t]+(\[.*\])$")
_ANY_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}(?:[ \t]+|$)")
_H2_HEADING_RE = re.compile(r"^##[ \t]+(.+)$")

MIGRATION_IMPACT_NOTE = (
    "Moving a header out of a preceding section changes that previous entry's "
    "chunk content, and therefore its content hash and chunk ID, upon re-indexing."
)


class NothingToMigrateError(RewriteRefusedError):
    """Raised before writing when no matching entry headers remain in the file."""


@dataclass(frozen=True, slots=True)
class HeaderMigrationMatch:
    """One pre-#2762 header-above-heading entry detected in a Markdown file."""

    header_start_line: int
    header_end_line: int
    heading_line: int
    heading: str
    created: str
    tags: tuple[str, ...]
    preceding_heading: str | None
    has_preceding_content: bool


@dataclass(frozen=True, slots=True)
class HeaderMigrationFilePreview:
    """Planned header migrations for a single Markdown file."""

    path: Path
    matches: tuple[HeaderMigrationMatch, ...]


@dataclass(frozen=True, slots=True)
class HeaderMigrationFileResult:
    """Outcome of migrating and re-indexing a single Markdown file."""

    path: Path
    entries_moved: int
    matches: tuple[HeaderMigrationMatch, ...]
    indexed_chunks: int
    deleted_chunks: int
    warning: str | None = None


@dataclass(frozen=True, slots=True)
class HeaderMigrationFileError:
    """Per-file failure or refusal recorded without aborting other files."""

    path: Path
    error: str


@dataclass(frozen=True, slots=True)
class HeaderMigrationPreviewReport:
    """Result of scanning writable Markdown memory files without modifying anything."""

    scanned_files: int
    files: tuple[HeaderMigrationFilePreview, ...]
    errors: tuple[HeaderMigrationFileError, ...]

    @property
    def total_entries(self) -> int:
        return sum(len(f.matches) for f in self.files)


@dataclass(frozen=True, slots=True)
class HeaderMigrationApplyReport:
    """Result of applying header migrations in place and re-indexing affected files."""

    scanned_files: int
    files: tuple[HeaderMigrationFileResult, ...]
    errors: tuple[HeaderMigrationFileError, ...]
    skipped_clean: int = 0

    @property
    def total_entries(self) -> int:
        return sum(f.entries_moved for f in self.files)


def _parse_created_timestamp(raw: str) -> str | None:
    """Validate an ISO-8601 date-time string as written by ``format_entry_block``."""
    ts = raw.strip()
    if _ISO_8601_DATETIME_RE.fullmatch(ts) is None:
        return None
    try:
        parsed = datetime.fromisoformat(ts)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return ts


def _parse_tags_line(raw: str) -> tuple[str, ...] | None:
    """Parse a ``[ ... ]`` tag list emitted on a ``> tags:`` line, or ``None``."""
    inner = raw.strip()
    try:
        decoded = json.loads(inner)
    except (ValueError, TypeError):
        decoded = None
    if isinstance(decoded, list) and all(isinstance(item, str) for item in decoded):
        return tuple(decoded)
    parsed = flat_yaml(f"tags: {inner}")
    if parsed is not None:
        tags = parsed.get("tags")
        if isinstance(tags, list) and all(isinstance(item, str) for item in tags):
            return tuple(tags)
    return None


def detect_header_migrations(text: str) -> list[HeaderMigrationMatch]:
    """Return every pre-#2762 header-above-``## `` entry in *text*, in file order.

    Matches only the exact writer shape:
    - a blockquote group starting with ``> created: <ISO-8601>``,
    - optionally followed by ``> tags: [...]`` (no other blockquote lines),
    - followed by one or more blank lines,
    - followed by a ``## `` heading (level 2) that does not already have a
      ``> created:`` header directly beneath it,
    - where the blockquote group does not itself sit directly under a heading,
    - and none of those lines lie inside YAML frontmatter or a fenced code block.
    """
    lines = split_source_lines(text)
    if not lines:
        return []

    ignored_lines = _fence_line_set(text) | _frontmatter_line_set(text)
    frontmatter_lines = _frontmatter_line_set(text)

    matches: list[HeaderMigrationMatch] = []
    i = 0
    while i < len(lines):
        if (i + 1) in ignored_lines:
            i += 1
            continue

        created_match = _CREATED_LINE_RE.match(lines[i])
        if created_match is None:
            i += 1
            continue

        created = _parse_created_timestamp(created_match.group(1))
        if created is None:
            i += 1
            continue

        # Must start its own separated blockquote group (not attached to prose or
        # another blockquote line directly above).
        if i > 0 and lines[i - 1].strip():
            i += 1
            continue

        # Must not itself sit directly under a heading (with only blank lines above).
        prev = i - 1
        while prev >= 0 and not lines[prev].strip():
            prev -= 1
        if prev >= 0 and (prev + 1) not in ignored_lines and _ANY_HEADING_RE.match(lines[prev]):
            i += 1
            continue

        group_end = i
        after_group = i + 1
        tags: tuple[str, ...] = ()
        if after_group < len(lines) and lines[after_group].strip():
            if (after_group + 1) in ignored_lines:
                i += 1
                continue
            tags_match = _TAGS_LINE_RE.match(lines[after_group])
            if tags_match is None:
                i += 1
                continue
            parsed_tags = _parse_tags_line(tags_match.group(1))
            if parsed_tags is None:
                i += 1
                continue
            tags = parsed_tags
            group_end = after_group
            after_group += 1

        # A third line in the blockquote group (or no blank separator) is not
        # the exact writer shape.
        if (
            after_group >= len(lines)
            or lines[after_group].strip()
            or (after_group + 1) in ignored_lines
        ):
            i += 1
            continue

        heading_idx = after_group
        while (
            heading_idx < len(lines)
            and not lines[heading_idx].strip()
            and (heading_idx + 1) not in ignored_lines
        ):
            heading_idx += 1

        if heading_idx >= len(lines) or (heading_idx + 1) in ignored_lines:
            i += 1
            continue

        heading_match = _H2_HEADING_RE.match(lines[heading_idx])
        if heading_match is None or not heading_match.group(1).strip():
            i += 1
            continue

        # Leave alone if the target ``## `` heading already has a leading
        # ``> created:`` header directly beneath it.
        under = heading_idx + 1
        while under < len(lines) and not lines[under].strip():
            under += 1
        if (
            under < len(lines)
            and (under + 1) not in ignored_lines
            and _CREATED_LINE_RE.match(lines[under]) is not None
        ):
            i += 1
            continue

        preceding_heading: str | None = None
        scan = prev
        while scan >= 0:
            if (scan + 1) not in ignored_lines and _HEADING_RE.match(lines[scan]):
                preceding_heading = lines[scan].strip()
                break
            scan -= 1

        has_preceding_content = any(
            lines[k].strip() and (k + 1) not in frontmatter_lines for k in range(i)
        )

        matches.append(
            HeaderMigrationMatch(
                header_start_line=i + 1,
                header_end_line=group_end + 1,
                heading_line=heading_idx + 1,
                heading=lines[heading_idx],
                created=created,
                tags=tags,
                preceding_heading=preceding_heading,
                has_preceding_content=has_preceding_content,
            )
        )
        i = heading_idx + 1

    return matches


def migrate_headers_in_text(text: str) -> tuple[str, list[HeaderMigrationMatch]]:
    """Rewrite pre-#2762 headers in *text* to sit directly under their ``## `` heading."""
    matches = detect_header_migrations(text)
    if not matches:
        return text, []

    trailing_newline = text.endswith("\n")
    lines = split_source_lines(text)
    out: list[str] = []
    pos = 0

    for match in matches:
        hs = match.header_start_line - 1
        he = match.header_end_line - 1
        h = match.heading_line - 1

        out.extend(lines[pos:hs])
        out.append(lines[h])

        after_h = h + 1
        while after_h < len(lines) and not lines[after_h].strip():
            after_h += 1

        header_lines = lines[hs : he + 1]
        if after_h < len(lines):
            out.append("")
            out.extend(header_lines)
            out.append("")
            pos = after_h
        else:
            out.append("")
            out.extend(header_lines)
            pos = len(lines)

    out.extend(lines[pos:])
    result = "\n".join(out)
    if trailing_newline and out:
        result += "\n"
    return result, matches


def rewrite_entry_headers(
    file_path: Path,
    *,
    expected_identity: tuple[int, int] | None = None,
    on_matches: Callable[[list[HeaderMigrationMatch]], None] | None = None,
) -> Rewrite:
    """Rewrite matching pre-#2762 entry headers in place under ``_rewrite_in_place``.

    Raises :class:`NothingToMigrateError` before truncating or writing anything
    if no matching headers remain when the descriptor is read.
    """

    def edit(text: str) -> str:
        require_lf_line_breaks(text)
        migrated, matches = migrate_headers_in_text(text)
        if not matches:
            raise NothingToMigrateError(f"{file_path}: no entry headers to migrate")
        if on_matches is not None:
            on_matches(matches)
        return migrated

    return _rewrite_in_place(file_path, expected_identity, edit)


def discover_migration_candidates(
    engine: IndexEngine, *, target_path: Path | None = None
) -> list[Path]:
    """Return sorted, deduplicated writable Markdown files to inspect."""
    raw_candidates: list[Path] = []
    if target_path is not None:
        expanded = target_path.expanduser()
        resolved = resolve_path(expanded)
        if not resolved.exists():
            raise FileNotFoundError(f"Path does not exist: {target_path}")
        if engine.is_read_only_source(resolved):
            raise ReadOnlySourceError(READ_ONLY_TARGET_DETAIL)
        if not engine.is_managed_source(resolved):
            raise UnmanagedSourceError(UNMANAGED_SOURCE_DETAIL)
        if resolved.is_file():
            if expanded.is_symlink():
                raise SourcePathChangedError(
                    f"{target_path}: symlink targets are not migrated; nothing was written."
                )
            if resolved.suffix.lower() not in MARKDOWN_EXTENSIONS:
                raise ValueError(f"{target_path} is not a Markdown file.")
            if not engine.is_excluded(resolved):
                raw_candidates.append(resolved)
        elif resolved.is_dir():
            raw_candidates.extend(
                engine.discover_indexable_files(resolved, recursive=True, path_scope="configured")
            )
    else:
        for root in engine._config.all_index_roots():
            if engine.is_read_only_source(root):
                continue
            raw_candidates.extend(
                engine.discover_indexable_files(root, recursive=True, path_scope="configured")
            )

    seen: set[str] = set()
    files: list[Path] = []
    for candidate in raw_candidates:
        if candidate.suffix.lower() not in MARKDOWN_EXTENSIONS:
            continue
        if candidate.is_symlink() or engine.is_read_only_source(candidate):
            continue
        key = fold_path_form(str(resolve_path(candidate)))
        if key in seen:
            continue
        seen.add(key)
        files.append(candidate)
    return sorted(files)


def _scan_file_preview(
    file_path: Path,
) -> tuple[HeaderMigrationFilePreview | None, HeaderMigrationFileError | None]:
    """Read *file_path* via a bound descriptor and return any preview matches or error."""
    from memtomem.indexing.redaction_exemption import indexer_text

    try:
        pre_image, _ = read_bound_pre_image(file_path)
    except FileNotFoundError:
        return None, None
    except (SourcePathChangedError, UnsupportedSourceError, OSError) as exc:
        return None, HeaderMigrationFileError(path=file_path, error=str(exc))

    try:
        text = indexer_text(pre_image.data)
    except UnicodeDecodeError:
        return None, HeaderMigrationFileError(path=file_path, error="Source is not readable UTF-8.")

    matches = detect_header_migrations(text)
    if not matches:
        return None, None

    try:
        require_lf_line_breaks(text)
    except NonLfLineBreakError as exc:
        return None, HeaderMigrationFileError(
            path=file_path,
            error=non_lf_line_break_refusal(exc.separators, exc.line),
        )

    return HeaderMigrationFilePreview(path=file_path, matches=tuple(matches)), None


def preview_header_migrations(
    engine: IndexEngine, *, target_path: Path | None = None
) -> HeaderMigrationPreviewReport:
    """Scan writable Markdown memory files and report headers that would move."""
    candidates = discover_migration_candidates(engine, target_path=target_path)
    previews: list[HeaderMigrationFilePreview] = []
    errors: list[HeaderMigrationFileError] = []

    for fp in candidates:
        preview, error = _scan_file_preview(fp)
        if error is not None:
            errors.append(error)
        elif preview is not None:
            previews.append(preview)

    return HeaderMigrationPreviewReport(
        scanned_files=len(candidates),
        files=tuple(previews),
        errors=tuple(errors),
    )


async def apply_header_migrations(
    engine: IndexEngine,
    *,
    target_path: Path | None = None,
    surface: RemedySurface,
) -> HeaderMigrationApplyReport:
    """Rewrite matching files in place under locks and identity checks, then re-index."""
    from memtomem.indexing.engine import MutationBlockedError, PrivacyRejection

    candidates = discover_migration_candidates(engine, target_path=target_path)
    results: list[HeaderMigrationFileResult] = []
    errors: list[HeaderMigrationFileError] = []
    skipped_clean = 0

    # Pre-screen read-only so clean files never get a ``.lock`` sidecar created.
    worklist: list[Path] = []
    for fp in candidates:
        preview, error = await asyncio.to_thread(_scan_file_preview, fp)
        if error is not None:
            errors.append(error)
        elif preview is not None:
            worklist.append(fp)

    for fp in worklist:
        if engine.is_read_only_source(fp):
            errors.append(HeaderMigrationFileError(path=fp, error=READ_ONLY_TARGET_DETAIL))
            continue
        if not engine.is_managed_source(fp):
            errors.append(HeaderMigrationFileError(path=fp, error=UNMANAGED_SOURCE_DETAIL))
            continue
        try:
            async with async_memory_file_lock(fp, timeout=_CRUD_SIDECAR_LOCK_BUDGET_S) as held:
                if not held:
                    errors.append(
                        HeaderMigrationFileError(
                            path=fp,
                            error=(
                                "Could not acquire cross-process file lock "
                                "(parent directory unavailable); nothing was written."
                            ),
                        )
                    )
                    continue

                applied_matches: list[HeaderMigrationMatch] = []

                def _mutate(
                    pre, _fp: Path = fp, _captured: list[HeaderMigrationMatch] = applied_matches
                ):
                    return rewrite_entry_headers(
                        _fp,
                        expected_identity=pre.identity,
                        on_matches=_captured.extend,
                    )

                stats = await mutate_source_and_reindex(
                    engine,
                    fp,
                    _mutate,
                    op="migrate-headers",
                    surface=surface,
                )
        except TimeoutError:
            errors.append(
                HeaderMigrationFileError(
                    path=fp,
                    error="Timed out waiting for the file lock; retry.",
                )
            )
            continue
        except NothingToMigrateError:
            skipped_clean += 1
            continue
        except PrivacyRejection as exc:
            outcome = exc.mutation_outcome or "not_written"
            detail = exc.mutation_detail(
                "mm mem migrate-headers", outcome=outcome, surface=surface
            ).removeprefix("Error: ")
            errors.append(HeaderMigrationFileError(path=fp, error=detail))
            continue
        except (
            MutationBlockedError,
            RewriteRefusedError,
            SourceChangedError,
            SourceMissingError,
            ExcludedSourceError,
            ReadOnlySourceError,
            UnmanagedSourceError,
            UnsupportedSourceError,
            StorageError,
            OSError,
        ) as exc:
            errors.append(HeaderMigrationFileError(path=fp, error=str(exc)))
            continue

        warning: str | None = None
        if stats.excluded_files:
            warning = EXCLUDED_AFTER_APPEND_NOTICE
        elif stats.relinked_files:
            warning = relinked_after_write_notice("file", str(fp))
        elif stats.scope_held:
            warning = "Re-index held the source because its project scope changed."

        if stats.errors:
            errors.append(HeaderMigrationFileError(path=fp, error="; ".join(stats.errors)))
            continue

        results.append(
            HeaderMigrationFileResult(
                path=fp,
                entries_moved=len(applied_matches),
                matches=tuple(applied_matches),
                indexed_chunks=stats.indexed_chunks,
                deleted_chunks=stats.deleted_chunks,
                warning=warning,
            )
        )

    return HeaderMigrationApplyReport(
        scanned_files=len(candidates),
        files=tuple(results),
        errors=tuple(errors),
        skipped_clean=skipped_clean,
    )
