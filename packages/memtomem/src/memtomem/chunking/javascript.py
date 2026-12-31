"""JavaScript/TypeScript chunker using tree-sitter AST (optional dependency)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memtomem.chunking.base import split_source_lines
from memtomem.chunking.code_ast import (
    JS_CLASS_NODE_TYPES,
    JS_FIELD_DEFINITION_TYPES,
    JS_FUNCTION_NODE_TYPES,
    attach_leading_prefix_start_line,
    classify_js_declaration,
    estimate_code_tokens,
    extract_js_declaration_name,
    is_js_namespace_statement,
    mark_partial_comment_spans_read_only,
    mark_shared_physical_lines_read_only,
    shared_prefix_lines,
    node_line_span,
    unwrap_js_declaration,
)
from memtomem.chunking.code_languages import JS_EXTENSIONS, TS_EXTENSIONS, TSX_EXTENSIONS
from memtomem.chunking.generic_code import GenericCodeChunker
from memtomem.models import Chunk, ChunkMetadata, ChunkType

if TYPE_CHECKING:
    from memtomem.config import IndexingConfig

logger = logging.getLogger(__name__)

_TS_DECLARATION_TYPES = frozenset(
    {
        "abstract_class_declaration",
        "interface_declaration",
        "type_alias_declaration",
        "enum_declaration",
        "function_signature",
    }
)

_NAMED_TOP_LEVEL_TYPES = (
    frozenset(
        {
            "function_declaration",
            "class_declaration",
            "generator_function_declaration",
            "export_statement",
            "lexical_declaration",
            "variable_declaration",
            "ambient_declaration",
            "module",
        }
    )
    | _TS_DECLARATION_TYPES
)

_COMMENT_NODE_TYPES = frozenset({"comment", "hash_bang_line"})


class JavaScriptChunker:
    """Chunks JS/TS files by top-level declarations and statements.

    Adjacent leading comments and decorators attach to their top-level
    declaration, while standalone unclaimed comments and module statements are
    preserved as ``CODE_BLOCK`` chunks. Classifies classes/interfaces/enums/namespaces as
    ``CODE_CLASS``, callable functions and arrow-function bindings as
    ``JS_FUNCTION``, and imports, non-callable constants, type aliases, and
    top-level expression statements as ``CODE_BLOCK``. Oversized containers
    (> ``max_chunk_tokens``) are subdivided along member declarations without
    duplicating shared lines. Falls back cleanly to :class:`GenericCodeChunker`
    (``ChunkType.CODE_BLOCK``) when the grammar is unavailable or
    ``root_node.has_error`` is set.
    """

    def __init__(
        self,
        *,
        max_chunk_tokens: int = 512,
        indexing_config: IndexingConfig | None = None,
        config_provider: Callable[[], IndexingConfig] | None = None,
        fallback_chunker: GenericCodeChunker | None = None,
    ) -> None:
        self._fallback = (
            fallback_chunker
            if fallback_chunker is not None
            else GenericCodeChunker(
                max_chunk_tokens=max_chunk_tokens,
                indexing_config=indexing_config,
                config_provider=config_provider,
            )
        )

    def bind_config_provider(self, provider: Callable[[], IndexingConfig]) -> None:
        """Bind a live ``IndexingConfig`` provider to the underlying fallback chunker."""
        self._fallback.bind_config_provider(provider)

    def supported_extensions(self) -> frozenset[str]:
        return JS_EXTENSIONS | TS_EXTENSIONS

    def chunk_file(self, file_path: Path, content: str) -> list[Chunk]:
        if not content.strip():
            return []
        try:
            return self._ast_chunk(file_path, content)
        except Exception:
            logger.debug(
                "JS/TS AST parsing failed for %s, using CODE_BLOCK fallback",
                file_path,
                exc_info=True,
            )
            return self._code_block_fallback(file_path, content)

    def _ast_chunk(self, file_path: Path, content: str) -> list[Chunk]:
        from tree_sitter import Language, Parser

        suffix = file_path.suffix.lower()
        if suffix in TS_EXTENSIONS:
            import tree_sitter_typescript as tsts

            lang = Language(
                tsts.language_tsx() if suffix in TSX_EXTENSIONS else tsts.language_typescript()
            )
            lang_name = "typescript"
        else:
            import tree_sitter_javascript as tsjs

            lang = Language(tsjs.language())
            lang_name = "javascript"

        source = content.encode("utf-8")
        tree = Parser(lang).parse(source)
        if tree.root_node.has_error:
            return self._code_block_fallback(file_path, content, language=lang_name)

        lines = split_source_lines(content)
        total_lines = len(lines)
        module_stem = file_path.stem
        max_tokens = self._fallback._max_tokens
        chunks: list[Chunk] = []
        stmt_start: int | None = None
        stmt_end: int | None = None
        last_emitted_line = 0
        shared_physical_lines: set[int] = set()

        def flush_gap(gap_end: int) -> None:
            nonlocal stmt_start, stmt_end, last_emitted_line
            gap_start = last_emitted_line + 1
            if gap_start <= gap_end:
                chunks.extend(
                    self._fallback.chunk_line_range(
                        file_path,
                        lines,
                        gap_start,
                        gap_end,
                        language=lang_name,
                        chunk_type=ChunkType.CODE_BLOCK,
                    )
                )
                last_emitted_line = max(last_emitted_line, gap_end)
            stmt_start = stmt_end = None

        top_nodes = [n for n in tree.root_node.children if n.is_named]
        for idx, node in enumerate(top_nodes):
            if node.type in _COMMENT_NODE_TYPES | {"decorator", "empty_statement"}:
                continue
            raw_start, end_line = node_line_span(node, total_lines)
            is_named_decl = node.type in _NAMED_TOP_LEVEL_TYPES or is_js_namespace_statement(node)
            if raw_start <= last_emitted_line:
                shared_physical_lines.add(raw_start)
            elif is_named_decl and stmt_end is not None and raw_start <= stmt_end:
                shared_physical_lines.add(raw_start)
            if end_line <= last_emitted_line:
                continue

            if not is_named_decl:
                s_start = max(raw_start, last_emitted_line + 1)
                if s_start > raw_start and s_start <= end_line:
                    shared_physical_lines.add(s_start)
                if stmt_start is None:
                    stmt_start, stmt_end = s_start, end_line
                else:
                    stmt_end = max(stmt_end or end_line, end_line)
                continue

            prefix_floor = max(
                last_emitted_line + 1,
                (stmt_end + 1) if stmt_end is not None else 1,
            )
            clamped_start = max(raw_start, prefix_floor)
            if clamped_start > raw_start and clamped_start <= end_line:
                shared_physical_lines.add(clamped_start)
            start_line = attach_leading_prefix_start_line(
                top_nodes,
                idx,
                clamped_start,
                min_line=prefix_floor,
                total_lines=total_lines,
                source=source,
            )
            flush_gap(start_line - 1)
            name = extract_js_declaration_name(node, source)
            _sym_kind, ctype, body_node = classify_js_declaration(node)
            hierarchy = (module_stem, name) if name else (module_stem,)
            body_text = "\n".join(lines[start_line - 1 : end_line])
            if not body_text.strip():
                continue

            if ctype == ChunkType.CODE_CLASS and estimate_code_tokens(body_text) > max_tokens:
                sub = self._subdivide_container(
                    file_path,
                    lines,
                    node,
                    body_node,
                    source,
                    outer_start=start_line,
                    outer_end=end_line,
                    hierarchy=hierarchy,
                    lang_name=lang_name,
                    max_tokens=max_tokens,
                    total_lines=total_lines,
                    shared_physical_lines=shared_physical_lines,
                )
                if sub:
                    chunks.extend(sub)
                    last_emitted_line = max(last_emitted_line, end_line)
                    continue

            chunks.extend(
                self._emit_or_split(
                    file_path,
                    lines,
                    start_line,
                    end_line,
                    hierarchy=hierarchy,
                    chunk_type=ctype,
                    lang_name=lang_name,
                    max_tokens=max_tokens,
                )
            )
            last_emitted_line = max(last_emitted_line, end_line)

        flush_gap(total_lines)
        if not chunks:
            chunks = self._code_block_fallback(file_path, content, language=lang_name)
        mark_shared_physical_lines_read_only(chunks, shared_physical_lines)
        return mark_partial_comment_spans_read_only(tree.root_node, chunks, total_lines)

    def _subdivide_container(
        self,
        file_path: Path,
        lines: list[str],
        outer_node: Any,
        body_node: Any,
        source: bytes,
        *,
        outer_start: int | None = None,
        outer_end: int | None = None,
        hierarchy: tuple[str, ...],
        lang_name: str,
        max_tokens: int,
        total_lines: int,
        shared_physical_lines: set[int] | None = None,
    ) -> list[Chunk]:
        if body_node is None:
            return []
        raw_outer_start, raw_outer_end = node_line_span(outer_node, total_lines)
        eff_outer_start = outer_start if outer_start is not None else raw_outer_start
        eff_outer_end = outer_end if outer_end is not None else raw_outer_end
        body_open_line = body_node.start_point[0] + 1
        members: list[tuple[int, int, str, ChunkType]] = []
        local_shared: set[int] = set()
        last_m_end = 0
        prev_body_end = 0
        pending_shared_prefix = False
        body_children = list(body_node.named_children)
        for idx, child in enumerate(body_children):
            if child.type in _COMMENT_NODE_TYPES | {"empty_statement"}:
                continue
            if child.type == "decorator":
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
            inner = unwrap_js_declaration(child)
            is_member = False
            m_name = ""
            m_type = ChunkType.CODE_BLOCK
            if (
                inner.type
                in JS_FUNCTION_NODE_TYPES | JS_CLASS_NODE_TYPES | JS_FIELD_DEFINITION_TYPES
                or child.type
                in (_NAMED_TOP_LEVEL_TYPES | JS_FIELD_DEFINITION_TYPES | {"method_definition"})
            ):
                _k, cand_type, _b = classify_js_declaration(child)
                cand_name = extract_js_declaration_name(child, source)
                if cand_name and cand_type in {ChunkType.JS_FUNCTION, ChunkType.CODE_CLASS}:
                    is_member = True
                    m_name = cand_name
                    m_type = cand_type

            had_shared_prefix = pending_shared_prefix
            pending_shared_prefix = False
            if not is_member:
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
            _, body_close_line = node_line_span(body_node, total_lines)
            if m_end >= body_close_line:
                local_shared.add(m_end)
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
                        lang_name=lang_name,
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
                    lang_name=lang_name,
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
                    lang_name=lang_name,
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
        lang_name: str,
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
                        language=lang_name,
                    ),
                )
            ]
        return self._fallback.chunk_line_range(
            file_path,
            lines,
            start_line,
            end_line,
            language=lang_name,
            chunk_type=chunk_type,
            heading_hierarchy=hierarchy,
        )

    def _code_block_fallback(
        self,
        file_path: Path,
        content: str,
        *,
        language: str | None = None,
    ) -> list[Chunk]:
        lang = (
            language
            if language is not None
            else ("typescript" if file_path.suffix.lower() in TS_EXTENSIONS else "javascript")
        )
        chunks = self._fallback.chunk_file(
            file_path,
            content,
            language=lang,
            chunk_type=ChunkType.CODE_BLOCK,
        )
        if chunks:
            return chunks
        lines = split_source_lines(content)
        return [
            Chunk(
                content=content,
                metadata=ChunkMetadata(
                    source_file=file_path,
                    heading_hierarchy=(file_path.stem,),
                    chunk_type=ChunkType.CODE_BLOCK,
                    start_line=1,
                    end_line=len(lines),
                    language=lang,
                ),
            )
        ]
