//! `memtomem.chunking.markdown`.

use super::frontmatter::{Flat, flat_yaml, get};
use super::{ChunkError, ChunkOptions, Chunked, Draft};
use crate::dates;
use crate::text::pyval::{self, ParseError, PyVal};
use crate::text::{
    self, FileName, char_len, is_blank, is_space, lstrip, newlines, rstrip, source_lines,
    source_lines_keepends, splitlines, strip,
};
use std::borrow::Cow;

/// Rough characters per token.
const TOKEN_CHAR_RATIO: usize = 4;

/// A fence marker line: its run, and whether nothing but whitespace follows it.
struct FenceMark<'l> {
    run: &'l str,
    bare: bool,
}

/// `^[ ]{0,3}(`{3,}|~{3,})(.*)$`.
fn fence_mark(line: &str) -> Option<FenceMark<'_>> {
    let body = line.trim_start_matches(' ');
    if line.len() - body.len() > 3 {
        return None;
    }
    let c = body.chars().next().filter(|c| *c == '`' || *c == '~')?;
    let rest = body.trim_start_matches(c);
    let run = &body[..body.len() - rest.len()];
    (run.len() >= 3).then(|| FenceMark {
        run,
        bare: is_blank(rest),
    })
}

fn closes(open: &FenceMark, line: &str) -> bool {
    fence_mark(line).is_some_and(|m| {
        m.bare && m.run.as_bytes()[0] == open.run.as_bytes()[0] && m.run.len() >= open.run.len()
    })
}

#[derive(Debug, Clone, PartialEq)]
pub struct FenceSpan {
    /// 0-based opener and last line.
    pub start: usize,
    pub end: usize,
    pub run: String,
    pub closed: bool,
}

pub fn fence_spans(lines: &[&str]) -> Vec<FenceSpan> {
    let mut spans = Vec::new();
    let mut i = 0;
    while i < lines.len() {
        let Some(open) = fence_mark(lines[i]) else {
            i += 1;
            continue;
        };
        let close = (i + 1..lines.len()).find(|&j| closes(&open, lines[j]));
        let end = close.unwrap_or(lines.len() - 1);
        spans.push(FenceSpan {
            start: i,
            end,
            run: open.run.into(),
            closed: close.is_some(),
        });
        i = end + 1;
    }
    spans
}

/// The run and 1-based opener line of the fence `text` ends inside.
pub fn unclosed_fence_opener(text: &str) -> Option<(String, usize)> {
    let last = fence_spans(&source_lines(text)).pop()?;
    (!last.closed).then(|| (last.run.clone(), last.start + 1))
}

/// The run of a fence an edit opens over the text after it (`fences_after_edit`).
pub fn fences_after_edit(before: &str, after: &str, tail_lines: usize) -> Option<String> {
    let (old_lines, new_lines) = (source_lines(before), source_lines(after));
    let (old, new) = (fence_spans(&old_lines), fence_spans(&new_lines));
    let covered = |i: i64| old.iter().any(|s| s.start as i64 <= i && i <= s.end as i64);
    if tail_lines > 0 {
        let shift = new_lines.len() as i64 - old_lines.len() as i64;
        let tail_start = new_lines.len().saturating_sub(tail_lines);
        for span in &new {
            let from = span.start.max(tail_start);
            for (i, line) in new_lines.iter().enumerate().take(span.end + 1).skip(from) {
                if !is_blank(line) && !covered(i as i64 - shift) {
                    return Some(span.run.clone());
                }
            }
        }
    }
    let open = |spans: &[FenceSpan]| spans.last().is_some_and(|s| !s.closed);
    if open(&new) && !open(&old) {
        new.last().map(|s| s.run.clone())
    } else {
        None
    }
}

/// Blank-line separated parts, each fence kept whole.
fn split_paragraphs(text: &str) -> Vec<&str> {
    let lines = source_lines_keepends(text);
    let mut starts = vec![0];
    for l in &lines {
        starts.push(starts[starts.len() - 1] + l.len());
    }
    let bare = |i: usize| lines[i].trim_end_matches('\n');
    // Line ranges of the parts, and the first line of the paragraph being read.
    let mut ranges = Vec::new();
    let mut open_at: Option<usize> = None;
    let mut i = 0;
    while i < lines.len() {
        let fence = fence_mark(bare(i));
        if fence.is_none() && !is_blank(lines[i]) {
            open_at.get_or_insert(i);
            i += 1;
            continue;
        }
        ranges.extend(open_at.take().map(|from| (from, i)));
        let mut end = i + 1;
        if let Some(open) = fence {
            let close = (i + 1..lines.len()).find(|&j| closes(&open, bare(j)));
            end = close.map_or(lines.len(), |j| j + 1);
            ranges.push((i, end));
        }
        i = end;
    }
    ranges.extend(open_at.map(|from| (from, lines.len())));
    let parts: Vec<&str> = ranges
        .into_iter()
        .map(|(a, b)| text[starts[a]..starts[b]].trim_matches('\n'))
        .filter(|p| !p.is_empty())
        .collect();
    if parts.is_empty() { vec![text] } else { parts }
}

/// `^[ \t]*\*\*[^*\n]+\*\*` at the start of a line.
fn is_bold_label(line: &str) -> bool {
    let body = line.trim_start_matches([' ', '\t']);
    let Some(rest) = body.strip_prefix("**") else {
        return false;
    };
    let inner = rest.trim_start_matches(|c| c != '*' && c != '\n');
    inner.len() < rest.len() && inner.starts_with("**")
}

fn split_on_bold_labels(text: &str) -> Vec<&str> {
    let mut positions = Vec::new();
    let mut at = 0;
    for line in source_lines_keepends(text) {
        if is_bold_label(line) {
            positions.push(at);
        }
        at += line.len();
    }
    if positions.len() < 2 {
        return vec![text];
    }
    let mut parts = Vec::new();
    let mut prev = 0;
    for pos in positions.into_iter().chain([text.len()]) {
        let segment = rstrip(&text[prev..pos]);
        if !segment.is_empty() {
            parts.push(segment);
        }
        prev = pos;
    }
    if parts.is_empty() { vec![text] } else { parts }
}

/// Byte spans of `(?<=[.!?])\s+`.
fn sentence_gaps(text: &str) -> Vec<(usize, usize)> {
    let mut gaps = Vec::new();
    let mut open: Option<usize> = None;
    let mut prev = '\0';
    for (i, c) in text.char_indices() {
        if is_space(c) {
            if matches!(prev, '.' | '!' | '?') {
                open = Some(i);
            }
        } else if let Some(from) = open.take() {
            gaps.push((from, i));
        }
        prev = c;
    }
    gaps.extend(open.map(|from| (from, text.len())));
    gaps
}

fn split_sentences(text: &str) -> Vec<&str> {
    let mut parts = Vec::new();
    let mut from = 0;
    for (a, b) in sentence_gaps(text) {
        parts.push(&text[from..a]);
        from = b;
    }
    parts.push(&text[from..]);
    parts
}

/// The part holds a fence, or is one pipe table.
fn is_atomic(text: &str) -> bool {
    let lines = source_lines(text);
    if lines.iter().any(|l| fence_mark(l).is_some()) {
        return true;
    }
    let mut any = false;
    lines.iter().filter(|l| !is_blank(l)).all(|l| {
        any = true;
        lstrip(l).starts_with('|')
    }) && any
}

/// A span of the section text, in bytes and in characters.
#[derive(Clone, Copy)]
struct Span {
    from: usize,
    to: usize,
    chars: usize,
}

fn span(text: &str, from: usize, to: usize) -> Span {
    Span {
        from,
        to,
        chars: char_len(&text[from..to]),
    }
}

fn locate_spans(text: &str, parts: &[&str]) -> Vec<Span> {
    let mut spans = Vec::new();
    let mut cursor = 0;
    for part in parts.iter().filter(|p| !p.is_empty()) {
        let Some(i) = text[cursor..].find(part) else {
            return vec![span(text, 0, text.len())];
        };
        let from = cursor + i;
        cursor = from + part.len();
        spans.push(span(text, from, cursor));
    }
    if spans.is_empty() {
        vec![span(text, 0, text.len())]
    } else {
        spans
    }
}

/// `_split_oversized_part`, offset into the section text.
fn split_oversized(text: &str, part: Span, max_chars: usize, out: &mut Vec<Span>) {
    let body = &text[part.from..part.to];
    if part.chars <= max_chars || is_atomic(body) {
        out.push(part);
        return;
    }
    let chars: Vec<(usize, char)> = body.char_indices().collect();
    let byte = |i: usize| chars.get(i).map_or(body.len(), |c| c.0);
    let boundaries: Vec<usize> = if source_lines(body).len() > 1 {
        (0..chars.len())
            .filter(|&i| chars[i].1 == '\n')
            .map(|i| i + 1)
            .collect()
    } else {
        sentence_gaps(body)
            .into_iter()
            .map(|(_, end)| chars.partition_point(|c| c.0 < end))
            .collect()
    };
    let before = out.len();
    let mut emit = |a: usize, b: usize| {
        if chars[a..b].iter().any(|c| !is_space(c.1)) {
            out.push(Span {
                from: part.from + byte(a),
                to: part.from + byte(b),
                chars: b - a,
            });
        }
    };
    let mut start = 0;
    while chars.len() - start > max_chars {
        let limit = start + max_chars;
        let i = boundaries.partition_point(|&b| b <= limit);
        let mut cut = if i > 0 && boundaries[i - 1] > start {
            boundaries[i - 1]
        } else {
            0
        };
        if cut == 0 {
            cut = limit;
            while cut > start && !is_space(chars[cut - 1].1) {
                cut -= 1;
            }
            if cut == start {
                cut = limit;
            }
        }
        emit(start, cut);
        start = cut;
    }
    emit(start, chars.len());
    if out.len() == before {
        out.push(part);
    }
}

/// `[[target|alias]]` becomes `alias`, `[[target]]` becomes `target`, within one line.
pub fn resolve_wikilinks(text: &str) -> Cow<'_, str> {
    if !text.contains("[[") {
        return Cow::Borrowed(text);
    }
    let b = text.as_bytes();
    let next = |from: usize, known: Option<usize>, stop: &dyn Fn(u8) -> bool| match known {
        Some(k) if k >= from => k,
        _ => (from..b.len()).find(|&i| stop(b[i])).unwrap_or(b.len()),
    };
    let (mut target_end, mut alias_end) = (None, None);
    let mut out = String::with_capacity(text.len());
    let mut copied = 0;
    let mut i = text.find("[[");
    while let Some(at) = i {
        let start = at + 2;
        let t = next(start, target_end, &|c| matches!(c, b']' | b'|' | b'\n'));
        target_end = Some(t);
        let mut found = None;
        if t > start {
            if b[t..].starts_with(b"]]") {
                found = Some((t + 2, &text[start..t]));
            } else if b.get(t) == Some(&b'|') {
                let a = next(t + 1, alias_end, &|c| matches!(c, b']' | b'\n'));
                alias_end = Some(a);
                if a > t + 1 && b[a..].starts_with(b"]]") {
                    found = Some((a + 2, &text[t + 1..a]));
                }
            }
        }
        let resume = match found {
            Some((end, shown)) => {
                out.push_str(&text[copied..at]);
                out.push_str(shown);
                copied = end;
                end
            }
            None => at + 1,
        };
        i = text[resume..].find("[[").map(|n| resume + n);
    }
    out.push_str(&text[copied..]);
    Cow::Owned(out)
}

/// The text between the delimiters, and where the match of the closing one ends.
fn front_matter(text: &str) -> Option<(&str, usize)> {
    let rest = text.strip_prefix("---\n")?;
    let close = rest.find("\n---")?;
    let end = 4 + close + 4;
    let end = if text[end..].starts_with('\n') {
        end + 1
    } else {
        end
    };
    Some((&rest[..close], end))
}

/// The frontmatter span at the head of the text whose wikilinks are resolved.
fn leading_frontmatter(resolved: &str) -> Option<&str> {
    let (_, end) = front_matter(resolved)?;
    if resolved[..end].ends_with('\n') {
        return Some(&resolved[..end]);
    }
    let rest = resolved[end..].trim_start_matches([' ', '\t']);
    let at = resolved.len() - rest.len();
    if rest.is_empty() {
        Some(resolved)
    } else {
        rest.starts_with('\n').then(|| &resolved[..at + 1])
    }
}

struct Section {
    hierarchy: Vec<String>,
    text: String,
    start_line: usize,
    end_line: usize,
    heading_levels: Vec<usize>,
}

/// `^(#{1,6})\s+(.+)$`: the level and the stripped heading text.
fn heading(line: &str) -> Option<(usize, &str)> {
    let rest = line.trim_start_matches('#');
    let level = line.len() - rest.len();
    if !(1..=6).contains(&level) {
        return None;
    }
    let mut chars = rest.chars();
    // One whitespace character for `\s+`, and one more character for `.+`.
    let ok = chars.next().is_some_and(is_space) && chars.next().is_some();
    ok.then(|| (level, strip(rest)))
}

fn split_by_headings(content: &str) -> Vec<Section> {
    let lines = source_lines(content);
    let mut ignored = vec![false; lines.len()];
    for s in fence_spans(&lines) {
        ignored[s.start..=s.end].fill(true);
    }
    // Wikilinks are resolved once more, as `_frontmatter_line_set` does: a link can open another.
    let again = resolve_wikilinks(content);
    if let Some(front) = leading_frontmatter(&again) {
        let n = source_lines(front).len().min(lines.len());
        ignored[..n].fill(true);
    }
    let mut sections = Vec::new();
    let mut hierarchy: Vec<(usize, String)> = Vec::new();
    let mut heading_levels = Vec::new();
    // First body line of the open section, and the line its range starts on.
    let (mut body, mut start_line) = (0, 1);
    for i in 0..=lines.len() {
        let found = match lines.get(i) {
            Some(line) if ignored[i] || heading(line).is_none() => continue,
            Some(line) => heading(line),
            None => None,
        };
        if i > body {
            sections.push(Section {
                hierarchy: hierarchy.iter().map(|h| h.1.clone()).collect(),
                text: lines[body..i].join("\n"),
                start_line,
                end_line: i,
                heading_levels: std::mem::take(&mut heading_levels),
            });
        }
        if let Some((level, title)) = found {
            heading_levels.push(level);
            hierarchy.retain(|h| h.0 < level);
            hierarchy.push((level, format!("{} {title}", "#".repeat(level))));
            body = i + 1;
            start_line = i + 1;
        }
    }
    if sections.is_empty() {
        sections.push(Section {
            hierarchy: Vec::new(),
            text: content.to_string(),
            start_line: 1,
            end_line: lines.len(),
            heading_levels: Vec::new(),
        });
    }
    sections
}

fn strip_quotes(s: &str) -> &str {
    s.trim_matches(['\'', '"'])
}

fn cleaned<S: AsRef<str>>(items: &[S]) -> Vec<String> {
    items
        .iter()
        .map(|t| strip(t.as_ref()))
        .filter(|t| !t.is_empty())
        .map(String::from)
        .collect()
}

fn parse_tags_value(value: &str, trailing: &[&str]) -> Chunked<Vec<String>> {
    let json = match text::json::loads(value) {
        Ok(PyVal::List(items)) => Some(items),
        Ok(_) | Err(ParseError::Invalid) => None,
        Err(e) => return Err(e.into()),
    };
    if let Some(items) = &json {
        let strings: Option<Vec<&str>> = items
            .iter()
            .map(|i| match i {
                PyVal::Str(s) => Some(s.as_str()),
                _ => None,
            })
            .collect();
        if let Some(strings) = strings {
            return Ok(cleaned(&strings));
        }
    }
    let mut doc = format!("tags: {value}\n");
    if is_blank(value) {
        let mut items = Vec::new();
        for line in trailing {
            let s = strip(line);
            if s.starts_with("- ") {
                items.push(format!("  {s}"));
            } else if !s.is_empty() && !s.starts_with('#') {
                break;
            }
        }
        doc.push_str(&items.join("\n"));
    }
    if let Some(parsed) = flat_yaml(&doc)? {
        return Ok(match get(&parsed, "tags") {
            Some(Flat::List(items)) => cleaned(items),
            Some(Flat::Scalar(s)) => cleaned(&[s]),
            _ => Vec::new(),
        });
    }
    let value = strip(value);
    if value.len() >= 2 && value.starts_with('[') && value.ends_with(']') {
        if let Some(items) = json {
            let items = items
                .iter()
                .map(pyval::py_str)
                .collect::<Result<Vec<_>, _>>()?;
            return Ok(cleaned(&items));
        }
        return Ok(value[1..value.len() - 1]
            .split(',')
            .map(strip)
            .filter(|t| !t.is_empty())
            .map(|t| strip_quotes(t).to_string())
            .collect());
    }
    if !value.is_empty() {
        return Ok(vec![strip_quotes(value).to_string()]);
    }
    let mut tags = Vec::new();
    for raw in trailing {
        let s = strip(raw);
        if let Some(item) = s.strip_prefix("- ") {
            tags.push(strip_quotes(strip(item)).to_string());
        } else if !s.is_empty() && !s.starts_with('#') {
            break;
        }
    }
    Ok(tags)
}

struct FileFacts {
    tags: Vec<String>,
    valid_from: Option<i64>,
    valid_to: Option<i64>,
}

fn upper_bound(value: &str) -> Chunked<Option<i64>> {
    if dates::validity_upper_overflows(value) {
        return Err(ChunkError::Failed("date value out of range".into()));
    }
    Ok(dates::validity_bound(value, true))
}

/// Tags and validity window from the frontmatter of the text as read, links unresolved.
fn file_facts(content: &str) -> Chunked<FileFacts> {
    let mut facts = FileFacts {
        tags: Vec::new(),
        valid_from: None,
        valid_to: None,
    };
    let Some((front, _)) = front_matter(content) else {
        return Ok(facts);
    };
    if let Some(parsed) = flat_yaml(front)? {
        facts.tags = match get(&parsed, "tags") {
            Some(Flat::List(items)) => cleaned(items),
            Some(Flat::Scalar(s)) => cleaned(&[s]),
            _ => Vec::new(),
        };
        if let Some(Flat::Scalar(s)) = get(&parsed, "valid_from") {
            facts.valid_from = dates::validity_bound(s, false);
        }
        if let Some(Flat::Scalar(s)) = get(&parsed, "valid_to") {
            facts.valid_to = upper_bound(s)?;
        }
        return Ok(facts);
    }
    let lines = splitlines(front);
    if let Some(i) = lines.iter().position(|l| l.starts_with("tags:")) {
        facts.tags = parse_tags_value(&strip(lines[i])[5..], &lines[i + 1..])?;
    }
    let last = |key: &str| {
        let line = lines.iter().rev().find(|l| l.starts_with(key))?;
        Some(strip_quotes(strip(&strip(line)[key.len()..])))
    };
    facts.valid_from = last("valid_from:").and_then(|v| dates::validity_bound(v, false));
    if let Some(v) = last("valid_to:") {
        facts.valid_to = upper_bound(v)?;
    }
    Ok(facts)
}

/// The blockquote group that opens a section: its inner lines, and the line after it.
fn leading_blockquote<'l>(lines: &[&'l str]) -> Option<(Vec<&'l str>, usize)> {
    let mut i = lines.iter().position(|l| !is_blank(l))?;
    if !lstrip(lines[i]).starts_with('>') {
        return None;
    }
    let mut inner = Vec::new();
    while i < lines.len() {
        let s = lstrip(lines[i]);
        if s.is_empty() {
            break;
        }
        inner.push(match s.strip_prefix('>') {
            Some(rest) => rest.strip_prefix(' ').unwrap_or(rest),
            None => s,
        });
        i += 1;
    }
    Some((inner, i))
}

/// Tags from the leading blockquote, the text after it, and how many lines were dropped.
fn section_tags(text: &str) -> Chunked<Option<(Vec<String>, String, usize)>> {
    let lines = source_lines(text);
    let Some((inner, end)) = leading_blockquote(&lines) else {
        return Ok(None);
    };
    let Some(i) = inner.iter().position(|l| strip(l).starts_with("tags:")) else {
        return Ok(None);
    };
    let tags = parse_tags_value(&strip(inner[i])[5..], &inner[i + 1..])?;
    if tags.is_empty() {
        return Ok(None);
    }
    let rest = (end..lines.len())
        .find(|&i| !is_blank(lines[i]))
        .unwrap_or(lines.len());
    Ok(Some((tags, lines[rest..].join("\n"), rest)))
}

fn section_created_at(text: &str) -> Chunked<Option<i64>> {
    let lines = source_lines(text);
    let Some((inner, _)) = leading_blockquote(&lines) else {
        return Ok(None);
    };
    for line in inner {
        if let Some(value) = strip(line).strip_prefix("created:") {
            return dates::iso_to_utc_micros(strip(value))
                .map_err(|e| ChunkError::Unsupported(e.into()));
        }
    }
    Ok(None)
}

struct Piece {
    text: String,
    start_line: usize,
    end_line: usize,
    line_map: Vec<i64>,
    overlap_before: usize,
}

/// `_split_section`.
fn split_section(
    text: &str,
    section_start: usize,
    body_offset: usize,
    o: &ChunkOptions,
) -> Vec<Piece> {
    let max_chars = o.max_chunk_tokens * TOKEN_CHAR_RATIO;
    let overlap_chars = o.chunk_overlap_tokens * TOKEN_CHAR_RATIO;
    let mut parts = if char_len(text) / TOKEN_CHAR_RATIO >= o.paragraph_split_threshold {
        split_paragraphs(text)
    } else {
        vec![text]
    };
    if parts.len() == 1 && char_len(parts[0]) > max_chars {
        let bold = split_on_bold_labels(text);
        if bold.len() > 1 {
            parts = bold;
        }
    }
    if parts.len() == 1 && char_len(parts[0]) > max_chars && !is_atomic(parts[0]) {
        parts = split_sentences(text);
    }
    let located = locate_spans(text, &parts);
    let mut pieces = Vec::new();
    for part in &located {
        if located.len() == 1 || text[part.from..part.to].contains('\n') {
            split_oversized(text, *part, max_chars, &mut pieces);
        } else {
            pieces.push(*part);
        }
    }

    let breaks: Vec<usize> = text.match_indices('\n').map(|m| m.0).collect();
    let line_of = |pos: usize| section_start + body_offset + breaks.partition_point(|b| *b < pos);
    let own_lines = |s: &Span| {
        let first = line_of(s.from) as i64;
        first..first + newlines(&text[s.from..s.to]) as i64 + 1
    };
    let record = |current: &str, map: &[i64], from: usize, to: usize, borrowed: usize, n: usize| {
        let source = &text[from..to];
        let trimmed_start = from + source.len() - lstrip(source).len();
        let trimmed_end = from + rstrip(source).len();
        // The last character starts on the same line as its last byte.
        let last = trimmed_start.max(trimmed_end.saturating_sub(1));
        let stripped = strip(current);
        let lead = &current[..current.len() - lstrip(current).len()];
        let skip = newlines(lead);
        let keep = (skip + newlines(stripped) + 1).min(map.len());
        Piece {
            text: stripped.to_string(),
            start_line: if n == 0 {
                section_start
            } else {
                line_of(trimmed_start)
            },
            end_line: line_of(last),
            line_map: map[skip.min(keep)..keep].to_vec(),
            overlap_before: borrowed
                .min(char_len(rstrip(current)))
                .saturating_sub(char_len(lead)),
        }
    };

    let mut result: Vec<Piece> = Vec::new();
    let mut current = String::new();
    let mut current_chars = 0;
    let mut map: Vec<i64> = Vec::new();
    let (mut from, mut to, mut borrowed) = (0, 0, 0);
    for part in &pieces {
        let body = &text[part.from..part.to];
        if current.is_empty() {
            current.push_str(body);
            current_chars = part.chars;
            map = own_lines(part).collect();
            (from, to) = (part.from, part.to);
            continue;
        }
        let separator = &text[to..part.from.max(to)];
        let added = char_len(separator) + part.chars;
        if current_chars + added > max_chars {
            result.push(record(&current, &map, from, to, borrowed, result.len()));
            if overlap_chars > 0 {
                let overlap = text::char_suffix(&current, overlap_chars);
                borrowed = char_len(overlap);
                let first = newlines(&current[..current.len() - overlap.len()]);
                map = map
                    .get(first..)
                    .unwrap_or_default()
                    .iter()
                    .map(|n| -n.abs())
                    .collect();
                map.push(0);
                map.extend(own_lines(part));
                current = format!("{overlap}\n\n{body}");
                current_chars = borrowed + 2 + part.chars;
            } else {
                borrowed = 0;
                current = body.to_string();
                current_chars = part.chars;
                map = own_lines(part).collect();
            }
            (from, to) = (part.from, part.to);
        } else {
            let last = line_of(to) as i64;
            let n = (newlines(separator) + newlines(body)) as i64;
            current.push_str(separator);
            current.push_str(body);
            current_chars += added;
            map.extend(last + 1..last + 1 + n);
            to = part.to;
        }
    }
    if !is_blank(&current) {
        result.push(record(&current, &map, from, to, borrowed, result.len()));
    }
    result
}

/// The scopes still open at `level`: everything shallower.
fn close_scopes<T>(scopes: &mut Vec<(usize, T)>, level: usize) {
    while scopes.last().is_some_and(|s| s.0 >= level) {
        scopes.pop();
    }
}

pub fn chunk_file(file: &FileName, raw: &str, o: &ChunkOptions) -> Chunked<Vec<Draft>> {
    let facts = file_facts(raw)?;
    let content = resolve_wikilinks(raw);
    let sections = split_by_headings(&content);

    let mut file_context = file.name.clone();
    let mut unique: Vec<&str> = Vec::new();
    let mut seen = std::collections::HashSet::new();
    for h in sections.iter().flat_map(|s| &s.hierarchy) {
        if seen.insert(h.as_str()) {
            unique.push(h);
        }
    }
    if !unique.is_empty() {
        file_context.push_str(" > ");
        file_context.push_str(&unique.join(" | "));
    }

    let mut chunks = Vec::new();
    let mut scope_tags: Vec<(usize, Vec<String>)> = Vec::new();
    let mut scope_created: Vec<(usize, i64)> = Vec::new();
    for section in &sections {
        for &level in &section.heading_levels {
            close_scopes(&mut scope_tags, level);
            close_scopes(&mut scope_created, level);
        }
        let raw_text = section.text.as_str();
        let text = strip(raw_text);
        if text.is_empty() {
            continue;
        }
        let leading = newlines(&raw_text[..raw_text.len() - lstrip(raw_text).len()]);
        let created = section_created_at(text)?;
        let (own_tags, text, quoted) = match section_tags(text)? {
            Some(found) => found,
            None => (Vec::new(), text.to_string(), 0),
        };
        let mut tags: Vec<String> = facts.tags.clone();
        tags.extend(own_tags.iter().cloned());
        tags.extend(scope_tags.iter().flat_map(|s| s.1.iter().cloned()));
        tags.sort();
        tags.dedup();
        let entry_created_at = created.or(scope_created.last().map(|s| s.1));
        if let Some(&level) = section.heading_levels.last() {
            if !own_tags.is_empty() {
                scope_tags.push((level, own_tags));
            }
            if let Some(created) = created {
                scope_created.push((level, created));
            }
        }
        if is_blank(&text) {
            continue;
        }
        let depth = section.hierarchy.len();
        let base = Draft {
            chunk_type: "markdown_section",
            heading_hierarchy: section.hierarchy.clone(),
            tags,
            parent_context: if depth >= 2 {
                section.hierarchy[depth - 2].clone()
            } else {
                String::new()
            },
            file_context: file_context.clone(),
            valid_from_unix: facts.valid_from,
            valid_to_unix: facts.valid_to,
            entry_created_at,
            ..Draft::new(String::new(), section.start_line, section.end_line)
        };
        let body_offset = usize::from(depth > 0) + leading + quoted;
        if char_len(&text) / TOKEN_CHAR_RATIO <= o.max_chunk_tokens {
            let first = (section.start_line + body_offset) as i64;
            let mut c = base.with_content(text);
            c.line_map = Some((first..first + newlines(&c.content) as i64 + 1).collect());
            chunks.push(c);
            continue;
        }
        if o.max_chunk_tokens == 0 {
            return Err(ChunkError::Unsupported("max_chunk_tokens = 0".into()));
        }
        for piece in split_section(&text, section.start_line, body_offset, o) {
            let mut c = base.with_content(piece.text);
            c.start_line = piece.start_line as i64;
            c.end_line = piece.end_line as i64;
            c.line_map = Some(piece.line_map);
            c.overlap_before = piece.overlap_before as i64;
            chunks.push(c);
        }
    }
    Ok(chunks)
}
