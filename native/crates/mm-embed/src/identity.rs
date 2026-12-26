//! `EmbeddingIdentity.from_config` and `embedding_policy_fingerprint`.

use crate::artifact;
use crate::catalog::{
    self, E5_REVISION, E5_TOKENIZER_SHA256, EMBEDDINGGEMMA2_REVISION,
    EMBEDDINGGEMMA2_TOKENIZER_SHA256, resolve_embedder_id,
};
use crate::config::EmbeddingSettings;
use crate::error::{EmbedError, Kind, Result};
use mm_core::embed::EmbeddingIdentity;

pub fn policy_fingerprint(settings: &EmbeddingSettings) -> Result<String> {
    let provider = mm_core::py::strip(&settings.provider).to_lowercase();
    if provider != "onnx" {
        return Ok(format!(
            "{}:v1",
            if provider.is_empty() {
                "none"
            } else {
                &provider
            }
        ));
    }
    let mut extra = String::new();
    if catalog::is_e5(&settings.model) {
        extra =
            format!(":e5={E5_REVISION}:tokenizer={E5_TOKENIZER_SHA256}:mean:l2:query-passage:v1");
    } else if resolve_embedder_id(&settings.model) == catalog::EMBEDDINGGEMMA2_MODEL {
        extra = format!(
            ":embeddinggemma2={EMBEDDINGGEMMA2_REVISION}:tokenizer={EMBEDDINGGEMMA2_TOKENIZER_SHA256}\
             :sentence-embedding:l2:retrieval-prompts:v1"
        );
    }
    if settings.onnx_variant != "fp32" {
        let digest = artifact::manifest_digest(&settings.onnx_artifact_path)
            .map_err(|e| EmbedError::new(Kind::Config, e))?;
        extra += &format!(":{}:{digest}", settings.onnx_variant);
    }
    Ok(format!(
        "onnx:v1:max_sequence_tokens={}{extra}",
        settings.max_sequence_tokens
    ))
}

pub fn identity(settings: &EmbeddingSettings) -> Result<EmbeddingIdentity> {
    Ok(EmbeddingIdentity {
        provider: settings.provider.clone(),
        model: settings.model.clone(),
        dimension: settings.dimension,
        policy: policy_fingerprint(settings)?,
    })
}
