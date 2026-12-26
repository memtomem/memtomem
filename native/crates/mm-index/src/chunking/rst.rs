//! `memtomem.chunking.restructured_text`.

use super::Draft;
use crate::text::{FileName, char_len, is_blank, lstrip, newlines, source_lines, strip};

/// `^([=\-~^"'+#*:.`_!])\1+$`: the adornment character.
fn adornment(line: &str) -> Option<char> {
    let c = line
        .chars()
        .next()
        .filter(|c| "=-~^\"'+#*:.`_!".contains(*c))?;
    (line.len() > 1 && line.chars().all(|d| d == c)).then_some(c)
}

struct Header<'l> {
    start: usize,
    title: &'l str,
    depth: usize,
    overline: bool,
}

struct Section {
    hierarchy: Vec<String>,
    text: String,
    line_map: Vec<i64>,
    start_line: usize,
    end_line: usize,
}

fn lines_map(from: usize, to: usize) -> impl Iterator<Item = i64> {
    (from..to).map(|n| n as i64)
}

fn sections(content: &str) -> Vec<Section> {
    let lines = source_lines(content);
    let mut levels: Vec<(char, bool)> = Vec::new();
    let mut headers: Vec<Header> = Vec::new();
    for i in 1..lines.len() {
        let Some(c) = adornment(lines[i]) else {
            continue;
        };
        let title = strip(lines[i - 1]);
        if title.is_empty() || lines[i].len() < char_len(title) {
            continue;
        }
        let overline = i >= 2 && adornment(lines[i - 2]) == Some(c);
        let depth = levels
            .iter()
            .position(|k| *k == (c, overline))
            .unwrap_or_else(|| {
                levels.push((c, overline));
                levels.len() - 1
            });
        headers.push(Header {
            start: i - 1 - usize::from(overline),
            title,
            depth,
            overline,
        });
    }
    let Some(first) = headers.first() else {
        return vec![Section {
            hierarchy: Vec::new(),
            text: content.to_string(),
            line_map: lines_map(1, newlines(content) + 2).collect(),
            start_line: 1,
            end_line: lines.len(),
        }];
    };
    let mut out = Vec::new();
    let before = lines[..first.start].join("\n");
    if !is_blank(&before) {
        out.push(Section {
            hierarchy: Vec::new(),
            text: before,
            line_map: lines_map(1, first.start + 1).collect(),
            start_line: 1,
            end_line: first.start,
        });
    }
    let mut hierarchy: Vec<(usize, &str)> = Vec::new();
    for (i, h) in headers.iter().enumerate() {
        hierarchy.retain(|p| p.0 < h.depth);
        hierarchy.push((h.depth, h.title));
        let title_at = h.start + usize::from(h.overline);
        let from = title_at + 2;
        let to = headers.get(i + 1).map_or(lines.len(), |n| n.start);
        let body = lines.get(from..to).unwrap_or_default().join("\n");
        let mut line_map = vec![title_at as i64 + 1];
        let mut text = h.title.to_string();
        if !is_blank(&body) {
            text.push('\n');
            text.push_str(&body);
            line_map.extend(lines_map(from + 1, to + 1));
        }
        out.push(Section {
            hierarchy: hierarchy.iter().map(|p| p.1.to_string()).collect(),
            text,
            line_map,
            start_line: h.start + 1,
            end_line: to,
        });
    }
    out
}

pub fn chunk_file(file: &FileName, content: &str) -> Vec<Draft> {
    let sections = sections(content);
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
    for s in &sections {
        let text = strip(&s.text);
        if text.is_empty() {
            continue;
        }
        let lead = newlines(&s.text[..s.text.len() - lstrip(&s.text).len()]);
        let end = (lead + newlines(text) + 1).min(s.line_map.len());
        let depth = s.hierarchy.len();
        let parent = if depth >= 2 {
            s.hierarchy[depth - 2].clone()
        } else {
            String::new()
        };
        chunks.push(Draft {
            line_map: Some(s.line_map[lead.min(end)..end].to_vec()),
            heading_hierarchy: s.hierarchy.clone(),
            chunk_type: "rst_section",
            parent_context: parent,
            file_context: file_context.clone(),
            ..Draft::new(text.to_string(), s.start_line, s.end_line)
        });
    }
    chunks
}
