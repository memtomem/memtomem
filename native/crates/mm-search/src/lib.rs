//! The search pipeline (`memtomem.search`) and its service layer
//! (`memtomem.services.search_service`). See ../../../DESIGN.md.

pub mod config;
mod entities;
mod error;
mod expansion;
mod fusion;
mod letter_tables;
mod mmr;
mod modifiers;
mod observe;
pub mod pipeline;
pub mod rerank;
pub mod service;
mod visibility;

pub use config::{EmbedderInfo, PipelineConfig};
pub use error::{Deadline, SearchError, SearchResultOf};
pub use fusion::reciprocal_rank_fusion;
pub use observe::PendingWrites;
pub use pipeline::{
    NamesArg, PublicError, SearchOutcome, SearchPipeline, SearchRequest, neighbors,
};
pub use rerank::{RerankError, Reranker};
pub use service::{ServiceOutcome, ServiceRequest, hidden_namespace_hint, run_search};
