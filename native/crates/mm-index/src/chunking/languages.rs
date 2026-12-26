//! `memtomem.chunking.code_languages`: extensions and tree-sitter node types.

use tree_sitter::Language;

const DEFAULT_DOC: [&str; 5] = [".md", ".json", ".yaml", ".yml", ".toml"];
const DEFAULT_CODE: [&str; 24] = [
    ".py", ".pyi", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go", ".rs",
    ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".kt", ".swift", ".rb", ".sh", "", "",
];

/// Suffixes memtomem itself creates beside indexed files.
pub fn never_indexed(ext: &str) -> bool {
    matches!(ext, ".lock" | ".tmp" | ".bak")
}

/// `DEFAULT_SUPPORTED_EXTENSIONS`.
pub fn default_supported_extensions() -> Vec<String> {
    DEFAULT_DOC
        .iter()
        .chain(DEFAULT_CODE.iter().filter(|e| !e.is_empty()))
        .map(|e| e.to_string())
        .collect()
}

pub fn is_python(ext: &str) -> bool {
    matches!(ext, ".py" | ".pyi")
}

pub fn is_js(ext: &str) -> bool {
    matches!(ext, ".js" | ".jsx" | ".mjs" | ".cjs")
}

pub fn is_ts(ext: &str) -> bool {
    matches!(ext, ".ts" | ".tsx" | ".mts" | ".cts")
}

pub struct Spec {
    pub name: &'static str,
    pub load: fn() -> Language,
    pub top_level: &'static [&'static str],
    pub symbols: &'static [&'static str],
    pub classes: &'static [&'static str],
    pub name_fields: &'static [&'static str],
    pub body_fields: &'static [&'static str],
}

const NAME: &[&str] = &["name"];
const DECLARATOR: &[&str] = &["name", "declarator"];
const BODY: &[&str] = &["body"];
const GO_CLASS: &[&str] = &["type_declaration", "type_spec"];
const RUST: &[&str] = &[
    "function_item",
    "struct_item",
    "enum_item",
    "trait_item",
    "impl_item",
    "mod_item",
    "macro_definition",
];
const JAVA_CLASS: &[&str] = &[
    "class_declaration",
    "interface_declaration",
    "enum_declaration",
    "record_declaration",
    "annotation_type_declaration",
];
const C: &[&str] = &[
    "function_definition",
    "struct_specifier",
    "enum_specifier",
    "union_specifier",
    "type_definition",
];
const CPP: &[&str] = &[
    "function_definition",
    "class_specifier",
    "struct_specifier",
    "enum_specifier",
    "namespace_definition",
    "template_declaration",
    "type_definition",
];
const CS_CLASS: &[&str] = &[
    "class_declaration",
    "struct_declaration",
    "interface_declaration",
    "enum_declaration",
    "record_declaration",
    "namespace_declaration",
];
const RUBY: &[&str] = &["class", "module", "method", "singleton_method"];
const BASH: &[&str] = &["function_definition"];

static SPECS: [Spec; 10] = [
    Spec {
        name: "go",
        load: || mm_grammars::GO.language(),
        top_level: &[
            "function_declaration",
            "method_declaration",
            "type_declaration",
        ],
        symbols: &[
            "function_declaration",
            "method_declaration",
            "type_declaration",
            "type_spec",
        ],
        classes: GO_CLASS,
        name_fields: NAME,
        body_fields: BODY,
    },
    Spec {
        name: "rust",
        load: || mm_grammars::RUST.language(),
        top_level: RUST,
        symbols: RUST,
        classes: &[
            "struct_item",
            "enum_item",
            "trait_item",
            "impl_item",
            "mod_item",
        ],
        name_fields: &["name", "type"],
        body_fields: BODY,
    },
    Spec {
        name: "java",
        load: || mm_grammars::JAVA.language(),
        top_level: JAVA_CLASS,
        symbols: &[
            "class_declaration",
            "interface_declaration",
            "enum_declaration",
            "record_declaration",
            "annotation_type_declaration",
            "method_declaration",
            "constructor_declaration",
        ],
        classes: JAVA_CLASS,
        name_fields: NAME,
        body_fields: BODY,
    },
    Spec {
        name: "c",
        load: || mm_grammars::C.language(),
        top_level: C,
        symbols: C,
        classes: &[
            "struct_specifier",
            "enum_specifier",
            "union_specifier",
            "type_definition",
        ],
        name_fields: DECLARATOR,
        body_fields: BODY,
    },
    Spec {
        name: "cpp",
        load: || mm_grammars::CPP.language(),
        top_level: CPP,
        symbols: CPP,
        classes: &[
            "class_specifier",
            "struct_specifier",
            "enum_specifier",
            "namespace_definition",
            "type_definition",
        ],
        name_fields: DECLARATOR,
        body_fields: BODY,
    },
    Spec {
        name: "csharp",
        load: || mm_grammars::C_SHARP.language(),
        top_level: CS_CLASS,
        symbols: &[
            "class_declaration",
            "struct_declaration",
            "interface_declaration",
            "enum_declaration",
            "record_declaration",
            "namespace_declaration",
            "method_declaration",
            "constructor_declaration",
        ],
        classes: CS_CLASS,
        name_fields: NAME,
        body_fields: BODY,
    },
    Spec {
        name: "kotlin",
        load: || mm_grammars::KOTLIN.language(),
        top_level: &[
            "class_declaration",
            "object_declaration",
            "function_declaration",
        ],
        symbols: &[
            "class_declaration",
            "object_declaration",
            "function_declaration",
            "companion_object",
        ],
        classes: &[
            "class_declaration",
            "object_declaration",
            "companion_object",
        ],
        name_fields: NAME,
        body_fields: &["class_body", "function_body", "body"],
    },
    Spec {
        name: "swift",
        load: || mm_grammars::SWIFT.language(),
        top_level: &[
            "class_declaration",
            "protocol_declaration",
            "function_declaration",
        ],
        symbols: &[
            "class_declaration",
            "protocol_declaration",
            "function_declaration",
            "init_declaration",
        ],
        classes: &["class_declaration", "protocol_declaration"],
        name_fields: NAME,
        body_fields: BODY,
    },
    Spec {
        name: "ruby",
        load: || mm_grammars::RUBY.language(),
        top_level: RUBY,
        symbols: RUBY,
        classes: &["class", "module"],
        name_fields: NAME,
        body_fields: BODY,
    },
    Spec {
        name: "bash",
        load: || mm_grammars::BASH.language(),
        top_level: BASH,
        symbols: BASH,
        classes: &[],
        name_fields: NAME,
        body_fields: BODY,
    },
];

pub fn spec(name: &str) -> Option<&'static Spec> {
    SPECS.iter().find(|s| s.name == name)
}

pub fn spec_for(ext: &str) -> Option<&'static Spec> {
    spec(match ext {
        ".go" => "go",
        ".rs" => "rust",
        ".java" => "java",
        ".c" | ".h" => "c",
        ".cpp" | ".cc" | ".cxx" | ".hpp" | ".hh" | ".hxx" => "cpp",
        ".cs" => "csharp",
        ".kt" | ".kts" => "kotlin",
        ".swift" => "swift",
        ".rb" => "ruby",
        ".sh" | ".bash" | ".zsh" => "bash",
        _ => return None,
    })
}

fn generic(ext: &str) -> Option<&'static str> {
    Some(match ext {
        ".php" => "php",
        ".scala" => "scala",
        ".dart" => "dart",
        ".lua" => "lua",
        ".r" => "r",
        ".ex" | ".exs" => "elixir",
        ".zig" => "zig",
        ".sql" => "sql",
        ".html" | ".htm" => "html",
        ".css" => "css",
        ".scss" => "scss",
        ".less" => "less",
        ".vue" => "vue",
        ".svelte" => "svelte",
        ".proto" => "protobuf",
        ".tf" | ".hcl" => "hcl",
        ".graphql" | ".gql" => "graphql",
        ".xml" => "xml",
        ".ps1" => "powershell",
        ".gradle" => "groovy",
        ".cmake" => "cmake",
        ".nix" => "nix",
        _ => return None,
    })
}

/// `ALL_CODE_EXTENSIONS`.
pub fn is_code(ext: &str) -> bool {
    is_python(ext) || is_js(ext) || is_ts(ext) || spec_for(ext).is_some() || generic(ext).is_some()
}

/// `language_for_extension`, for a lowercase extension.
pub fn language_for(ext: &str) -> &str {
    if is_python(ext) {
        return "python";
    }
    if is_ts(ext) {
        return "typescript";
    }
    if is_js(ext) {
        return "javascript";
    }
    if let Some(spec) = spec_for(ext) {
        return spec.name;
    }
    if let Some(name) = generic(ext) {
        return name;
    }
    let bare = ext.trim_start_matches('.');
    if bare.is_empty() { "text" } else { bare }
}
