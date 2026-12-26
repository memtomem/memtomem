//! The code chunkers used without an exact token budget: Python, JavaScript/TypeScript, the
//! tree-sitter languages, and the block chunker behind them.

use super::languages::{self, Spec};
use super::{ChunkOptions, Chunked, Draft, RAW_TEXT};
use crate::text::{FileName, char_len, is_blank, source_lines};
use tree_sitter::{Language, Node, Parser, Tree};

const TOKEN_CHAR_RATIO: usize = 3;

fn estimate(text: &str) -> usize {
    (char_len(text) / TOKEN_CHAR_RATIO).max(1)
}

pub fn chunk_file(file: &FileName, content: &str, o: &ChunkOptions) -> Chunked<Vec<Draft>> {
    let ext = file.suffix_lower();
    Ok(if languages::is_python(&ext) {
        python(file, content)
    } else if languages::is_js(&ext) || languages::is_ts(&ext) {
        javascript(file, content, &ext)
    } else if let Some(spec) = languages::spec_for(&ext) {
        tree_sitter_file(file, content, spec, &ext, o)
    } else {
        let kind = if languages::is_code(&ext) {
            "code_block"
        } else {
            RAW_TEXT
        };
        blocks(file, content, languages::language_for(&ext), kind, o)
    })
}

pub fn parse(language: Language, source: &str) -> Option<Tree> {
    let mut parser = Parser::new();
    parser.set_language(&language).ok()?;
    let _ctype = super::ctype::enter();
    parser.parse(source, None)
}

pub fn node_text<'s>(node: Node, source: &'s str) -> &'s str {
    source
        .get(node.start_byte()..node.end_byte())
        .unwrap_or_default()
}

pub fn named_children<'t>(node: Node<'t>) -> Vec<Node<'t>> {
    node.named_children(&mut node.walk()).collect()
}

pub fn children<'t>(node: Node<'t>) -> Vec<Node<'t>> {
    node.children(&mut node.walk()).collect()
}

/// `"\n".join(lines[from:to])` with Python's clamping.
fn joined(lines: &[&str], from: usize, to: usize) -> String {
    lines
        .get(from..to.min(lines.len()))
        .unwrap_or_default()
        .join("\n")
}

struct Shape<'a> {
    hierarchy: Vec<String>,
    kind: &'static str,
    language: &'a str,
}

fn draft(content: String, start: usize, end: usize, shape: Shape) -> Draft {
    Draft {
        heading_hierarchy: shape.hierarchy,
        chunk_type: shape.kind,
        language: shape.language.to_string(),
        ..Draft::new(content, start, end)
    }
}

fn named(file: &FileName, name: &str) -> Vec<String> {
    let mut out = vec![file.stem.clone()];
    if !name.is_empty() {
        out.push(name.to_string());
    }
    out
}

fn whole(file: &FileName, content: &str, language: &str) -> Vec<Draft> {
    let shape = Shape {
        hierarchy: named(file, ""),
        kind: RAW_TEXT,
        language,
    };
    vec![draft(
        content.to_string(),
        1,
        source_lines(content).len(),
        shape,
    )]
}

fn python(file: &FileName, content: &str) -> Vec<Draft> {
    let Some(tree) = parse(mm_grammars::PYTHON.language(), content) else {
        return whole(file, content, "python");
    };
    let lines = source_lines(content);
    let top = children(tree.root_node());
    let mut chunks = Vec::new();
    if let Some(first) = top.iter().find(|n| n.kind() != "comment")
        && first.kind() == "expression_statement"
        && children(*first).iter().any(|c| c.kind() == "string")
    {
        let end = first.end_position().row + 1;
        let shape = Shape {
            hierarchy: named(file, "__module_doc__"),
            kind: RAW_TEXT,
            language: "python",
        };
        chunks.push(draft(joined(&lines, 0, end), 1, end, shape));
    }
    let is_definition = |n: &Node| matches!(n.kind(), "function_definition" | "class_definition");
    for node in top {
        let actual = if node.kind() == "decorated_definition" {
            children(node)
                .into_iter()
                .find(is_definition)
                .unwrap_or(node)
        } else {
            node
        };
        if !is_definition(&actual) {
            continue;
        }
        let name = children(actual)
            .into_iter()
            .find(|c| c.kind() == "identifier")
            .map_or("", |c| node_text(c, content));
        let (start, end) = (node.start_position().row + 1, node.end_position().row + 1);
        let class = actual.kind() == "class_definition";
        let kind = if class {
            "python_class"
        } else {
            "python_function"
        };
        let shape = Shape {
            hierarchy: named(file, name),
            kind,
            language: "python",
        };
        chunks.push(draft(joined(&lines, start - 1, end), start, end, shape));
    }
    if chunks.is_empty() {
        whole(file, content, "python")
    } else {
        chunks
    }
}

fn js_declaration(kind: &str) -> bool {
    matches!(
        kind,
        "function_declaration"
            | "class_declaration"
            | "generator_function_declaration"
            | "lexical_declaration"
            | "variable_declaration"
            | "ambient_declaration"
            | "module"
            | "abstract_class_declaration"
            | "interface_declaration"
            | "type_alias_declaration"
            | "enum_declaration"
    )
}

fn js_name(node: Node, source: &str) -> String {
    if matches!(node.kind(), "internal_module" | "module") {
        return node
            .child_by_field_name("name")
            .map_or("", |n| node_text(n, source))
            .to_string();
    }
    for child in children(node) {
        let kind = child.kind();
        if js_declaration(kind) || matches!(kind, "internal_module" | "function_signature") {
            return js_name(child, source);
        }
        if matches!(kind, "identifier" | "type_identifier") {
            return node_text(child, source).to_string();
        }
        if kind == "variable_declarator"
            && let Some(name) = child.child_by_field_name("name")
            && name.kind() == "identifier"
        {
            return node_text(name, source).to_string();
        }
    }
    String::new()
}

pub fn js_language(ext: &str) -> Language {
    if ext == ".tsx" {
        mm_grammars::TSX.language()
    } else if languages::is_ts(ext) {
        mm_grammars::TYPESCRIPT.language()
    } else {
        mm_grammars::JAVASCRIPT.language()
    }
}

fn javascript(file: &FileName, content: &str, ext: &str) -> Vec<Draft> {
    let language = languages::language_for(ext);
    let Some(tree) = parse(js_language(ext), content) else {
        return whole(file, content, language);
    };
    let lines = source_lines(content);
    let mut chunks = Vec::new();
    for node in children(tree.root_node()) {
        let namespace = node.kind() == "expression_statement"
            && children(node).iter().any(|c| c.kind() == "internal_module");
        if !js_declaration(node.kind()) && node.kind() != "export_statement" && !namespace {
            continue;
        }
        let (start, end) = (node.start_position().row + 1, node.end_position().row + 1);
        let hierarchy = named(file, &js_name(node, content));
        let shape = Shape {
            hierarchy,
            kind: "js_function",
            language,
        };
        chunks.push(draft(joined(&lines, start - 1, end), start, end, shape));
    }
    if chunks.is_empty() {
        whole(file, content, language)
    } else {
        chunks
    }
}

fn unwraps_name(kind: &str) -> bool {
    matches!(
        kind,
        "type_spec"
            | "function_declarator"
            | "pointer_declarator"
            | "reference_declarator"
            | "qualified_identifier"
            | "parenthesized_declarator"
            | "array_declarator"
            | "template_declaration"
            | "function_definition"
            | "class_specifier"
            | "struct_specifier"
            | "enum_specifier"
    )
}

fn is_name_node(kind: &str) -> bool {
    matches!(
        kind,
        "identifier"
            | "type_identifier"
            | "field_identifier"
            | "namespace_identifier"
            | "simple_identifier"
            | "constant"
            | "word"
    )
}

/// `extract_treesitter_node_name`.
pub fn symbol_name(node: Node, source: &str, spec: &Spec, depth: usize) -> String {
    if depth > 6 {
        return String::new();
    }
    let nested = |n: Node| symbol_name(n, source, spec, depth + 1);
    if node.kind() == "impl_item"
        && let Some(target) = node.child_by_field_name("type")
    {
        let target = node_text(target, source);
        return match node.child_by_field_name("trait") {
            Some(t) => format!("{} for {target}", node_text(t, source)),
            None => target.to_string(),
        };
    }
    let wraps = |child: &Node| match node.kind() {
        "template_declaration" => child.kind() != "template_parameter_list",
        "type_declaration" => child.kind() == "type_spec",
        _ => false,
    };
    for child in named_children(node).into_iter().filter(wraps) {
        let name = nested(child);
        if !name.is_empty() {
            return name;
        }
    }
    for field in spec.name_fields {
        let Some(target) = node.child_by_field_name(field) else {
            continue;
        };
        if !is_name_node(target.kind()) && unwraps_name(target.kind()) {
            let name = nested(target);
            if !name.is_empty() {
                return name;
            }
        }
        return node_text(target, source).to_string();
    }
    for child in named_children(node) {
        if is_name_node(child.kind()) {
            return node_text(child, source).to_string();
        }
        if unwraps_name(child.kind()) {
            let name = nested(child);
            if !name.is_empty() {
                return name;
            }
        }
    }
    String::new()
}

/// The C tree of a header holds a C++ keyword as an identifier.
fn has_cpp_keyword(root: Node, source: &str) -> bool {
    let mut stack = vec![root];
    while let Some(node) = stack.pop() {
        match node.kind() {
            "comment" | "string_literal" | "char_literal" | "preproc_arg" | "system_lib_string" => {
                continue;
            }
            "identifier" | "type_identifier"
                if matches!(node_text(node, source), "namespace" | "template" | "class") =>
            {
                return true;
            }
            _ => stack.extend(children(node)),
        }
    }
    false
}

/// `parse_with_spec`: a `.h` file is read as C, then as C++ when that fits better.
pub fn parse_with_spec(
    spec: &'static Spec,
    source: &str,
    ext: &str,
) -> Option<(Tree, &'static Spec)> {
    let tree = parse((spec.load)(), source)?;
    if ext == ".h"
        && (tree.root_node().has_error() || has_cpp_keyword(tree.root_node(), source))
        && let Some(cpp) = languages::spec("cpp")
        && let Some(retry) = parse((cpp.load)(), source)
        && !retry.root_node().has_error()
    {
        return Some((retry, cpp));
    }
    Some((tree, spec))
}

/// Children of the root, looking through `#ifdef` and `#if` wrappers.
fn top_level<'t>(parent: Node<'t>, out: &mut Vec<Node<'t>>) {
    for child in children(parent) {
        if matches!(child.kind(), "preproc_ifdef" | "preproc_if") {
            top_level(child, out);
        } else {
            out.push(child);
        }
    }
}

fn symbol_kind(node: Node, spec: &Spec) -> &'static str {
    if node.kind() == "template_declaration" {
        for child in named_children(node) {
            if spec.classes.contains(&child.kind()) {
                return "code_class";
            }
            if child.kind() == "function_definition" {
                return "code_function";
            }
        }
    }
    if spec.classes.contains(&node.kind()) {
        "code_class"
    } else {
        "code_function"
    }
}

fn tree_sitter_file(
    file: &FileName,
    content: &str,
    spec: &'static Spec,
    ext: &str,
    o: &ChunkOptions,
) -> Vec<Draft> {
    let Some((tree, active)) = parse_with_spec(spec, content, ext) else {
        return blocks(file, content, spec.name, "code_block", o);
    };
    let lines = source_lines(content);
    let mut symbols = Vec::new();
    if !tree.root_node().has_error() {
        let mut nodes = Vec::new();
        top_level(tree.root_node(), &mut nodes);
        let mut last_end = 0;
        for node in nodes
            .into_iter()
            .filter(|n| active.top_level.contains(&n.kind()))
        {
            let start = node.start_position().row + 1;
            let end = lines.len().min(node.end_position().row + 1);
            if start <= last_end || start > end {
                continue;
            }
            symbols.push((start, end, node));
            last_end = end;
        }
    }
    if symbols.is_empty() {
        return blocks(file, content, active.name, "code_block", o);
    }
    let mut chunks = Vec::new();
    let mut cursor = 1;
    for (start, end, node) in symbols {
        line_blocks(
            file,
            &lines,
            cursor,
            start - 1,
            active.name,
            "code_block",
            o,
            &mut chunks,
        );
        let body = joined(&lines, start - 1, end);
        if !is_blank(&body) {
            let shape = Shape {
                hierarchy: named(file, &symbol_name(node, content, active, 0)),
                kind: symbol_kind(node, active),
                language: active.name,
            };
            chunks.push(draft(body, start, end, shape));
        }
        cursor = end + 1;
    }
    line_blocks(
        file,
        &lines,
        cursor,
        lines.len(),
        active.name,
        "code_block",
        o,
        &mut chunks,
    );
    chunks
}

fn blocks(
    file: &FileName,
    content: &str,
    language: &str,
    kind: &'static str,
    o: &ChunkOptions,
) -> Vec<Draft> {
    let lines = source_lines(content);
    let mut out = Vec::new();
    line_blocks(file, &lines, 1, lines.len(), language, kind, o, &mut out);
    out
}

/// `GenericCodeChunker.chunk_line_range` over 1-based inclusive lines.
#[allow(clippy::too_many_arguments)]
fn line_blocks(
    file: &FileName,
    lines: &[&str],
    start: usize,
    end: usize,
    language: &str,
    kind: &'static str,
    o: &ChunkOptions,
    out: &mut Vec<Draft>,
) {
    if start > end || start < 1 || end > lines.len() {
        return;
    }
    let mut found: Vec<(usize, usize)> = Vec::new();
    let mut open = false;
    for n in start..=end {
        if is_blank(lines[n - 1]) {
            open = false;
        } else if let (true, Some(last)) = (open, found.last_mut()) {
            last.1 = n;
        } else {
            found.push((n, n));
            open = true;
        }
    }
    let max_tokens = o.max_chunk_tokens.max(1);
    let mut emit = |s: usize, e: usize| {
        let text = joined(lines, s - 1, e);
        if !is_blank(&text) {
            let shape = Shape {
                hierarchy: named(file, ""),
                kind,
                language,
            };
            out.push(draft(text, s, e, shape));
        }
    };
    let mut group: Option<(usize, usize)> = None;
    for (s, e) in found {
        if estimate(&joined(lines, s - 1, e)) > max_tokens {
            if let Some((a, b)) = group.take() {
                emit(a, b);
            }
            let (mut from, mut chars) = (s, 0);
            for n in s..=e {
                let len = char_len(lines[n - 1]) + 1;
                if chars > 0 && chars + len > max_tokens * TOKEN_CHAR_RATIO {
                    emit(from, n - 1);
                    (from, chars) = (n, 0);
                }
                chars += len;
            }
            emit(from, e);
            continue;
        }
        group = match group {
            Some((a, _)) if estimate(&joined(lines, a - 1, e)) <= max_tokens => Some((a, e)),
            Some((a, b)) => {
                emit(a, b);
                Some((s, e))
            }
            None => Some((s, e)),
        };
    }
    if let Some((a, b)) = group {
        emit(a, b);
    }
}
