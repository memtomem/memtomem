"""Python code chunker using tree-sitter AST with stdlib ``ast`` and block fallbacks."""

from __future__ import annotations

from dataclasses import replace as dataclass_replace
import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memtomem.chunking.base import split_source_lines
from memtomem.chunking.code_ast import (
    PythonAstItem,
    estimate_code_tokens,
    extract_python_stdlib_items,
    finalize_python_ast_items,
)
from memtomem.chunking.code_languages import PYTHON_EXTENSIONS
from memtomem.chunking.generic_code import GenericCodeChunker
from memtomem.models import Chunk, ChunkMetadata, ChunkType

if TYPE_CHECKING:
    from memtomem.config import IndexingConfig

logger = logging.getLogger(__name__)


class PythonChunker:
    """Chunks Python files by top-level symbols, docstrings, and statement blocks.

    Adjacent leading ``#`` comments attach to their top-level function or class,
    while standalone unclaimed comments and module statements are preserved as
    ``ChunkType.CODE_BLOCK`` chunks. Prefers ``tree-sitter-python`` when
    installed, falls back to stdlib ``ast`` when absent, and degrades cleanly to
    :class:`GenericCodeChunker` (``ChunkType.CODE_BLOCK``) on syntax errors.
    Oversized module docstrings, classes, and functions (> ``max_chunk_tokens``)
    are subdivided within the token budget.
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
        return PYTHON_EXTENSIONS

    def chunk_file(self, file_path: Path, content: str) -> list[Chunk]:
        if not content.strip():
            return []
        try:
            return self._treesitter_chunk(file_path, content)
        except ImportError:
            pass
        except Exception:
            logger.debug(
                "Python tree-sitter parsing failed for %s, trying stdlib ast",
                file_path,
                exc_info=True,
            )
        try:
            return self._stdlib_ast_chunk(file_path, content)
        except Exception:
            logger.debug(
                "Python AST parsing failed for %s, using CODE_BLOCK fallback",
                file_path,
                exc_info=True,
            )
            return self._code_block_fallback(file_path, content)

    def _treesitter_chunk(self, file_path: Path, content: str) -> list[Chunk]:
        import tree_sitter_python as tspython
        from tree_sitter import Language, Parser

        lang = Language(tspython.language())
        source = content.encode("utf-8")
        tree = Parser(lang).parse(source)
        if tree.root_node.has_error:
            return self._code_block_fallback(file_path, content)

        lines = split_source_lines(content)
        total_lines = len(lines)
        items: list[PythonAstItem] = []

        non_comment_children = [n for n in tree.root_node.children if n.type != "comment"]
        for idx, node in enumerate(non_comment_children):
            start_line = node.start_point[0] + 1
            end_line = min(total_lines, node.end_point[0] + 1)
            if idx == 0 and node.type == "expression_statement":
                if any(child.type == "string" for child in node.children):
                    items.append(PythonAstItem("docstring", "__module_doc__", 1, end_line))
                    continue

            actual = self._unwrap_decorated(node)
            if actual.type == "function_definition":
                name = self._node_name(actual, source)
                items.append(PythonAstItem("function", name, start_line, end_line))
            elif actual.type == "class_definition":
                name = self._node_name(actual, source)
                members = self._extract_ts_class_members(actual, source, total_lines)
                items.append(PythonAstItem("class", name, start_line, end_line, members))
            else:
                items.append(PythonAstItem("statement", "", start_line, end_line))

        return self._emit_items(
            file_path,
            content,
            lines,
            finalize_python_ast_items(items, lines),
        )

    def _stdlib_ast_chunk(self, file_path: Path, content: str) -> list[Chunk]:
        lines = split_source_lines(content)
        items = extract_python_stdlib_items(content, len(lines))
        return self._emit_items(file_path, content, lines, items)

    def _emit_items(
        self,
        file_path: Path,
        content: str,
        lines: list[str],
        items: list[PythonAstItem],
    ) -> list[Chunk]:
        if not items:
            return self._code_block_fallback(file_path, content)

        module_stem = file_path.stem
        max_tokens = self._fallback._max_tokens
        chunks: list[Chunk] = []
        stmt_start: int | None = None
        stmt_end: int | None = None
        last_emitted_line = 0
        shared_physical_lines: set[int] = set()

        def flush_statements() -> None:
            nonlocal stmt_start, stmt_end, last_emitted_line
            if stmt_start is not None and stmt_end is not None:
                s = max(stmt_start, last_emitted_line + 1)
                if s <= stmt_end:
                    chunks.extend(
                        self._fallback.chunk_line_range(
                            file_path,
                            lines,
                            s,
                            stmt_end,
                            language="python",
                            chunk_type=ChunkType.CODE_BLOCK,
                        )
                    )
                    last_emitted_line = max(last_emitted_line, stmt_end)
                stmt_start = stmt_end = None

        for item in items:
            if item.start_line <= last_emitted_line:
                shared_physical_lines.add(item.start_line)
            elif item.kind != "statement" and stmt_end is not None and item.start_line <= stmt_end:
                shared_physical_lines.add(item.start_line)
            if item.end_line <= last_emitted_line:
                continue

            if item.kind == "statement":
                s_start = max(item.start_line, last_emitted_line + 1)
                if s_start > item.start_line and s_start <= item.end_line:
                    shared_physical_lines.add(s_start)
                if stmt_start is None:
                    stmt_start, stmt_end = s_start, item.end_line
                else:
                    stmt_end = max(stmt_end or item.end_line, item.end_line)
                continue

            flush_statements()
            item_start = max(item.start_line, last_emitted_line + 1)
            if item_start > item.end_line:
                continue
            if item_start > item.start_line:
                shared_physical_lines.add(item_start)
            body = "\n".join(lines[item_start - 1 : item.end_line])
            if not body.strip():
                continue

            if item.kind == "docstring":
                chunks.extend(
                    self._emit_symbol_or_split(
                        file_path,
                        lines,
                        item_start,
                        item.end_line,
                        hierarchy=(module_stem, "__module_doc__"),
                        chunk_type=ChunkType.CODE_BLOCK,
                        max_tokens=max_tokens,
                    )
                )
                last_emitted_line = max(last_emitted_line, item.end_line)
            elif item.kind == "function":
                hierarchy = (module_stem, item.name) if item.name else (module_stem,)
                chunks.extend(
                    self._emit_symbol_or_split(
                        file_path,
                        lines,
                        item_start,
                        item.end_line,
                        hierarchy=hierarchy,
                        chunk_type=ChunkType.PYTHON_FUNCTION,
                        max_tokens=max_tokens,
                    )
                )
                last_emitted_line = max(last_emitted_line, item.end_line)
            elif item.kind == "class":
                class_hierarchy = (module_stem, item.name) if item.name else (module_stem,)
                has_named_members = any(m.kind in {"function", "class"} for m in item.members)
                if estimate_code_tokens(body) <= max_tokens or not has_named_members:
                    chunks.extend(
                        self._emit_symbol_or_split(
                            file_path,
                            lines,
                            item_start,
                            item.end_line,
                            hierarchy=class_hierarchy,
                            chunk_type=ChunkType.PYTHON_CLASS,
                            max_tokens=max_tokens,
                        )
                    )
                else:
                    sub = self._subdivide_class(
                        file_path,
                        lines,
                        item,
                        outer_start=item_start,
                        class_hierarchy=class_hierarchy,
                        max_tokens=max_tokens,
                        shared_physical_lines=shared_physical_lines,
                    )
                    if sub:
                        chunks.extend(sub)
                    else:
                        chunks.extend(
                            self._emit_symbol_or_split(
                                file_path,
                                lines,
                                item_start,
                                item.end_line,
                                hierarchy=class_hierarchy,
                                chunk_type=ChunkType.PYTHON_CLASS,
                                max_tokens=max_tokens,
                            )
                        )
                last_emitted_line = max(last_emitted_line, item.end_line)

        flush_statements()
        if shared_physical_lines:
            for chunk in chunks:
                if any(
                    chunk.metadata.start_line <= ln <= chunk.metadata.end_line
                    for ln in shared_physical_lines
                ):
                    chunk.metadata = dataclass_replace(chunk.metadata, source_read_only=True)
        return chunks if chunks else self._code_block_fallback(file_path, content)

    def _subdivide_class(
        self,
        file_path: Path,
        lines: list[str],
        class_item: PythonAstItem,
        *,
        outer_start: int | None = None,
        class_hierarchy: tuple[str, ...],
        max_tokens: int,
        shared_physical_lines: set[int] | None = None,
    ) -> list[Chunk]:
        eff_start = outer_start if outer_start is not None else class_item.start_line
        named_members: list[PythonAstItem] = []
        local_shared: set[int] = set()
        last_m_end = 0
        prev_body_end = 0
        for member in class_item.members:
            if member.end_line < eff_start or member.start_line > member.end_line:
                continue
            raw_start = max(member.start_line, eff_start)
            if member.kind not in {"function", "class"}:
                if raw_start <= last_m_end:
                    local_shared.add(raw_start)
                    if member.end_line > last_m_end:
                        local_shared.add(last_m_end + 1)
                prev_body_end = max(prev_body_end, member.end_line)
                continue
            floor_end = max(
                last_m_end,
                prev_body_end,
                eff_start if raw_start == eff_start else 0,
            )
            if raw_start <= floor_end:
                local_shared.add(raw_start)
                if member.end_line <= floor_end:
                    prev_body_end = max(prev_body_end, member.end_line)
                    continue
                m_start = floor_end + 1
                local_shared.add(m_start)
                adjusted = dataclass_replace(member, start_line=m_start)
            else:
                adjusted = dataclass_replace(member, start_line=raw_start)
            named_members.append(adjusted)
            last_m_end = max(last_m_end, member.end_line)
            prev_body_end = max(prev_body_end, member.end_line)
        if not named_members:
            return []
        if (
            len(named_members) == 1
            and named_members[0].start_line == eff_start
            and named_members[0].end_line == class_item.end_line
        ):
            return []
        if shared_physical_lines is not None:
            shared_physical_lines.update(local_shared)

        # Coalesce the class header and any consecutive class-body statements/comments
        # between named members into single contiguous source ranges so adjacent
        # attribute lines keep their verbatim newlines instead of one-line chunks.
        out: list[Chunk] = []
        cursor = eff_start
        for member in named_members:
            if cursor < member.start_line:
                out.extend(
                    self._emit_symbol_or_split(
                        file_path,
                        lines,
                        cursor,
                        member.start_line - 1,
                        hierarchy=class_hierarchy,
                        chunk_type=ChunkType.PYTHON_CLASS,
                        max_tokens=max_tokens,
                    )
                )
            member_hierarchy = (*class_hierarchy, member.name) if member.name else class_hierarchy
            m_type = ChunkType.PYTHON_CLASS if member.kind == "class" else ChunkType.PYTHON_FUNCTION
            out.extend(
                self._emit_symbol_or_split(
                    file_path,
                    lines,
                    member.start_line,
                    member.end_line,
                    hierarchy=member_hierarchy,
                    chunk_type=m_type,
                    max_tokens=max_tokens,
                )
            )
            cursor = member.end_line + 1

        if cursor <= class_item.end_line:
            out.extend(
                self._emit_symbol_or_split(
                    file_path,
                    lines,
                    cursor,
                    class_item.end_line,
                    hierarchy=class_hierarchy,
                    chunk_type=ChunkType.PYTHON_CLASS,
                    max_tokens=max_tokens,
                )
            )

        return out

    def _emit_symbol_or_split(
        self,
        file_path: Path,
        lines: list[str],
        start_line: int,
        end_line: int,
        *,
        hierarchy: tuple[str, ...],
        chunk_type: ChunkType,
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
                        language="python",
                    ),
                )
            ]
        return self._fallback.chunk_line_range(
            file_path,
            lines,
            start_line,
            end_line,
            language="python",
            chunk_type=chunk_type,
            heading_hierarchy=hierarchy,
        )

    @staticmethod
    def _unwrap_decorated(node: Any) -> Any:
        if node.type == "decorated_definition":
            for child in node.children:
                if child.type in ("function_definition", "class_definition"):
                    return child
        return node

    @classmethod
    def _extract_ts_class_members(
        cls, class_node: Any, source: bytes, total_lines: int
    ) -> tuple[PythonAstItem, ...]:
        block = class_node.child_by_field_name("body")
        if block is None:
            block = next((c for c in class_node.children if c.type == "block"), None)
        if block is None:
            return ()
        members: list[PythonAstItem] = []
        for child in block.children:
            if child.type in {":", "comment", "indent", "dedent", "newline"}:
                continue
            c_start = child.start_point[0] + 1
            c_end = min(total_lines, child.end_point[0] + 1)
            actual = cls._unwrap_decorated(child)
            if actual.type == "function_definition":
                members.append(
                    PythonAstItem("function", cls._node_name(actual, source), c_start, c_end)
                )
            elif actual.type == "class_definition":
                members.append(
                    PythonAstItem("class", cls._node_name(actual, source), c_start, c_end)
                )
            elif child.is_named:
                members.append(PythonAstItem("statement", "", c_start, c_end))
        return tuple(members)

    @staticmethod
    def _node_name(node: Any, source: bytes) -> str:
        for child in node.children:
            if child.type == "identifier":
                return source[child.start_byte : child.end_byte].decode("utf-8")
        return ""

    def _code_block_fallback(self, file_path: Path, content: str) -> list[Chunk]:
        chunks = self._fallback.chunk_file(
            file_path,
            content,
            language="python",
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
                    language="python",
                ),
            )
        ]
