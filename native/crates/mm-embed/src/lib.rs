//! Tokenizer, ONNX inference, the model cache, and the resident process that keeps a model
//! warm. Python source: `embedding/` and `search/reranker/`.

mod artifact;
pub mod cache;
pub mod catalog;
pub mod config;
mod download;
mod endpoint;
pub mod error;
mod http;
pub mod identity;
pub mod language;
pub mod local;
mod memory;
mod ort;
mod pool;
pub mod remote;
pub mod resident;
mod scripts_table;
mod tokenizer;
pub mod warn;

pub use download::Progress;
pub use ort::{available as has_runtime, version as runtime_version};

use config::{EmbeddingSettings, RerankSettings, ResidentOptions};
use error::{EmbedError, Kind, Result};
use local::{FastEmbedReranker, LocalEmbedder, LocalScorer};
use mm_core::embed::{Embedder, EmbeddingIdentity, Reranker};

/// `NoopEmbedder`: `provider = "none"`, where search is by keyword only.
struct NoEmbedder(EmbeddingIdentity);

impl Embedder for NoEmbedder {
    fn identity(&self) -> &EmbeddingIdentity {
        &self.0
    }

    fn embed_query(&self, _: &str) -> anyhow::Result<Vec<f32>> {
        Ok(Vec::new())
    }

    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>> {
        Ok(vec![Vec::new(); texts.len()])
    }

    fn embed_probe(&self, _: &str) -> anyhow::Result<Vec<f32>> {
        Ok(Vec::new())
    }
}

/// `create_embedder`. A local model runs in the resident process when `resident` says how to
/// start it, and in this process otherwise. Nothing loads or connects before the first text.
pub fn create_embedder(
    settings: EmbeddingSettings,
    resident: Option<ResidentOptions>,
    progress: Box<Progress>,
) -> Result<Box<dyn Embedder>> {
    match settings.provider.to_lowercase().as_str() {
        "none" => Ok(Box::new(NoEmbedder(identity::identity(&settings)?))),
        "onnx" => Ok(match resident {
            Some(options) => Box::new(resident::ResidentEmbedder::new(
                settings, options, progress,
            )?),
            None => Box::new(LocalEmbedder::new(settings, progress)?),
        }),
        _ => Ok(Box::new(remote::RemoteEmbedder::new(settings)?)),
    }
}

/// `create_reranker` for a configuration with reranking enabled.
pub fn create_reranker(
    settings: RerankSettings,
    resident: Option<ResidentOptions>,
    progress: Box<Progress>,
) -> Result<Box<dyn Reranker>> {
    match settings.provider.to_lowercase().as_str() {
        "fastembed" => Ok(match resident {
            Some(options) => Box::new(FastEmbedReranker(resident::ResidentScorer::new(
                settings, options, progress,
            )?)),
            None => Box::new(FastEmbedReranker(LocalScorer::new(&settings, progress)?)),
        }),
        "cohere" => Ok(Box::new(remote::CohereReranker::new(settings)?)),
        "local" => Err(EmbedError::unsupported(
            "rerank.provider=local needs sentence-transformers, which only the Python program loads",
        )),
        _ => Err(EmbedError::new(
            Kind::Config,
            format!(
                "Unknown reranker provider: '{}'. Supported: cohere, local, fastembed",
                settings.provider
            ),
        )),
    }
}

/// The `dense_error` a search reports for a failed embedding (`_leg_error_text`).
pub fn leg_error_text(error: &anyhow::Error) -> String {
    match error.downcast_ref::<EmbedError>() {
        Some(e) => e.leg_text(),
        None => "Exception — details are in the server log".into(),
    }
}
