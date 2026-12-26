//! `indexing/differ.py`: which stored ids the new chunks keep.

use crate::chunking::Draft;
use mm_store::write::{IndexState, StoredState};
use std::collections::{HashMap, HashSet};

type Match<'a> = dyn Fn(&StoredState, &Draft) -> bool + 'a;

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Outcome {
    /// New, or its headings or description changed: embedded and written.
    Upsert,
    Unchanged,
    /// Same text and headings, other tags or validity window.
    MetadataOnly,
}

pub struct Diff {
    /// Per new chunk: the stored id it takes over, if any, and what happens to it.
    pub chunks: Vec<(Option<String>, Outcome)>,
    /// Stored ids nothing took over.
    pub deleted: Vec<String>,
}

fn metadata_differs(old: &StoredState, new: &Draft) -> bool {
    let set = |tags: &[String]| tags.iter().cloned().collect::<HashSet<_>>();
    set(&old.tags) != set(&new.tags)
        || (old.valid_from_unix, old.valid_to_unix) != (new.valid_from_unix, new.valid_to_unix)
}

pub fn compute(stored: &IndexState, new: &[Draft]) -> Diff {
    let mut by_hash: HashMap<&str, Vec<usize>> = HashMap::new();
    for (i, s) in stored.iter().enumerate() {
        by_hash.entry(&s.content_hash).or_default().push(i);
    }
    let mut used = vec![false; stored.len()];
    let mut taken: Vec<Option<usize>> = vec![None; new.len()];
    // The closest matches first, over the whole file: an earlier renamed copy must not take the
    // id a later unchanged one should keep.
    let same_headings = |s: &StoredState, c: &Draft| s.heading_hierarchy == c.heading_hierarchy;
    let exact = |s: &StoredState, c: &Draft| {
        same_headings(s, c) && !metadata_differs(s, c) && s.retrieval_context == c.retrieval_context
    };
    let passes: [&Match; 3] = [&exact, &same_headings, &|_, _| true];
    for fits in passes {
        for (i, c) in new.iter().enumerate() {
            if taken[i].is_some() {
                continue;
            }
            let candidates = by_hash
                .get(c.content_hash.as_str())
                .map_or(&[][..], Vec::as_slice);
            let found = candidates
                .iter()
                .copied()
                .find(|&s| !used[s] && fits(&stored[s], c));
            if let Some(s) = found {
                used[s] = true;
                taken[i] = Some(s);
            }
        }
    }
    let chunks = taken
        .iter()
        .zip(new)
        .map(|(taken, c)| {
            let Some(old) = taken.map(|s| &stored[s]) else {
                return (None, Outcome::Upsert);
            };
            let outcome = if !same_headings(old, c) || old.retrieval_context != c.retrieval_context
            {
                Outcome::Upsert
            } else if metadata_differs(old, c) {
                Outcome::MetadataOnly
            } else {
                Outcome::Unchanged
            };
            (Some(old.id.clone()), outcome)
        })
        .collect();
    let deleted = stored
        .iter()
        .zip(&used)
        .filter(|(_, used)| !**used)
        .map(|(s, _)| s.id.clone())
        .collect();
    Diff { chunks, deleted }
}
