//! The query/document embedding and reranking interfaces, implemented by mm-embed.

use crate::model::SearchResult;
use std::time::Instant;

/// What the store's stamp is compared with (`memtomem.embedding.identity`).
#[derive(Debug, Clone, PartialEq)]
pub struct EmbeddingIdentity {
    pub provider: String,
    pub model: String,
    pub dimension: usize,
    pub policy: String,
}

pub trait Embedder: Send + Sync {
    fn identity(&self) -> &EmbeddingIdentity;

    fn embed_query(&self, text: &str) -> anyhow::Result<Vec<f32>>;

    /// `embed_query` for a search with a deadline: a query still waiting its turn at `deadline`
    /// fails instead of running. One that started runs to its end.
    fn embed_query_by(&self, text: &str, deadline: Option<Instant>) -> anyhow::Result<Vec<f32>> {
        let _ = deadline;
        self.embed_query(text)
    }

    /// Vectors to store. A model with a fixed budget refuses a text that does not fit.
    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>>;

    /// Document text for a similarity lookup whose vector is never stored, so an over-long text
    /// is cut instead of refused (`memtomem.embedding.probe`).
    fn embed_probe(&self, text: &str) -> anyhow::Result<Vec<f32>>;
}

pub trait Reranker: Send + Sync {
    /// At most `top_k` results, best first, with `source` "reranked" and new ranks. When the
    /// model cannot score them the first `top_k` come back as they were.
    fn rerank(
        &self,
        query: &str,
        results: &[SearchResult],
        top_k: usize,
    ) -> anyhow::Result<Vec<SearchResult>>;
}
