//! `memtomem.chunking.bounded`: splitting under an exact token budget.

use super::code::{js_language, named_children, node_text, parse, parse_with_spec, symbol_name};
use super::languages::{self, Spec};
use super::{ChunkError, ChunkOptions, Chunked, Draft, RAW_TEXT, python_ast};
use crate::text::json::{Duplicates, raw_decode};
use crate::text::pyval::{ParseError, PyVal};
use crate::text::{FileName, is_blank, is_space, json_unicode, newlines, splitlines};
use mm_core::config::profiles::E5_TOKENIZER_SHA256;
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

pub struct TokenBudget {
    path: PathBuf,
    /// Read when the first text is counted: most runs find no file that needs chunking.
    tokenizer: OnceLock<Result<mm_tokens::Tokenizer, String>>,
    /// SHA-256 of the tokenizer file.
    pub fingerprint: String,
    body: usize,
    context: usize,
    model: usize,
    input_prefix: String,
}

fn failed(message: &str) -> ChunkError {
    ChunkError::Failed(message.to_string())
}

/// A string addressed by character offsets.
struct Text<'t> {
    s: &'t str,
    /// Byte offset of each character and of the end; `None` for ASCII.
    offsets: Option<Vec<usize>>,
}

impl<'t> Text<'t> {
    fn new(s: &'t str) -> Text<'t> {
        let offsets =
            (!s.is_ascii()).then(|| s.char_indices().map(|c| c.0).chain([s.len()]).collect());
        Text { s, offsets }
    }

    fn len(&self) -> usize {
        self.offsets.as_ref().map_or(self.s.len(), |o| o.len() - 1)
    }

    fn byte(&self, i: usize) -> usize {
        match &self.offsets {
            Some(o) => o[i.min(o.len() - 1)],
            None => i.min(self.s.len()),
        }
    }

    fn char_at_byte(&self, byte: usize) -> usize {
        self.offsets
            .as_ref()
            .map_or(byte, |o| o.partition_point(|b| *b < byte))
    }

    /// `text[a:b]`.
    fn slice(&self, a: usize, b: usize) -> &'t str {
        let (a, b) = (self.byte(a), self.byte(b));
        &self.s[a..b.max(a)]
    }
}

impl TokenBudget {
    /// `path` is a `tokenizer.json`. One that is not a pinned file is read at once, because only
    /// that tells whether it can be used.
    pub fn load(path: &Path, o: &ChunkOptions) -> Chunked<TokenBudget> {
        let fingerprint = mm_tokens::cache::digest(path, mm_tokens::cache::directory().as_deref())
            .map_err(|e| ChunkError::Failed(format!("cannot read the chunk tokenizer: {e}")))?;
        let pinned = fingerprint == E5_TOKENIZER_SHA256;
        let budget = TokenBudget {
            path: path.to_owned(),
            tokenizer: OnceLock::new(),
            fingerprint,
            body: o.hard_max_chunk_tokens,
            context: o.chunk_context_tokens,
            model: o.chunk_model_tokens,
            input_prefix: o.chunk_input_prefix.clone(),
        };
        if !pinned {
            budget.tokenizer()?;
        }
        if o.hard_max_chunk_tokens < 1 {
            return Err(failed("an exact token budget must be positive"));
        }
        Ok(budget)
    }

    fn tokenizer(&self) -> Chunked<&mm_tokens::Tokenizer> {
        let read = || {
            let (mut tokenizer, digest) = mm_tokens::load(&self.path)
                .map_err(|e| format!("cannot load the chunk tokenizer: {e}"))?;
            if digest != self.fingerprint {
                return Err("the chunk tokenizer changed while it was in use".into());
            }
            tokenizer
                .with_truncation(None)
                .map_err(|e| format!("cannot configure the chunk tokenizer: {e}"))?;
            tokenizer.with_padding(None);
            Ok(tokenizer)
        };
        self.tokenizer
            .get_or_init(read)
            .as_ref()
            .map_err(|e| ChunkError::Failed(e.clone()))
    }

    fn encode(&self, text: &str, special: bool) -> Chunked<usize> {
        self.tokenizer()?
            .encode_fast(text, special)
            .map(|e| e.len())
            .map_err(|e| ChunkError::Failed(format!("tokenizer: {e}")))
    }

    pub fn count(&self, text: &str) -> Chunked<usize> {
        self.encode(text, false)
    }

    /// Tokens of the whole embedder input.
    fn count_input(&self, text: &str) -> Chunked<usize> {
        self.encode(&format!("{}{text}", self.input_prefix), true)
    }

    /// Length in characters of a prefix that fits. Counts are not monotonic, so not the longest.
    fn prefix(&self, text: &str, limit: usize) -> Chunked<usize> {
        let t = Text::new(text);
        if self.count(text)? <= limit {
            return Ok(t.len());
        }
        let (mut low, mut high) = (0, t.len());
        while low + 1 < high {
            let mid = (low + high) / 2;
            if self.count(t.slice(0, mid))? <= limit {
                low = mid;
            } else {
                high = mid;
            }
        }
        if low == 0 {
            return Err(failed(
                "token budget cannot hold the next Unicode character",
            ));
        }
        Ok(low)
    }

    fn trim<'t>(&self, text: &'t str, limit: usize) -> Chunked<&'t str> {
        if text.is_empty() {
            return Ok(text);
        }
        Ok(crate::text::char_prefix(text, self.prefix(text, limit)?))
    }

    /// Spans covering `text[from..to]`, relative to `from`. `boundaries` are preferred cuts.
    fn spans(
        &self,
        t: &Text,
        from: usize,
        to: usize,
        boundaries: &[usize],
    ) -> Chunked<Vec<(usize, usize)>> {
        let mut spans = Vec::new();
        let len = to - from;
        let window = 65_536.min((self.body * 4).max(256));
        let mut start = 0;
        while start < len {
            let stop = (start + window).min(len);
            let mut end = start + self.prefix(t.slice(from + start, from + stop), self.body)?;
            if end < len {
                let i = boundaries.partition_point(|b| *b <= end);
                let mut preferred = if i > 0 { boundaries[i - 1] } else { 0 };
                if preferred <= start {
                    let line = t.slice(from + start, from + end);
                    preferred = match line.rfind('\n') {
                        Some(b) => t.char_at_byte(t.byte(from + start) + b) + 1 - from,
                        None => 0,
                    };
                }
                if preferred > start
                    && self.count(t.slice(from + start, from + preferred))? <= self.body
                {
                    end = preferred;
                }
            }
            spans.push((start, end));
            start = end;
        }
        Ok(spans)
    }

    fn describe(&self, chunk: &mut Draft, description: &str) -> Chunked<()> {
        let context = self.trim(description, self.context)?.to_string();
        chunk.retrieval_context = context.clone();
        if context.is_empty() {
            self.validate_description(chunk)?;
            self.validate_body(chunk)?;
            return self.validate_composed(chunk);
        }
        if self.count_input(&chunk.retrieval_content())? > self.model {
            let t = Text::new(&context);
            let (mut low, mut high) = (0, t.len());
            while low < high {
                let mid = (low + high).div_ceil(2);
                chunk.retrieval_context = t.slice(0, mid).to_string();
                if self.count_input(&chunk.retrieval_content())? <= self.model {
                    low = mid;
                } else {
                    high = mid - 1;
                }
            }
            chunk.retrieval_context = t.slice(0, low.max(1)).to_string();
            self.validate_description(chunk)?;
            if low == 0 {
                self.validate_composed(chunk)?;
            }
        }
        self.validate_body(chunk)
    }

    fn validate_description(&self, chunk: &Draft) -> Chunked<()> {
        let hierarchy = chunk.heading_hierarchy.join(" > ");
        let prefix = if chunk.retrieval_context.is_empty() {
            &hierarchy
        } else {
            &chunk.retrieval_context
        };
        if self.count(prefix)? > self.context {
            return Err(failed("chunk description exceeds exact token budget"));
        }
        Ok(())
    }

    fn validate_body(&self, chunk: &Draft) -> Chunked<()> {
        if self.count(&chunk.content)? > self.body {
            return Err(failed("chunk body exceeds exact token budget"));
        }
        Ok(())
    }

    fn validate_composed(&self, chunk: &Draft) -> Chunked<()> {
        if self.count_input(&chunk.retrieval_content())? > self.model {
            return Err(failed(
                "composed retrieval input exceeds model token budget",
            ));
        }
        Ok(())
    }
}

/// Source range of content lines `first..=last`, and whether one of them is the file's own.
fn fragment_lines(map: &[i64], first: usize, last: usize) -> (Option<(i64, i64)>, bool) {
    let window = map
        .get(first..(last + 1).min(map.len()))
        .unwrap_or_default();
    let mut lines: Vec<i64> = window.iter().copied().filter(|n| *n > 0).collect();
    let own = !lines.is_empty();
    if !own {
        lines = window.iter().filter(|n| **n < 0).map(|n| -n).collect();
    }
    if let (Some(a), Some(b)) = (lines.iter().min(), lines.iter().max()) {
        return (Some((*a, *b)), own);
    }
    let near = |n: &&i64| **n != 0;
    let before = map[..first.min(map.len())].iter().rev().find(near);
    let after = map.get(last + 1..).unwrap_or_default().iter().find(near);
    (before.or(after).map(|n| (n.abs(), n.abs())), own)
}

pub fn bound_chunks(
    file: &FileName,
    chunks: Vec<Draft>,
    budget: &TokenBudget,
    preserve_source_lines: bool,
) -> Chunked<Vec<Draft>> {
    let mut result: Vec<(Draft, bool)> = Vec::new();
    for chunk in chunks {
        let t = Text::new(&chunk.content);
        let len = t.len();
        let spans = budget.spans(&t, 0, len, &[])?;
        let virtual_lines = preserve_source_lines || spans.len() == 1;
        let (first, last) = (chunk.start_line, chunk.end_line);
        let map = chunk.source_line_map();
        let hierarchy = chunk.heading_hierarchy.join(" > ");
        for (i, &(start, end)) in spans.iter().enumerate() {
            let body = t.slice(start, end);
            let offset = newlines(t.slice(0, start));
            let inner = newlines(body.strip_suffix('\n').unwrap_or(body));
            let (lines, own) = fragment_lines(&map, offset, offset + inner);
            let sourceless = !virtual_lines && lines.is_some() && !own;
            let (line, line_end) =
                lines.unwrap_or((first + offset as i64, first + (offset + inner) as i64));
            let mut part = if spans.len() == 1 {
                chunk.clone()
            } else {
                chunk.with_content(body.to_string())
            };
            part.source_read_only |= spans.len() > 1 || preserve_source_lines;
            part.source_span_hash = None;
            (part.start_line, part.end_line) = if virtual_lines {
                (first, last)
            } else {
                (line, line_end)
            };
            let (start, end, len) = (start as i64, end as i64, len as i64);
            part.overlap_before = (end.min(chunk.overlap_before) - start).max(0);
            part.overlap_after = (end - start.max(len - chunk.overlap_after)).max(0);
            let source = format!("File: {}", file.name);
            let ordinal = format!("Fragment {}/{}", i + 1, spans.len());
            let description = [&chunk.retrieval_context, &hierarchy, &source, &ordinal]
                .into_iter()
                .filter(|s| !s.is_empty())
                .cloned()
                .collect::<Vec<_>>()
                .join("\n");
            budget.describe(&mut part, &description)?;
            result.push((part, sourceless));
        }
    }
    // A fragment made only of borrowed text can equal another one at the same line.
    let key = |c: &Draft| (c.content_hash.clone(), c.start_line);
    let mut owned: HashSet<_> = result.iter().filter(|r| !r.1).map(|r| key(&r.0)).collect();
    Ok(result
        .into_iter()
        .filter(|(c, copy)| !copy || owned.insert(key(c)))
        .map(|(c, _)| c)
        .collect())
}

/// A definition and the characters it spans.
#[derive(Debug, Clone)]
pub struct Symbol {
    pub start: usize,
    pub end: usize,
    pub name: String,
    pub signature: String,
    pub doc: String,
    pub class: bool,
}

#[derive(Debug, Default)]
pub struct Structure {
    pub symbols: Vec<Symbol>,
    pub statements: Vec<usize>,
}

/// Every named node, parents before children and in order.
fn preorder(root: tree_sitter::Node<'_>) -> Vec<tree_sitter::Node<'_>> {
    let mut out = Vec::new();
    let mut stack = vec![root];
    while let Some(node) = stack.pop() {
        out.push(node);
        let mut children = named_children(node);
        children.reverse();
        stack.extend(children);
    }
    out
}

fn js_structure(t: &Text, ext: &str) -> Option<Structure> {
    let tree = parse(js_language(ext), t.s)?;
    if tree.root_node().has_error() {
        return None;
    }
    let mut out = Structure::default();
    for node in preorder(tree.root_node()) {
        let start = t.char_at_byte(node.start_byte());
        let end = t.char_at_byte(node.end_byte());
        let kind = node.kind();
        if kind.ends_with("statement") || kind.ends_with("declaration") {
            out.statements.push(start);
        }
        if !matches!(
            kind,
            "function_declaration"
                | "generator_function_declaration"
                | "class_declaration"
                | "method_definition"
                | "arrow_function"
                | "function_expression"
        ) {
            continue;
        }
        let name = node
            .child_by_field_name("name")
            .or_else(|| node.parent().and_then(|p| p.child_by_field_name("name")))
            .map_or(kind, |n| node_text(n, t.s));
        let body = node.child_by_field_name("body");
        out.symbols
            .push(symbol(t, start, end, name, body, kind.contains("class")));
    }
    Some(out)
}

fn symbol(
    t: &Text,
    start: usize,
    end: usize,
    name: &str,
    body: Option<tree_sitter::Node>,
    class: bool,
) -> Symbol {
    let signature_end = body.map_or(end.min(start + 1000), |b| t.char_at_byte(b.start_byte()));
    Symbol {
        start,
        end,
        name: name.to_string(),
        signature: t.slice(start, signature_end.min(start + 4000)).to_string(),
        doc: String::new(),
        class,
    }
}

fn spec_structure(t: &Text, spec: &'static Spec, ext: &str) -> Option<(Structure, &'static str)> {
    let (tree, active) = parse_with_spec(spec, t.s, ext)?;
    if tree.root_node().has_error() {
        return None;
    }
    let mut out = Structure::default();
    for node in preorder(tree.root_node()) {
        let start = t.char_at_byte(node.start_byte());
        let end = t.char_at_byte(node.end_byte());
        let kind = node.kind();
        if ["statement", "declaration", "definition", "item"]
            .iter()
            .any(|s| kind.ends_with(s))
        {
            out.statements.push(start);
        }
        if !active.symbols.contains(&kind) {
            continue;
        }
        let name = symbol_name(node, t.s, active, 0);
        let name = if name.is_empty() { kind } else { &name };
        let children = named_children(node);
        let body = active
            .body_fields
            .iter()
            .find_map(|f| node.child_by_field_name(f))
            .or_else(|| {
                children
                    .iter()
                    .copied()
                    .find(|c| active.body_fields.contains(&c.kind()))
            });
        let class = if kind == "template_declaration" {
            children.iter().any(|c| active.classes.contains(&c.kind()))
        } else {
            active.classes.contains(&kind)
        };
        out.symbols.push(symbol(t, start, end, name, body, class));
    }
    Some((out, active.name))
}

/// Symbols holding the whole range, outermost first.
fn enclosing(symbols: &[Symbol], start: usize, end: usize) -> Vec<&Symbol> {
    let mut found: Vec<&Symbol> = symbols
        .iter()
        .filter(|s| s.start <= start && end <= s.end)
        .collect();
    found.sort_by_key(|s| (s.start, std::cmp::Reverse(s.end)));
    found
}

type Span = (usize, usize);

fn merge_short_spans(
    t: &Text,
    spans: Vec<Span>,
    budget: &TokenBudget,
    floor: usize,
) -> Chunked<Vec<Span>> {
    if floor == 0 || spans.len() <= 1 {
        return Ok(spans);
    }
    let count = |s: Span| budget.count(t.slice(s.0, s.1));
    let mut pending = Vec::with_capacity(spans.len());
    for span in spans {
        pending.push((span, count(span)?));
    }
    let mut merged: Vec<(Span, usize)> = Vec::new();
    for i in 0..pending.len() {
        let ((start, end), tokens) = pending[i];
        if tokens < floor {
            let fits = |span: Span, other: usize| -> Chunked<Option<(Span, usize, usize)>> {
                let total = count(span)?;
                Ok((total <= budget.body).then_some((span, total, other)))
            };
            let left = match merged.last() {
                Some(prev) => fits((prev.0.0, end), prev.1)?,
                None => None,
            };
            let right = match pending.get(i + 1) {
                Some(next) => fits((start, next.0.1), next.1)?,
                None => None,
            };
            if let (Some(l), Some(prev)) = (left, merged.last_mut())
                && right.is_none_or(|r| l.2 <= r.2)
            {
                *prev = (l.0, l.1);
                continue;
            }
            if let Some(r) = right {
                pending[i + 1] = (r.0, r.1);
                continue;
            }
        }
        merged.push(((start, end), tokens));
    }
    Ok(merged.into_iter().map(|m| m.0).collect())
}

fn pack_spans(
    t: &Text,
    spans: Vec<Span>,
    budget: &TokenBudget,
    target: usize,
    ceiling: usize,
) -> Chunked<Vec<Span>> {
    if target == 0 || spans.len() <= 1 {
        return Ok(spans);
    }
    let mut packed = Vec::new();
    let mut i = 0;
    while i < spans.len() {
        let (start, mut end) = spans[i];
        let mut tokens = budget.count(t.slice(start, end))?;
        while tokens < target && i + 1 < spans.len() {
            let total = budget.count(t.slice(start, spans[i + 1].1))?;
            if total > ceiling {
                break;
            }
            (end, tokens) = (spans[i + 1].1, total);
            i += 1;
        }
        packed.push((start, end));
        i += 1;
    }
    Ok(packed)
}

/// `min(max_chunk_tokens or body, body)`.
fn packing_ceiling(o: &ChunkOptions, budget: &TokenBudget) -> usize {
    if o.max_chunk_tokens == 0 {
        budget.body
    } else {
        o.max_chunk_tokens.min(budget.body)
    }
}

/// Where each line of `text` starts, in characters, and where the `len` characters end.
fn line_offsets(text: &str, len: usize) -> Vec<usize> {
    let mut lines = vec![0];
    lines.extend(
        text.chars()
            .enumerate()
            .filter(|c| c.1 == '\n')
            .map(|c| c.0 + 1),
    );
    if lines.last() != Some(&len) {
        lines.push(len);
    }
    lines
}

/// The one step of [`chunk_code`] that can leave a text to Python.
pub fn code_refusal(ext: &str, text: &str) -> Chunked<()> {
    if is_blank(text) || !languages::is_python(ext) {
        return Ok(());
    }
    python_ast::structure(text, &line_offsets(text, Text::new(text).len())).map(drop)
}

pub fn chunk_code(
    file: &FileName,
    text: &str,
    o: &ChunkOptions,
    budget: &TokenBudget,
) -> Chunked<Vec<Draft>> {
    if is_blank(text) {
        return Ok(Vec::new());
    }
    let t = Text::new(text);
    let len = t.len();
    let lines = line_offsets(text, len);
    let ext = file.suffix_lower();
    let mut language = languages::language_for(&ext);
    let python = languages::is_python(&ext);
    let js = languages::is_js(&ext) || languages::is_ts(&ext);
    let structure = if python {
        python_ast::structure(text, &lines)?
    } else if js {
        js_structure(&t, &ext)
    } else if let Some(spec) = languages::spec_for(&ext) {
        spec_structure(&t, spec, &ext).map(|(s, name)| {
            language = name;
            s
        })
    } else {
        None
    };
    let Structure {
        symbols,
        mut statements,
    } = structure.unwrap_or_default();
    statements.sort_unstable();
    statements.dedup();
    let mut cuts: Vec<usize> = symbols.iter().flat_map(|s| [s.start, s.end]).collect();
    cuts.extend([0, len]);
    cuts.sort_unstable();
    cuts.dedup();

    let mut packed: Vec<Span> = Vec::new();
    for pair in cuts.windows(2) {
        let (begin, finish) = (pair[0], pair[1]);
        let inside = statements.partition_point(|p| *p <= begin)
            ..statements.partition_point(|p| *p < finish);
        let boundaries: Vec<usize> = statements[inside].iter().map(|p| p - begin).collect();
        for (left, right) in budget.spans(&t, begin, finish, &boundaries)? {
            let (start, end) = (begin + left, begin + right);
            if let Some(last) = packed.last_mut()
                && is_blank(t.slice(start, end))
                && budget.count(t.slice(last.0, end))? <= budget.body
            {
                last.1 = end;
            } else {
                packed.push((start, end));
            }
        }
    }
    let packed = merge_short_spans(&t, packed, budget, o.min_chunk_tokens)?;
    let ceiling = packing_ceiling(o, budget);
    let packed = pack_spans(&t, packed, budget, o.target_chunk_tokens, ceiling)?;

    let mut totals: HashMap<Vec<String>, usize> = HashMap::new();
    let mut result = Vec::with_capacity(packed.len());
    for &(start, end) in &packed {
        let inside = enclosing(&symbols, start, end);
        let kind = match inside.last() {
            None => RAW_TEXT,
            Some(_) if js => "js_function",
            Some(s) if python => {
                if s.class {
                    "python_class"
                } else {
                    "python_function"
                }
            }
            Some(s) => {
                if s.class {
                    "code_class"
                } else {
                    "code_function"
                }
            }
        };
        let line = |at: usize| lines.partition_point(|l| *l <= at);
        let mut c = Draft::new(
            t.slice(start, end).to_string(),
            line(start),
            line(start.max(end - 1)),
        );
        c.heading_hierarchy = [&file.stem]
            .into_iter()
            .chain(inside.iter().map(|s| &s.name))
            .cloned()
            .collect();
        c.chunk_type = kind;
        c.language = language.to_string();
        c.source_read_only = (start > 0 && t.slice(start - 1, start) != "\n")
            || (end < len && t.slice(end - 1, end) != "\n");
        *totals.entry(c.heading_hierarchy.clone()).or_default() += 1;
        result.push(c);
    }
    let detail_limit = (budget.context / 4).max(1);
    let mut seen: HashMap<Vec<String>, usize> = HashMap::new();
    for (&(start, end), c) in packed.iter().zip(&mut result) {
        let nth = seen.entry(c.heading_hierarchy.clone()).or_default();
        *nth += 1;
        let nearby = splitlines(t.slice(start.saturating_sub(2000), start));
        let comments = nearby[nearby.len().saturating_sub(6)..]
            .iter()
            .filter(|l| {
                let l = crate::text::lstrip(l);
                ["#", "//", "/*", "*", "--"]
                    .iter()
                    .any(|p| l.starts_with(p))
            })
            .map(|l| crate::text::strip(l))
            .collect::<Vec<_>>()
            .join("\n");
        let identity = format!(
            "{}\nFile: {}\nFragment {nth}/{}",
            c.heading_hierarchy.join(" > "),
            file.name,
            totals.get(&c.heading_hierarchy).copied().unwrap_or(0)
        );
        let mut details = vec![identity.as_str(), budget.trim(&comments, detail_limit)?];
        for s in enclosing(&symbols, start, end).into_iter().rev() {
            details.push(budget.trim(&s.signature, detail_limit)?);
            details.push(budget.trim(&s.doc, detail_limit)?);
        }
        details.retain(|d| !d.is_empty());
        budget.describe(c, &details.join("\n"))?;
    }
    Ok(result)
}

struct Member {
    start: usize,
    value_start: usize,
    end: usize,
    name: String,
    tokens: usize,
}

impl Member {
    fn segment(&self) -> String {
        self.name.replace('~', "~0").replace('/', "~1")
    }
}

/// A cut chosen from the member's name, weighted by its size.
fn is_anchor(member: &Member, floor: usize, target: usize) -> bool {
    use blake2::Digest;
    if target == 0 {
        return true;
    }
    let window = target.saturating_sub(floor).max(1) as u64;
    let digest = blake2::Blake2b::<blake2::digest::consts::U8>::digest(member.segment().as_bytes());
    let n = digest.iter().fold(0u64, |n, b| n << 8 | u64::from(*b));
    n % window < member.tokens as u64
}

struct JsonSplit<'a> {
    file: &'a FileName,
    text: &'a str,
    budget: &'a TokenBudget,
    floor: usize,
    target: usize,
    ceiling: usize,
    chunks: Vec<Draft>,
}

impl JsonSplit<'_> {
    fn whitespace(&self, pos: usize) -> usize {
        self.text.len() - crate::text::lstrip(&self.text[pos..]).len()
    }

    fn decode(&self, pos: usize) -> Result<(PyVal, usize), ChunkOrValue> {
        raw_decode(self.text, pos, Duplicates::Reject).map_err(|e| match e {
            ParseError::Invalid | ParseError::Raised => ChunkOrValue::Value,
            e => ChunkOrValue::Chunk(e.into()),
        })
    }

    fn pack(&self, members: &[Member]) -> Chunked<Vec<(usize, usize)>> {
        let tokens = |a: usize, b: usize| {
            self.budget
                .count(&self.text[members[a].start..members[b - 1].end])
        };
        let mut groups: Vec<(usize, usize)> = Vec::new();
        let (mut start, mut end) = (0, 0);
        while end < members.len() {
            let n = tokens(start, end + 1)?;
            if end > start && n > self.ceiling {
                groups.push((start, end));
                start = end;
                continue;
            }
            end += 1;
            if n >= self.floor && is_anchor(&members[end - 1], self.floor, self.target) {
                groups.push((start, end));
                start = end;
            }
        }
        if start < end {
            groups.push((start, end));
        }
        let mut i = 0;
        while self.floor > 0 && i < groups.len() {
            let (start, end) = groups[i];
            if tokens(start, end)? >= self.floor {
                i += 1;
                continue;
            }
            if i > 0 && tokens(groups[i - 1].0, end)? <= self.ceiling {
                groups[i - 1].1 = end;
                groups.remove(i);
                i -= 1;
                continue;
            }
            if i + 1 < groups.len() && tokens(start, groups[i + 1].1)? <= self.ceiling {
                groups[i + 1].0 = start;
                groups.remove(i);
                continue;
            }
            if i > 0 {
                let (from, to) = groups[i - 1];
                let fits = |a, b| -> Chunked<bool> {
                    let n = tokens(a, b)?;
                    Ok(self.floor <= n && n <= self.ceiling)
                };
                for boundary in (from + 1..to).rev() {
                    if fits(from, boundary)? && fits(boundary, end)? {
                        groups[i - 1].1 = boundary;
                        groups[i].0 = boundary;
                        break;
                    }
                }
            }
            i += 1;
        }
        Ok(groups)
    }

    fn emit(&mut self, pos: usize, end: usize, body: String, label: String, grouped: bool) {
        let kind = if grouped { "members" } else { "pointer" };
        let line = |at: usize| newlines(&self.text[..at]) + 1;
        let mut c = Draft::new(body, line(pos), line(end));
        c.retrieval_context = format!("JSON {kind}: {label}");
        c.heading_hierarchy = vec![self.file.stem.clone(), label];
        self.chunks.push(c);
    }

    fn emit_run(
        &mut self,
        run: &mut Vec<Member>,
        pointer: &str,
        depth: usize,
    ) -> Result<(), ChunkOrValue> {
        let run = std::mem::take(run);
        if run.is_empty() {
            return Ok(());
        }
        for (first, last) in self.pack(&run)? {
            if last == first + 1 {
                let m = &run[first];
                self.visit(
                    m.value_start,
                    &format!("{pointer}/{}", m.segment()),
                    depth + 1,
                )?;
                continue;
            }
            let (a, b) = (&run[first], &run[last - 1]);
            let mut label = String::from("{\"parent\":");
            json_unicode(if pointer.is_empty() { "/" } else { pointer }, &mut label);
            label.push_str(",\"first\":");
            json_unicode(&a.name, &mut label);
            label.push_str(",\"last\":");
            json_unicode(&b.name, &mut label);
            label.push('}');
            self.emit(
                a.start,
                b.end,
                self.text[a.start..b.end].to_string(),
                label,
                true,
            );
        }
        Ok(())
    }

    fn visit(&mut self, pos: usize, pointer: &str, depth: usize) -> Result<usize, ChunkOrValue> {
        if depth > 32 {
            return Err(ChunkOrValue::Value);
        }
        let pos = self.whitespace(pos);
        let (value, end) = self.decode(pos)?;
        let raw = &self.text[pos..end];
        let oversized = self.budget.count(raw)? > self.budget.body;
        let (count, object) = match &value {
            PyVal::Dict(d) => (d.len(), true),
            PyVal::List(l) => (l.len(), false),
            _ => (0, false),
        };
        if !oversized || count == 0 {
            let body = match value {
                PyVal::Str(s) if oversized => s,
                _ => raw.to_string(),
            };
            let label = if pointer.is_empty() { "/" } else { pointer };
            self.emit(pos, end, body, label.to_string(), false);
            return Ok(end);
        }
        let mut cursor = pos + 1;
        let mut run: Vec<Member> = Vec::new();
        for i in 0..count {
            let start = self.whitespace(cursor);
            let mut value_at = start;
            let mut name = i.to_string();
            if object {
                let (key, after) = self.decode(start)?;
                let PyVal::Str(key) = key else {
                    return Err(ChunkOrValue::Value);
                };
                name = key;
                value_at = self.whitespace(after) + 1;
            }
            let value_start = self.whitespace(value_at);
            let (_, member_end) = self.decode(value_start)?;
            cursor = self.whitespace(member_end) + 1;
            let tokens = self.budget.count(&self.text[start..member_end])?;
            let member = Member {
                start,
                value_start,
                end: member_end,
                name,
                tokens,
            };
            if tokens <= self.ceiling {
                run.push(member);
            } else {
                self.emit_run(&mut run, pointer, depth)?;
                let pointer = format!("{pointer}/{}", member.segment());
                self.visit(value_start, &pointer, depth + 1)?;
            }
        }
        self.emit_run(&mut run, pointer, depth)?;
        Ok(end)
    }
}

/// A Python `ValueError` that falls back to raw splitting, or an error that stops the file.
enum ChunkOrValue {
    Value,
    Chunk(ChunkError),
}

impl From<ChunkError> for ChunkOrValue {
    fn from(e: ChunkError) -> Self {
        match e {
            // The budget's own refusals are `ValueError`s too.
            ChunkError::Failed(_) => ChunkOrValue::Value,
            e => ChunkOrValue::Chunk(e),
        }
    }
}

pub fn chunk_json(
    file: &FileName,
    text: &str,
    o: &ChunkOptions,
    budget: &TokenBudget,
) -> Chunked<Vec<Draft>> {
    let mut split = JsonSplit {
        file,
        text,
        budget,
        floor: o.min_chunk_tokens,
        target: o.target_chunk_tokens,
        ceiling: packing_ceiling(o, budget),
        chunks: Vec::new(),
    };
    let serialized = match split.visit(0, "", 0) {
        Ok(end) => text[end..].chars().all(is_space),
        Err(ChunkOrValue::Value) => false,
        Err(ChunkOrValue::Chunk(e)) => return Err(e),
    };
    let chunks = if serialized {
        split.chunks
    } else {
        vec![Draft::new(
            text.to_string(),
            1,
            crate::text::source_lines(text).len(),
        )]
    };
    let mut bounded = bound_chunks(file, chunks, budget, serialized)?;
    for c in &mut bounded {
        c.source_read_only = true;
    }
    Ok(bounded)
}
