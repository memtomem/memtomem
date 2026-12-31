"""Shared AST helpers for unbounded code chunkers and bounded code structure extraction."""

from __future__ import annotations

import ast
from bisect import bisect_left, bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, replace as dataclass_replace
from typing import TYPE_CHECKING, Any

from memtomem.chunking.code_languages import SPECS_BY_NAME, TreeSitterLanguageSpec
from memtomem.models import ChunkType

if TYPE_CHECKING:
    from memtomem.models import Chunk

_TOKEN_CHAR_RATIO = 3


def estimate_code_tokens(text: str) -> int:
    """Rough token estimate matching ``GenericCodeChunker`` (3 chars/token)."""
    return max(1, len(text) // _TOKEN_CHAR_RATIO)


def mark_shared_physical_lines_read_only(
    chunks: list[Chunk],
    shared_physical_lines: set[int] | Sequence[int],
) -> list[Chunk]:
    """Mark chunks spanning any line in *shared_physical_lines* as ``source_read_only``.

    Sorts *shared_physical_lines* once and probes each chunk's ``[start_line, end_line]``
    interval via ``bisect_left`` in ``O((C + S) log S)`` instead of ``O(C * S)``.
    """
    if not chunks or not shared_physical_lines:
        return chunks
    ordered = sorted(shared_physical_lines)
    n_shared = len(ordered)
    for chunk in chunks:
        idx = bisect_left(ordered, chunk.metadata.start_line)
        if idx < n_shared and ordered[idx] <= chunk.metadata.end_line:
            chunk.metadata = dataclass_replace(chunk.metadata, source_read_only=True)
    return chunks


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

    if node.type == "template_declaration":
        for child in node.named_children:
            if child.type != "template_parameter_list":
                name = extract_treesitter_node_name(child, source, spec, depth=depth + 1)
                if name:
                    return name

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
    """Parse *source* using *spec*, retrying once with an alternate spec when configured."""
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


ATTACHABLE_PREFIX_NODE_TYPES: frozenset[str] = frozenset(
    {
        "comment",
        "line_comment",
        "block_comment",
        "attribute_item",
        "attribute_list",
        "attribute",
        "decorator",
        "marker_annotation",
        "annotation",
    }
)


def node_line_span(node: Any, total_lines: int) -> tuple[int, int]:
    """Return 1-based inclusive ``(start_line, end_line)`` for a tree-sitter node.

    Grammars whose ``line_comment`` token includes the trailing newline report
    ``end_point = (next_row, 0)``; clamping ``end_col == 0`` back to ``end_row``
    prevents the comment span from claiming the following declaration's first line.
    """
    start_line = node.start_point[0] + 1
    end_row, end_col = node.end_point
    end_line = end_row if (end_col == 0 and end_row > node.start_point[0]) else end_row + 1
    return start_line, min(total_lines, max(start_line, end_line))


def _is_attachable_prefix_node(node: Any, source: bytes) -> bool:
    if node.type not in ATTACHABLE_PREFIX_NODE_TYPES:
        return False
    if node.type in {"line_comment", "block_comment"}:
        raw = source[node.start_byte : min(node.end_byte, node.start_byte + 16)].lstrip()
        if raw.startswith((b"//!", b"/*!")):
            return False
    return True


def displaced_prefix_lines(node: Any, source: bytes, total_lines: int) -> set[int]:
    """The lines of a decorator or attribute that does not start its own line.

    ``} #[inline]`` puts the next method's attribute on the closing line of the
    previous one, and ``impl Engine { #[inline]`` on the container's opening
    line. Another chunk owns that line, so deleting either chunk would move the
    attribute. Decided from the text before *node* on its first line, not from
    where earlier siblings ended: it holds whichever chunk owns the line.
    Returns no line when *node* starts its line. The caller also marks the first
    line of the declaration that *node* belongs to.
    """
    line_start = source.rfind(b"\n", 0, node.start_byte) + 1
    if not source[line_start : node.start_byte].strip():
        return set()
    start, end = node_line_span(node, total_lines)
    return set(range(start, end + 1))


def attach_leading_prefix_start_line(
    siblings: Sequence[Any],
    index: int,
    sym_start_line: int,
    *,
    min_line: int,
    total_lines: int,
    source: bytes,
) -> int:
    """Extend *sym_start_line* backward over directly adjacent doc comments, attributes, and decorators."""
    non_prefix_floor = min_line
    for k in range(index - 1, -1, -1):
        prev = siblings[k]
        if not _is_attachable_prefix_node(prev, source):
            _, prev_end = node_line_span(prev, total_lines)
            non_prefix_floor = max(non_prefix_floor, prev_end + 1)
            break

    attached = sym_start_line
    for j in range(index - 1, -1, -1):
        prev = siblings[j]
        if not _is_attachable_prefix_node(prev, source):
            break
        p_start, p_end = node_line_span(prev, total_lines)
        if p_start < non_prefix_floor or p_end < attached - 1:
            break
        attached = min(attached, p_start)
    return attached


def mark_partial_comment_spans_read_only(
    root_node: Any,
    chunks: list[Chunk],
    total_lines: int,
) -> list[Chunk]:
    """Mark any chunk whose line span partially intersects a multiline AST comment read-only.

    When a multiline block comment (such as ``/* ...\\n... */`` or Ruby
    ``=begin ... =end``) starts on a preceding declaration's closing line or
    crosses a chunk boundary, neither chunk owns a complete syntactic comment
    span: deleting or replacing either chunk alone would leave an unterminated
    comment delimiter in the source file.
    """
    if not chunks:
        return chunks
    comment_spans: list[tuple[int, int]] = []
    stack = [root_node]
    while stack:
        node = stack.pop()
        if "comment" in node.type:
            c_start, c_end = node_line_span(node, total_lines)
            if c_end > c_start:
                comment_spans.append((c_start, c_end))
            continue
        if node.child_count:
            stack.extend(node.children)
    if not comment_spans:
        return chunks
    comment_spans.sort()
    starts = [span[0] for span in comment_spans]
    prefix_max_end: list[int] = []
    running_max = 0
    for _, c_end in comment_spans:
        if c_end > running_max:
            running_max = c_end
        prefix_max_end.append(running_max)

    for chunk in chunks:
        if chunk.metadata.source_read_only:
            continue
        s_line = chunk.metadata.start_line
        e_line = chunk.metadata.end_line
        if s_line <= 0 or e_line < s_line:
            continue
        # A comment (c_start, c_end) partially intersects [s_line, e_line] iff
        # either c_start < s_line <= c_end (crosses s_line) or
        # c_start <= e_line < c_end (crosses e_line).
        before_s = bisect_left(starts, s_line)
        if before_s > 0 and prefix_max_end[before_s - 1] >= s_line:
            chunk.metadata = dataclass_replace(chunk.metadata, source_read_only=True)
            continue
        at_or_before_e = bisect_right(starts, e_line)
        if at_or_before_e > 0 and prefix_max_end[at_or_before_e - 1] > e_line:
            chunk.metadata = dataclass_replace(chunk.metadata, source_read_only=True)
    return chunks


# ---------------------------------------------------------------------------
# Shared JavaScript / TypeScript AST declaration helpers
# ---------------------------------------------------------------------------

JS_CLASS_NODE_TYPES: frozenset[str] = frozenset(
    {
        "class",
        "class_declaration",
        "abstract_class_declaration",
        "interface_declaration",
        "enum_declaration",
        "module",
        "internal_module",
    }
)

JS_FUNCTION_NODE_TYPES: frozenset[str] = frozenset(
    {
        "function_declaration",
        "generator_function_declaration",
        "function_signature",
        "method_definition",
    }
)

JS_CALLABLE_VALUE_TYPES: frozenset[str] = frozenset(
    {"arrow_function", "function_expression", "generator_function"}
)

JS_FIELD_DEFINITION_TYPES: frozenset[str] = frozenset(
    {"field_definition", "public_field_definition"}
)

JS_WRAPPER_NODE_TYPES: frozenset[str] = frozenset({"export_statement", "ambient_declaration"})

_JS_NAMED_BY_FIELD_TYPES: frozenset[str] = frozenset({"internal_module", "module"})
_JS_NAME_NODE_TYPES: frozenset[str] = frozenset({"identifier", "type_identifier"})


def is_js_namespace_statement(node: Any) -> bool:
    """True for a top-level ``namespace N {}`` (parsed as ``expression_statement``)."""
    return node.type == "expression_statement" and any(
        child.type in _JS_NAMED_BY_FIELD_TYPES for child in node.children
    )


def unwrap_js_declaration(node: Any) -> Any:
    """Unwrap ``export``, ``declare``, and ``namespace`` statement wrappers."""
    cur = node
    while True:
        if is_js_namespace_statement(cur):
            inner = next(
                (c for c in cur.children if c.type in _JS_NAMED_BY_FIELD_TYPES),
                None,
            )
            if inner is None:
                return cur
            cur = inner
            continue
        if cur.type in JS_WRAPPER_NODE_TYPES:
            inner = next(
                (
                    c
                    for c in cur.named_children
                    if c.type
                    not in {
                        "comment",
                        "decorator",
                        "export_clause",
                        "namespace_export",
                        "string",
                    }
                    and (
                        c.type not in _JS_NAME_NODE_TYPES
                        or c.type in JS_CLASS_NODE_TYPES | JS_FUNCTION_NODE_TYPES
                    )
                ),
                None,
            )
            if inner is None:
                return cur
            cur = inner
            continue
        return cur


def extract_js_declaration_name(node: Any, source: bytes) -> str:
    """Extract the declaration name from a JS/TS AST node using UTF-8 byte offsets."""
    inner = unwrap_js_declaration(node)
    if inner.type in _JS_NAMED_BY_FIELD_TYPES:
        name = inner.child_by_field_name("name")
        return source[name.start_byte : name.end_byte].decode() if name is not None else ""
    if inner.type in JS_FIELD_DEFINITION_TYPES:
        name = inner.child_by_field_name("name") or inner.child_by_field_name("property")
        return source[name.start_byte : name.end_byte].decode() if name is not None else ""
    if inner.type in JS_CALLABLE_VALUE_TYPES:
        # Anonymous ``arrow_function`` nodes like ``x => x + 1`` have the
        # bare parameter ``x`` as a direct ``identifier`` child — only a
        # named function/generator expression's ``name`` field is a symbol name.
        name = inner.child_by_field_name("name")
        return source[name.start_byte : name.end_byte].decode() if name is not None else ""
    if inner.type in JS_CLASS_NODE_TYPES | JS_FUNCTION_NODE_TYPES | {"type_alias_declaration"}:
        name = inner.child_by_field_name("name")
        if name is not None:
            return source[name.start_byte : name.end_byte].decode()
        for child in inner.children:
            if child.type in _JS_NAME_NODE_TYPES:
                return source[child.start_byte : child.end_byte].decode()
        return ""
    if inner.type in {"lexical_declaration", "variable_declaration"}:
        for child in inner.children:
            if child.type == "variable_declarator":
                name = child.child_by_field_name("name")
                if name is not None and name.type == "identifier":
                    return source[name.start_byte : name.end_byte].decode()
        return ""
    return ""


_JS_TRANSPARENT_EXPR_WRAPPERS: frozenset[str] = frozenset(
    {
        "parenthesized_expression",
        "as_expression",
        "satisfies_expression",
        "type_assertion",
        "non_null_expression",
    }
)

JS_NON_SYMBOL_EXPR_TYPES: frozenset[str] = _JS_TRANSPARENT_EXPR_WRAPPERS | {"call_expression"}


_JS_CALLABLE_WRAPPER_NAMES: frozenset[str] = frozenset({"memo", "forwardRef", "useCallback"})


def _is_known_js_callable_wrapper(call_node: Any) -> bool:
    """True when *call_node* is an allowlisted higher-order function/component wrapper.

    Allowlists known React/hook callable wrappers (``memo``, ``forwardRef``,
    ``useCallback``, and ``React.<name>``) rather than accepting arbitrary
    callback-taking calls like ``rows.map(...)`` or ``setTimeout(...)``.
    """
    fn_node = call_node.child_by_field_name("function")
    if fn_node is None:
        return False
    if fn_node.type == "identifier":
        name = (fn_node.text or b"").decode("utf-8", errors="ignore")
        return name in _JS_CALLABLE_WRAPPER_NAMES
    if fn_node.type == "member_expression":
        obj = fn_node.child_by_field_name("object")
        prop = fn_node.child_by_field_name("property")
        if obj is not None and prop is not None and obj.type == "identifier":
            obj_name = (obj.text or b"").decode("utf-8", errors="ignore")
            prop_name = (prop.text or b"").decode("utf-8", errors="ignore")
            return obj_name == "React" and prop_name in _JS_CALLABLE_WRAPPER_NAMES
    return False


def _unwrap_js_transparent_child(node: Any) -> Any | None:
    """Return the inner expression of a transparent JS/TS expression wrapper."""
    non_comment = [c for c in node.named_children if "comment" not in c.type]
    if not non_comment:
        return None
    if node.type == "type_assertion":
        # TypeScript ``<Type>expr`` places ``type_arguments`` before the expression.
        return next((c for c in non_comment if c.type != "type_arguments"), None)
    # ``parenthesized_expression``, ``as_expression``, ``satisfies_expression``,
    # and ``non_null_expression`` all place the wrapped expression before any
    # trailing type node or postfix ``!``.
    return non_comment[0]


def _unwrap_js_callable_value(node: Any | None) -> Any | None:
    """Return the underlying callable AST node if *node* is or wraps a function.

    Recognizes direct callables (``() => {}``, ``function() {}``), parenthesized
    / TS-asserted callables, and allowlisted higher-order wrappers
    (``memo``, ``forwardRef``, ``useCallback``, ``React.*``).
    """
    cur = node
    for _ in range(8):
        if cur is None:
            return None
        if cur.type in JS_CALLABLE_VALUE_TYPES:
            return cur
        if cur.type in _JS_TRANSPARENT_EXPR_WRAPPERS:
            cur = _unwrap_js_transparent_child(cur)
            continue
        if cur.type == "call_expression":
            if not _is_known_js_callable_wrapper(cur):
                return None
            args = cur.child_by_field_name("arguments")
            if args is None:
                return None
            arg_exprs = [c for c in args.named_children if "comment" not in c.type]
            if not arg_exprs:
                return None
            cur = arg_exprs[0]
            continue
        return None
    return None


def unwrap_js_callable_value(node: Any | None) -> Any | None:
    """Public alias of :func:`_unwrap_js_callable_value` for bounded fallback naming."""
    return _unwrap_js_callable_value(node)


def _unwrap_js_class_value(node: Any | None) -> Any | None:
    """Return the underlying ``class`` expression if *node* is or transparently wraps one."""
    cur = node
    for _ in range(8):
        if cur is None:
            return None
        if cur.type == "class":
            return cur
        if cur.type in _JS_TRANSPARENT_EXPR_WRAPPERS:
            cur = _unwrap_js_transparent_child(cur)
            continue
        return None
    return None


def _js_node_cache_key(node: Any) -> object:
    """Return a stable per-tree cache key for a JS/TS AST node across C wrapper instances."""
    return (getattr(node, "id", None), node.type, node.start_byte, node.end_byte)


def _classify_js_declaration_uncached(node: Any) -> tuple[str | None, ChunkType, Any | None]:
    inner = unwrap_js_declaration(node)
    if inner.type in JS_CLASS_NODE_TYPES:
        return ("class", ChunkType.CODE_CLASS, inner.child_by_field_name("body"))
    if inner.type in JS_FUNCTION_NODE_TYPES | JS_CALLABLE_VALUE_TYPES:
        return ("function", ChunkType.JS_FUNCTION, inner.child_by_field_name("body"))
    if node.type == "export_statement":
        wrapped_class = _unwrap_js_class_value(inner)
        if wrapped_class is not None:
            return ("class", ChunkType.CODE_CLASS, wrapped_class.child_by_field_name("body"))
        wrapped_callable = _unwrap_js_callable_value(inner)
        if wrapped_callable is not None:
            return ("function", ChunkType.JS_FUNCTION, wrapped_callable.child_by_field_name("body"))
    if inner.type in JS_FIELD_DEFINITION_TYPES:
        callable_val = _unwrap_js_callable_value(inner.child_by_field_name("value"))
        if callable_val is not None:
            return ("function", ChunkType.JS_FUNCTION, callable_val.child_by_field_name("body"))
        return (None, ChunkType.CODE_BLOCK, None)
    if inner.type in {"lexical_declaration", "variable_declaration"}:
        declarators = [c for c in inner.named_children if c.type == "variable_declarator"]
        if len(declarators) == 1:
            val = _unwrap_js_class_value(declarators[0].child_by_field_name("value"))
            if val is not None:
                return ("class", ChunkType.CODE_CLASS, val.child_by_field_name("body"))
        if declarators:
            first_callable: Any | None = None
            for d in declarators:
                callable_val = _unwrap_js_callable_value(d.child_by_field_name("value"))
                if callable_val is None:
                    return (None, ChunkType.CODE_BLOCK, None)
                if first_callable is None:
                    first_callable = callable_val
            assert first_callable is not None  # nosec B101
            return ("function", ChunkType.JS_FUNCTION, first_callable.child_by_field_name("body"))
        return (None, ChunkType.CODE_BLOCK, None)
    return (None, ChunkType.CODE_BLOCK, None)


def classify_js_declaration(
    node: Any,
    *,
    decl_cache: dict[object, tuple[str | None, ChunkType, Any | None]] | None = None,
) -> tuple[str | None, ChunkType, Any | None]:
    """Classify a JS/TS AST node into ``(symbol_kind, ChunkType, body_node)``.

    ``symbol_kind`` is ``"class"``, ``"function"``, or ``None`` (non-symbol
    ``CODE_BLOCK`` such as imports, non-callable constants, type aliases, or
    top-level expression statements). Anonymous default exports
    (``export default () => {}``, ``export default function() {}``,
    ``export default class {}``), higher-order function wrappers
    (``export const Card = React.memo(() => {})``), and all-callable
    multi-declarators (``const a = () => 1, b = () => 2``) are classified as
    ``JS_FUNCTION`` / ``CODE_CLASS``.
    """
    if decl_cache is not None:
        cache_key = _js_node_cache_key(node)
        cached = decl_cache.get(cache_key)
        if cached is not None:
            return cached
        result = _classify_js_declaration_uncached(node)
        decl_cache[cache_key] = result
        return result
    return _classify_js_declaration_uncached(node)


def is_wrapped_js_inner_node(
    node: Any,
    *,
    decl_cache: dict[object, tuple[str | None, ChunkType, Any | None]] | None = None,
) -> bool:
    """True when an ancestor already owns *node*'s classified symbol span."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type in JS_WRAPPER_NODE_TYPES:
        return classify_js_declaration(parent, decl_cache=decl_cache)[0] is not None
    if parent.type == "expression_statement" and node.type in _JS_NAMED_BY_FIELD_TYPES:
        return True
    if node.type in JS_CALLABLE_VALUE_TYPES | {"class"}:
        cur = parent
        for _ in range(10):
            if cur is None:
                break
            if cur.type in JS_FIELD_DEFINITION_TYPES:
                return _unwrap_js_callable_value(cur.child_by_field_name("value")) == node
            if cur.type == "variable_declarator":
                grand = cur.parent
                if grand is not None and grand.type in {
                    "lexical_declaration",
                    "variable_declaration",
                }:
                    val_node = cur.child_by_field_name("value")
                    return classify_js_declaration(grand, decl_cache=decl_cache)[
                        0
                    ] is not None and (
                        _unwrap_js_callable_value(val_node) == node
                        or _unwrap_js_class_value(val_node) == node
                    )
                return False
            if cur.type in JS_WRAPPER_NODE_TYPES:
                wrapped_inner = unwrap_js_declaration(cur)
                return classify_js_declaration(cur, decl_cache=decl_cache)[0] is not None and (
                    _unwrap_js_callable_value(wrapped_inner) == node
                    or _unwrap_js_class_value(wrapped_inner) == node
                )
            if cur.type in _JS_TRANSPARENT_EXPR_WRAPPERS | {"arguments", "call_expression"}:
                cur = cur.parent
                continue
            break
    return False


# ---------------------------------------------------------------------------
# Stdlib Python ``ast`` fallback item extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PythonAstItem:
    kind: str  # "docstring" | "class" | "function" | "statement"
    name: str
    start_line: int
    end_line: int
    members: tuple[PythonAstItem, ...] = ()


def python_decorator_at_lines(content: str) -> tuple[int, ...]:
    """Return sorted 1-based physical line numbers of decorator ``@`` openers in *content*."""
    if "@" not in content:
        return ()
    import io
    import tokenize

    at_lines: list[int] = []
    at_stmt_start = True
    paren_depth = 0
    try:
        tokens = tokenize.generate_tokens(io.StringIO(content, newline=None).readline)
        for tok in tokens:
            ttype = tok.type
            if ttype in (tokenize.ENCODING, tokenize.COMMENT, tokenize.NL):
                continue
            if ttype in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
                if paren_depth == 0:
                    at_stmt_start = True
                continue
            if ttype == tokenize.OP:
                tstr = tok.string
                if tstr == "@" and at_stmt_start and paren_depth == 0:
                    at_lines.append(tok.start[0])
                    at_stmt_start = False
                    continue
                if tstr in ("(", "[", "{"):
                    paren_depth += 1
                elif tstr in (")", "]", "}"):
                    paren_depth = max(0, paren_depth - 1)
                elif tstr == ";" and paren_depth == 0:
                    at_stmt_start = True
                    continue
            at_stmt_start = False
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return tuple(sorted(set(at_lines)))


def python_node_first_line(node: ast.AST, decorator_at_lines: Sequence[int] = ()) -> int:
    """Return 1-based physical first line of *node*, including parenthesized ``@(...)`` decorators."""
    node_line = int(getattr(node, "lineno", 1))
    decorators = getattr(node, "decorator_list", ())
    if not decorators:
        return node_line
    first_expr_line = min(int(getattr(d, "lineno", node_line)) for d in decorators)
    first_line = min(node_line, first_expr_line)
    if decorator_at_lines:
        idx = bisect_right(decorator_at_lines, first_expr_line) - 1
        if idx >= 0:
            first_line = min(first_line, decorator_at_lines[idx])
    return first_line


def _extract_python_class_members(
    cls_node: ast.ClassDef,
    total_lines: int,
    decorator_at_lines: Sequence[int],
) -> tuple[PythonAstItem, ...]:
    members: list[PythonAstItem] = []
    for child in cls_node.body:
        c_first = python_node_first_line(child, decorator_at_lines)
        c_end = min(total_lines, getattr(child, "end_lineno", None) or child.lineno)
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            members.append(PythonAstItem("function", child.name, c_first, c_end))
        elif isinstance(child, ast.ClassDef):
            nested = _extract_python_class_members(child, total_lines, decorator_at_lines)
            members.append(PythonAstItem("class", child.name, c_first, c_end, nested))
        else:
            members.append(PythonAstItem("statement", "", c_first, c_end))
    return tuple(members)


def finalize_python_ast_items(
    raw_items: Sequence[PythonAstItem],
    source_lines: Sequence[str],
) -> list[PythonAstItem]:
    """Attach adjacent leading/indented comments to symbols and keep unclaimed comments.

    Ensures both tree-sitter and stdlib ``ast`` paths behave identically:
    1. Indented trailing comments inside a top-level ``function`` or ``class`` body
       stay within that symbol's ``end_line``.
    2. Contiguous leading ``#`` comment lines immediately above a top-level
       ``function`` or ``class`` (with no intervening blank line) attach to that
       symbol's ``start_line``.
    3. Every remaining unclaimed non-blank line range (such as standalone
       comments before, between, or after top-level statements or symbols) is
       emitted as a ``"statement"`` item so ``CODE_BLOCK`` emission stays lossless.
    """
    total_lines = len(source_lines)
    if total_lines <= 0:
        return []

    adjusted: list[PythonAstItem] = []
    prev_end = 0
    for idx, item in enumerate(raw_items):
        start = max(1, item.start_line)
        end = min(total_lines, item.end_line)
        next_start = (
            max(1, raw_items[idx + 1].start_line) if idx + 1 < len(raw_items) else total_lines + 1
        )
        if item.kind in {"function", "class"}:
            if start > prev_end + 1:
                probe_up = start - 1
                while probe_up > prev_end:
                    if source_lines[probe_up - 1].lstrip().startswith("#"):
                        start = probe_up
                        probe_up -= 1
                    else:
                        break
            header_line = source_lines[min(total_lines, item.start_line) - 1]
            base_indent = len(header_line) - len(header_line.lstrip())
            probe_down = end + 1
            while probe_down < next_start and probe_down <= total_lines:
                raw_ln = source_lines[probe_down - 1]
                stripped = raw_ln.lstrip()
                if not stripped:
                    probe_down += 1
                    continue
                indent = len(raw_ln) - len(stripped)
                if stripped.startswith("#") and indent > base_indent:
                    end = probe_down
                    probe_down += 1
                    continue
                break
        if start != item.start_line or end != item.end_line:
            item = dataclass_replace(item, start_line=start, end_line=end)
        adjusted.append(item)
        prev_end = max(prev_end, end)

    def _nonblank_gap_item(low: int, high: int) -> PythonAstItem | None:
        g_start = max(1, low)
        g_end = min(total_lines, high)
        while g_start <= g_end and not source_lines[g_start - 1].strip():
            g_start += 1
        while g_end >= g_start and not source_lines[g_end - 1].strip():
            g_end -= 1
        if g_start <= g_end:
            return PythonAstItem("statement", "", g_start, g_end)
        return None

    final_items: list[PythonAstItem] = []
    cursor = 1
    for item in adjusted:
        if cursor < item.start_line:
            gap_item = _nonblank_gap_item(cursor, item.start_line - 1)
            if gap_item is not None:
                final_items.append(gap_item)
        final_items.append(item)
        cursor = max(cursor, item.end_line + 1)
    if cursor <= total_lines:
        tail_gap = _nonblank_gap_item(cursor, total_lines)
        if tail_gap is not None:
            final_items.append(tail_gap)
    return final_items


def extract_python_stdlib_items(content: str, total_lines: int) -> list[PythonAstItem]:
    """Parse Python source with stdlib ``ast`` into ordered top-level items."""
    from memtomem.chunking.base import split_source_lines

    source_lines = split_source_lines(content)
    eff_total = min(total_lines, len(source_lines)) if total_lines > 0 else len(source_lines)
    tree = ast.parse(content)
    decorator_at_lines = python_decorator_at_lines(content)
    body_stmts = list(tree.body)
    first_lines = [python_node_first_line(s, decorator_at_lines) for s in body_stmts]
    items: list[PythonAstItem] = []
    for idx, stmt in enumerate(body_stmts):
        first_line = first_lines[idx]
        end_line = min(eff_total, getattr(stmt, "end_lineno", None) or stmt.lineno)
        if (
            idx == 0
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            items.append(PythonAstItem("docstring", "__module_doc__", 1, end_line))
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            items.append(PythonAstItem("function", stmt.name, first_line, end_line))
            continue
        if isinstance(stmt, ast.ClassDef):
            members = _extract_python_class_members(stmt, eff_total, decorator_at_lines)
            items.append(PythonAstItem("class", stmt.name, first_line, end_line, members))
            continue
        items.append(PythonAstItem("statement", "", first_line, end_line))
    return finalize_python_ast_items(items, source_lines[:eff_total])
