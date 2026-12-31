"""Multi-language AST code chunker using optional tree-sitter grammars."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memtomem.chunking.base import split_source_lines
from memtomem.chunking.code_ast import (
    _TRANSPARENT_TOP_LEVEL_WRAPPERS,
    _is_attachable_prefix_node,
    attach_leading_prefix_start_line,
    estimate_code_tokens,
    extract_treesitter_node_name,
    mark_partial_comment_spans_read_only,
    mark_shared_physical_lines_read_only,
    shared_prefix_lines,
    node_line_span,
    parse_with_spec,
)
from memtomem.chunking.code_languages import (
    TREESITTER_CODE_EXTENSIONS,
    TreeSitterLanguageSpec,
    spec_for_extension,
)
from memtomem.chunking.generic_code import GenericCodeChunker
from memtomem.models import Chunk, ChunkMetadata, ChunkType

if TYPE_CHECKING:
    from memtomem.config import IndexingConfig

__all__ = [
    "TreeSitterCodeChunker",
    "extract_treesitter_node_name",
    "parse_with_spec",
]

logger = logging.getLogger(__name__)


class TreeSitterCodeChunker:
    """Lossless AST-aware chunker for Tier-1B programming languages.

    Extracts top-level symbol chunks (``CODE_CLASS`` / ``CODE_FUNCTION``),
    subdivides oversized container symbols (> ``max_chunk_tokens``) along member
    declarations, and preserves every non-blank inter-symbol region as
    ``CODE_BLOCK`` chunks via :class:`GenericCodeChunker`.
    """

    def __init__(
        self,
        *,
        indexing_config: IndexingConfig | None = None,
        config_provider: Callable[[], IndexingConfig] | None = None,
        fallback_chunker: GenericCodeChunker | None = None,
    ) -> None:
        self._fallback = (
            fallback_chunker
            if fallback_chunker is not None
            else GenericCodeChunker(
                indexing_config=indexing_config, config_provider=config_provider
            )
        )

    def bind_config_provider(self, provider: Callable[[], IndexingConfig]) -> None:
        """Bind a live ``IndexingConfig`` provider to the underlying fallback chunker."""
        self._fallback.bind_config_provider(provider)

    def supported_extensions(self) -> frozenset[str]:
        return TREESITTER_CODE_EXTENSIONS

    def chunk_file(self, file_path: Path, content: str) -> list[Chunk]:
        if not content.strip():
            return []
        suffix = file_path.suffix.lower()
        spec = spec_for_extension(suffix)
        if spec is None:
            return self._fallback.chunk_file(file_path, content)
        try:
            return self._ast_chunk(file_path, content, spec, suffix)
        except Exception:
            logger.debug(
                "%s AST parsing failed for %s, using fallback",
                spec.name,
                file_path,
                exc_info=True,
            )
            return self._fallback.chunk_file(
                file_path, content, language=spec.name, chunk_type=ChunkType.CODE_BLOCK
            )

    def _ast_chunk(
        self,
        file_path: Path,
        content: str,
        spec: TreeSitterLanguageSpec,
        suffix: str,
    ) -> list[Chunk]:
        source = content.encode("utf-8")
        tree, active_spec = parse_with_spec(spec, source, suffix)
        if tree.root_node.has_error:
            return self._fallback.chunk_file(
                file_path, content, language=active_spec.name, chunk_type=ChunkType.CODE_BLOCK
            )

        lines = split_source_lines(content)
        total_lines = len(lines)
        module_stem = file_path.stem
        max_tokens = self._fallback._max_tokens

        symbols: list[tuple[int, int, str, ChunkType, Any]] = []
        last_end = 0
        prev_non_symbol_end = 0
        pending_shared_prefix = False
        shared_physical_lines: set[int] = set()
        top_nodes = [n for n in self._iter_top_level_nodes(tree.root_node) if n.is_named]
        for idx, node in enumerate(top_nodes):
            if "comment" in node.type or node.type in {"empty_statement", "modifiers"}:
                continue
            if (
                node.type == "expression_statement"
                and source[node.start_byte : node.end_byte].strip() == b";"
            ):
                continue
            raw_start, end_line = node_line_span(node, total_lines)
            if raw_start > end_line:
                continue
            if _is_attachable_prefix_node(node, source):
                shared = shared_prefix_lines(
                    node, floor_end=max(last_end, prev_non_symbol_end), total_lines=total_lines
                )
                if shared:
                    shared_physical_lines.update(shared)
                    pending_shared_prefix = True
                continue
            if node.type not in active_spec.top_level_types:
                pending_shared_prefix = False
                if raw_start <= last_end:
                    shared_physical_lines.add(raw_start)
                    if end_line > last_end:
                        shared_physical_lines.add(last_end + 1)
                prev_non_symbol_end = max(prev_non_symbol_end, end_line)
                continue

            floor_end = max(last_end, prev_non_symbol_end)
            had_shared_prefix = pending_shared_prefix
            pending_shared_prefix = False
            if raw_start <= floor_end:
                shared_physical_lines.add(raw_start)
                if end_line <= floor_end:
                    prev_non_symbol_end = max(prev_non_symbol_end, end_line)
                    continue
                start_line = floor_end + 1
                shared_physical_lines.add(start_line)
            else:
                start_line = attach_leading_prefix_start_line(
                    top_nodes,
                    idx,
                    raw_start,
                    min_line=floor_end + 1,
                    total_lines=total_lines,
                    source=source,
                )
                if had_shared_prefix:
                    shared_physical_lines.add(start_line)
            name = extract_treesitter_node_name(node, source, active_spec)
            ctype = self._classify_node(node, active_spec)
            symbols.append((start_line, end_line, name, ctype, node))
            last_end = max(last_end, end_line)

        if not symbols:
            fallback_chunks = self._fallback.chunk_file(
                file_path, content, language=active_spec.name, chunk_type=ChunkType.CODE_BLOCK
            )
            return mark_partial_comment_spans_read_only(
                tree.root_node,
                self._mark_shared_lines_read_only(fallback_chunks, shared_physical_lines),
                total_lines,
            )

        chunks: list[Chunk] = []
        cursor = 1
        for start_line, end_line, name, ctype, node in symbols:
            if cursor < start_line:
                chunks.extend(
                    self._fallback.chunk_line_range(
                        file_path,
                        lines,
                        cursor,
                        start_line - 1,
                        language=active_spec.name,
                        chunk_type=ChunkType.CODE_BLOCK,
                    )
                )
            body = "\n".join(lines[start_line - 1 : end_line])
            if body.strip():
                hierarchy = (module_stem, name) if name else (module_stem,)
                if ctype == ChunkType.CODE_CLASS and estimate_code_tokens(body) > max_tokens:
                    sub = self._subdivide_class_node(
                        file_path,
                        lines,
                        node,
                        source,
                        active_spec,
                        outer_start=start_line,
                        outer_end=end_line,
                        hierarchy=hierarchy,
                        max_tokens=max_tokens,
                        total_lines=total_lines,
                        shared_physical_lines=shared_physical_lines,
                    )
                    if sub:
                        chunks.extend(sub)
                        cursor = max(cursor, end_line + 1)
                        continue
                chunks.extend(
                    self._emit_or_split(
                        file_path,
                        lines,
                        start_line,
                        end_line,
                        hierarchy=hierarchy,
                        chunk_type=ctype,
                        language=active_spec.name,
                        max_tokens=max_tokens,
                    )
                )
            cursor = max(cursor, end_line + 1)

        if cursor <= total_lines:
            chunks.extend(
                self._fallback.chunk_line_range(
                    file_path,
                    lines,
                    cursor,
                    total_lines,
                    language=active_spec.name,
                    chunk_type=ChunkType.CODE_BLOCK,
                )
            )

        return mark_partial_comment_spans_read_only(
            tree.root_node,
            self._mark_shared_lines_read_only(chunks, shared_physical_lines),
            total_lines,
        )

    @staticmethod
    def _mark_shared_lines_read_only(
        chunks: list[Chunk], shared_physical_lines: set[int]
    ) -> list[Chunk]:
        return mark_shared_physical_lines_read_only(chunks, shared_physical_lines)

    def _subdivide_class_node(
        self,
        file_path: Path,
        lines: list[str],
        node: Any,
        source: bytes,
        spec: TreeSitterLanguageSpec,
        *,
        outer_start: int | None = None,
        outer_end: int | None = None,
        hierarchy: tuple[str, ...],
        max_tokens: int,
        total_lines: int,
        shared_physical_lines: set[int] | None = None,
    ) -> list[Chunk]:
        body = None
        for body_field in spec.body_fields:
            body = node.child_by_field_name(body_field)
            if body is not None:
                break
        if body is None:
            for child in node.named_children:
                if child.type in spec.body_fields:
                    body = child
                    break
        if body is None:
            return []

        raw_outer_start, raw_outer_end = node_line_span(node, total_lines)
        eff_outer_start = outer_start if outer_start is not None else raw_outer_start
        eff_outer_end = outer_end if outer_end is not None else raw_outer_end
        body_open_line = body.start_point[0] + 1
        members: list[tuple[int, int, str, ChunkType]] = []
        local_shared: set[int] = set()
        last_m_end = 0
        prev_body_end = 0
        pending_shared_prefix = False
        body_children = list(body.named_children)
        for idx, child in enumerate(body_children):
            if "comment" in child.type or child.type == "modifiers":
                continue
            if child.type in {"attribute_item", "decorator"}:
                # The opening line belongs to the container's own chunk.
                open_line = body_open_line if eff_outer_start <= body_open_line else 0
                shared = shared_prefix_lines(
                    child,
                    floor_end=max(last_m_end, prev_body_end, open_line),
                    total_lines=total_lines,
                )
                if shared:
                    local_shared.update(shared)
                    pending_shared_prefix = True
                continue
            raw_start, m_end = node_line_span(child, total_lines)
            if m_end < eff_outer_start or raw_start > m_end:
                continue
            if raw_start < eff_outer_start:
                raw_start = eff_outer_start
            m_name = (
                extract_treesitter_node_name(child, source, spec)
                if child.type in spec.symbol_types
                else ""
            )
            had_shared_prefix = pending_shared_prefix
            pending_shared_prefix = False
            if not m_name:
                if raw_start <= last_m_end:
                    local_shared.add(raw_start)
                    if m_end > last_m_end:
                        local_shared.add(last_m_end + 1)
                prev_body_end = max(prev_body_end, m_end)
                continue

            open_floor = (
                body_open_line
                if raw_start <= body_open_line and eff_outer_start <= body_open_line
                else 0
            )
            floor_end = max(last_m_end, prev_body_end, open_floor)
            if raw_start <= floor_end:
                local_shared.add(raw_start)
                if m_end <= floor_end:
                    prev_body_end = max(prev_body_end, m_end)
                    continue
                m_start = floor_end + 1
                local_shared.add(m_start)
            else:
                prefix_min = max(
                    floor_end + 1,
                    body_open_line + 1 if raw_start > body_open_line else eff_outer_start,
                )
                m_start = attach_leading_prefix_start_line(
                    body_children,
                    idx,
                    raw_start,
                    min_line=prefix_min,
                    total_lines=total_lines,
                    source=source,
                )
                if had_shared_prefix:
                    local_shared.add(m_start)
            _, body_close_line = node_line_span(body, total_lines)
            if m_end >= body_close_line:
                local_shared.add(m_end)
            m_type = self._classify_node(child, spec)
            members.append((m_start, m_end, m_name, m_type))
            last_m_end = max(last_m_end, m_end)
            prev_body_end = max(prev_body_end, m_end)

        if not members:
            return []
        if (
            len(members) == 1
            and members[0][0] == eff_outer_start
            and members[0][1] == eff_outer_end
        ):
            return []
        if shared_physical_lines is not None:
            shared_physical_lines.update(local_shared)

        out: list[Chunk] = []
        cursor = eff_outer_start
        for m_start, m_end, m_name, m_type in members:
            if cursor < m_start:
                out.extend(
                    self._emit_or_split(
                        file_path,
                        lines,
                        cursor,
                        m_start - 1,
                        hierarchy=hierarchy,
                        chunk_type=ChunkType.CODE_CLASS,
                        language=spec.name,
                        max_tokens=max_tokens,
                    )
                )
            out.extend(
                self._emit_or_split(
                    file_path,
                    lines,
                    m_start,
                    m_end,
                    hierarchy=(*hierarchy, m_name),
                    chunk_type=m_type,
                    language=spec.name,
                    max_tokens=max_tokens,
                )
            )
            cursor = m_end + 1
        if cursor <= eff_outer_end:
            out.extend(
                self._emit_or_split(
                    file_path,
                    lines,
                    cursor,
                    eff_outer_end,
                    hierarchy=hierarchy,
                    chunk_type=ChunkType.CODE_CLASS,
                    language=spec.name,
                    max_tokens=max_tokens,
                )
            )
        return out

    def _emit_or_split(
        self,
        file_path: Path,
        lines: list[str],
        start_line: int,
        end_line: int,
        *,
        hierarchy: tuple[str, ...],
        chunk_type: ChunkType,
        language: str,
        max_tokens: int,
    ) -> list[Chunk]:
        body = "\n".join(lines[start_line - 1 : end_line])
        if not body.strip():
            return []
        if estimate_code_tokens(body) <= max_tokens:
            return [
                Chunk(
                    content=body,
                    metadata=ChunkMetadata(
                        source_file=file_path,
                        heading_hierarchy=hierarchy,
                        chunk_type=chunk_type,
                        start_line=start_line,
                        end_line=end_line,
                        language=language,
                    ),
                )
            ]
        return self._fallback.chunk_line_range(
            file_path,
            lines,
            start_line,
            end_line,
            language=language,
            chunk_type=chunk_type,
            heading_hierarchy=hierarchy,
        )

    @classmethod
    def _iter_top_level_nodes(cls, parent: Any) -> list[Any]:
        nodes: list[Any] = []
        for child in parent.children:
            if child.type in _TRANSPARENT_TOP_LEVEL_WRAPPERS:
                nodes.extend(cls._iter_top_level_nodes(child))
            else:
                nodes.append(child)
        return nodes

    @staticmethod
    def _classify_node(node: Any, spec: TreeSitterLanguageSpec) -> ChunkType:
        if node.type == "template_declaration":
            for child in node.named_children:
                if child.type in spec.class_types:
                    return ChunkType.CODE_CLASS
                if child.type == "function_definition":
                    return ChunkType.CODE_FUNCTION
        if node.type in spec.class_types:
            return ChunkType.CODE_CLASS
        return ChunkType.CODE_FUNCTION
