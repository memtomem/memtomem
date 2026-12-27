//! Query expansion from stored tags and headings (`memtomem.search.expansion`).

use mm_core::labels::{LabelError, Labels, only_python, text_for};
use mm_core::py;
use mm_core::pyjson::{HALF_PAIR, Val};

/// `items[:n]` for an expansion's terms.
fn first(terms: Vec<String>, n: i64) -> Vec<String> {
    crate::fusion::head(terms, n)
}

fn appended(query: &str, terms: Vec<String>, max_terms: i64) -> String {
    if terms.is_empty() {
        return query.to_owned();
    }
    format!("{query} {}", first(terms, max_terms).join(" "))
}

/// `expand_query_tags`, given the tags by descending count.
pub(crate) fn with_tags(query: &str, tags: Vec<Val>, max_terms: i64) -> Result<String, LabelError> {
    let lower = py::lower(query);
    let words: Vec<&str> = py::split(&lower)
        .filter(|w| w.chars().count() >= 3)
        .collect();
    let mut matched = Vec::new();
    for tag in &tags {
        let text = text_for(tag, "lower")?;
        let tag = py::lower(text);
        if !lower.contains(&tag)
            && !tag.contains(&lower)
            && words.iter().any(|w| tag.contains(w) || w.contains(&tag))
        {
            matched.push(text.to_owned());
        }
    }
    Ok(appended(query, matched, max_terms))
}

/// `expand_query_headings`, given the headings of the nearest chunks.
pub(crate) fn with_headings<'a>(
    query: &str,
    headings: impl Iterator<Item = &'a Labels>,
    max_terms: i64,
) -> Result<String, LabelError> {
    let lower = py::lower(query);
    let mut seen: Vec<String> = py::split(&lower).map(str::to_owned).collect();
    let mut terms = Vec::new();
    for labels in headings {
        for word in labels
            .texts_for("lstrip")?
            .into_iter()
            .flat_map(|heading| py::split(py::strip(heading.trim_start_matches('#'))))
        {
            let word = py::lower(word);
            let word = word.trim_matches(['.', ',', ';', ':', '!', '?']);
            if word.chars().count() >= 3 && !seen.iter().any(|s| s == word) {
                if word.contains(HALF_PAIR) {
                    return Err(only_python("half a surrogate pair"));
                }
                terms.push(word.to_owned());
                seen.push(word.to_owned());
            }
        }
    }
    Ok(appended(query, terms, max_terms))
}
