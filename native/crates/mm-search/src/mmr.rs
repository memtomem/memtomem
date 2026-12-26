//! `memtomem.search.mmr`.

use std::collections::HashMap;

use mm_core::model::SearchResult;

/// `sum()` over floats, which CPython compensates (Neumaier) from 3.12 on.
fn py_sum(values: impl Iterator<Item = f64>) -> f64 {
    let mut total = 0.0_f64;
    let mut lost = 0.0_f64;
    let mut first = true;
    for x in values {
        if first {
            // The integer start and the first float are added plainly.
            total = 0.0 + x;
            first = false;
            continue;
        }
        let t = total + x;
        lost += if total.abs() >= x.abs() {
            (total - t) + x
        } else {
            (x - t) + total
        };
        total = t;
    }
    if lost != 0.0 && lost.is_finite() {
        total + lost
    } else {
        total
    }
}

/// `cosine_similarity`.
fn cosine(a: &[f32], b: &[f32]) -> f64 {
    if a.len() != b.len() || a.is_empty() {
        return 0.0;
    }
    let square = |v: &[f32]| py_sum(v.iter().map(|x| f64::from(*x) * f64::from(*x))).sqrt();
    let dot = py_sum(a.iter().zip(b).map(|(x, y)| f64::from(*x) * f64::from(*y)));
    let (norm_a, norm_b) = (square(a), square(b));
    if norm_a < 1e-10 || norm_b < 1e-10 {
        return 0.0;
    }
    dot / (norm_a * norm_b)
}

/// `apply_mmr`: greedy re-ranking by relevance less similarity to what is already chosen.
pub fn apply_mmr(
    results: Vec<SearchResult>,
    embeddings: &HashMap<String, Vec<f32>>,
    lambda: f64,
) -> Vec<SearchResult> {
    let mut top = f64::NEG_INFINITY;
    for r in &results {
        if r.score > top {
            top = r.score;
        }
    }
    if top < 1e-10 {
        top = 1.0;
    }
    let vectors: Vec<&[f32]> = results
        .iter()
        .map(|r| embeddings.get(&r.chunk.id).map_or(&[][..], Vec::as_slice))
        .collect();
    let n = results.len();
    let mut similarity = vec![0.0; n * n];
    for i in 0..n {
        for j in i + 1..n {
            let s = cosine(vectors[i], vectors[j]);
            similarity[i * n + j] = s;
            similarity[j * n + i] = s;
        }
    }
    let mut remaining: Vec<usize> = (1..n).collect();
    let mut chosen: Vec<usize> = (0..n.min(1)).collect();
    while !remaining.is_empty() {
        let mut best = (f64::NEG_INFINITY, 0);
        for (at, i) in remaining.iter().enumerate() {
            let relevance = results[*i].score / top;
            let mut nearest = f64::NEG_INFINITY;
            for j in &chosen {
                let s = similarity[*i * n + *j];
                if s > nearest {
                    nearest = s;
                }
            }
            let score = lambda * relevance - (1.0 - lambda) * nearest;
            if score > best.0 {
                best = (score, at);
            }
        }
        chosen.push(remaining.remove(best.1));
    }
    let mut slots: Vec<Option<SearchResult>> = results.into_iter().map(Some).collect();
    chosen
        .into_iter()
        .filter_map(|i| slots[i].take())
        .enumerate()
        .map(|(i, r)| SearchResult {
            rank: i + 1,
            source: "mmr",
            context: None,
            via_session_summary: false,
            ..r
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sums_are_compensated() {
        assert_eq!(py_sum([0.1; 10].into_iter()), 1.0);
        assert_eq!(py_sum([1e16, 1.0, -1e16].into_iter()), 1.0);
        assert_eq!(py_sum(std::iter::empty()), 0.0);
    }
}
