//! `memtomem.privacy`: the content scan at the write boundary and its verdicts.
//!
//! The rules run on [`crate::text::pyre`], which reads the same pattern text the way CPython
//! does. If a rule could not be read, every scan reports a hit: the gate fails closed.

pub mod exemption;
mod patterns;

pub use patterns::DEFAULT_PATTERNS;

use crate::text::pyre::Regex;
use std::sync::OnceLock;

/// One matched span, in code points. Matched text is never kept.
#[derive(Debug, Clone, PartialEq)]
pub struct Hit {
    pub pattern_index: usize,
    pub span: (usize, usize),
}

/// The pattern index of the hit reported when a rule itself is unusable.
pub const UNREADABLE_RULE: usize = usize::MAX;

fn rules() -> &'static [Result<Regex, String>] {
    static RULES: OnceLock<Vec<Result<Regex, String>>> = OnceLock::new();
    RULES.get_or_init(|| DEFAULT_PATTERNS.iter().map(|p| Regex::new(p, 0)).collect())
}

fn is_word(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '_'
}

/// Where the rule this one replaced began the same match: at the first `eyJ` of the run of
/// segment characters that sits on a word boundary, not before the previous match's end.
fn jwt_start(text: &[char], start: usize, floor: usize) -> usize {
    let mut run = start;
    while run > floor && (is_word(text[run - 1]) || text[run - 1] == '-') {
        run -= 1;
    }
    (run..start)
        .find(|&i| {
            i + 3 <= start && text[i..i + 3] == ['e', 'y', 'J'] && (i == 0 || !is_word(text[i - 1]))
        })
        .unwrap_or(start)
}

fn scan_chars(text: &[char]) -> Vec<Hit> {
    let mut hits = Vec::new();
    for (pattern_index, rule) in rules().iter().enumerate() {
        let Ok(rule) = rule else {
            hits.push(Hit {
                pattern_index: UNREADABLE_RULE,
                span: (0, 0),
            });
            continue;
        };
        let mut floor = 0;
        for m in rule.find_iter(text) {
            let start = if pattern_index == patterns::JWT_RULE {
                jwt_start(text, m.start, floor)
            } else {
                m.start
            };
            hits.push(Hit {
                pattern_index,
                span: (start, m.end),
            });
            floor = m.end;
        }
    }
    hits
}

/// `scan(text)` with the default rules.
pub fn scan(text: &str) -> Vec<Hit> {
    scan_chars(&text.chars().collect::<Vec<_>>())
}

fn hex4(c: &[char]) -> Option<u32> {
    c.get(..4)?
        .iter()
        .try_fold(0, |n, d| Some(n * 16 + d.to_digit(16)?))
}

/// The character an escape at the start of `rest` stands for, and the escape's length.
fn escape(rest: &[char]) -> Option<(char, usize)> {
    let ['\\', kind, tail @ ..] = rest else {
        return None;
    };
    let simple = match kind {
        '"' | '\\' | '/' => *kind,
        'b' => '\u{8}',
        'f' => '\u{c}',
        'n' => '\n',
        'r' => '\r',
        't' => '\t',
        'u' => {
            let code = hex4(tail)?;
            if (0xd800..0xdc00).contains(&code)
                && let Some(['\\', 'u', low @ ..]) = tail.get(4..)
                && let Some(low) = hex4(low).filter(|l| (0xdc00..0xe000).contains(l))
            {
                let c = 0x10000 + ((code - 0xd800) << 10) + (low - 0xdc00);
                return char::from_u32(c).map(|c| (c, 12));
            }
            return char::from_u32(code).map(|c| (c, 6));
        }
        _ => return None,
    };
    Some((simple, 2))
}

/// One level of JSON-style escapes resolved.
fn resolve_escapes(text: &[char]) -> Vec<char> {
    let mut out = Vec::with_capacity(text.len());
    let mut i = 0;
    while i < text.len() {
        let rest = &text[i..];
        if let Some((c, n)) = escape(rest) {
            out.push(c);
            i += n;
        } else if let ['\\', 'u', tail @ ..] = rest
            && hex4(tail).is_some()
        {
            // A lone surrogate stays spelled out, and is consumed as one escape.
            out.extend(&rest[..6]);
            i += 6;
        } else {
            out.push(rest[0]);
            i += 1;
        }
    }
    out
}

/// `scan_with_escape_views`: spans index the text followed by its escape views.
pub fn scan_with_escape_views(text: &str) -> Vec<Hit> {
    let mut joined: Vec<char> = text.chars().collect();
    let mut current = joined.clone();
    for _ in 0..2 {
        if !current.contains(&'\\') {
            break;
        }
        let next = resolve_escapes(&current);
        if next == current {
            break;
        }
        joined.extend("\n---\n".chars());
        joined.extend(&next);
        current = next;
    }
    scan_chars(&joined)
}

/// `sanitize_audit_value` for a string.
pub fn sanitize_audit_value(value: &str) -> String {
    if !scan_with_escape_views(value).is_empty() {
        return "<redacted: secret-shape>".into();
    }
    match value.char_indices().nth(200) {
        Some((i, _)) => format!("{}...(truncated)", &value[..i]),
        None => value.to_string(),
    }
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Decision {
    Pass,
    Blocked,
    Bypassed,
    BlockedProjectShared,
    Exempted,
}

impl Decision {
    pub fn as_str(self) -> &'static str {
        match self {
            Decision::Pass => "pass",
            Decision::Blocked => "blocked",
            Decision::Bypassed => "bypassed",
            Decision::BlockedProjectShared => "blocked_project_shared",
            Decision::Exempted => "exempted",
        }
    }

    pub fn refuses(self) -> bool {
        matches!(self, Decision::Blocked | Decision::BlockedProjectShared)
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Verdict {
    pub decision: Decision,
    pub hits: Vec<Hit>,
    /// The warning Python logs for a bypass or a declared exemption, without matched text.
    pub audit: Option<String>,
}

/// Whether every hit is one of the two rules that also match prose about a credential.
pub fn exemption_covers(hits: &[Hit]) -> bool {
    !hits.is_empty()
        && hits
            .iter()
            .all(|h| patterns::EXEMPTIBLE.contains(&h.pattern_index))
}

/// `enforce_write_guard`. `declared` is the file's own frontmatter exemption, `context` the
/// audit pairs.
pub fn enforce_write_guard(
    content: &str,
    surface: &str,
    force_unsafe: bool,
    scope: &str,
    declared: bool,
    context: &[(&str, &str)],
) -> Verdict {
    let hits = scan_with_escape_views(content);
    if hits.is_empty() {
        return Verdict {
            decision: Decision::Pass,
            hits,
            audit: None,
        };
    }
    let shared = scope == "project_shared";
    let covered = exemption_covers(&hits);
    let decision = if (force_unsafe || declared) && shared {
        Decision::BlockedProjectShared
    } else if force_unsafe {
        Decision::Bypassed
    } else if declared && covered {
        Decision::Exempted
    } else {
        Decision::Blocked
    };
    let mut pairs: Vec<(&str, &str)> = context.to_vec();
    if decision == Decision::BlockedProjectShared {
        pairs.push(("blocked_scope", "project_shared"));
    }
    let by_file = declared && !force_unsafe;
    if by_file {
        pairs.push(("exemption", exemption::DOCUMENTS_PATTERNS));
        if !shared && !covered {
            pairs.push(("exemption_refused", "uncovered_pattern"));
        }
    }
    let shown: String = pairs
        .iter()
        .map(|(k, v)| format!(", {k}='{}'", sanitize_audit_value(v)))
        .collect();
    let (chars, n) = (crate::text::char_len(content), hits.len());
    let audit = if by_file {
        Some(format!(
            "redaction exemption declared in file (surface={surface}, decision={}{shown}, \
             content_chars={chars}, hits={n})",
            decision.as_str()
        ))
    } else if force_unsafe {
        Some(format!(
            "redaction bypass via force_unsafe=True (surface={surface}{shown}, \
             content_chars={chars}, hits={n})"
        ))
    } else {
        None
    };
    Verdict {
        decision,
        hits,
        audit,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_rule_compiles() {
        for (rule, pattern) in rules().iter().zip(DEFAULT_PATTERNS) {
            assert!(rule.is_ok(), "{pattern}: {rule:?}");
        }
    }

    /// Token-shaped text is assembled here so that none is written in the source.
    fn token() -> String {
        format!("{}_{}", "ghp", "a1".repeat(18))
    }

    #[test]
    fn verdicts() {
        let guard = |text: &str, force, scope, declared| {
            enforce_write_guard(text, "index", force, scope, declared, &[]).decision
        };
        let label = format!("pass{}: x", "word");
        assert_eq!(guard("plain notes", false, "user", true), Decision::Pass);
        assert_eq!(guard(&label, false, "user", false), Decision::Blocked);
        assert_eq!(guard(&label, false, "user", true), Decision::Exempted);
        assert_eq!(guard(&label, true, "user", false), Decision::Bypassed);
        assert_eq!(
            guard(&label, true, "project_shared", false),
            Decision::BlockedProjectShared
        );
        assert_eq!(
            guard(&label, false, "project_shared", true),
            Decision::BlockedProjectShared
        );
        assert_eq!(
            guard(&format!("{label} {}", token()), false, "user", true),
            Decision::Blocked
        );
    }

    #[test]
    fn escaped_spellings_are_scanned() {
        let text = format!("{{\\\"pass{}\\\": \\\"x\\\"}}", "word");
        assert!(!scan_with_escape_views(&text).is_empty());
    }

    #[test]
    fn audit_text_holds_no_match() {
        let path = format!("/notes/{}.md", token());
        let v = enforce_write_guard(&token(), "index", true, "user", false, &[("path", &path)]);
        assert!(!v.audit.unwrap_or_default().contains(&token()));
    }
}
