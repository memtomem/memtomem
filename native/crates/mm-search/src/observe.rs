//! What a search records once its results are known: access counts and the query-run row.

use std::time::{Duration, Instant};

use mm_core::isotime::{now_unix, utc_isoformat_seconds};
use mm_core::model::SearchResult;
use mm_core::py::{push_json_float, push_json_str};
use mm_core::stats::RetrievalStats;
use mm_store::{Observation, Store};
use sha2::{Digest, Sha256};

use crate::config::{EmbedderInfo, SearchSection};
use crate::fusion::head;
use crate::pipeline::{NamesArg, SearchRequest};

/// Writes left for after the output. Python makes them before it prints, and a failure there
/// changes neither the output nor the exit code; it is logged.
#[derive(Debug, Default)]
pub struct PendingWrites {
    pub(crate) accessed: Vec<String>,
    pub(crate) observation: Option<Box<Observation>>,
}

impl PendingWrites {
    pub fn is_empty(&self) -> bool {
        self.accessed.is_empty() && self.observation.is_none()
    }

    /// Makes the writes, each in its own transaction, and returns what Python would log about
    /// the ones that failed. `wait` bounds the time spent on another process's lock.
    pub fn settle(self, store: &Store, wait: Duration) -> Vec<String> {
        let started = Instant::now();
        let mut log = Vec::new();
        if let Err(e) = store.increment_access(&self.accessed, wait) {
            log.push(format!("Background task failed: {e}"));
        }
        let left = wait.saturating_sub(started.elapsed());
        if let Some(o) = self.observation
            && store.save_search_observation(&o, left).is_err()
        {
            log.push(format!(
                "search observation persistence failed for run {}; the run ID stays unresolvable",
                o.run_id
            ));
        }
        log
    }
}

/// A JSON value, written with the separators given.
enum Json<'a> {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(&'a str),
    List(Vec<Json<'a>>),
    /// In the order it is written; callers sort the keys where Python does.
    Dict(Vec<(&'static str, Json<'a>)>),
}

impl<'a> Json<'a> {
    fn opt(s: Option<&'a str>) -> Self {
        s.map_or(Self::Null, Self::Str)
    }

    fn write(&self, out: &mut String, comma: &str, colon: &str) {
        match self {
            Self::Null => out.push_str("null"),
            Self::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Self::Int(n) => out.push_str(&n.to_string()),
            Self::Float(x) => push_json_float(out, *x),
            Self::Str(s) => push_json_str(out, s, false),
            Self::List(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    out.push_str(if i > 0 { comma } else { "" });
                    item.write(out, comma, colon);
                }
                out.push(']');
            }
            Self::Dict(items) => {
                out.push('{');
                for (i, (key, item)) in items.iter().enumerate() {
                    out.push_str(if i > 0 { comma } else { "" });
                    push_json_str(out, key, false);
                    out.push_str(colon);
                    item.write(out, comma, colon);
                }
                out.push('}');
            }
        }
    }

    fn text(&self, comma: &str, colon: &str) -> String {
        let mut out = String::new();
        self.write(&mut out, comma, colon);
        out
    }
}

fn names(arg: &NamesArg) -> Json<'_> {
    match arg {
        NamesArg::Unset => Json::Null,
        NamesArg::One(s) => Json::Str(s),
        NamesArg::List(items) => Json::List(items.iter().map(|s| Json::Str(s)).collect()),
    }
}

fn count(n: usize) -> Json<'static> {
    Json::Int(n as i64)
}

fn query_language(query: &str) -> &'static str {
    if query
        .chars()
        .any(|c| ('\u{ac00}'..='\u{d7a3}').contains(&c))
    {
        "ko"
    } else if query.chars().any(|c| c.is_ascii_alphabetic()) {
        "en"
    } else {
        "other"
    }
}

/// A random version 4 UUID.
fn run_id() -> Option<String> {
    let mut b = [0_u8; 16];
    getrandom::fill(&mut b).ok()?;
    b[6] = b[6] & 0x0f | 0x40;
    b[8] = b[8] & 0x3f | 0x80;
    let hex: String = b.iter().map(|x| format!("{x:02x}")).collect();
    Some(
        [
            &hex[..8],
            &hex[8..12],
            &hex[12..16],
            &hex[16..20],
            &hex[20..],
        ]
        .join("-"),
    )
}

/// Everything `_record_ranked_search` is given besides the request.
pub(crate) struct Ran<'a> {
    pub query: &'a str,
    pub embedding: Vec<f32>,
    pub results: &'a [SearchResult],
    pub stats: &'a RetrievalStats,
    pub top_k: i64,
    pub weights: [f64; 2],
    pub has_metadata: bool,
}

/// `_record_ranked_search`: the row, stamped now.
pub(crate) fn observe(
    ran: Ran,
    req: &SearchRequest,
    cfg: &SearchSection,
    embedder: &EmbedderInfo,
) -> Option<Box<Observation>> {
    let stats = ran.stats;
    let origin = match req.origin.as_str() {
        known @ ("web" | "cli" | "mcp" | "shell" | "langgraph") => known,
        _ => "internal",
    };
    let reranker = || Json::opt(stats.reranker_model.as_deref());
    let profile = || {
        Json::Dict(vec![
            ("bm25_candidates", Json::Int(cfg.bm25_candidates)),
            ("bm25_enabled", Json::Bool(cfg.enable_bm25)),
            ("dense_candidates", Json::Int(cfg.dense_candidates)),
            ("dense_enabled", Json::Bool(cfg.enable_dense)),
            ("embedding_dimension", count(embedder.dimension)),
            ("embedding_model", Json::Str(&embedder.model_name)),
            ("embedding_provider", Json::Str(embedder.class_name)),
            ("rerank_applied", Json::Bool(stats.rerank_applied)),
            ("reranker", reranker()),
            (
                "rrf_weights",
                Json::List(ran.weights.map(Json::Float).into()),
            ),
        ])
    };
    let digest = Sha256::digest(profile().text(",", ":").as_bytes());
    let profile_id: String = digest.iter().map(|b| format!("{b:02x}")).collect();
    let observation = Json::Dict(vec![
        ("bm25_candidates", count(stats.bm25_candidates)),
        ("bm25_degraded", Json::Bool(stats.bm25_error.is_some())),
        ("cache_hit", Json::Bool(stats.cache_hit)),
        ("dense_candidates", count(stats.dense_candidates)),
        ("dense_degraded", Json::Bool(stats.dense_error.is_some())),
        (
            "filters",
            Json::Dict(vec![
                ("has_as_of", Json::Bool(req.as_of_unix.is_some())),
                ("has_metadata_filter", Json::Bool(ran.has_metadata)),
                ("has_source_filter", Json::Bool(req.source_filter.is_some())),
                ("has_tag_filter", Json::Bool(req.tag_filter.is_some())),
                ("namespace", names(&req.namespace)),
                ("scope", names(&req.scope)),
            ]),
        ),
        ("final_total", count(stats.final_total)),
        (
            "latency_ms",
            stats.latency_ms.map_or(Json::Null, Json::Float),
        ),
        ("origin", Json::Str(origin)),
        ("profile", profile()),
        ("profile_id", Json::Str(&profile_id)),
        ("purpose", Json::Str("search")),
        ("query_language", Json::Str(query_language(ran.query))),
        ("reranker", reranker()),
        ("score_scale", Json::opt(stats.score_scale)),
        ("top_k", Json::Int(ran.top_k)),
    ])
    .text(", ", ": ");
    let shown = head(ran.results.iter().collect(), ran.top_k);
    let snapshot = Json::List(
        shown
            .iter()
            .map(|r| {
                let meta = &r.chunk.metadata;
                let name = meta.source_file.rsplit(std::path::MAIN_SEPARATOR).next();
                let headings = meta
                    .heading_hierarchy
                    .iter()
                    .map(|h| Json::Str(h))
                    .collect();
                Json::Dict(vec![
                    ("chunk_id", Json::Str(&r.chunk.id)),
                    ("rank", count(r.rank)),
                    ("score", Json::Float(r.score)),
                    ("source_name", Json::Str(name.unwrap_or(""))),
                    ("content_hash", Json::Str(&r.chunk.content_hash)),
                    ("heading_hierarchy", Json::List(headings)),
                    ("namespace", Json::Str(&meta.namespace)),
                    ("language", Json::Str(&meta.language)),
                ])
            })
            .collect(),
    )
    .text(", ", ": ");
    Some(Box::new(Observation {
        run_id: run_id()?,
        query_text: ran.query.to_owned(),
        query_embedding: ran.embedding,
        result_ids: shown.iter().map(|r| r.chunk.id.clone()).collect(),
        result_scores: shown.iter().map(|r| r.score).collect(),
        observation_json: observation,
        result_snapshot_json: snapshot,
        project_root: req.project_root.clone(),
        scope: match &req.scope {
            NamesArg::Unset => None,
            NamesArg::One(s) => Some(vec![s.clone()]),
            NamesArg::List(items) => Some(items.clone()),
        },
        created_at: utc_isoformat_seconds(now_unix()),
    }))
}
