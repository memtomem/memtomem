//! `indexing/differ.py`: which stored ids the new chunks keep.

use crate::chunking::Draft;
use mm_store::write::{IndexState, StoredState, WriteError, WriteResult};
use mm_store::{StoreError, uuid_str};
use std::collections::HashMap;

type Match<'a> = dyn Fn(&StoredState, &Draft) -> WriteResult<bool> + 'a;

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

fn metadata_differs(old: &StoredState, new: &Draft) -> WriteResult<bool> {
    old.tags.check_set().map_err(StoreError::from)?;
    Ok(!old.tags.same_set(&new.tags.clone().into())
        || (old.valid_from_unix, old.valid_to_unix) != (new.valid_from_unix, new.valid_to_unix))
}

/// `UUID(id)`.
fn uuid(id: &str) -> WriteResult<String> {
    let text = "badly formed hexadecimal UUID string";
    uuid_str(id).ok_or_else(|| WriteError::Raised("ValueError", text.into()))
}

pub fn compute(stored: &IndexState, new: &[Draft]) -> WriteResult<Diff> {
    let mut by_hash: HashMap<&str, Vec<usize>> = HashMap::new();
    for (i, s) in stored.iter().enumerate() {
        by_hash.entry(&s.content_hash).or_default().push(i);
    }
    let mut used = vec![false; stored.len()];
    let mut taken: Vec<Option<usize>> = vec![None; new.len()];
    // The closest matches first, over the whole file: an earlier renamed copy must not take the
    // id a later unchanged one should keep.
    let same_headings = |s: &StoredState, c: &Draft| s.heading_hierarchy.are(&c.heading_hierarchy);
    let exact = |s: &StoredState, c: &Draft| {
        Ok(same_headings(s, c)
            && !metadata_differs(s, c)?
            && s.retrieval_context == c.retrieval_context)
    };
    let passes: [&Match; 3] = [&exact, &|s, c| Ok(same_headings(s, c)), &|_, _| Ok(true)];
    for fits in passes {
        for (i, c) in new.iter().enumerate() {
            if taken[i].is_some() {
                continue;
            }
            let candidates = by_hash
                .get(c.content_hash.as_str())
                .map_or(&[][..], Vec::as_slice);
            for &s in candidates {
                if !used[s] && fits(&stored[s], c)? {
                    used[s] = true;
                    taken[i] = Some(s);
                    break;
                }
            }
        }
    }
    let chunks = taken
        .iter()
        .zip(new)
        .map(|(taken, c)| {
            let Some(old) = taken.map(|s| &stored[s]) else {
                return Ok((None, Outcome::Upsert));
            };
            let outcome = if !same_headings(old, c) || old.retrieval_context != c.retrieval_context
            {
                Outcome::Upsert
            } else if metadata_differs(old, c)? {
                Outcome::MetadataOnly
            } else {
                Outcome::Unchanged
            };
            Ok((Some(uuid(&old.id)?), outcome))
        })
        .collect::<WriteResult<_>>()?;
    let deleted = stored
        .iter()
        .zip(&used)
        .filter(|(_, used)| !**used)
        .map(|(s, _)| uuid(&s.id))
        .collect::<WriteResult<_>>()?;
    Ok(Diff { chunks, deleted })
}
