//! `memtomem.tools.entity_extraction.extract_entities`: the regex extractor run on every write.

use crate::entity_patterns as p;
use crate::text::pyre::{Match, Regex};
use crate::text::{char_len, char_prefix, strip};
use std::collections::HashSet;
use std::sync::LazyLock;

#[derive(Debug, Clone, PartialEq)]
pub struct Entity {
    pub entity_type: &'static str,
    pub value: String,
    pub confidence: f64,
    /// Code-point offset in the chunk.
    pub position: usize,
}

struct Rules {
    person: Regex,
    mention: Regex,
    iso_date: Regex,
    natural_date: Regex,
    decision: Regex,
    action: Regex,
    known: Regex,
    pascal: Regex,
    quoted: Regex,
}

static RULES: LazyLock<Result<Rules, String>> = LazyLock::new(|| {
    let re = |(pattern, flags): (&str, u8)| Regex::new(pattern, flags);
    Ok(Rules {
        person: re(p::PERSON_CONTEXT)?,
        mention: re(p::MENTION)?,
        iso_date: re(p::ISO_DATE)?,
        natural_date: re(p::NATURAL_DATE)?,
        decision: re(p::DECISION)?,
        action: re(p::ACTION)?,
        known: re(p::KNOWN_TECH)?,
        pascal: re(p::PASCAL_CASE)?,
        quoted: re(p::QUOTED_TERM)?,
    })
});

pub fn extract(text: &str) -> Result<Vec<Entity>, String> {
    let rules = RULES.as_ref().map_err(Clone::clone)?;
    let chars: Vec<char> = text.chars().collect();
    let group = |m: &Match, i: usize| -> String {
        m.groups[i - 1].map_or(String::new(), |(a, b)| chars[a..b].iter().collect())
    };
    let group_start = |m: &Match| m.groups[0].map_or(m.start, |g| g.0);
    let mut found: Vec<Entity> = Vec::new();
    let mut add = |entity_type, value: &str, confidence, position| {
        found.push(Entity {
            entity_type,
            value: value.to_string(),
            confidence,
            position,
        });
    };
    for m in rules.person.find_iter(&chars) {
        let name = group(&m, 1);
        let name = strip(&name);
        if char_len(name) > 3 {
            add("person", name, 0.8, group_start(&m));
        }
    }
    for m in rules.mention.find_iter(&chars) {
        add("person", &format!("@{}", group(&m, 1)), 0.7, m.start);
    }
    for m in rules.iso_date.find_iter(&chars) {
        add("date", &group(&m, 1), 0.95, m.start);
    }
    for m in rules.natural_date.find_iter(&chars) {
        add("date", strip(&group(&m, 1)), 0.8, m.start);
    }
    for m in rules.decision.find_iter(&chars) {
        let value = group(&m, 1);
        let value = strip(&value);
        if char_len(value) > 5 {
            add("decision", char_prefix(value, 200), 0.85, m.start);
        }
    }
    for m in rules.action.find_iter(&chars) {
        let value = (1..=3)
            .map(|i| group(&m, i))
            .find(|g| !g.is_empty())
            .unwrap_or_default();
        let value = strip(&value);
        if char_len(value) > 3 {
            add("action_item", char_prefix(value, 200), 0.9, m.start);
        }
    }
    let mut seen_tech = HashSet::new();
    for m in rules.known.find_iter(&chars) {
        let value = group(&m, 1);
        let tech = value.to_lowercase();
        if p::KNOWN.contains(&tech.as_str()) && seen_tech.insert(tech) {
            add("technology", &value, 0.9, group_start(&m));
        }
    }
    for m in rules.pascal.find_iter(&chars) {
        let word = group(&m, 1);
        if !p::KNOWN.contains(&word.to_lowercase().as_str()) && char_len(&word) > 4 {
            add("technology", &word, 0.5, m.start);
        }
    }
    for m in rules.quoted.find_iter(&chars) {
        let term = group(&m, 1);
        let term = strip(&term);
        if char_len(term) > 3 {
            add("concept", term, 0.7, m.start);
        }
    }
    // The folding SQLite's NOCASE applies, which is what the table compares with.
    let mut seen = HashSet::new();
    found.retain(|e| seen.insert((e.entity_type, e.value.to_ascii_lowercase())));
    Ok(found)
}
