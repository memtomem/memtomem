"""Single source of truth for supported code languages, extensions, and AST specs."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

# Sidecar, atomic-temp, and backup suffixes that memtomem itself creates next to
# indexed files. Never indexed even if a user lists them in config.json.
NEVER_INDEX_EXTENSIONS: frozenset[str] = frozenset({".lock", ".tmp", ".bak"})

# Default non-code document/config extensions.
DEFAULT_DOC_EXTENSIONS: frozenset[str] = frozenset({".md", ".json", ".yaml", ".yml", ".toml"})

# Tier 1A: Python and JavaScript/TypeScript families (existing dedicated chunkers).
PYTHON_EXTENSIONS: frozenset[str] = frozenset({".py", ".pyi"})
JS_EXTENSIONS: frozenset[str] = frozenset({".js", ".jsx", ".mjs", ".cjs"})
TS_EXTENSIONS: frozenset[str] = frozenset({".ts", ".tsx", ".mts", ".cts"})
TSX_EXTENSIONS: frozenset[str] = frozenset({".tsx"})


def normalize_extension(raw: str) -> str | None:
    """Normalize an extension string to lowercase ``'.ext'``, or ``None`` if empty."""
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if not cleaned.startswith("."):
        cleaned = f".{cleaned}"
    return None if cleaned == "." else cleaned


# ---------------------------------------------------------------------------
# Lazy grammar loaders — explicit ``import tree_sitter_<lang>`` statements so
# ``tests/test_receipt_chunker_versions.py`` sees every third-party grammar
# dependency via AST inspection and pins it against ``CHUNKER_DISTRIBUTIONS``.
# ---------------------------------------------------------------------------


def _load_go() -> object:
    import tree_sitter_go as grammar

    return grammar.language()


def _load_rust() -> object:
    import tree_sitter_rust as grammar

    return grammar.language()


def _load_java() -> object:
    import tree_sitter_java as grammar

    return grammar.language()


def _load_c() -> object:
    import tree_sitter_c as grammar

    return grammar.language()


def _load_cpp() -> object:
    import tree_sitter_cpp as grammar

    return grammar.language()


def _load_csharp() -> object:
    import tree_sitter_c_sharp as grammar

    return grammar.language()


def _load_kotlin() -> object:
    import tree_sitter_kotlin as grammar

    return grammar.language()


def _load_swift() -> object:
    import tree_sitter_swift as grammar

    return grammar.language()


def _load_ruby() -> object:
    import tree_sitter_ruby as grammar

    return grammar.language()


def _load_bash() -> object:
    import tree_sitter_bash as grammar

    return grammar.language()


@dataclass(frozen=True, slots=True)
class TreeSitterLanguageSpec:
    """AST chunking specification for a Tier-1B tree-sitter language."""

    name: str
    extensions: frozenset[str]
    default_extensions: frozenset[str]
    load_language: Callable[[], object]
    top_level_types: frozenset[str]
    symbol_types: frozenset[str]
    class_types: frozenset[str]
    name_fields: tuple[str, ...] = ("name",)
    name_node_types: frozenset[str] = frozenset(
        {
            "identifier",
            "type_identifier",
            "field_identifier",
            "namespace_identifier",
            "simple_identifier",
            "constant",
            "word",
        }
    )
    body_fields: tuple[str, ...] = ("body", "block", "declaration_list")
    comment_prefixes: tuple[str, ...] = ("#", "//", "/*", "*")
    # Optional secondary grammar name to retry when ``root_node.has_error`` on
    # ambiguous extensions (e.g. ``.h`` parsed as C first, retried as C++).
    retry_spec_by_extension: tuple[tuple[str, str], ...] = ()


TREESITTER_SPECS: tuple[TreeSitterLanguageSpec, ...] = (
    TreeSitterLanguageSpec(
        name="go",
        extensions=frozenset({".go"}),
        default_extensions=frozenset({".go"}),
        load_language=_load_go,
        top_level_types=frozenset(
            {"function_declaration", "method_declaration", "type_declaration"}
        ),
        symbol_types=frozenset(
            {"function_declaration", "method_declaration", "type_declaration", "type_spec"}
        ),
        class_types=frozenset({"type_declaration", "type_spec"}),
        name_fields=("name",),
        body_fields=("body",),
        comment_prefixes=("//", "/*", "*"),
    ),
    TreeSitterLanguageSpec(
        name="rust",
        extensions=frozenset({".rs"}),
        default_extensions=frozenset({".rs"}),
        load_language=_load_rust,
        top_level_types=frozenset(
            {
                "function_item",
                "struct_item",
                "enum_item",
                "trait_item",
                "impl_item",
                "mod_item",
                "macro_definition",
            }
        ),
        symbol_types=frozenset(
            {
                "function_item",
                "struct_item",
                "enum_item",
                "trait_item",
                "impl_item",
                "mod_item",
                "macro_definition",
            }
        ),
        class_types=frozenset({"struct_item", "enum_item", "trait_item", "impl_item", "mod_item"}),
        name_fields=("name", "type"),
        body_fields=("body",),
        comment_prefixes=("//", "/*", "*"),
    ),
    TreeSitterLanguageSpec(
        name="java",
        extensions=frozenset({".java"}),
        default_extensions=frozenset({".java"}),
        load_language=_load_java,
        top_level_types=frozenset(
            {
                "class_declaration",
                "interface_declaration",
                "enum_declaration",
                "record_declaration",
                "annotation_type_declaration",
            }
        ),
        symbol_types=frozenset(
            {
                "class_declaration",
                "interface_declaration",
                "enum_declaration",
                "record_declaration",
                "annotation_type_declaration",
                "method_declaration",
                "constructor_declaration",
            }
        ),
        class_types=frozenset(
            {
                "class_declaration",
                "interface_declaration",
                "enum_declaration",
                "record_declaration",
                "annotation_type_declaration",
            }
        ),
        name_fields=("name",),
        body_fields=("body",),
        comment_prefixes=("//", "/*", "*"),
    ),
    TreeSitterLanguageSpec(
        name="c",
        extensions=frozenset({".c", ".h"}),
        default_extensions=frozenset({".c", ".h"}),
        load_language=_load_c,
        top_level_types=frozenset(
            {
                "function_definition",
                "struct_specifier",
                "enum_specifier",
                "union_specifier",
                "type_definition",
            }
        ),
        symbol_types=frozenset(
            {
                "function_definition",
                "struct_specifier",
                "enum_specifier",
                "union_specifier",
                "type_definition",
            }
        ),
        class_types=frozenset(
            {"struct_specifier", "enum_specifier", "union_specifier", "type_definition"}
        ),
        name_fields=("name", "declarator"),
        body_fields=("body",),
        comment_prefixes=("//", "/*", "*"),
        retry_spec_by_extension=((".h", "cpp"),),
    ),
    TreeSitterLanguageSpec(
        name="cpp",
        extensions=frozenset({".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"}),
        default_extensions=frozenset({".cpp", ".hpp"}),
        load_language=_load_cpp,
        top_level_types=frozenset(
            {
                "function_definition",
                "class_specifier",
                "struct_specifier",
                "enum_specifier",
                "namespace_definition",
                "template_declaration",
                "type_definition",
            }
        ),
        symbol_types=frozenset(
            {
                "function_definition",
                "class_specifier",
                "struct_specifier",
                "enum_specifier",
                "namespace_definition",
                "template_declaration",
                "type_definition",
            }
        ),
        class_types=frozenset(
            {
                "class_specifier",
                "struct_specifier",
                "enum_specifier",
                "namespace_definition",
                "type_definition",
            }
        ),
        name_fields=("name", "declarator"),
        body_fields=("body",),
        comment_prefixes=("//", "/*", "*"),
    ),
    TreeSitterLanguageSpec(
        name="csharp",
        extensions=frozenset({".cs"}),
        default_extensions=frozenset({".cs"}),
        load_language=_load_csharp,
        top_level_types=frozenset(
            {
                "class_declaration",
                "struct_declaration",
                "interface_declaration",
                "enum_declaration",
                "record_declaration",
                "namespace_declaration",
            }
        ),
        symbol_types=frozenset(
            {
                "class_declaration",
                "struct_declaration",
                "interface_declaration",
                "enum_declaration",
                "record_declaration",
                "namespace_declaration",
                "method_declaration",
                "constructor_declaration",
            }
        ),
        class_types=frozenset(
            {
                "class_declaration",
                "struct_declaration",
                "interface_declaration",
                "enum_declaration",
                "record_declaration",
                "namespace_declaration",
            }
        ),
        name_fields=("name",),
        body_fields=("body",),
        comment_prefixes=("//", "/*", "*"),
    ),
    TreeSitterLanguageSpec(
        name="kotlin",
        extensions=frozenset({".kt", ".kts"}),
        default_extensions=frozenset({".kt"}),
        load_language=_load_kotlin,
        top_level_types=frozenset(
            {"class_declaration", "object_declaration", "function_declaration"}
        ),
        symbol_types=frozenset(
            {"class_declaration", "object_declaration", "function_declaration", "companion_object"}
        ),
        class_types=frozenset({"class_declaration", "object_declaration", "companion_object"}),
        name_fields=("name",),
        body_fields=("class_body", "function_body", "body"),
        comment_prefixes=("//", "/*", "*"),
    ),
    TreeSitterLanguageSpec(
        name="swift",
        extensions=frozenset({".swift"}),
        default_extensions=frozenset({".swift"}),
        load_language=_load_swift,
        top_level_types=frozenset(
            {"class_declaration", "protocol_declaration", "function_declaration"}
        ),
        symbol_types=frozenset(
            {
                "class_declaration",
                "protocol_declaration",
                "function_declaration",
                "init_declaration",
            }
        ),
        class_types=frozenset({"class_declaration", "protocol_declaration"}),
        name_fields=("name",),
        body_fields=("body",),
        comment_prefixes=("//", "/*", "*"),
    ),
    TreeSitterLanguageSpec(
        name="ruby",
        extensions=frozenset({".rb"}),
        default_extensions=frozenset({".rb"}),
        load_language=_load_ruby,
        top_level_types=frozenset({"class", "module", "method", "singleton_method"}),
        symbol_types=frozenset({"class", "module", "method", "singleton_method"}),
        class_types=frozenset({"class", "module"}),
        name_fields=("name",),
        body_fields=("body",),
        comment_prefixes=("#",),
    ),
    TreeSitterLanguageSpec(
        name="bash",
        extensions=frozenset({".sh", ".bash", ".zsh"}),
        default_extensions=frozenset({".sh"}),
        load_language=_load_bash,
        top_level_types=frozenset({"function_definition"}),
        symbol_types=frozenset({"function_definition"}),
        class_types=frozenset(),
        name_fields=("name",),
        body_fields=("body",),
        comment_prefixes=("#",),
    ),
)

SPECS_BY_NAME: dict[str, TreeSitterLanguageSpec] = {spec.name: spec for spec in TREESITTER_SPECS}
SPECS_BY_EXTENSION: dict[str, TreeSitterLanguageSpec] = {
    ext: spec for spec in TREESITTER_SPECS for ext in spec.extensions
}

# Tier 2: Curated code, web, query, and infrastructure extensions handled by
# GenericCodeChunker (excluded from directory discovery, watcher, and Web UI
# upload by default; explicit single-file indexing still chunks them; never
# includes .txt/.csv/.ini/.cfg so unregistered plain-text guards stay intact
# until explicitly opted in).
GENERIC_CODE_LANGUAGES: dict[str, str] = {
    ".php": "php",
    ".scala": "scala",
    ".dart": "dart",
    ".lua": "lua",
    ".r": "r",
    ".ex": "elixir",
    ".exs": "elixir",
    ".zig": "zig",
    ".sql": "sql",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".scss": "scss",
    ".less": "less",
    ".vue": "vue",
    ".svelte": "svelte",
    ".proto": "protobuf",
    ".tf": "hcl",
    ".hcl": "hcl",
    ".graphql": "graphql",
    ".gql": "graphql",
    ".xml": "xml",
    ".ps1": "powershell",
    ".gradle": "groovy",
    ".cmake": "cmake",
    ".nix": "nix",
}

TREESITTER_CODE_EXTENSIONS: frozenset[str] = frozenset(SPECS_BY_EXTENSION)
GENERIC_CODE_EXTENSIONS: frozenset[str] = frozenset(GENERIC_CODE_LANGUAGES)

ALL_CODE_EXTENSIONS: frozenset[str] = (
    PYTHON_EXTENSIONS
    | JS_EXTENSIONS
    | TS_EXTENSIONS
    | TREESITTER_CODE_EXTENSIONS
    | GENERIC_CODE_EXTENSIONS
)

DEFAULT_CODE_EXTENSIONS: frozenset[str] = (
    PYTHON_EXTENSIONS
    | JS_EXTENSIONS
    | TS_EXTENSIONS
    | frozenset().union(*(spec.default_extensions for spec in TREESITTER_SPECS))
)

DEFAULT_SUPPORTED_EXTENSIONS: frozenset[str] = DEFAULT_DOC_EXTENSIONS | DEFAULT_CODE_EXTENSIONS


def spec_for_extension(suffix: str) -> TreeSitterLanguageSpec | None:
    """Return the Tier-1B tree-sitter spec for *suffix* (case-insensitive), or ``None``."""
    return SPECS_BY_EXTENSION.get(suffix.lower())


def language_for_extension(suffix: str) -> str:
    """Return a canonical language label for *suffix* (case-insensitive)."""
    ext = suffix.lower()
    if ext in PYTHON_EXTENSIONS:
        return "python"
    if ext in TS_EXTENSIONS:
        return "typescript"
    if ext in JS_EXTENSIONS:
        return "javascript"
    spec = SPECS_BY_EXTENSION.get(ext)
    if spec is not None:
        return spec.name
    generic = GENERIC_CODE_LANGUAGES.get(ext)
    if generic is not None:
        return generic
    stripped = ext.lstrip(".")
    return stripped if stripped else "text"


ALL_CODE_LANGUAGES: frozenset[str] = frozenset(
    language_for_extension(ext) for ext in ALL_CODE_EXTENSIONS
)
