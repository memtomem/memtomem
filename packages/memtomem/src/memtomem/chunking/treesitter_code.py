"""Multi-language AST code chunker using optional tree-sitter grammars."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from memtomem.chunking.base import split_source_lines
from memtomem.chunking.code_languages import (
    SPECS_BY_NAME,
    TREESITTER_CODE_EXTENSIONS,
    TreeSitterLanguageSpec,
    spec_for_extension,
)
from memtomem.chunking.generic_code import GenericCodeChunker
from memtomem.models import Chunk, ChunkMetadata, ChunkType

if TYPE_CHECKING:
    from memtomem.config import IndexingConfig

logger = logging.getLogger(__name__)

# Wrappers whose direct children should be inspected as top-level declarations:
# C/C++ preprocessor blocks (e.g. ``#ifndef FOO_H ... #endif`` include guards), and
# ``namespace Demo;`` in C#, which holds the types after it since tree-sitter-c-sharp
# 0.25 and stands beside them before that.
_TRANSPARENT_TOP_LEVEL_WRAPPERS: frozenset[str] = frozenset(
    {"preproc_ifdef", "preproc_if", "file_scoped_namespace_declaration"}
)

# Non-code C AST nodes skipped when checking whether a ``.h`` file uses C++
# keywords (so comments like ``/* this class of bugs */`` stay labelled ``c``).
_CPP_HINT_SKIP_NODES: frozenset[str] = frozenset(
    {"comment", "string_literal", "char_literal", "preproc_arg", "system_lib_string"}
)
_CPP_KEYWORD_TOKENS: frozenset[bytes] = frozenset({b"namespace", b"template", b"class"})


def _has_non_comment_cpp_keyword(root: Any, source: bytes) -> bool:
    """True when the C parse tree holds a C++ keyword outside comments/literals."""
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in _CPP_HINT_SKIP_NODES:
            continue
        if (
            node.type in ("identifier", "type_identifier")
            and source[node.start_byte : node.end_byte] in _CPP_KEYWORD_TOKENS
        ):
            return True
        stack.extend(node.children)
    return False


# Wrapper/declarator node types we unwrap recursively to find a symbol's name.
_UNWRAP_NAME_TYPES: frozenset[str] = frozenset(
    {
        "type_spec",
        "function_declarator",
        "pointer_declarator",
        "reference_declarator",
        "qualified_identifier",
        "parenthesized_declarator",
        "array_declarator",
        "template_declaration",
        "function_definition",
        "class_specifier",
        "struct_specifier",
        "enum_specifier",
    }
)


def extract_treesitter_node_name(
    node: Any, source: bytes, spec: TreeSitterLanguageSpec, *, depth: int = 0
) -> str:
    """Extract a symbol's display name using UTF-8 byte offsets."""
    if depth > 6 or node is None:
        return ""

    # Rust ``impl Trait for Type`` or ``impl Type``: format clearly.
    if node.type == "impl_item":
        trait_node = node.child_by_field_name("trait")
        type_node = node.child_by_field_name("type")
        if trait_node is not None and type_node is not None:
            trait_name = source[trait_node.start_byte : trait_node.end_byte].decode(
                errors="replace"
            )
            type_name = source[type_node.start_byte : type_node.end_byte].decode(errors="replace")
            return f"{trait_name} for {type_name}"
        if type_node is not None:
            return source[type_node.start_byte : type_node.end_byte].decode(errors="replace")

    # C++ template_declaration wraps the actual class/function declaration.
    if node.type == "template_declaration":
        for child in node.named_children:
            if child.type != "template_parameter_list":
                name = extract_treesitter_node_name(child, source, spec, depth=depth + 1)
                if name:
                    return name

    # Go type_declaration wraps one or more type_spec nodes.
    if node.type == "type_declaration":
        for child in node.named_children:
            if child.type == "type_spec":
                name = extract_treesitter_node_name(child, source, spec, depth=depth + 1)
                if name:
                    return name

    for field in spec.name_fields:
        target = node.child_by_field_name(field)
        if target is None:
            continue
        if target.type in spec.name_node_types:
            return source[target.start_byte : target.end_byte].decode(errors="replace")
        if target.type in _UNWRAP_NAME_TYPES:
            nested = extract_treesitter_node_name(target, source, spec, depth=depth + 1)
            if nested:
                return nested
        # Field exists with a composite identifier (e.g. C++ qualified_identifier or Ruby scope_resolution).
        return source[target.start_byte : target.end_byte].decode(errors="replace")

    for child in node.named_children:
        if child.type in spec.name_node_types:
            return source[child.start_byte : child.end_byte].decode(errors="replace")
        if child.type in _UNWRAP_NAME_TYPES:
            nested = extract_treesitter_node_name(child, source, spec, depth=depth + 1)
            if nested:
                return nested
    return ""


def parse_with_spec(
    spec: TreeSitterLanguageSpec, source: bytes, suffix: str
) -> tuple[Any, TreeSitterLanguageSpec]:
    """Parse *source* using *spec*, retrying once with an alternate spec when configured.

    For ambiguous extensions such as ``.h``, C is tried first; if the C grammar
    reports syntax errors (typical for C++ headers containing ``class`` /
    ``namespace`` / ``template``), we retry with the configured ``cpp`` spec.
    """
    from tree_sitter import Language, Parser

    tree = Parser(Language(spec.load_language())).parse(source)
    should_retry = tree.root_node.has_error or (
        suffix == ".h" and _has_non_comment_cpp_keyword(tree.root_node, source)
    )
    if should_retry:
        for ext, retry_name in spec.retry_spec_by_extension:
            if suffix == ext:
                retry_spec = SPECS_BY_NAME.get(retry_name)
                if retry_spec is not None:
                    try:
                        retry_tree = Parser(Language(retry_spec.load_language())).parse(source)
                    except Exception:
                        break
                    if not retry_tree.root_node.has_error:
                        return retry_tree, retry_spec
                break
    return tree, spec


class TreeSitterCodeChunker:
    """Lossless AST-aware chunker for Tier-1B programming languages.

    Extracts top-level symbol chunks (``CODE_CLASS`` / ``CODE_FUNCTION``) and
    preserves every non-blank inter-symbol region (imports, macros, prototypes,
    top-level constants/commands) as ``CODE_BLOCK`` chunks via
    :class:`GenericCodeChunker`. Falls back cleanly to ``GenericCodeChunker``
    when the optional grammar is unavailable, parsing fails, ``root_node.has_error``
    is set, or the file has no top-level symbols.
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

        # Collect non-overlapping top-level symbol spans (1-based inclusive lines),
        # looking through ``_TRANSPARENT_TOP_LEVEL_WRAPPERS``.
        symbols: list[tuple[int, int, str, ChunkType]] = []
        last_end = 0
        for node in self._iter_top_level_nodes(tree.root_node):
            if node.type not in active_spec.top_level_types:
                continue
            start_line = node.start_point[0] + 1
            end_line = min(total_lines, node.end_point[0] + 1)
            if start_line <= last_end or start_line > end_line:
                continue
            name = extract_treesitter_node_name(node, source, active_spec)
            ctype = self._classify_node(node, active_spec)
            symbols.append((start_line, end_line, name, ctype))
            last_end = end_line

        if not symbols:
            return self._fallback.chunk_file(
                file_path, content, language=active_spec.name, chunk_type=ChunkType.CODE_BLOCK
            )

        # Lossless partition: emit inter-symbol gaps as CODE_BLOCK and symbols as
        # CODE_CLASS / CODE_FUNCTION so zero non-blank lines are dropped.
        chunks: list[Chunk] = []
        cursor = 1
        for start_line, end_line, name, ctype in symbols:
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
                chunks.append(
                    Chunk(
                        content=body,
                        metadata=ChunkMetadata(
                            source_file=file_path,
                            heading_hierarchy=(module_stem, name) if name else (module_stem,),
                            chunk_type=ctype,
                            start_line=start_line,
                            end_line=end_line,
                            language=active_spec.name,
                        ),
                    )
                )
            cursor = end_line + 1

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

        return chunks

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
