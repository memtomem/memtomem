//! `memtomem.search.pipeline.RetrievalStats`.

use serde_json::Value;

#[derive(Debug, Clone, Default, PartialEq)]
pub struct RetrievalStats {
    pub bm25_candidates: usize,
    pub dense_candidates: usize,
    pub fused_total: usize,
    pub final_total: usize,
    pub bm25_error: Option<String>,
    pub dense_error: Option<String>,
    pub dense_error_code: Option<&'static str>,
    pub hidden_system_ns: i64,
    /// In configured prefix order; prefixes that hid nothing are absent.
    pub hidden_by_prefix: Vec<(String, i64)>,
    pub rerank_applied: bool,
    /// "rerank", "rrf", "bm25", "dense" or "none".
    pub score_scale: Option<&'static str>,
    pub reranker_model: Option<String>,
    pub query_run_id: Option<String>,
    pub cache_hit: bool,
    pub latency_ms: Option<f64>,
    pub expansion_failed: bool,
    pub rescue_failed: bool,
    pub dense_suppressed_mismatch: bool,
    /// The `embedding_mismatch` object, with the key order Python builds it in.
    pub mismatch_detail: Option<Value>,
}
