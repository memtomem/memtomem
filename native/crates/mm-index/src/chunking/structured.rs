//! `memtomem.chunking.structured`: JSON, YAML and TOML by top-level key.

use super::{ChunkOptions, Chunked, Draft};
use crate::text::pyval::{Dict, ParseError, PyVal, dumps_indent2, py_str};
use crate::text::{
    FileName, char_len, is_blank, is_space, json, lstrip, newlines, splitlines,
    splitlines_keepends, toml, yaml,
};
use std::collections::HashMap;

const TOKEN_CHAR_RATIO: usize = 3;
const MAX_DEPTH: usize = 50;

fn estimate(text: &str) -> usize {
    (char_len(text) / TOKEN_CHAR_RATIO).max(1)
}

fn draft(content: String, hierarchy: Vec<String>, start: usize, end: usize) -> Draft {
    Draft {
        heading_hierarchy: hierarchy,
        ..Draft::new(content, start, end)
    }
}

fn whole(file: &FileName, content: &str) -> Vec<Draft> {
    vec![draft(content.to_string(), vec![file.stem.clone()], 0, 0)]
}

pub fn chunk_file(file: &FileName, content: &str, o: &ChunkOptions) -> Chunked<Vec<Draft>> {
    // The suffix as written: `.JSON` reaches this chunker and then matches no parser.
    let parsed = match file.suffix.as_str() {
        ".json" => json::loads(content),
        ".yaml" | ".yml" => yaml::safe_load(content),
        ".toml" => toml::loads(content),
        _ => Err(ParseError::Invalid),
    };
    let data = match parsed {
        Ok(PyVal::Dict(d)) => d,
        Ok(_) | Err(ParseError::Invalid | ParseError::Raised) => return Ok(whole(file, content)),
        Err(e) => return Err(e.into()),
    };
    if o.recursive_structured {
        return recursive(file, data, o.max_chunk_tokens);
    }
    original(file, content, &data, o.max_chunk_tokens)
}

fn original(file: &FileName, content: &str, data: &Dict, max_tokens: usize) -> Chunked<Vec<Draft>> {
    let lines = splitlines_keepends(content);
    let mut numbers = Vec::with_capacity(lines.len());
    let mut line = 1;
    for l in &lines {
        numbers.push(line);
        line += newlines(l);
    }
    let keys = data
        .entries
        .iter()
        .map(|(k, _)| py_str(k))
        .collect::<Result<Vec<_>, _>>()?;
    let ranges = key_ranges(&file.suffix, &splitlines(content), &keys);
    let mut chunks = Vec::new();
    for (key, (_, value)) in keys.iter().zip(&data.entries) {
        let hierarchy = vec![file.stem.clone(), key.clone()];
        let (start, end) = ranges.get(key).copied().unwrap_or((0, 0));
        if start == 0 || end == 0 {
            chunks.push(draft(dumps_indent2(value)?, hierarchy, 0, 0));
            continue;
        }
        // Two keys on one line leave the first with `end == start - 1`: an empty section.
        let section: String = lines[start - 1..end].concat();
        let section = section.trim_end_matches('\n');
        if estimate(section) <= max_tokens {
            let (first, last) = (numbers[start - 1], numbers[end - 1]);
            chunks.push(draft(section.to_string(), hierarchy, first, last));
            continue;
        }
        let max_chars = max_tokens * TOKEN_CHAR_RATIO;
        let mut from = start - 1;
        let mut chars = 0;
        for i in start - 1..=end {
            let len = if i < end { char_len(lines[i]) } else { 0 };
            if i > from && (i == end || chars + len > max_chars) {
                let body = lines[from..i].concat();
                let body = body.trim_end_matches('\n').to_string();
                chunks.push(draft(
                    body,
                    hierarchy.clone(),
                    numbers[from],
                    numbers[i - 1],
                ));
                from = i;
                chars = 0;
            }
            chars += len;
        }
    }
    Ok(if chunks.is_empty() {
        whole(file, content)
    } else {
        chunks
    })
}

fn starts_key(line: &str, suffix: &str, key: &str) -> bool {
    let then = |rest: Option<&str>, c: char| rest.is_some_and(|r| lstrip(r).starts_with(c));
    match suffix {
        ".json" => {
            let quoted = |s: &str| {
                let rest = lstrip(s)
                    .strip_prefix('"')
                    .and_then(|s| s.strip_prefix(key));
                then(rest.and_then(|s| s.strip_prefix('"')), ':')
            };
            let first = line.chars().next();
            quoted(line)
                || first.is_some_and(|c| {
                    (c == '{' || c == ',' || is_space(c)) && quoted(&line[c.len_utf8()..])
                })
        }
        ".toml" => {
            line.strip_prefix('[')
                .and_then(|s| s.strip_prefix(key))
                .is_some_and(|s| s.starts_with(']'))
                || then(line.strip_prefix(key), '=')
        }
        _ => then(line.strip_prefix(key), ':'),
    }
}

/// 1-based inclusive line ranges; `(0, 0)` for a key no line starts with.
fn key_ranges(suffix: &str, lines: &[&str], keys: &[String]) -> HashMap<String, (usize, usize)> {
    let mut positions: Vec<(usize, &String)> = keys
        .iter()
        .map(|k| {
            (
                lines
                    .iter()
                    .position(|l| starts_key(l, suffix, k))
                    .map_or(0, |i| i + 1),
                k,
            )
        })
        .collect();
    positions.sort_by_key(|p| p.0);
    let mut out = HashMap::new();
    for (i, (start, key)) in positions.iter().enumerate() {
        let start = *start;
        let mut end = 0;
        if start > 0 {
            end = match positions.get(i + 1) {
                Some((next, _)) if *next > 0 => next - 1,
                _ => lines.len(),
            };
            while end > start && is_blank(lines[end - 1]) {
                end -= 1;
            }
        }
        out.insert((*key).clone(), (start, end));
    }
    out
}

fn recursive(file: &FileName, data: Dict, max_tokens: usize) -> Chunked<Vec<Draft>> {
    let mut chunks = Vec::new();
    for (k, v) in &data.entries {
        recurse(
            v,
            vec![file.stem.clone(), py_str(k)?],
            max_tokens,
            0,
            &mut chunks,
        )?;
    }
    if chunks.is_empty() {
        return Ok(whole(file, &dumps_indent2(&PyVal::Dict(data))?));
    }
    Ok(chunks)
}

fn recurse(
    value: &PyVal,
    hierarchy: Vec<String>,
    max_tokens: usize,
    depth: usize,
    chunks: &mut Vec<Draft>,
) -> Chunked<()> {
    let serialized = dumps_indent2(value)?;
    let child = |name: String| hierarchy.iter().cloned().chain([name]).collect::<Vec<_>>();
    if depth < MAX_DEPTH && estimate(&serialized) > max_tokens {
        match value {
            PyVal::Dict(d) if d.len() > 1 => {
                for (k, v) in &d.entries {
                    recurse(v, child(py_str(k)?), max_tokens, depth + 1, chunks)?;
                }
                return Ok(());
            }
            PyVal::List(items) if items.len() > 1 => {
                for (i, v) in items.iter().enumerate() {
                    recurse(v, child(format!("[{i}]")), max_tokens, depth + 1, chunks)?;
                }
                return Ok(());
            }
            _ => {}
        }
    }
    chunks.push(draft(serialized, hierarchy, 0, 0));
    Ok(())
}
