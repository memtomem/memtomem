//! Whether `pathspec.GitIgnoreSpec` accepts a pattern.

use crate::error::{CoreError, Result};
use crate::py;

/// The message of the `GitIgnorePatternError` that `GitIgnoreSpec.from_lines([pattern])` raises,
/// or `None` when it raises none.
pub(crate) fn gitignore_error(pattern: &str) -> Result<Option<String>> {
    let text = if pattern.ends_with("\\ ") {
        pattern
    } else {
        py::rstrip(pattern)
    };
    if text.is_empty() || text.starts_with('#') || text == "/" {
        return Ok(None);
    }
    let text = text.strip_prefix('!').unwrap_or(text);
    let invalid = Ok(Some(format!(
        "Invalid git pattern: {}",
        py::repr_str(pattern)
    )));
    if text.is_empty() {
        return invalid;
    }
    let mut reversed_range = false;
    for segment in text.split('/') {
        match segment_state(segment) {
            Segment::Fine => {}
            Segment::ReversedRange => reversed_range = true,
            // Git, and `pathspec` with it, drops a pattern with an unclosed bracket.
            Segment::Unclosed => return Ok(None),
            Segment::DanglingEscape => return invalid,
        }
    }
    if reversed_range {
        // Python stops at `re.error`, whose text has a position in the generated expression.
        return Err(CoreError::unsupported(
            "a glob with a reversed character range",
        ));
    }
    Ok(None)
}

enum Segment {
    Fine,
    ReversedRange,
    Unclosed,
    DanglingEscape,
}

fn segment_state(segment: &str) -> Segment {
    let chars: Vec<char> = segment.chars().collect();
    let mut state = Segment::Fine;
    let mut at = 0;
    while at < chars.len() {
        let c = chars[at];
        at += 1;
        match c {
            '\\' if at == chars.len() => return Segment::DanglingEscape,
            '\\' => at += 1,
            '[' => {
                let start = at + usize::from(matches!(chars.get(at), Some('!' | '^')));
                let first = start + usize::from(chars.get(start) == Some(&']'));
                let Some(len) = chars[first.min(chars.len())..]
                    .iter()
                    .position(|&c| c == ']')
                else {
                    return Segment::Unclosed;
                };
                if has_reversed_range(&chars[start..first + len]) {
                    state = Segment::ReversedRange;
                }
                at = first + len + 1;
            }
            _ => {}
        }
    }
    state
}

/// Whether the inside of a bracket expression, every character literal, has a range like `z-a`.
fn has_reversed_range(set: &[char]) -> bool {
    let mut at = 0;
    while at < set.len() {
        if set.get(at + 1) == Some(&'-') && at + 2 < set.len() {
            if set[at] > set[at + 2] {
                return true;
            }
            at += 3;
        } else {
            at += 1;
        }
    }
    false
}
