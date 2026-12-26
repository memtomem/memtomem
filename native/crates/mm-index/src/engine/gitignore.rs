//! `pathspec.GitIgnoreSpec` as `_build_exclude_spec` uses it: patterns and paths lowercased.

use crate::text::pyre::Regex;
use mm_core::py;

struct Rule {
    include: bool,
    regex: Regex,
}

pub struct ExcludeSpec {
    rules: Vec<Rule>,
}

const DIR_MARK: &str = "(?P<ps_d>/)";
const DIR_MARK_OPTIONAL: &str = "(?:(?P<ps_d>/)|$)";

fn push_literal(c: char, out: &mut String) {
    if !c.is_ascii_alphanumeric() && c.is_ascii() {
        out.push('\\');
    }
    out.push(c);
}

/// `_translate_segment_glob`. `Ok(None)` for a bracket that never closes: git, and `pathspec`
/// with it, drops such a pattern.
fn translate_segment(segment: &str) -> Result<Option<String>, String> {
    let p: Vec<char> = segment.chars().collect();
    let mut out = String::new();
    let mut i = 0;
    while i < p.len() {
        let c = p[i];
        i += 1;
        match c {
            '\\' => {
                let next = p.get(i).ok_or("an escape with nothing to escape")?;
                push_literal(*next, &mut out);
                i += 1;
            }
            '*' => out.push_str("[^/]*"),
            '?' => out.push_str("[^/]"),
            '[' => {
                let mut j = i;
                if matches!(p.get(j), Some('!' | '^')) {
                    j += 1;
                }
                if p.get(j) == Some(&']') {
                    j += 1;
                }
                let Some(close) = (j..p.len()).find(|&k| p[k] == ']') else {
                    return Ok(None);
                };
                out.push('[');
                if matches!(p[i], '!' | '^') {
                    out.push('^');
                    i += 1;
                }
                for c in &p[i..=close] {
                    if *c == '\\' {
                        out.push('\\');
                    }
                    out.push(*c);
                }
                i = close + 1;
            }
            c => push_literal(c, &mut out),
        }
    }
    Ok(Some(out))
}

/// `GitIgnoreSpecPattern.pattern_to_regex`: the expression and whether it includes.
fn translate(pattern: &str) -> Result<Option<(String, bool)>, String> {
    let text = if pattern.ends_with("\\ ") {
        pattern
    } else {
        py::rstrip(pattern)
    };
    if text.is_empty() || text.starts_with('#') || text == "/" {
        return Ok(None);
    }
    let (text, include) = match text.strip_prefix('!') {
        Some(rest) => (rest, false),
        None => (text, true),
    };
    let mut segments: Vec<&str> = text.split('/').collect();
    let directory = segments.last() == Some(&"");
    if segments[0].is_empty() {
        segments.remove(0);
    } else if (segments.len() == 1 || (segments.len() == 2 && segments[1].is_empty()))
        && segments[0] != "**"
    {
        segments.insert(0, "**");
    }
    let Some(last) = segments.last_mut() else {
        return Err("a pattern that names nothing".into());
    };
    if last.is_empty() {
        *last = "**";
    }
    segments.dedup_by(|b, a| *a == "**" && *b == "**");
    let whole = match segments.as_slice() {
        ["**"] | ["**", "*", "**"] if directory => Some(DIR_MARK),
        ["**"] | ["**", "*"] => Some("."),
        ["**", "*", "**"] => Some("/"),
        _ => None,
    };
    if let Some(regex) = whole {
        return Ok(Some((regex.to_string(), include)));
    }
    let mut out = String::new();
    let mut need_slash = false;
    let end = segments.len() - 1;
    for (i, segment) in segments.iter().enumerate() {
        if *segment == "**" {
            if i == 0 {
                out.push_str("^(?:.+/)?");
            } else if i < end {
                out.push_str("(?:/.+)?");
                need_slash = true;
            } else {
                out.push_str(if directory { DIR_MARK } else { "/" });
            }
            continue;
        }
        if i == 0 {
            out.push('^');
        }
        if need_slash {
            out.push('/');
        }
        if *segment == "*" {
            out.push_str("[^/]+");
        } else {
            match translate_segment(segment)? {
                Some(glob) => out.push_str(&glob),
                None => return Ok(None),
            }
        }
        if i == end {
            out.push_str(DIR_MARK_OPTIONAL);
        }
        need_slash = true;
    }
    Ok(Some((out, include)))
}

impl ExcludeSpec {
    /// An error is a pattern Python refuses, or one whose bracket this matcher cannot read.
    pub fn new<S: AsRef<str>>(patterns: impl IntoIterator<Item = S>) -> Result<Self, String> {
        let mut rules = Vec::new();
        for pattern in patterns {
            let pattern = pattern.as_ref();
            let refuse = |why: String| format!("exclude pattern {pattern:?}: {why}");
            if let Some((text, include)) = translate(&py::lower(pattern)).map_err(refuse)? {
                let regex = Regex::new(&text, 0).map_err(refuse)?;
                rules.push(Rule { include, regex });
            }
        }
        Ok(Self { rules })
    }

    /// `match_file` for a path that is already lowercase and `/`-separated.
    pub fn matches(&self, path: &str) -> bool {
        if self.rules.is_empty() {
            return false;
        }
        let path = path
            .strip_prefix('/')
            .or_else(|| path.strip_prefix("./"))
            .unwrap_or(path);
        let chars: Vec<char> = path.chars().collect();
        // The last rule matching the path itself decides; failing that, the last one matching a
        // directory above it.
        let mut by_directory = None;
        for rule in self.rules.iter().rev() {
            if let Some(m) = rule.regex.search(&chars, 0) {
                if m.groups.iter().all(Option::is_none) {
                    return rule.include;
                }
                by_directory.get_or_insert(rule.include);
            }
        }
        by_directory.unwrap_or(false)
    }
}
