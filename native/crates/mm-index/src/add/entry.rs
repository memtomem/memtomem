//! The text of one entry (`tools/memory_writer.py`, `templates.py`) and the name of the day file
//! it goes to.

use crate::chunking::markdown::{resolve_wikilinks, unclosed_fence_opener};
use crate::text::{indexer_text, json_unicode, sha256_hex};
use mm_core::isotime::utc_isoformat_seconds;
use mm_core::py;
use mm_core::pyjson::{self, JsonError};

/// The caller's words, as they go into the file.
#[derive(Debug, Clone, Copy)]
pub struct Entry<'a> {
    pub content: &'a str,
    pub title: Option<&'a str>,
    pub tags: &'a [String],
}

const LINE_ENDS: [char; 2] = ['\r', '\n'];

fn without_line_end(text: &str) -> Option<&str> {
    text.strip_prefix("\r\n")
        .or_else(|| text.strip_prefix(LINE_ENDS))
}

/// `_split_leading_h2`.
pub fn split_leading_h2(stripped: &str) -> (&str, &str) {
    let Some(at) = stripped.find(LINE_ENDS) else {
        return (stripped, "");
    };
    let mut body = without_line_end(&stripped[at..]).unwrap_or_default();
    while let Some(rest) = without_line_end(body.trim_start_matches([' ', '\t'])) {
        body = rest;
    }
    (&stripped[..at], body)
}

fn tag_list(tags: &[String]) -> String {
    let mut out = String::from("[");
    for (i, tag) in tags.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        json_unicode(tag, &mut out);
    }
    out.push(']');
    out
}

impl Entry<'_> {
    /// `_render_entry_block`.
    fn render(&self, created: &str, untitled: impl FnOnce() -> String) -> String {
        let tags = if self.tags.is_empty() {
            String::new()
        } else {
            format!("\n> tags: {}", tag_list(self.tags))
        };
        let stripped = py::strip(self.content);
        if stripped.starts_with("## ") {
            let (heading, body) = split_leading_h2(stripped);
            return if body.is_empty() {
                format!("\n{heading}\n\n> created: {created}{tags}\n")
            } else {
                format!("\n{heading}\n\n> created: {created}{tags}\n\n{body}\n")
            };
        }
        let heading = match self.title {
            Some(title) if !title.is_empty() => format!("## {title}"),
            _ => untitled(),
        };
        format!("\n{heading}\n\n> created: {created}{tags}\n\n{stripped}\n")
    }

    /// `format_entry_block` at the instant `now_us`. `unique` is a fresh UUID in hex, which keeps
    /// two untitled entries from being merged into one chunk.
    pub fn block(&self, now_us: i64, unique: &str) -> String {
        let created = utc_isoformat_seconds(now_us.div_euclid(1_000_000));
        self.render(&created, || {
            let millis = now_us.rem_euclid(1_000_000) / 1000;
            let instant = &created[..created.len() - "+00:00".len()];
            format!("## Entry {instant}.{millis:03}+00:00 {unique}")
        })
    }

    fn fixed_block(&self) -> String {
        self.render("1970-01-01T00:00:00+00:00", || "## Entry".into())
    }

    /// `entry_guard_text`: everything of the caller's that lands in the file.
    pub fn guard_text(&self) -> String {
        let mut parts = vec![self.fixed_block()];
        parts.extend(self.tags.iter().cloned());
        parts.join("\n\0\n")
    }

    /// `entry_open_fence`, as the refusal of `open_fence_refusal`.
    pub fn open_fence(&self) -> Option<String> {
        let view = indexer_text(self.fixed_block().as_bytes());
        let (run, _) = unclosed_fence_opener(&resolve_wikilinks(&view))?;
        Some(format!(
            "The entry leaves a {run} code fence open, so every entry written to the file after \
             it would be indexed inside that fence. Close the fence and retry; the entry was not \
             appended."
        ))
    }
}

fn is_created_line(text: &str) -> Option<&str> {
    let mut rest = text.strip_prefix("> created: ")?;
    for expected in "0000-00-00T00:00:00+00:00".chars().enumerate() {
        let mut chars = rest.chars();
        let found = chars.next()?;
        // The date and the time are any decimal digits; the offset is these very characters.
        let matches = match expected {
            (..19, '0') => py::decimal_digit(found).is_some(),
            (_, literal) => found == literal,
        };
        if !matches {
            return None;
        }
        rest = chars.as_str();
    }
    Some(rest)
}

/// `_UNTAGGED_ENTRY_HEADER.match`: what follows the header of an entry without tags.
pub fn after_untagged_header(text: &str) -> Option<&str> {
    let start = match text.strip_prefix("## ").and_then(|t| t.split_once('\n')) {
        Some((title, rest)) if !title.is_empty() => rest.strip_prefix('\n')?,
        _ => text,
    };
    let rest = is_created_line(start)?;
    match rest.strip_prefix("\n\n") {
        Some(body) => Some(body),
        None => rest.is_empty().then_some(rest),
    }
}

/// `day_file_name`: the default namespace keeps the plain name, every other one gets its own.
pub fn day_file_name(namespace: Option<&str>, default_namespace: &str, date: &str) -> String {
    let Some(namespace) = namespace.filter(|ns| *ns != default_namespace) else {
        return format!("{date}.md");
    };
    let digest = &sha256_hex(namespace.as_bytes())[..16];
    let safe = |c: char| c.is_ascii_alphanumeric() || "._-".contains(c);
    let slug: String = namespace
        .chars()
        .map(|c| if safe(c) { c } else { '-' })
        .collect();
    let slug = slug.trim_matches('-');
    let slug = slug[..slug.len().min(60)].trim_matches('-');
    if slug.is_empty() {
        format!("{date}--{digest}.md")
    } else {
        format!("{date}--{slug}-{digest}.md")
    }
}

const TEMPLATES: [(&str, &str, &[&str]); 5] = [
    (
        "adr",
        "## ADR: {title}\n\n**Status**: {status}\n**Context**: {context}\n\
         **Decision**: {decision}\n**Consequences**: {consequences}",
        &["title", "status", "context", "decision", "consequences"],
    ),
    (
        "debug",
        "## Debug: {title}\n\n**Symptom**: {symptom}\n**Root Cause**: {root_cause}\n\
         **Fix**: {fix}\n**Prevention**: {prevention}",
        &["title", "symptom", "root_cause", "fix", "prevention"],
    ),
    (
        "decision",
        "## Decision: {title}\n\n**Options**: {options}\n**Chosen**: {chosen}\n\
         **Rationale**: {rationale}",
        &["title", "options", "chosen", "rationale"],
    ),
    (
        "meeting",
        "## Meeting: {title}\n\n**Date**: {date}\n**Attendees**: {attendees}\n\
         **Agenda**: {agenda}\n**Decisions**: {decisions}\n**Action Items**: {action_items}",
        &[
            "title",
            "date",
            "attendees",
            "agenda",
            "decisions",
            "action_items",
        ],
    ),
    (
        "procedure",
        "## Procedure: {title}\n\n**Trigger**: {trigger}\n**Steps**:\n{steps}\n**Tags**: {tags}",
        &["title", "trigger", "steps", "tags"],
    ),
];

/// Why a template gave no text.
#[derive(Debug, PartialEq, Eq)]
pub enum NoTemplate {
    /// The `ValueError`, followed by the list of templates.
    Unknown(String),
    NeedsPython(String),
}

/// `render_template`. `today` is the UTC date.
pub fn render_template(
    name: &str,
    content: &str,
    title: Option<&str>,
    today: &str,
) -> Result<String, NoTemplate> {
    let Some((_, template, fields)) = TEMPLATES.iter().find(|t| t.0 == name) else {
        let names: Vec<&str> = TEMPLATES.iter().map(|t| t.0).collect();
        let listed: Vec<String> = TEMPLATES
            .iter()
            .map(|(name, _, fields)| format!("  {name}: {}", fields.join(", ")))
            .collect();
        return Err(NoTemplate::Unknown(format!(
            "Unknown template '{name}'. Available: {}\n\nAvailable templates:\n{}",
            names.join(", "),
            listed.join("\n")
        )));
    };
    let mut values: Vec<(String, String)> = Vec::new();
    match pyjson::loads(content) {
        Ok(parsed) => {
            if let Some(object) = parsed.as_dict() {
                values.extend(object.iter().map(|(k, v)| (k.clone(), v.py_str())));
            }
        }
        Err(JsonError::Decode(_)) => values.push((fields[1].to_owned(), content.to_owned())),
        Err(JsonError::Unsupported(what)) => {
            return Err(NoTemplate::NeedsPython(format!(
                "a template given JSON with {what}"
            )));
        }
    }
    let mut out = (*template).to_owned();
    for field in *fields {
        let given = values.iter().rev().find(|(k, _)| k == field);
        let value = match (given, *field, name) {
            (Some((_, value)), ..) => value.clone(),
            (None, "title", _) if title.is_some_and(|t| !t.is_empty()) => {
                title.unwrap_or_default().to_owned()
            }
            (None, "date", "meeting") => today.to_owned(),
            (None, "status", "adr") => "proposed".to_owned(),
            _ => format!("(fill: {field})"),
        };
        out = out.replace(&format!("{{{field}}}"), &value);
    }
    let kept: Vec<&str> = py::splitlines(&out)
        .into_iter()
        .filter(|line| !line.contains("(fill: ") || py::lstrip(line).starts_with('#'))
        .collect();
    Ok(kept.join("\n"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_leading_heading_keeps_its_place() {
        assert_eq!(
            split_leading_h2("## A\r\n \t\n\nbody\n"),
            ("## A", "body\n")
        );
        assert_eq!(split_leading_h2("## A"), ("## A", ""));
        let entry = Entry {
            content: "  ## A\nb ",
            title: Some("unused"),
            tags: &["태그\"".to_owned()],
        };
        assert_eq!(
            entry.block(1_500, "x"),
            "\n## A\n\n> created: 1970-01-01T00:00:00+00:00\n> tags: [\"태그\\\"\"]\n\nb\n"
        );
    }

    #[test]
    fn untagged_headers() {
        let line = "> created: 2026-01-02T03:04:05+00:00";
        assert_eq!(
            after_untagged_header(&format!("## T\n\n{line}\n\nb")),
            Some("b")
        );
        assert_eq!(after_untagged_header(line), Some(""));
        assert_eq!(after_untagged_header(&format!("{line}\nb")), None);
        assert_eq!(after_untagged_header(&format!("## \n\n{line}")), None);
    }

    #[test]
    fn day_files() {
        assert_eq!(day_file_name(Some("default"), "default", "D"), "D.md");
        let name = day_file_name(Some("agent-runtime:a"), "default", "D");
        assert!(name.starts_with("D--agent-runtime-a-"), "{name}");
        assert_eq!(day_file_name(Some("한글"), "default", "D").len(), 22);
    }
}
