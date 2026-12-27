//! `memtomem.embedding.profiles`, `embeddinggemma` and `aliases`: what a configuration derives
//! from the embedding model it names.

use std::path::Path;

use sha2::{Digest, Sha256};

use super::schema::{EmbeddingConfig, Section};
use super::validate::expand_setting_path;
use super::{Loader, Raw};
use crate::error::{Class, CoreError, Result, strerror};
use crate::paths::{Env, resolve};
use crate::py;
use crate::pyjson::Val;

pub const E5_MODEL: &str = "intfloat/multilingual-e5-small";
pub const E5_REVISION: &str = "614241f622f53c4eeff9890bdc4f31cfecc418b3";
pub const E5_TOKENIZER: &str =
    "model:intfloat/multilingual-e5-small@614241f622f53c4eeff9890bdc4f31cfecc418b3";
pub const E5_TOKENIZER_SHA256: &str =
    "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39";
pub const BGE_M3_MODEL: &str = "BAAI/bge-m3";
pub const EMBEDDINGGEMMA2_MODEL: &str = "onnx-community/embeddinggemma-2-ONNX";
pub const EMBEDDINGGEMMA2_REVISION: &str = "daa72c51243991dfcaf9f9137d2c573d8f7790c0";
pub const EMBEDDINGGEMMA2_TOKENIZER_SHA256: &str =
    "4d777ef5bdc1aa36227abdfb77c3e49e7b9c892d16e1b6bda41c393504828be4"; // gitleaks:allow

/// `resolve_embedder_id`: a known short name or id, in any case, as its canonical id.
pub fn resolve_embedder_id(model: &str) -> &str {
    match py::lower(model).as_str() {
        "multilingual-e5-small" | "intfloat/multilingual-e5-small" => E5_MODEL,
        "all-minilm-l6-v2" | "sentence-transformers/all-minilm-l6-v2" => {
            "sentence-transformers/all-MiniLM-L6-v2"
        }
        "bge-small-en-v1.5" | "baai/bge-small-en-v1.5" => "BAAI/bge-small-en-v1.5",
        "bge-m3" | "baai/bge-m3" => BGE_M3_MODEL,
        "embeddinggemma-2" | "onnx-community/embeddinggemma-2-onnx" => EMBEDDINGGEMMA2_MODEL,
        _ => model,
    }
}

pub fn is_e5(model: &str) -> bool {
    resolve_embedder_id(model) == E5_MODEL
}

pub fn is_embeddinggemma2(model: &str) -> bool {
    resolve_embedder_id(model) == EMBEDDINGGEMMA2_MODEL
}

fn uses_onnx(embedding: &Section) -> bool {
    py::lower(embedding.str("provider")) == "onnx"
}

fn refuse<T>(message: impl Into<String>) -> Result<T> {
    Err(CoreError::raised(Class::Value, message))
}

/// `EmbeddingConfig.cpu_model_defaults`.
pub(crate) fn check_embedding(section: &mut Section) -> Result<()> {
    let onnx = uses_onnx(section);
    let auto_selected = onnx && section.str("model").is_empty();
    if auto_selected {
        section.put("model", Val::Str("multilingual-e5-small".into()));
    }
    let model = section.str("model").to_owned();
    let fill = |section: &mut Section, field: &str, value: i128| {
        if !section.is_set(field) {
            section.put(field, Val::Int(value));
        }
    };
    if onnx && is_e5(&model) {
        fill(section, "dimension", 384);
        fill(section, "max_sequence_tokens", 512);
        fill(section, "threads", 2);
        fill(section, "onnx_batch_size", 4);
        let wrong = [("dimension", 384), ("max_sequence_tokens", 512)]
            .into_iter()
            .find(|&(field, required)| section.int(field) != required);
        if let Some((field, required)) = wrong {
            let mut message = format!("multilingual-e5-small requires {field}={required}");
            if model != "multilingual-e5-small" && model != E5_MODEL {
                message += &format!(" ({} is {E5_MODEL})", py::repr_str(&model));
            }
            if auto_selected {
                message += &format!(
                    " (embedding.model is empty, so multilingual-e5-small was selected \
                     automatically; set embedding.model and embedding.dimension for the model you \
                     intend, for example bge-m3 and 1024, or remove embedding.{field})"
                );
            }
            return refuse(message);
        }
    }
    let variant = section.str("onnx_variant").to_owned();
    if onnx && is_embeddinggemma2(&model) {
        fill(section, "dimension", 768);
        if section.int("dimension") != 768 {
            return refuse("embeddinggemma-2 requires dimension=768");
        }
        if variant != "fp32" {
            return refuse("embeddinggemma-2 supports onnx_variant=fp32 only");
        }
    }
    let artifact = !section.str("onnx_artifact_path").is_empty();
    if variant == "fp32" {
        if artifact {
            return refuse("onnx_artifact_path is only used for explicit quantized variants");
        }
        return Ok(());
    }
    if !onnx || !(is_e5(&model) || resolve_embedder_id(&model) == BGE_M3_MODEL) {
        return refuse("quantized CPU profiles support ONNX E5-small and BGE-M3 only");
    }
    if !artifact {
        return refuse("quantized ONNX requires a verified onnx_artifact_path");
    }
    Ok(())
}

/// The generic value of every field a model profile derives, `PROFILE_INDEXING_FIELDS`.
fn generic_indexing_defaults() -> [(&'static str, Val); 9] {
    [
        ("hard_max_chunk_tokens", Val::Int(0)),
        ("chunk_context_tokens", Val::Int(512)),
        ("chunk_model_tokens", Val::Int(8192)),
        ("chunk_tokenizer_path", Val::Str(String::new())),
        ("max_chunk_tokens", Val::Int(512)),
        ("target_chunk_tokens", Val::Int(384)),
        ("min_chunk_tokens", Val::Int(128)),
        ("chunk_overlap_tokens", Val::Int(0)),
        ("chunk_input_prefix", Val::Str(String::new())),
    ]
}

/// `e5_indexing_defaults`: empty when `embedding` does not name E5.
pub(crate) fn e5_indexing_defaults(
    env: &Env,
    embedding: &Section,
) -> Result<Vec<(&'static str, Val)>> {
    if !uses_onnx(embedding) || !is_e5(embedding.str("model")) {
        return Ok(Vec::new());
    }
    Ok(vec![
        ("hard_max_chunk_tokens", Val::Int(384)),
        ("chunk_context_tokens", Val::Int(96)),
        ("chunk_model_tokens", Val::Int(512)),
        (
            "chunk_tokenizer_path",
            Val::Str(e5_tokenizer_path(env, embedding)?),
        ),
        ("max_chunk_tokens", Val::Int(384)),
        ("target_chunk_tokens", Val::Int(320)),
        ("min_chunk_tokens", Val::Int(96)),
        ("chunk_overlap_tokens", Val::Int(0)),
        ("chunk_input_prefix", Val::Str("passage: ".into())),
    ])
}

fn e5_tokenizer_path(env: &Env, embedding: &Section) -> Result<String> {
    if embedding.str("onnx_variant") == "fp32" {
        return Ok(E5_TOKENIZER.to_owned());
    }
    let artifact = expand_setting_path(
        env,
        "embedding.onnx_artifact_path",
        embedding.str("onnx_artifact_path"),
    )?;
    let tokenizer = resolve(&artifact.join("tokenizer.json"))?;
    match tokenizer.into_os_string().into_string() {
        Ok(path) => Ok(path),
        Err(_) => Err(CoreError::unsupported(
            "an ONNX artifact path that is not Unicode",
        )),
    }
}

impl Loader<'_> {
    /// `apply_e5_defaults`, or without `validate` `fill_e5_defaults`.
    pub(crate) fn apply_e5_defaults(&mut self, config: &mut Raw, validate: bool) -> Result<()> {
        let defaults = e5_indexing_defaults(self.env, config.get("embedding"))?;
        let is_e5 = !defaults.is_empty();
        let indexing = config.get_mut("indexing");
        let generated = if is_e5 {
            defaults
        } else {
            generic_indexing_defaults().into()
        };
        let tokenizer = generated[3].1.clone();
        for (field, value) in generated {
            if !indexing.is_set(field) {
                indexing.put(field, value);
            }
        }
        if !validate {
            return Ok(());
        }
        if is_e5 {
            if indexing.str("chunk_input_prefix") != "passage: " {
                return refuse("E5 chunk_input_prefix must be 'passage: '");
            }
            if indexing.int("chunk_model_tokens") > 512
                || indexing.int("hard_max_chunk_tokens") == 0
            {
                return refuse("E5 requires exact chunk budgets with chunk_model_tokens <= 512");
            }
            if !indexing.get("chunk_tokenizer_path").py_eq(&tokenizer) {
                return refuse(
                    "E5 requires its pinned model tokenizer; migrate the chunk configuration",
                );
            }
        }
        let dump = super::dump(indexing, |_, _| true);
        self.validate(indexing.spec, &dump)
            .map(|_| ())
            .map_err(|invalid| invalid.raise("IndexingConfig"))
    }
}

/// `variant_identity`: the digest of a quantized artifact's manifest.
pub fn variant_identity(env: &Env, directory: &str) -> Result<String> {
    let directory = expand_setting_path(env, "embedding.onnx_artifact_path", directory)?;
    let manifest = resolve(&directory)?.join("manifest.json");
    match std::fs::read(&manifest) {
        Ok(bytes) => Ok(Sha256::digest(bytes)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect()),
        Err(error) => refuse(format!(
            "ONNX artifact manifest is unreadable at {}: {}",
            manifest.display(),
            strerror(&error)
        )),
    }
}

/// `embedding_policy_fingerprint`: the identity of the settings that shape stored vectors.
pub fn embedding_policy_fingerprint(env: &Env, config: &EmbeddingConfig) -> Result<String> {
    let provider = py::lower(py::strip(&config.provider));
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
    if is_e5(&config.model) {
        extra =
            format!(":e5={E5_REVISION}:tokenizer={E5_TOKENIZER_SHA256}:mean:l2:query-passage:v1");
    } else if is_embeddinggemma2(&config.model) {
        extra = format!(
            ":embeddinggemma2={EMBEDDINGGEMMA2_REVISION}:tokenizer=\
             {EMBEDDINGGEMMA2_TOKENIZER_SHA256}:sentence-embedding:l2:retrieval-prompts:v1"
        );
    }
    if config.onnx_variant != "fp32" {
        let identity = variant_identity(env, &config.onnx_artifact_path)?;
        extra += &format!(":{}:{identity}", config.onnx_variant);
    }
    Ok(format!(
        "onnx:v1:max_sequence_tokens={}{extra}",
        config.max_sequence_tokens
    ))
}

/// Whether `resolve_tokenizer` reads `value` as a model id and not as a path.
pub fn is_tokenizer_identifier(value: &str) -> bool {
    value == E5_TOKENIZER
}

/// Whether the path in a configured field is relative, `_is_relative_path_value`.
pub(crate) fn is_relative(env: &Env, field: &str, text: &str) -> Result<bool> {
    let other = match field {
        "sqlite_path" => text == ":memory:" || text.starts_with("file:"),
        "chunk_tokenizer_path" => is_tokenizer_identifier(text),
        _ => false,
    };
    if text.is_empty() || other {
        return Ok(false);
    }
    let path = crate::paths::py_path(text);
    Ok(!crate::paths::expanduser_in(env, Path::new(&path))?.is_absolute())
}
