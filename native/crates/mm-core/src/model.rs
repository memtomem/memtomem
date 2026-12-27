//! `memtomem.models`: the chunk and the search result.

use serde::{Deserialize, Serialize};

use crate::labels::Labels;

/// `ChunkMetadata`. Paths stay as the stored string: that spelling is the row's key.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct ChunkMetadata {
    pub source_file: String,
    pub heading_hierarchy: Labels,
    pub chunk_type: String,
    pub start_line: i64,
    pub end_line: i64,
    pub language: String,
    pub tags: Labels,
    pub namespace: String,
    pub overlap_before: i64,
    pub overlap_after: i64,
    pub parent_context: String,
    pub file_context: String,
    pub valid_from_unix: Option<i64>,
    pub valid_to_unix: Option<i64>,
    pub scope: String,
    pub project_root: Option<String>,
    pub origin: Option<String>,
    pub source_span_hash: Option<String>,
    pub retrieval_context: String,
    pub redaction_count: i64,
    pub source_read_only: bool,
}

/// `Chunk`. Timestamps keep the stored ISO-8601 text; parse at the point of use.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
pub struct Chunk {
    pub id: String,
    pub content: String,
    pub content_hash: String,
    pub metadata: ChunkMetadata,
    pub created_at: String,
    pub updated_at: String,
    /// What Python logs of the stored fields it could not read and gave a stand-in.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct ContextInfo {
    pub window_before: Vec<Chunk>,
    pub window_after: Vec<Chunk>,
    pub chunk_position: i64,
    pub total_chunks_in_file: i64,
    pub context_tier_used: Option<&'static str>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SearchResult {
    pub chunk: Chunk,
    pub score: f64,
    pub rank: usize,
    /// "bm25", "dense", "fused", "reranked", "recall".
    pub source: &'static str,
    pub context: Option<ContextInfo>,
    pub via_session_summary: bool,
}
