//! Vectors, scores and stamps equal to the Python package's, bit for bit.
//!
//! ```sh
//! export MM_PARITY_PYTHON=<a python with memtomem's [onnx] extra>
//! export PYTHONPATH=<repo>/packages/memtomem/src
//! export MEMTOMEM_FASTEMBED_CACHE=<a cache with the models> HF_HUB_OFFLINE=1
//! cargo test --release -p mm-embed --test parity -- --ignored --test-threads 1
//! ```
//!
//! `MM_PARITY_MODELS` and `MM_PARITY_RERANKERS` (comma separated) choose the models; the default
//! is the model a new configuration gets. `MM_PARITY_LIMIT` takes only the first texts.

use mm_core::embed::Embedder;
use mm_embed::config::{EmbeddingSettings, RerankSettings};
use mm_embed::local::{LocalEmbedder, LocalScorer, Scorer};
use std::path::{Path, PathBuf};
use std::process::Command;

struct Bench {
    dir: PathBuf,
}

impl Bench {
    fn new(name: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("mm-parity-{}-{name}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        Self { dir }
    }

    fn path(&self, name: &str) -> String {
        self.dir.join(name).to_string_lossy().into_owned()
    }

    fn python(&self, args: &[&str]) {
        let python = std::env::var("MM_PARITY_PYTHON")
            .expect("set MM_PARITY_PYTHON, see the top of this file");
        let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/python/reference.py");
        let output = Command::new(python)
            .arg(script)
            .args(args)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
    }

    fn texts(&self) -> Vec<String> {
        let path = self.path("texts");
        self.python(&["texts", &path]);
        let mut texts: Vec<String> = json_lines(&path);
        assert!(texts.len() > 2000, "only {} texts", texts.len());
        if let Some(limit) = std::env::var("MM_PARITY_LIMIT")
            .ok()
            .and_then(|v| v.parse().ok())
        {
            texts.truncate(limit);
        }
        write_lines(&path, &texts);
        texts
    }
}

impl Drop for Bench {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn json_lines<T: serde::de::DeserializeOwned>(path: &str) -> Vec<T> {
    let text = std::fs::read_to_string(path).unwrap();
    text.lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

fn write_lines(path: &str, texts: &[String]) {
    let lines: Vec<String> = texts
        .iter()
        .map(|t| serde_json::to_string(t).unwrap())
        .collect();
    std::fs::write(path, lines.join("\n") + "\n").unwrap();
}

fn floats(path: &str) -> Vec<f32> {
    let bytes = std::fs::read(path).unwrap();
    bytes
        .as_chunks::<4>()
        .0
        .iter()
        .map(|b| f32::from_le_bytes(*b))
        .collect()
}

fn models(variable: &str, default: &str) -> Vec<String> {
    let list = std::env::var(variable).unwrap_or_else(|_| default.into());
    list.split(',').map(str::to_owned).collect()
}

/// What `cpu_model_defaults` gives a configuration that names only the model.
fn settings(model: &str) -> EmbeddingSettings {
    let spec = mm_embed::catalog::embedder(model).unwrap();
    if mm_embed::catalog::is_e5(model) {
        return EmbeddingSettings::default_model();
    }
    EmbeddingSettings {
        provider: "onnx".into(),
        model: model.into(),
        dimension: spec.dimension,
        ..Default::default()
    }
}

fn assert_same(what: &str, native: &[f32], python: &[f32], width: usize) {
    assert_eq!(native.len(), python.len(), "{what}");
    let differing = native
        .chunks(width)
        .zip(python.chunks(width))
        .filter(|(a, b)| a.iter().zip(*b).any(|(x, y)| x.to_bits() != y.to_bits()))
        .count();
    let largest = native
        .iter()
        .zip(python)
        .map(|(a, b)| (a - b).abs())
        .fold(0.0, f32::max);
    eprintln!(
        "{what}: {} rows, {differing} differ, largest difference {largest:e}",
        native.len() / width
    );
    assert_eq!(differing, 0, "{what}: largest difference {largest:e}");
}

#[test]
#[ignore = "needs Python with memtomem[onnx] and the models"]
fn embeddings_equal_python() {
    let bench = Bench::new("embed");
    let texts = bench.texts();
    for model in models("MM_PARITY_MODELS", "multilingual-e5-small") {
        let settings = settings(&model);
        let json = serde_json::json!({
            "provider": "onnx", "model": model, "dimension": settings.dimension,
        });
        let embedder = LocalEmbedder::new(settings.clone(), Box::new(|_, _, _| {})).unwrap();
        // E5 refuses to store a text over its budget, so documents are the shorter ones.
        let short: Vec<String> = texts.iter().filter(|t| t.len() < 400).cloned().collect();
        for (role, texts) in [("query", &texts), ("probe", &texts), ("document", &short)] {
            let (input, output) = (bench.path("in"), bench.path("out"));
            write_lines(&input, texts);
            bench.python(&["embed", &json.to_string(), role, &input, &output]);
            let native: Vec<Vec<f32>> = match role {
                "query" => texts
                    .iter()
                    .map(|t| embedder.embed_query(t).unwrap())
                    .collect(),
                "probe" => texts
                    .iter()
                    .map(|t| embedder.embed_probe(t).unwrap())
                    .collect(),
                _ => embedder.embed_documents(texts).unwrap(),
            };
            assert_same(
                &format!("{model} {role}"),
                &native.concat(),
                &floats(&output),
                settings.dimension,
            );
        }
    }
}

#[test]
#[ignore = "needs Python with memtomem[onnx] and the models"]
fn scores_equal_python() {
    let bench = Bench::new("score");
    bench.texts();
    let (pairs, output) = (bench.path("pairs"), bench.path("out"));
    bench.python(&["pairs", &bench.path("texts"), &pairs]);
    for model in models("MM_PARITY_RERANKERS", "Xenova/ms-marco-MiniLM-L-6-v2") {
        bench.python(&["score", &model, &pairs, &output]);
        let settings = RerankSettings {
            model: model.clone(),
            ..Default::default()
        };
        let scorer = LocalScorer::new(&settings, Box::new(|_, _, _| {})).unwrap();
        let mut native = Vec::new();
        for item in json_lines::<serde_json::Value>(&pairs) {
            let documents: Vec<&str> = item["documents"]
                .as_array()
                .unwrap()
                .iter()
                .map(|d| d.as_str().unwrap())
                .collect();
            native.extend(
                scorer
                    .score(item["query"].as_str().unwrap(), &documents)
                    .unwrap(),
            );
        }
        assert_same(&model, &native, &floats(&output), 1);
    }
}

#[test]
#[ignore = "needs Python with memtomem"]
fn stamps_and_languages_equal_python() {
    let bench = Bench::new("stamp");
    let texts = bench.texts();
    let output = bench.path("out");
    bench.python(&["foreign", &bench.path("texts"), &output]);
    let english = RerankSettings::default();
    let native: Vec<bool> = texts
        .iter()
        .map(|t| !mm_embed::language::reranker_reads_query(&english, t))
        .collect();
    assert_eq!(native, json_lines::<bool>(&output));

    let configurations = serde_json::json!([
        {"provider": "onnx"},
        {"provider": "ONNX", "model": "BGE-M3", "dimension": 1024},
        {"provider": "onnx", "model": "embeddinggemma-2"},
        {"provider": "onnx", "model": "all-MiniLM-L6-v2", "dimension": 384, "max_sequence_tokens": 0},
        {"provider": "ollama", "model": "nomic-embed-text", "dimension": 768},
        {"provider": "none"},
    ]);
    bench.python(&["fingerprints", &configurations.to_string(), &output]);
    let filled = |item: &serde_json::Value| -> EmbeddingSettings {
        let model = item["model"].as_str().unwrap_or("multilingual-e5-small");
        let mut settings: EmbeddingSettings = serde_json::from_value(item.clone()).unwrap();
        if settings.is_onnx() && mm_embed::catalog::is_e5(model) {
            settings = EmbeddingSettings::default_model();
        }
        settings
    };
    let native: Vec<String> = configurations
        .as_array()
        .unwrap()
        .iter()
        .map(|item| mm_embed::identity::policy_fingerprint(&filled(item)).unwrap())
        .collect();
    assert_eq!(native, json_lines::<String>(&output));
}
