//! `memtomem.search.fusion`: weighted reciprocal rank fusion.

use std::collections::HashMap;

use mm_core::model::{Chunk, SearchResult};

/// `items[:n]`, where a negative `n` drops from the end.
pub(crate) fn head<T>(mut items: Vec<T>, n: i64) -> Vec<T> {
    let keep = if n >= 0 {
        usize::try_from(n).unwrap_or(usize::MAX)
    } else {
        items
            .len()
            .saturating_sub(usize::try_from(n.unsigned_abs()).unwrap_or(usize::MAX))
    };
    items.truncate(keep);
    items
}

/// The order of `reverse=True` on floats, where the two zeros are equal.
fn descending(a: f64, b: f64) -> std::cmp::Ordering {
    b.partial_cmp(&a).unwrap_or(std::cmp::Ordering::Equal)
}

/// `sorted(items, key=score, reverse=True)`: equal scores keep their order.
pub(crate) fn sort_by_score(results: &mut [SearchResult]) {
    results.sort_by(|a, b| descending(a.score, b.score));
}

struct Fused {
    chunk: Chunk,
    score: f64,
    lists: usize,
    first: usize,
    via_summary: bool,
}

/// `reciprocal_rank_fusion`. A list whose weight is not positive contributes nothing; a result in
/// one list keeps that list's label and one in several is "fused".
pub fn reciprocal_rank_fusion(
    lists: &[&[SearchResult]],
    k: i64,
    top_k: i64,
    weights: &[f64],
    labels: &[&'static str],
) -> Vec<SearchResult> {
    let mut at: HashMap<&str, usize> = HashMap::new();
    let mut fused: Vec<Fused> = Vec::new();
    for (i, list) in lists.iter().enumerate() {
        let weight = weights.get(i).copied().unwrap_or(1.0);
        if weight <= 0.0 {
            continue;
        }
        for (rank, result) in (1_i64..).zip(list.iter()) {
            let share = weight / (k + rank) as f64;
            match at.get(result.chunk.id.as_str()) {
                Some(&slot) => {
                    let f = &mut fused[slot];
                    f.score += share;
                    f.lists += 1;
                    f.via_summary |= result.via_session_summary;
                    f.chunk = result.chunk.clone();
                }
                None => {
                    at.insert(&result.chunk.id, fused.len());
                    fused.push(Fused {
                        chunk: result.chunk.clone(),
                        score: 0.0 + share,
                        lists: 1,
                        first: i,
                        via_summary: result.via_session_summary,
                    });
                }
            }
        }
    }
    fused.sort_by(|a, b| descending(a.score, b.score));
    fused.truncate(usize::try_from(top_k).unwrap_or(0));
    fused
        .into_iter()
        .enumerate()
        .map(|(i, f)| SearchResult {
            chunk: f.chunk,
            score: f.score,
            rank: i + 1,
            source: if f.lists > 1 {
                "fused"
            } else {
                labels[f.first]
            },
            context: None,
            via_session_summary: f.via_summary,
        })
        .collect()
}
