//! `memtomem.indexing.redaction_exemption`: the frontmatter line `redaction: documents-patterns`.
//! Only the literal, top-level, column-zero spelling declares; everything else declares nothing.

use crate::text::pyval::ParseError;
use crate::text::yaml::{self, Event, EventKind, NodeValue, Style};

pub const DOCUMENTS_PATTERNS: &str = "documents-patterns";
const KEY: &str = "redaction";

/// The block closes at the first line starting with `---`, which must hold nothing else.
fn frontmatter_block(text: &str) -> Option<String> {
    let body = text.strip_prefix("---\n")?;
    let mut lines = Vec::new();
    for line in body.split('\n') {
        if line.starts_with("---") {
            return (line.trim_end_matches([' ', '\t']) == "---").then(|| lines.join("\n"));
        }
        lines.push(line);
    }
    None
}

fn is_bare(event: &Event, literal: &str) -> bool {
    matches!(
        &event.kind,
        EventKind::Scalar { anchor: None, tag: None, value, style: Style::Plain, .. }
            if value == literal
    )
}

/// How many top-level keys the composed document calls `redaction`, or `None` if it is not one
/// valid mapping.
fn semantic_count(block: &str) -> Result<Option<usize>, ParseError> {
    let (graph, roots) = match yaml::compose_all(block) {
        Ok(found) => found,
        Err(ParseError::Invalid) => return Ok(None),
        Err(e) => return Err(e),
    };
    let &[root] = roots.as_slice() else {
        return Ok(None);
    };
    let NodeValue::Mapping(items) = &graph.nodes[root].value else {
        return Ok(None);
    };
    let named = items.iter().filter(|(k, _)| {
        matches!(&graph.nodes[*k].value, NodeValue::Scalar { value, .. } if &**value == KEY)
    });
    Ok(Some(named.count()))
}

/// The value event (`None` for a collection) and key end of each top-level `redaction` key.
fn declarations(events: &[Event]) -> Option<Vec<(Option<&Event>, usize)>> {
    let mut stream = events.iter();
    loop {
        match stream.next()?.kind {
            EventKind::Scalar { .. } | EventKind::Alias(_) | EventKind::SequenceStart { .. } => {
                return None;
            }
            EventKind::MappingStart { .. } => break,
            _ => {}
        }
    }
    let mut found = Vec::new();
    let mut depth = 1;
    let mut expect_key = true;
    let mut collection_is_value = false;
    let mut pending = None;
    for event in stream {
        match event.kind {
            EventKind::MappingStart { .. } | EventKind::SequenceStart { .. } => {
                depth += 1;
                if depth == 2 {
                    collection_is_value = !expect_key;
                    if collection_is_value && let Some(end) = pending.take() {
                        found.push((None, end));
                    }
                }
            }
            EventKind::MappingEnd | EventKind::SequenceEnd => {
                depth -= 1;
                if depth == 0 {
                    break;
                }
                if depth == 1 {
                    expect_key = collection_is_value;
                }
            }
            EventKind::Scalar { .. } | EventKind::Alias(_) if depth == 1 => {
                if expect_key {
                    pending =
                        (is_bare(event, KEY) && event.start.column == 0).then_some(event.end.index);
                } else if let Some(end) = pending.take() {
                    found.push((Some(event), end));
                }
                expect_key = !expect_key;
            }
            _ => {}
        }
    }
    Some(found)
}

/// Whether the file declares the exemption. `suffix` is the lowercase file suffix.
pub fn declares(suffix: &str, content: &str) -> Result<bool, ParseError> {
    if !matches!(suffix, ".md" | ".markdown") {
        return Ok(false);
    }
    let Some(block) = frontmatter_block(content) else {
        return Ok(false);
    };
    // Only the literal spelling grants the exemption, so a block without it declares nothing.
    if !block.contains(KEY) {
        return Ok(false);
    }
    let Some(count) = semantic_count(&block)? else {
        return Ok(false);
    };
    let events = match yaml::parse_events(&block) {
        Ok(events) => events,
        Err(ParseError::Invalid) => return Ok(false),
        Err(e) => return Err(e),
    };
    let Some(found) = declarations(&events) else {
        return Ok(false);
    };
    let &[(Some(value), key_end)] = found.as_slice() else {
        return Ok(false);
    };
    if count > 1 || !is_bare(value, DOCUMENTS_PATTERNS) {
        return Ok(false);
    }
    let between: String = block
        .chars()
        .skip(key_end)
        .take(value.start.index.saturating_sub(key_end))
        .collect();
    Ok(between
        .strip_prefix(':')
        .is_some_and(|s| s.chars().all(|c| c == ' ' || c == '\t')))
}
