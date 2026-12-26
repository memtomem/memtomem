//! Query expansion from stored tags and headings (`memtomem.search.expansion`).

use mm_core::py;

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
pub(crate) fn with_tags(query: &str, tags: Vec<String>, max_terms: i64) -> String {
    let lower = py::lower(query);
    let words: Vec<&str> = py::split(&lower)
        .filter(|w| w.chars().count() >= 3)
        .collect();
    let matched = tags
        .into_iter()
        .filter(|tag| {
            let tag = py::lower(tag);
            !lower.contains(&tag)
                && !tag.contains(&lower)
                && words.iter().any(|w| tag.contains(w) || w.contains(&tag))
        })
        .collect();
    appended(query, matched, max_terms)
}

/// `expand_query_headings`, given the headings of the nearest chunks.
pub(crate) fn with_headings<'a>(
    query: &str,
    headings: impl Iterator<Item = &'a String>,
    max_terms: i64,
) -> String {
    let lower = py::lower(query);
    let mut seen: Vec<String> = py::split(&lower).map(str::to_owned).collect();
    let mut terms = Vec::new();
    for heading in headings {
        for word in py::split(py::strip(heading.trim_start_matches('#'))) {
            let word = py::lower(word);
            let word = word.trim_matches(['.', ',', ';', ':', '!', '?']);
            if word.chars().count() >= 3 && !seen.iter().any(|s| s == word) {
                terms.push(word.to_owned());
                seen.push(word.to_owned());
            }
        }
    }
    appended(query, terms, max_terms)
}
