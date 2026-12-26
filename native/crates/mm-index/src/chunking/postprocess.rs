//! The merging, overlap and source-span steps of `IndexEngine.chunk_content`.

use super::Draft;
use crate::text::{char_len, char_prefix, char_suffix, newlines, sha256_hex, splitlines};
use std::collections::{HashMap, HashSet};

/// Four characters per token, two where Hangul dominates.
fn estimate(text: &str) -> usize {
    let (mut chars, mut hangul) = (0usize, 0usize);
    for c in text.chars() {
        chars += 1;
        hangul += usize::from(('\u{ac00}'..='\u{d7a3}').contains(&c));
    }
    let ratio = if hangul as f64 > chars as f64 * 0.3 {
        2
    } else {
        4
    };
    (chars / ratio).max(1)
}

/// The level of a Markdown-style heading, else 0.
fn heading_level(heading: &str) -> usize {
    let s = crate::text::lstrip(heading);
    let rest = s.trim_start_matches('#');
    let level = s.len() - rest.len();
    if (1..=6).contains(&level) && rest.starts_with(' ') {
        level
    } else {
        0
    }
}

fn can_merge(a: &Draft, b: &Draft, short: bool) -> bool {
    let (ch, nh) = (&a.heading_hierarchy, &b.heading_hierarchy);
    if ch == nh || ch.is_empty() {
        return true;
    }
    if ch.len() >= 2 && nh.len() >= 2 && ch[..ch.len() - 1] == nh[..nh.len() - 1] {
        return true;
    }
    if ch.starts_with(nh) || nh.starts_with(ch) {
        return true;
    }
    if short && !nh.is_empty() {
        if ch[0] == nh[0] {
            return true;
        }
        let (cur, next) = (heading_level(&ch[0]), heading_level(&nh[0]));
        return cur > 0 && next > 0 && cur > next;
    }
    false
}

fn merged_hierarchy(ch: &[String], nh: &[String]) -> Vec<String> {
    if ch == nh || ch.is_empty() {
        return nh.to_vec();
    }
    let common = ch.iter().zip(nh).take_while(|(a, b)| a == b).count();
    if common > 0 {
        ch[..common].to_vec()
    } else {
        nh.to_vec()
    }
}

fn merge_pair(a: &Draft, b: &Draft) -> Draft {
    let hierarchy = merged_hierarchy(&a.heading_hierarchy, &b.heading_hierarchy);
    let mut content = String::with_capacity(a.content.len() + b.content.len() + 64);
    let mut line_map = Vec::new();
    for (i, part) in [a, b].into_iter().enumerate() {
        if i == 1 {
            content.push_str("\n\n");
            line_map.push(0);
        }
        let dropped = part
            .heading_hierarchy
            .get(hierarchy.len()..)
            .unwrap_or_default();
        if !dropped.is_empty() {
            let labels = dropped.join("\n");
            line_map.extend(std::iter::repeat_n(0, newlines(&labels) + 2));
            content.push_str(&labels);
            content.push_str("\n\n");
        }
        content.push_str(&part.content);
        line_map.extend(part.source_line_map());
    }
    let mut merged = a.with_content(content);
    merged.line_map = Some(line_map);
    merged.heading_hierarchy = hierarchy;
    merged.end_line = b.end_line;
    // Python joins two sets here, in an order that changes from run to run.
    merged.tags.extend(b.tags.iter().cloned());
    merged.tags.sort();
    merged.tags.dedup();
    merged.entry_created_at = match (a.entry_created_at, b.entry_created_at) {
        (Some(x), Some(y)) => Some(x.min(y)),
        (x, y) => x.or(y),
    };
    merged
}

pub fn merge_short_chunks(
    chunks: Vec<Draft>,
    min_tokens: usize,
    max_tokens: usize,
    target_tokens: usize,
) -> Vec<Draft> {
    if min_tokens == 0 || chunks.len() <= 1 {
        return chunks;
    }
    let max_tokens = if max_tokens <= min_tokens {
        (min_tokens * 4).max(512)
    } else {
        max_tokens
    };

    let mut out: Vec<Draft> = Vec::new();
    let mut rest = chunks.into_iter().peekable();
    while let Some(mut c) = rest.next() {
        let mut tokens = estimate(&c.content);
        while tokens < min_tokens {
            let Some(next) = rest.next_if(|n| {
                let n_tokens = estimate(&n.content);
                can_merge(&c, n, true) && (tokens + n_tokens < max_tokens || n_tokens > max_tokens)
            }) else {
                break;
            };
            c = merge_pair(&c, &next);
            tokens = estimate(&c.content);
        }
        out.push(c);
    }

    if target_tokens > min_tokens && out.len() > 1 {
        let mut rest = std::mem::take(&mut out).into_iter().peekable();
        while let Some(mut c) = rest.next() {
            let mut tokens = estimate(&c.content);
            while tokens < target_tokens {
                let Some(next) = rest.next_if(|n| {
                    can_merge(&c, n, false) && tokens + estimate(&n.content) < max_tokens
                }) else {
                    break;
                };
                c = merge_pair(&c, &next);
                tokens = estimate(&c.content);
            }
            out.push(c);
        }
    }

    if let [.., prev, last] = out.as_slice() {
        let (prev_tokens, last_tokens) = (estimate(&prev.content), estimate(&last.content));
        if last_tokens < min_tokens
            && (prev_tokens + last_tokens < max_tokens || prev_tokens > max_tokens)
            && can_merge(prev, last, true)
        {
            let merged = merge_pair(prev, last);
            out.truncate(out.len() - 2);
            out.push(merged);
        }
    }
    out
}

pub fn add_overlap(chunks: Vec<Draft>, overlap_tokens: usize) -> Vec<Draft> {
    if overlap_tokens == 0 || chunks.len() <= 1 {
        return chunks;
    }
    let overlap_chars = (overlap_tokens * 3).min(5000);
    let borrowed = |map: &[i64]| map.iter().map(|n| -n.abs()).collect::<Vec<_>>();
    let mut out = Vec::with_capacity(chunks.len());
    for (i, c) in chunks.iter().enumerate() {
        let mut content = String::new();
        let mut map = Vec::new();
        let (mut before, mut after) = (0, 0);
        if i > 0 {
            let prev = &chunks[i - 1];
            let prefix = char_suffix(&prev.content, overlap_chars);
            before = char_len(prefix);
            let first = newlines(&prev.content[..prev.content.len() - prefix.len()]);
            map = borrowed(prev.source_line_map().get(first..).unwrap_or_default());
            if !prefix.is_empty() {
                content.push_str(prefix);
                content.push('\n');
            }
        }
        content.push_str(&c.content);
        map.extend(c.source_line_map());
        if let Some(next) = chunks.get(i + 1) {
            let suffix = char_prefix(&next.content, overlap_chars);
            after = char_len(suffix);
            let next_map = next.source_line_map();
            map.extend(borrowed(
                &next_map[..(newlines(suffix) + 1).min(next_map.len())],
            ));
            if !suffix.is_empty() {
                content.push('\n');
                content.push_str(suffix);
            }
        }
        if before == 0 && after == 0 {
            out.push(c.clone());
            continue;
        }
        let mut wide = c.with_content(content);
        wide.line_map = Some(map);
        wide.overlap_before = before as i64;
        wide.overlap_after = after as i64;
        out.push(wide);
    }
    out
}

/// Marks the chunks whose lines cannot be rewritten, and hashes the spans of the others.
pub fn bind_source_spans(chunks: &mut [Draft], original: &str, read_only_root: bool) {
    let lines = splitlines(original);
    let mut lf: Vec<&str> = original.split('\n').collect();
    if original.ends_with('\n') {
        lf.pop();
    }
    // `"".split("\n")` is one empty line, `"".splitlines()` is none.
    let incompatible = lines != lf;
    let mut ranges: Vec<(i64, i64, usize)> = chunks
        .iter()
        .enumerate()
        .filter(|(_, c)| 1 <= c.start_line && c.start_line <= c.end_line)
        .map(|(i, c)| (c.start_line, c.end_line, i))
        .collect();
    ranges.sort_unstable();
    let mut shared = HashSet::new();
    let mut furthest: Option<(i64, usize)> = None;
    for (start, end, i) in ranges {
        if let Some((last, j)) = furthest
            && start <= last
        {
            shared.extend([i, j]);
        }
        if furthest.is_none_or(|f| end > f.0) {
            furthest = Some((end, i));
        }
    }
    let mut hashes: HashMap<(i64, i64), Option<String>> = HashMap::new();
    for (i, c) in chunks.iter_mut().enumerate() {
        c.source_read_only |= shared.contains(&i) || incompatible || read_only_root;
        c.source_span_hash = if c.source_read_only {
            None
        } else {
            let (start, end) = (c.start_line, c.end_line);
            hashes
                .entry((start, end))
                .or_insert_with(|| {
                    (1 <= start && start <= end && end <= lines.len() as i64).then(|| {
                        sha256_hex(
                            lines[start as usize - 1..end as usize]
                                .join("\n")
                                .as_bytes(),
                        )
                    })
                })
                .clone()
        };
    }
}

/// Keeps the first chunk of each `(content_hash, start_line)`, the key rows are unique on.
pub fn drop_storage_key_copies(chunks: Vec<Draft>) -> Vec<Draft> {
    let mut seen = HashSet::new();
    chunks
        .into_iter()
        .filter(|c| seen.insert((c.content_hash.clone(), c.start_line)))
        .collect()
}
