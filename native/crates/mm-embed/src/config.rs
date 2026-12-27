//! The settings this crate reads, with the defaults and checks of `memtomem.config`.
//!
//! mm-core loads and validates the configuration files. These are plain values so that the
//! resident process can receive them, and nothing here holds a secret when that happens.

use crate::catalog::{self, resolve_embedder_id};
use crate::error::{EmbedError, Kind, Result};
use serde::{Deserialize, Serialize};
use std::path::PathBuf;

/// `EmbeddingConfig`, after `cpu_model_defaults` has run.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct EmbeddingSettings {
    pub provider: String,
    pub model: String,
    pub dimension: usize,
    pub onnx_variant: String,
    pub onnx_artifact_path: String,
    pub base_url: String,
    #[serde(skip_serializing)]
    pub api_key: String,
    pub batch_size: usize,
    pub onnx_batch_size: usize,
    pub max_concurrent_batches: usize,
    pub max_sequence_tokens: usize,
    pub onnx_cpu_mem_arena: bool,
    pub threads: usize,
}

impl Default for EmbeddingSettings {
    fn default() -> Self {
        Self {
            provider: "none".into(),
            model: String::new(),
            dimension: 0,
            onnx_variant: "fp32".into(),
            onnx_artifact_path: String::new(),
            base_url: String::new(),
            api_key: String::new(),
            batch_size: 64,
            onnx_batch_size: 8,
            max_concurrent_batches: 4,
            max_sequence_tokens: 1024,
            onnx_cpu_mem_arena: false,
            threads: 4,
        }
    }
}

impl EmbeddingSettings {
    /// multilingual-e5-small with the values `cpu_model_defaults` fills in.
    pub fn default_model() -> Self {
        Self {
            provider: "onnx".into(),
            model: "multilingual-e5-small".into(),
            dimension: 384,
            max_sequence_tokens: 512,
            threads: 2,
            onnx_batch_size: 4,
            ..Self::default()
        }
    }

    pub fn is_onnx(&self) -> bool {
        self.provider.to_lowercase() == "onnx"
    }

    /// `e5_contract_error` and `embeddinggemma2_contract_error`, which the loader repeats.
    pub fn check_contract(&self) -> Result<()> {
        let refuse = |message: String| Err(EmbedError::vetted(Kind::Embedding, message));
        if catalog::is_e5(&self.model) {
            let spelled =
                if self.model == "multilingual-e5-small" || self.model == catalog::E5_MODEL {
                    String::new()
                } else {
                    format!(" ({} is {})", mm_repr(&self.model), catalog::E5_MODEL)
                };
            if self.dimension != 384 {
                return refuse(format!(
                    "multilingual-e5-small requires dimension=384{spelled}"
                ));
            }
            if self.max_sequence_tokens != 512 {
                return refuse(format!(
                    "multilingual-e5-small requires max_sequence_tokens=512{spelled}"
                ));
            }
        }
        if resolve_embedder_id(&self.model) == catalog::EMBEDDINGGEMMA2_MODEL {
            if self.dimension != 768 {
                return refuse("embeddinggemma-2 requires dimension=768".into());
            }
            if self.onnx_variant != "fp32" {
                return refuse("embeddinggemma-2 supports onnx_variant=fp32 only".into());
            }
        }
        Ok(())
    }
}

/// `repr()` of a model name: quotes only, which is all a model name can need here.
fn mm_repr(s: &str) -> String {
    if s.contains('\'') && !s.contains('"') {
        format!("\"{s}\"")
    } else {
        format!("'{}'", s.replace('\'', "\\'"))
    }
}

/// The part of `RerankConfig` that names and reaches the model.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct RerankSettings {
    pub provider: String,
    pub model: String,
    #[serde(skip_serializing)]
    pub api_key: String,
}

impl Default for RerankSettings {
    fn default() -> Self {
        Self {
            provider: "fastembed".into(),
            model: "Xenova/ms-marco-MiniLM-L-6-v2".into(),
            api_key: String::new(),
        }
    }
}

/// How the resident process is found, started and stopped.
#[derive(Debug, Clone, PartialEq)]
pub struct ResidentOptions {
    /// The program to start, and the arguments that make it call [`crate::resident::serve_stdin`].
    pub program: PathBuf,
    pub args: Vec<String>,
    /// `None` is the per-user directory of `resident::runtime_dir`.
    pub runtime_dir: Option<PathBuf>,
    pub idle_exit: std::time::Duration,
}

impl ResidentOptions {
    pub const DEFAULT_IDLE: std::time::Duration = std::time::Duration::from_secs(30 * 60);

    /// Starts the running executable again as `<exe> <args>`.
    pub fn current_exe(args: &[&str]) -> std::io::Result<Self> {
        let mut program = std::env::current_exe()?;
        // Linux says so of a program that was replaced while it runs. The new one is at the path.
        if cfg!(target_os = "linux")
            && let Some(path) = program.to_str().and_then(|p| p.strip_suffix(" (deleted)"))
        {
            program = path.into();
        }
        Ok(Self {
            program,
            args: args.iter().map(|a| a.to_string()).collect(),
            runtime_dir: None,
            idle_exit: Self::DEFAULT_IDLE,
        })
    }
}
