//! `memtomem.embedding.identity` and the mismatch record of `SqliteBackend`.

use mm_core::embed::EmbeddingIdentity;
use mm_core::py;
use serde_json::{Value, json};

/// Lower-cased alias or full id, and the id FastEmbed registers (`embedding/aliases.py`).
const EMBEDDER_IDS: [(&str, &str); 10] = [
    ("multilingual-e5-small", "intfloat/multilingual-e5-small"),
    ("all-minilm-l6-v2", "sentence-transformers/all-MiniLM-L6-v2"),
    ("bge-small-en-v1.5", "BAAI/bge-small-en-v1.5"),
    ("bge-m3", "BAAI/bge-m3"),
    ("embeddinggemma-2", "onnx-community/embeddinggemma-2-ONNX"),
    (
        "intfloat/multilingual-e5-small",
        "intfloat/multilingual-e5-small",
    ),
    (
        "sentence-transformers/all-minilm-l6-v2",
        "sentence-transformers/all-MiniLM-L6-v2",
    ),
    ("baai/bge-small-en-v1.5", "BAAI/bge-small-en-v1.5"),
    ("baai/bge-m3", "BAAI/bge-m3"),
    (
        "onnx-community/embeddinggemma-2-onnx",
        "onnx-community/embeddinggemma-2-ONNX",
    ),
];

fn canonical(model: &str) -> &str {
    let lower = model.to_lowercase();
    EMBEDDER_IDS
        .iter()
        .find(|(k, _)| *k == lower)
        .map_or(model, |(_, id)| id)
}

fn is_onnx(provider: &str) -> bool {
    py::strip(provider).to_lowercase() == "onnx"
}

fn same_model(provider_a: &str, a: &str, provider_b: &str, b: &str) -> bool {
    a == b || (is_onnx(provider_a) && is_onnx(provider_b) && canonical(a) == canonical(b))
}

/// `embedding_identity_complete`: a real provider needs a model.
pub(crate) fn complete(provider: &str, model: &str) -> bool {
    !py::strip(provider).is_empty()
        && (provider.to_lowercase() == "none" || !py::strip(model).is_empty())
}

/// `model_mismatch_for_stamp`: the stored provider and model when they do not fit the configured.
pub fn model_mismatch_for_stamp(
    stored_provider: Option<&str>,
    stored_model: Option<&str>,
    provider: &str,
    model: &str,
) -> Option<(String, String)> {
    if stored_provider.is_none() && stored_model.is_none() {
        return None;
    }
    let (sp, sm) = (stored_provider.unwrap_or(""), stored_model.unwrap_or(""));
    let configured = py::strip(provider).to_lowercase();
    let real = !configured.is_empty() && configured != "none";
    let differs = !provider.is_empty()
        && (!model.is_empty() || real)
        && (sp != provider || !same_model(sp, sm, provider, model));
    (!complete(sp, sm) || differs).then(|| (sp.to_owned(), sm.to_owned()))
}

/// The embedding stamp rows of `_memtomem_meta`.
#[derive(Debug, Clone, Default, PartialEq)]
pub(crate) struct Stamp {
    pub dimension: Option<String>,
    pub provider: Option<String>,
    pub model: Option<String>,
    pub policy: Option<String>,
    pub max_tokens: Option<String>,
}

pub(crate) fn stamp_int(raw: Option<&String>) -> Option<i64> {
    raw.and_then(|v| py::int_from_str(v).ok())
        .and_then(|n| i64::try_from(n).ok())
}

/// What `SqliteBackend.embedding_mismatch` is built from, recorded when the store was opened.
#[derive(Debug, Clone, Default)]
pub struct Mismatch {
    /// `(stored, configured)`.
    pub dimension: Option<(i64, i64)>,
    pub model: Option<(String, String)>,
    /// The stored fingerprint and token cap.
    pub policy: Option<(String, Option<i64>)>,
}

/// The configured side, as the backend was built with it.
#[derive(Debug, Clone, Default)]
pub(crate) struct Configured {
    pub dimension: i64,
    pub provider: String,
    pub model: String,
    pub policy: String,
    pub max_tokens: Option<i64>,
}

impl Mismatch {
    pub fn is_none(&self) -> bool {
        self.dimension.is_none() && self.model.is_none() && self.policy.is_none()
    }

    /// `SqliteBackend.embedding_mismatch`; `None` when everything fits.
    pub(crate) fn to_value(&self, stamp: &Stamp, dim: i64, cfg: &Configured) -> Option<Value> {
        if self.is_none() {
            return None;
        }
        let (stored_dim, cfg_dim) = self.dimension.unwrap_or((dim, dim));
        let (provider, model) = match &self.model {
            Some(pair) => pair.clone(),
            None if stamp.provider.is_some() || stamp.model.is_some() => (
                stamp.provider.clone().unwrap_or_default(),
                stamp.model.clone().unwrap_or_default(),
            ),
            None => (cfg.provider.clone(), cfg.model.clone()),
        };
        let (stored_policy, stored_max) = match &self.policy {
            Some((policy, max)) => (Some(policy.clone()), *max),
            None if stamp.policy.is_some() => (Some(cfg.policy.clone()), cfg.max_tokens),
            None => (None, None),
        };
        Some(json!({
            "dimension_mismatch": self.dimension.is_some(),
            "model_mismatch": self.model.is_some(),
            "policy_mismatch": self.policy.is_some(),
            "changed_while_open": false,
            "stored": {
                "dimension": stored_dim,
                "provider": provider,
                "model": model,
                "policy_fingerprint": stored_policy,
                "max_sequence_tokens": stored_max,
            },
            "configured": {
                "dimension": cfg_dim,
                "provider": cfg.provider,
                "model": cfg.model,
                "policy_fingerprint": cfg.policy,
                "max_sequence_tokens": cfg.max_tokens,
            },
        }))
    }
}

/// Whether two policy fingerprints conflict; a missing side is unknown, not a conflict.
pub(crate) fn policies_differ(stored: Option<&String>, configured: &str) -> bool {
    !configured.is_empty() && stored.is_some_and(|s| s != configured)
}

/// `_stale_probe_error`: the mismatch when `probe` is not what the stamp describes.
pub(crate) fn stale_probe(
    now: &Stamp,
    opened: &Stamp,
    recorded: &Mismatch,
    probe: &EmbeddingIdentity,
) -> Option<Value> {
    let dim = stamp_int(now.dimension.as_ref());
    let dim_differs = dim.is_some_and(|d| d != probe.dimension as i64);
    let model_differs = model_mismatch_for_stamp(
        now.provider.as_deref(),
        now.model.as_deref(),
        &probe.provider,
        &probe.model,
    )
    .is_some();
    let policy_differs = policies_differ(now.policy.as_ref(), &probe.policy);
    if !(dim_differs || model_differs || policy_differs) {
        return None;
    }
    let identity = |s: &Stamp| Stamp {
        max_tokens: None,
        ..s.clone()
    };
    Some(json!({
        "dimension_mismatch": dim_differs,
        "model_mismatch": model_differs,
        "policy_mismatch": policy_differs,
        "stored": {
            "dimension": dim,
            "provider": now.provider,
            "model": now.model,
            "policy_fingerprint": now.policy,
            "max_sequence_tokens": stamp_int(now.max_tokens.as_ref()),
        },
        "configured": {
            "dimension": probe.dimension,
            "provider": probe.provider,
            "model": probe.model,
            "policy_fingerprint": probe.policy,
        },
        "changed_while_open": recorded.is_none() || identity(now) != identity(opened),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stamp_rules() {
        let m = |sp, sm, p, c| model_mismatch_for_stamp(sp, sm, p, c).is_some();
        assert!(!m(None, None, "onnx", "bge-m3"));
        assert!(!m(Some("onnx"), Some("bge-m3"), "onnx", "BAAI/bge-m3"));
        assert!(m(Some("ollama"), Some("bge-m3"), "onnx", "bge-m3"));
        assert!(m(Some("onnx"), None, "onnx", "bge-m3"));
        assert!(m(None, Some("bge-m3"), "none", ""));
        assert!(!m(Some("onnx"), Some("bge-m3"), "none", ""));
        assert!(m(Some("onnx"), Some("bge-m3"), "onnx", ""));
    }
}
