//! `mem_search` and `mem_recall`.

use super::format::{self, Envelope};
use super::{Context, hint_tail, within};
use crate::args::Args;
use crate::backend::{Answer, RecallRequest, SearchRequest, SearchStats};
use crate::dates::parse_recall_date;
use crate::json::Json;
use crate::text::str_repr;
use mm_core::py;

const MAX_QUERY_LENGTH: usize = 10_000;

/// A window wider than any file reads as the widest one.
fn clamp(value: &Json) -> i64 {
    match value {
        Json::Int(i) => *i,
        Json::Big(s) if s.starts_with('-') => i64::MIN,
        _ => i64::MAX,
    }
}

pub fn search(args: &Args, cx: &Context) -> Answer<String> {
    let query = args.string("query");
    if py::strip(&query).is_empty() {
        return Ok("Error: query cannot be empty.".into());
    }
    if let Some(count) = format::over(&query, MAX_QUERY_LENGTH) {
        return Ok(format!(
            "Error: query too long (max 10,000 characters, got {count})."
        ));
    }
    let top_k = match within(args.int("top_k"), 1, 100) {
        Ok(k) => k,
        Err(given) => {
            return Ok(format!(
                "Error: top_k must be between 1 and 100, got {given}."
            ));
        }
    };
    let deadline = args.int("deadline_ms");
    if !deadline.is_null() && clamp(deadline) < 1 {
        let given = deadline.repr();
        return Ok(format!(
            "Error: deadline_ms must be a positive integer, got {given}."
        ));
    }
    let mut layout = args.string("output_format");
    if layout == "compact" && args.flag("verbose") {
        layout = "verbose".into();
    }
    let request = SearchRequest {
        query,
        top_k: top_k as usize,
        source_filter: args.optional("source_filter"),
        tag_filter: args.optional("tag_filter"),
        namespace: args.optional("namespace"),
        current_namespace: cx.ambient.namespace.clone(),
        as_of: args.optional("as_of"),
        bm25_weight: args.number("bm25_weight"),
        dense_weight: args.number("dense_weight"),
        context_window: clamp(args.int("context_window")),
        scope: args.optional("scope"),
        rerank: args.optional_flag("rerank"),
        record: args.flag("record"),
        deadline_ms: (!deadline.is_null()).then(|| clamp(deadline)),
    };
    cx.backend.check_search(&request)?;
    (cx.open)()?;
    let mut found = cx.backend.search(&request, cx.cancel)?;
    // The per-search notice names the same dimensions and the same fix, and leaves the
    // once-per-process one for a write.
    if !found.stats.dense_suppressed_mismatch {
        found.hints.extend(cx.announce_mismatch()?);
    }
    let structured = layout == "structured";
    if found.results.is_empty() {
        let filtered = request
            .source_filter
            .as_deref()
            .is_some_and(|f| !f.is_empty());
        return empty(
            filtered,
            structured,
            &found.stats,
            found.hints,
            request.record,
        );
    }
    let stats = &found.stats;
    if structured {
        return format::structured(
            &found.results,
            &Envelope {
                hints: &found.hints,
                score_scale: stats.score_scale.as_deref(),
                reranker: stats.reranker_model.as_deref(),
                query_run_id: stats.query_run_id.as_deref(),
                recorded: Some(request.record),
            },
        );
    }
    let verbose = layout == "verbose";
    let mut out = format::results(&found.results, verbose)?;
    if stats.bm25_error.is_some() && !verbose {
        out += "\n\n(Note: keyword index unavailable — results from semantic search only)";
    }
    if verbose {
        out += &format!("\n\n---\npipeline: {}", pipeline(stats));
    }
    for hint in &found.hints {
        out += &format!("\n\n({hint})");
    }
    Ok(out)
}

fn pipeline(stats: &SearchStats) -> String {
    let mut parts = Vec::new();
    for (label, count) in [
        ("BM25", stats.bm25_candidates),
        ("Dense", stats.dense_candidates),
        ("RRF", stats.fused_total),
    ] {
        if count != 0 {
            parts.push(format!("{label}:{count}"));
        }
    }
    parts.push(format!("Final:{}", stats.final_total));
    for (label, error) in [
        ("BM25-err", &stats.bm25_error),
        ("Dense-err", &stats.dense_error),
    ] {
        if let Some(text) = error {
            parts.push(format!("{label}:{text}"));
        }
    }
    parts.join(" → ")
}

fn empty(
    filtered: bool,
    structured: bool,
    stats: &SearchStats,
    mut hints: Vec<String>,
    recorded: bool,
) -> Answer<String> {
    let filter_note = (filtered && stats.fused_total > 0).then(|| {
        format!(
            "No results match your filters ({} results found before filtering). \
             Try a broader filter or remove source_filter.",
            stats.fused_total
        )
    });
    let errors = (stats.bm25_error.as_deref(), stats.dense_error.as_deref());
    if structured {
        hints.extend(filter_note);
        match errors {
            (Some(bm25), Some(dense)) => hints.push(format!(
                "Search unavailable: both keyword and semantic search failed. \
                 BM25: {bm25}; Dense: {dense}"
            )),
            (Some(bm25), None) => hints.push(format!("keyword search unavailable: {bm25}")),
            (None, Some(dense)) => hints.push(format!("semantic search unavailable: {dense}")),
            (None, None) => {}
        }
        return format::structured(
            &[],
            &Envelope {
                hints: &hints,
                query_run_id: stats.query_run_id.as_deref(),
                recorded: Some(recorded),
                ..Envelope::default()
            },
        );
    }
    let message = filter_note.unwrap_or_else(|| match errors {
        (Some(bm25), Some(dense)) => format!(
            "Search unavailable: both keyword and semantic search failed.\n\
             - BM25: {bm25}\n- Dense: {dense}"
        ),
        (Some(bm25), None) => {
            format!("No results found. (Note: keyword search unavailable: {bm25})")
        }
        (None, Some(dense)) => {
            format!("No results found. (Note: semantic search unavailable: {dense})")
        }
        (None, None) => "No results found.".into(),
    });
    Ok(message + &hint_tail(&hints))
}

pub fn recall(args: &Args, cx: &Context) -> Answer<String> {
    let limit = match within(args.int("limit"), 1, 500) {
        Ok(limit) => limit,
        Err(given) => {
            return Ok(format!(
                "Error: limit must be between 1 and 500, got {given}."
            ));
        }
    };
    let scope = args.optional("scope");
    cx.backend.check_scope(scope.as_deref())?;
    (cx.open)()?;
    let named = |key: &str| args.optional(key).filter(|v| !v.is_empty());
    let (since, until) = (named("since"), named("until"));
    let bound = |text: &Option<String>, end| {
        text.as_deref()
            .map(|t| parse_recall_date(t, end))
            .transpose()
    };
    let bounds = bound(&since, false).and_then(|from| Ok((from, bound(&until, true)?)));
    let (from, to) = match bounds {
        Ok(bounds) => bounds,
        Err(text) => return Ok(format!("Error: {text}")),
    };
    if let (Some(from), Some(to)) = (&from, &to)
        && from >= to
    {
        return Ok("Error: 'since' must be earlier than 'until'.".into());
    }
    let namespace = named("namespace").or_else(|| cx.ambient.namespace.clone());
    let source_filter = args.optional("source_filter");
    let found = cx.backend.recall(&RecallRequest {
        since: from.map(|d| d.isoformat()),
        until: to.map(|d| d.isoformat()),
        source_filter: source_filter.clone(),
        tag_filter: args.optional("tag_filter"),
        namespace: namespace.clone(),
        limit: limit as usize,
        scope,
    })?;
    let mut hints: Vec<String> = found.hidden_hint.into_iter().collect();
    hints.extend(cx.announce_mismatch()?);
    if args.string("output_format") == "structured" {
        return format::recall_structured(&found.chunks, &hints);
    }
    let tail = hint_tail(&hints);
    if found.chunks.is_empty() {
        let mut filters = Vec::new();
        filters.extend(since.map(|s| format!("since={s}")));
        filters.extend(until.map(|u| format!("until={u}")));
        let source = source_filter.filter(|s| !s.is_empty());
        filters.extend(source.map(|s| format!("source={}", str_repr(&s))));
        filters.extend(namespace.map(|n| format!("namespace={}", str_repr(&n))));
        let suffix = if filters.is_empty() {
            String::new()
        } else {
            format!(" ({})", filters.join(", "))
        };
        return Ok(format!("No memories found{suffix}.{tail}"));
    }
    let count = found.chunks.len();
    let mut header = format!(
        "Found {count} memor{}",
        if count == 1 { "y" } else { "ies" }
    );
    if since.is_some() || until.is_some() {
        header += &format!(
            " ({} → {})",
            since.as_deref().unwrap_or("…"),
            until.as_deref().unwrap_or("now")
        );
    }
    Ok(format!(
        "{header}:\n\n{}{tail}",
        format::recall_compact(&found.chunks)?.join("\n\n")
    ))
}
