//! Locally exported INT8 models: `profiles.artifact_manifest` and `variant_identity`.

use crate::cache::{expand_user, hex, sha256_file};
use crate::catalog::{E5_MODEL, E5_REVISION, E5_TOKENIZER_SHA256};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::path::PathBuf;

fn root(directory: &str) -> Result<PathBuf, String> {
    let path = expand_user(directory)
        .map_err(|e| format!("embedding.onnx_artifact_path {directory}: {e}"))?;
    Ok(std::fs::canonicalize(&path).unwrap_or(path))
}

/// The manifest's SHA-256, which is the artifact's part of the embedding policy.
pub fn manifest_digest(directory: &str) -> Result<String, String> {
    let manifest = root(directory)?.join("manifest.json");
    std::fs::read(&manifest)
        .map(|raw| hex(&Sha256::digest(&raw)))
        .map_err(|e| {
            format!(
                "ONNX artifact manifest is unreadable at {}: {e}",
                manifest.display()
            )
        })
}

/// Checks the artifact and returns its directory. `expected` is the digest the caller's
/// identity was built from.
pub fn verify(
    directory: &str,
    model: &str,
    variant: &str,
    expected: &str,
) -> Result<PathBuf, String> {
    let root = root(directory)?;
    let raw = std::fs::read(root.join("manifest.json")).map_err(|e| e.to_string())?;
    if hex(&Sha256::digest(&raw)) != expected {
        return Err(
            "The ONNX artifact files changed after this process started, so the model was \
                    not loaded. Restart this process to use the new files."
                .into(),
        );
    }
    let data: Value = serde_json::from_slice(&raw).map_err(|e| e.to_string())?;
    let field = |key: &str| data.get(key).and_then(Value::as_str);
    if !data.is_object() {
        return Err("ONNX artifact manifest must be a JSON object".into());
    }
    if field("model") != Some(model) || field("variant") != Some(variant) {
        return Err("ONNX artifact model/variant does not match configuration".into());
    }
    if data.get("schema").and_then(Value::as_i64) != Some(1) || field("precision") != Some("int8") {
        return Err("Unsupported ONNX artifact manifest schema or precision".into());
    }
    if model == E5_MODEL && field("revision") != Some(E5_REVISION) {
        return Err("E5 artifact must use the pinned model revision".into());
    }
    let expected_arch = if variant == "int8-arm64" {
        "aarch64"
    } else {
        "x86_64"
    };
    if std::env::consts::ARCH != expected_arch {
        return Err(format!(
            "ONNX variant {variant} is not approved for CPU architecture {}",
            std::env::consts::ARCH
        ));
    }
    let incomplete = || "ONNX artifact manifest is incomplete".to_owned();
    let files = data
        .get("files")
        .and_then(Value::as_object)
        .ok_or_else(incomplete)?;
    if !files.contains_key("model.onnx") || !files.contains_key("tokenizer.json") {
        return Err(incomplete());
    }
    for (name, expected) in files {
        let path = std::fs::canonicalize(root.join(name))
            .ok()
            .filter(|p| p.starts_with(&root) && p.is_file())
            .ok_or("ONNX artifact file is missing or escapes its directory")?;
        let actual = sha256_file(&path).map_err(|e| e.to_string())?;
        if Some(actual.as_str()) != expected.as_str() {
            return Err(format!("ONNX artifact checksum mismatch: {name}"));
        }
    }
    if model == E5_MODEL && files["tokenizer.json"].as_str() != Some(E5_TOKENIZER_SHA256) {
        return Err("E5 artifact tokenizer differs from its chunk-budget tokenizer".into());
    }
    Ok(root)
}
