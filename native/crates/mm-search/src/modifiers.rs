//! The score modifiers: `decay.py`, `access.py`, `importance.py`, `entity_boost.py`. Each
//! re-sorts and re-ranks, and drops the context and the rescue flag as Python's fresh result
//! objects do.

use std::collections::HashMap;

use mm_core::isotime::{now_us, parse_iso, total_seconds};
use mm_core::model::SearchResult;

use crate::fusion::sort_by_score;

fn rescored(
    results: Vec<SearchResult>,
    mut score: impl FnMut(&SearchResult) -> f64,
) -> Vec<SearchResult> {
    let mut out: Vec<SearchResult> = results
        .into_iter()
        .map(|r| {
            let score = score(&r);
            SearchResult {
                score,
                context: None,
                via_session_summary: false,
                ..r
            }
        })
        .collect();
    sort_by_score(&mut out);
    for (i, r) in out.iter_mut().enumerate() {
        r.rank = i + 1;
    }
    out
}

/// `boosted_score`: a factor of at least one moves a score up on either side of zero.
fn boosted(score: f64, factor: f64) -> f64 {
    if score < 0.0 {
        if factor == 0.0 { score } else { score / factor }
    } else {
        score * factor
    }
}

/// `decay_factor`.
fn decay_factor(age_days: f64, half_life_days: f64) -> f64 {
    if age_days <= 0.0 || half_life_days <= 0.0 {
        return 1.0;
    }
    (-(2.0_f64.ln()) * age_days / half_life_days).exp()
}

/// `apply_score_decay`, with ages measured at the unix second `now`.
pub fn decay(results: Vec<SearchResult>, half_life_days: f64, now: i64) -> Vec<SearchResult> {
    if results.is_empty() || half_life_days <= 0.0 {
        return results;
    }
    rescored(results, |r| {
        // An unreadable timestamp reads as the present, as when the row is decoded in Python.
        let updated = parse_iso(&r.chunk.updated_at).map_or_else(now_us, |t| t.utc_us);
        let age = total_seconds(now * 1_000_000 - updated) / 86_400.0;
        r.score * decay_factor(if age > 0.0 { age } else { 0.0 }, half_life_days)
    })
}

/// `apply_access_boost`.
pub fn access(
    results: Vec<SearchResult>,
    counts: &HashMap<String, i64>,
    max_boost: f64,
) -> Vec<SearchResult> {
    rescored(results, |r| {
        let count = counts.get(&r.chunk.id).copied().unwrap_or(0);
        let factor = if count <= 0 {
            1.0
        } else {
            1.0 + (max_boost - 1.0) * (count as f64).ln_1p() / 100.0_f64.ln_1p()
        };
        boosted(r.score, factor)
    })
}

/// `apply_importance_boost`.
pub fn importance(
    results: Vec<SearchResult>,
    scores: &HashMap<String, f64>,
    max_boost: f64,
) -> Vec<SearchResult> {
    rescored(results, |r| {
        let importance = scores.get(&r.chunk.id).copied().unwrap_or(0.0);
        boosted(r.score, 1.0 + (max_boost - 1.0) * importance)
    })
}

/// `apply_entity_boost`, given how many of the query's `total` entities each chunk carries.
pub fn entities(
    results: Vec<SearchResult>,
    matches: &HashMap<String, usize>,
    total: usize,
    max_boost: f64,
) -> Vec<SearchResult> {
    rescored(results, |r| {
        let matched = matches.get(&r.chunk.id).copied().unwrap_or(0);
        let factor = if matched == 0 {
            1.0
        } else {
            let coverage = matched.min(total) as f64 / total as f64;
            1.0 + (max_boost - 1.0) * coverage
        };
        boosted(r.score, factor)
    })
}
