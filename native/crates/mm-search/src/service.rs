//! `memtomem.services.search_service`: a search as every surface runs it, and its hints.

use mm_core::filter::{NON_SYSTEM_NAMESPACES, parse_as_of_bound, validate_scope_vocabulary};
use serde_json::Value;

use crate::error::{Deadline, SearchError, SearchResultOf};
use crate::pipeline::{NamesArg, SearchOutcome, SearchPipeline, SearchRequest};

pub const DENSE_LEG_DROPPED_HINT: &str =
    "semantic search failed for this query — results may be incomplete";

const RERANK_SKIPPED_HINT: &str = "rerank=true requested but these results are un-reranked: \
    server reranking is disabled (rerank.enabled=false), or its model reads English only and the \
    query is in another script.";

/// The arguments of `run_search`.
#[derive(Debug, Clone)]
pub struct ServiceRequest {
    pub query: String,
    pub top_k: i64,
    pub source_filter: Option<String>,
    pub tag_filter: Option<String>,
    pub namespace: Option<String>,
    /// The surface's ambient namespace.
    pub current_namespace: Option<String>,
    pub as_of: Option<String>,
    pub bm25_weight: Option<f64>,
    pub dense_weight: Option<f64>,
    pub context_window: i64,
    pub scope: Option<String>,
    pub rerank: Option<bool>,
    pub record: bool,
    pub project_root: Option<String>,
    /// "cli", "mcp", "web", "shell", "langgraph" or "internal".
    pub origin: String,
    pub deadline: Option<Deadline>,
}

impl Default for ServiceRequest {
    fn default() -> Self {
        Self {
            query: String::new(),
            top_k: 10,
            source_filter: None,
            tag_filter: None,
            namespace: None,
            current_namespace: None,
            as_of: None,
            bm25_weight: None,
            dense_weight: None,
            context_window: 0,
            scope: None,
            rerank: None,
            record: true,
            project_root: None,
            origin: "internal".into(),
            deadline: None,
        }
    }
}

#[derive(Debug, Default)]
pub struct ServiceOutcome {
    pub search: SearchOutcome,
    pub hints: Vec<String>,
}

/// `run_search`.
pub fn run_search(
    pipeline: &SearchPipeline,
    req: &ServiceRequest,
) -> SearchResultOf<ServiceOutcome> {
    let as_of_unix = parse_as_of_bound(req.as_of.as_deref())?;
    let scope = validate_scope_vocabulary(req.scope.as_deref())?;
    let namespace = [&req.namespace, &req.current_namespace]
        .into_iter()
        .flatten()
        .find(|ns| !ns.is_empty())
        .or(req.current_namespace.as_ref());
    let search = pipeline.search(&SearchRequest {
        query: req.query.clone(),
        top_k: Some(req.top_k),
        source_filter: req.source_filter.clone(),
        tag_filter: req.tag_filter.clone(),
        namespace: NamesArg::from(namespace.cloned()),
        rrf_weights: rrf_weights(req.bm25_weight, req.dense_weight)?,
        context_window: (req.context_window > 0).then_some(req.context_window),
        as_of_unix,
        scope: NamesArg::from(scope.map(str::to_owned)),
        project_root: req.project_root.clone(),
        rerank: req.rerank,
        record: req.record,
        origin: req.origin.clone(),
        deadline: req.deadline,
        ..Default::default()
    })?;
    let stats = &search.stats;
    let mut hints = Vec::new();
    if req.rerank == Some(true) && !stats.rerank_applied {
        hints.push(RERANK_SKIPPED_HINT.to_owned());
    }
    if stats.dense_suppressed_mismatch {
        hints.push(dense_degraded_hint(stats.mismatch_detail.as_ref()));
    } else if !search.results.is_empty() && stats.dense_error.is_some() {
        hints.push(DENSE_LEG_DROPPED_HINT.to_owned());
    }
    if namespace.is_none_or(|ns| ns == NON_SYSTEM_NAMESPACES) && stats.hidden_system_ns > 0 {
        hints.push(hidden_namespace_hint(
            stats.hidden_system_ns,
            &stats.hidden_by_prefix,
            "result(s)",
        ));
    }
    Ok(ServiceOutcome { search, hints })
}

/// `rrf_weights_from`.
pub fn rrf_weights(bm25: Option<f64>, dense: Option<f64>) -> SearchResultOf<Option<Vec<f64>>> {
    if bm25.is_none() && dense.is_none() {
        return Ok(None);
    }
    let weights = [("bm25_weight", bm25), ("dense_weight", dense)];
    for (name, weight) in weights {
        let weight = weight.unwrap_or(1.0);
        let shown = mm_core::py::repr_float(weight);
        if !weight.is_finite() {
            return Err(SearchError::Weight(format!(
                "{name} must be a finite number, got {shown}."
            )));
        }
        if weight < 0.0 {
            return Err(SearchError::Weight(format!(
                "{name} must be >= 0, got {shown}."
            )));
        }
    }
    let pair = weights.map(|(_, w)| w.unwrap_or(1.0));
    if pair.iter().all(|w| *w == 0.0) {
        return Err(SearchError::Weight(
            "bm25_weight and dense_weight cannot both be zero — at least one leg must carry weight."
                .into(),
        ));
    }
    Ok(Some(pair.to_vec()))
}

/// `hidden_namespace_hint`: names each prefix that hid rows, and a query that finds them.
pub fn hidden_namespace_hint(total: i64, by_prefix: &[(String, i64)], noun: &str) -> String {
    let general = "(pass an explicit namespace to include them).";
    if by_prefix.is_empty() {
        return format!("{total} {noun} hidden in system namespaces {general}");
    }
    let mut prefixes: Vec<&(String, i64)> = by_prefix.iter().collect();
    prefixes.sort();
    let breakdown: Vec<String> = prefixes
        .iter()
        .map(|(p, n)| format!("{n} in {p}*"))
        .collect();
    let breakdown = breakdown.join(", ");
    // A prefix with one of these cannot be written as a glob that means itself.
    let quotable: Vec<&str> = prefixes
        .iter()
        .map(|(p, _)| p.as_str())
        .filter(|p| !p.contains(['%', '*', '\\', '"']))
        .collect();
    if quotable.is_empty() {
        return format!("{total} {noun} hidden in system namespaces: {breakdown} {general}");
    }
    let queries: Vec<String> = quotable
        .iter()
        .map(|p| format!("namespace=\"{p}*\""))
        .collect();
    let suffix = if quotable.len() < prefixes.len() {
        "to include the groups it names"
    } else if quotable.len() == 1 {
        "to include them"
    } else {
        "to include each group"
    };
    format!(
        "{total} {noun} hidden in system namespaces: {breakdown} (pass {} {suffix}).",
        queries.join(" or ")
    )
}

/// `_embedding_side`: `provider/model (Nd)`.
fn embedding_side(side: Option<&Value>) -> String {
    let Some(side) = side.filter(|s| s.is_object()) else {
        return "unknown".into();
    };
    let text = |key: &str| side.get(key).and_then(Value::as_str).unwrap_or("");
    let provider = match text("provider") {
        "" => "unknown",
        known => known,
    };
    let name = match text("model") {
        "" => provider.to_owned(),
        model => format!("{provider}/{model}"),
    };
    match side.get("dimension").and_then(Value::as_i64) {
        Some(dimension) => format!("{name} ({dimension}d)"),
        None => name,
    }
}

/// `dense_degraded_hint`.
pub fn dense_degraded_hint(mismatch: Option<&Value>) -> String {
    let detail = mismatch.map_or_else(String::new, |m| {
        format!(
            ": DB stored {}, config uses {}",
            embedding_side(m.get("stored")),
            embedding_side(m.get("configured"))
        )
    });
    let changed = mismatch
        .and_then(|m| m.get("changed_while_open"))
        .and_then(Value::as_bool);
    if changed == Some(true) {
        return format!(
            "dense retrieval did not contribute to this query — another process changed the \
             store's embedding settings while this one was running{detail}. Fix: check that the \
             configuration names the stored model, then restart this process."
        );
    }
    format!(
        "dense retrieval did not contribute to this query — the stored embeddings do not match \
         the configured embedding policy{detail}. Fix: run `mm embedding-reset` (CLI) or \
         mem_embedding_reset(mode=\"status\") (MCP) for the reset options \
         (docs/guides/configuration.md#reset-flow)."
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hidden_hint_names_queries_that_work() {
        let hint = |rows: &[(&str, i64)]| {
            let rows: Vec<_> = rows.iter().map(|(p, n)| ((*p).to_owned(), *n)).collect();
            hidden_namespace_hint(3, &rows, "result(s)")
        };
        assert_eq!(
            hint(&[("b:", 1), ("a:", 2)]),
            "3 result(s) hidden in system namespaces: 2 in a:*, 1 in b:* (pass \
             namespace=\"a:*\" or namespace=\"b:*\" to include each group)."
        );
        assert!(hint(&[("a%", 2)]).ends_with("(pass an explicit namespace to include them)."));
        assert!(hint(&[]).contains("namespaces (pass"));
    }
}
