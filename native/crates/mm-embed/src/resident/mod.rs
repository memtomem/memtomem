//! A process that keeps one model loaded and answers over a local socket.
//!
//! One process serves one [`Spec`]: a program version, a model and its settings. Its files are
//! in a directory only the owner can enter, apart from the Python daemon's:
//!
//! ```text
//! <key>.lock   held for the life of the process; whoever holds it owns the socket
//! <key>.start  held by the caller that starts one, so that others wait instead of starting more
//! <key>.sock   the socket (Windows uses the pipe \\.\pipe\memtomem-native-<key>)
//! <key>.log    what the process wrote to stderr
//! ```
//!
//! Every request has its own connection. A caller that dies closes it, and nothing else happens.

mod client;
mod server;
#[cfg_attr(unix, path = "unix.rs")]
#[cfg_attr(windows, path = "windows.rs")]
mod sys;
mod wire;

pub use client::{Client, ResidentEmbedder, ResidentScorer, running, stop_all};
pub use server::{Other, serve_stdin};
pub use sys::runtime_dir;
pub use wire::Status;

use crate::cache;
use crate::config::{EmbeddingSettings, RerankSettings};
use crate::error::{EmbedError, Result};
use crate::identity;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};

/// Raised when the messages change, so that no process answers a caller it cannot understand.
const PROTOCOL: u32 = 2;

/// What one process serves.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
enum Model {
    Embedding {
        settings: EmbeddingSettings,
        policy: String,
    },
    Reranker {
        settings: RerankSettings,
    },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub(crate) struct Spec {
    protocol: u32,
    version: String,
    runtime: String,
    cache_dir: PathBuf,
    /// The process inherits its starter's environment, and this part of it decides an answer.
    offline: bool,
    model: Model,
}

/// The process does not run in the caller's directory.
fn absolute(path: PathBuf) -> PathBuf {
    std::path::absolute(&path).unwrap_or(path)
}

impl Spec {
    fn new(model: Model) -> Result<Self> {
        Ok(Self {
            protocol: PROTOCOL,
            version: env!("CARGO_PKG_VERSION").into(),
            runtime: crate::runtime_version(),
            cache_dir: absolute(cache::cache_dir().map_err(EmbedError::embedding)?),
            offline: cache::offline(),
            model,
        })
    }

    pub(crate) fn embedding(settings: &EmbeddingSettings) -> Result<Self> {
        let policy = identity::policy_fingerprint(settings)?;
        let mut settings = settings.clone();
        if !settings.onnx_artifact_path.is_empty() {
            let path =
                cache::expand_user(&settings.onnx_artifact_path).map_err(EmbedError::embedding)?;
            settings.onnx_artifact_path = absolute(path).to_string_lossy().into_owned();
        }
        // A local model has no use for these, and they would split one model over two processes.
        settings.base_url = String::new();
        settings.api_key = String::new();
        settings.batch_size = 0;
        settings.max_concurrent_batches = 0;
        Self::new(Model::Embedding { settings, policy })
    }

    pub(crate) fn reranker(settings: &RerankSettings) -> Result<Self> {
        let settings = RerankSettings {
            api_key: String::new(),
            ..settings.clone()
        };
        Self::new(Model::Reranker { settings })
    }

    /// The file name stem: a digest of everything above.
    fn key(&self) -> String {
        let text = serde_json::to_vec(self).unwrap_or_default();
        cache::hex(&Sha256::digest(&text)[..8])
    }
}

/// What a starter writes to the new process's stdin.
#[derive(Serialize, Deserialize)]
struct Launch {
    spec: Spec,
    runtime_dir: PathBuf,
    idle_seconds: u64,
}

struct Files {
    dir: PathBuf,
    key: String,
}

impl Files {
    fn new(dir: &Path, spec: &Spec) -> Self {
        Self {
            dir: dir.to_owned(),
            key: spec.key(),
        }
    }

    fn path(&self, suffix: &str) -> PathBuf {
        self.dir.join(format!("{}.{suffix}", self.key))
    }

    fn open_lock(&self, suffix: &str) -> std::io::Result<std::fs::File> {
        sys::private_file()
            .create(true)
            .truncate(false)
            .write(true)
            .open(self.path(suffix))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_key_follows_what_changes_an_answer() {
        let base = EmbeddingSettings::default_model();
        let key = |s: &EmbeddingSettings| Spec::embedding(s).unwrap().key();
        assert_eq!(
            key(&base),
            key(&EmbeddingSettings {
                batch_size: 7,
                api_key: "k".into(),
                ..base.clone()
            })
        );
        assert_ne!(
            key(&base),
            key(&EmbeddingSettings {
                threads: 1,
                ..base.clone()
            })
        );
        assert_ne!(
            key(&base),
            key(&EmbeddingSettings {
                model: "bge-m3".into(),
                ..base
            })
        );
    }

    #[test]
    fn a_launch_carries_no_key() {
        let settings = RerankSettings {
            api_key: "secret".into(),
            ..Default::default()
        };
        let spec = Spec::reranker(&settings).unwrap();
        assert!(!serde_json::to_string(&spec).unwrap().contains("secret"));
    }
}
