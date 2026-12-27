//! `collect_status_report`: what `mem_status` shows.

use mm_core::config::{Config, IndexingConfig, LoadDiagnostic};
use mm_core::paths::{expanduser_in, resolve};
use mm_core::project_context::resolve_project_context_root;
use mm_core::py;
use mm_mcp::backend::{Answer, Failure};
use mm_mcp::json::Json;
use mm_store::StoreReport;
use serde_json::Value;

use crate::engine::Engine;

/// `_PREFIX_INDEX_NOTICE_MIN_CHUNKS`.
const PREFIX_INDEX_NOTICE_MIN_CHUNKS: i64 = 10_000;

fn warning(parts: &[(&str, &str)]) -> Json {
    Json::Dict(
        parts
            .iter()
            .map(|(key, text)| ((*key).to_owned(), Json::str(*text)))
            .collect(),
    )
}

/// The report, or why only the Python program can make it.
pub fn report(
    engine: &Engine,
    indexing: &IndexingConfig,
    bound: Option<&std::path::Path>,
    reset_fix: Option<String>,
) -> Answer<Json> {
    let config = &engine.config;
    let needs = |why: &str| Err(Failure::NotServed(format!("the status report: {why}")));
    if !indexing.retain_missing_dirs.is_empty() {
        return needs("indexing.retain_missing_dirs is set");
    }
    let remote = |provider: &str| !matches!(py::lower(provider).as_str(), "none" | "onnx");
    if remote(&config.embedding.provider)
        || config.llm.enabled
        || (config.rerank.enabled && py::lower(&config.rerank.provider) == "cohere")
    {
        return needs("it names the inference servers of the configuration");
    }
    let failed = |error: mm_store::StoreError| Failure::NotServed(error.to_string());
    let store = engine.store.report().map_err(failed)?;
    let cwd = std::env::current_dir()
        .ok()
        .and_then(|cwd| resolve(&cwd).ok());
    let dirs = &indexing.project_memory_dirs;
    let is_bound = bound.is_some();
    let project = match bound {
        Some(bound) => Some(bound.to_owned()),
        None => resolve_project_context_root(&engine.env, dirs, None)
            .map_err(|error| Failure::NotServed(error.to_string()))?,
    };
    let through_worktree = matches!((&project, &cwd), (Some(p), Some(c)) if !c.starts_with(p));
    let shown = |path: std::path::PathBuf| Json::str(path.to_string_lossy());
    let resolved = |dirs: &[String]| {
        let paths = dirs.iter().map(|dir| {
            let path = expanduser_in(&engine.env, dir.as_ref()).and_then(|path| resolve(&path));
            path.map(shown)
        });
        let paths: Result<Vec<_>, _> = paths.collect();
        paths
            .map(Json::List)
            .map_err(|error| Failure::NotServed(error.to_string()))
    };
    let missing = |file: &&String| !std::path::Path::new(file).exists();
    let orphaned = store.expected_files.iter().filter(missing).count();
    let search = &config.search;
    let embedding = &config.embedding;
    let (provider, model, dimension) = store.embedding.clone();
    let watcher = match indexing.watcher_backend.as_str() {
        "auto" if cfg!(target_os = "macos") => "polling",
        "auto" => "native",
        other => other,
    };
    Ok(Json::dict([
        (
            "inference",
            Json::dict([
                (
                    "llm",
                    provider_state(config.llm.enabled, &config.llm.provider),
                ),
                (
                    "rerank",
                    provider_state(config.rerank.enabled, &config.rerank.provider),
                ),
                ("remote_endpoints", Json::List(Vec::new())),
            ]),
        ),
        (
            "config",
            Json::dict([
                ("storage_backend", Json::str(&*config.storage.backend)),
                ("db_path", Json::str(engine.store.path())),
                (
                    "embedding",
                    Json::dict([
                        ("provider", Json::Str(provider)),
                        ("model", Json::Str(model)),
                        ("dimension", Json::Int(dimension)),
                        ("source", Json::str("stored")),
                    ]),
                ),
                ("top_k", Json::Int(search.default_top_k)),
                ("rrf_k", Json::Int(search.rrf_k)),
                (
                    "rrf_weights",
                    Json::List(search.rrf_weights.iter().map(|w| Json::Float(*w)).collect()),
                ),
                ("bm25_candidates", Json::Int(search.bm25_candidates)),
                ("dense_candidates", Json::Int(search.dense_candidates)),
                ("memory_dirs", resolved(&indexing.memory_dirs)?),
                ("project_memory_dirs", resolved(dirs)?),
                (
                    "read_only_memory_dirs",
                    resolved(&indexing.read_only_memory_dirs)?,
                ),
                ("retain_missing_dirs", Json::List(Vec::new())),
                ("watcher_backend", Json::str(watcher)),
            ]),
        ),
        (
            "runtime",
            Json::dict([
                ("cwd", cwd.map_or(Json::Null, shown)),
                ("project_context_root", project.map_or(Json::Null, shown)),
                (
                    "project_context_source",
                    Json::str(if is_bound {
                        "bound"
                    } else if through_worktree {
                        "linked_worktree"
                    } else {
                        "cwd"
                    }),
                ),
            ]),
        ),
        (
            "index",
            Json::dict([
                ("total_chunks", Json::Int(store.chunks)),
                ("total_sources", Json::Int(store.sources)),
                (
                    "orphaned_sources",
                    Json::Int(i64::try_from(orphaned).unwrap_or(i64::MAX)),
                ),
                ("archived_sources", Json::Int(0)),
                ("held_sources", Json::Int(store.held)),
                ("pending_source_checks", Json::Int(store.pending)),
                ("dense_coverage", coverage(&store)),
            ]),
        ),
        (
            "immutable",
            Json::dict([
                ("embedding.provider", Json::str(&*embedding.provider)),
                (
                    "embedding.model",
                    if embedding.model.is_empty() {
                        Json::Null
                    } else {
                        Json::str(&*embedding.model)
                    },
                ),
                ("embedding.dimension", Json::Int(embedding.dimension)),
                ("search.tokenizer", Json::str(&*search.tokenizer)),
                ("storage.backend", Json::str(&*config.storage.backend)),
            ]),
        ),
        ("warnings", Json::List(warnings(engine, &store, reset_fix))),
    ]))
}

fn provider_state(enabled: bool, provider: &str) -> Json {
    Json::dict([
        ("enabled", Json::Bool(enabled)),
        ("provider", Json::str(provider)),
    ])
}

fn coverage(store: &StoreReport) -> Json {
    let (state, percent) = match store.with_dense {
        _ if store.chunks == 0 => ("empty", Json::Null),
        some => {
            let state = match some {
                0 => "none",
                all if all == store.chunks => "full",
                _ => "partial",
            };
            let percent = some as f64 / store.chunks as f64 * 100.0;
            // `round(x, 1)` is the nearest of the decimals that `%.1f` chooses from.
            (
                state,
                Json::Float(py::fixed(percent, 1).parse().unwrap_or(percent)),
            )
        }
    };
    Json::dict([
        ("with_dense", Json::Int(store.with_dense)),
        ("total", Json::Int(store.chunks)),
        ("percent", percent),
        ("state", Json::str(state)),
    ])
}

/// `ConfigLoadDiagnostic.as_status_warning`.
fn load_warning(found: &LoadDiagnostic) -> Json {
    let LoadDiagnostic { path, error, .. } = found;
    match &found.section {
        None => warning(&[
            ("kind", "config_file_unusable"),
            ("path", path),
            ("error", error),
            (
                "fix",
                &format!("fix or remove {path}: {error} (the whole file is ignored)"),
            ),
        ]),
        Some(section) => warning(&[
            ("kind", "config_section_rejected"),
            ("section", section),
            ("path", path),
            ("error", error),
            (
                "fix",
                &format!(
                    "fix [{section}] in {path}: {error} (that file's values for the section are \
                     ignored until it validates)"
                ),
            ),
        ]),
    }
}

/// One side of an embedding mismatch, with every field it has.
fn side(value: &Value) -> Json {
    match value {
        Value::Object(fields) => Json::Dict(
            fields
                .iter()
                .map(|(key, value)| (key.clone(), side(value)))
                .collect(),
        ),
        Value::String(text) => Json::str(&**text),
        Value::Number(number) => Json::Int(number.as_i64().unwrap_or(0)),
        _ => Json::Null,
    }
}

fn warnings(engine: &Engine, store: &StoreReport, reset_fix: Option<String>) -> Vec<Json> {
    let config = &engine.config;
    let mut out: Vec<Json> = config.load_diagnostics.iter().map(load_warning).collect();
    if config.scheduler.enabled && !config.health_watchdog.enabled {
        out.push(warning(&[
            ("kind", "scheduler_watchdog_disabled"),
            (
                "detail",
                "scheduler.enabled=True but health_watchdog.enabled=False",
            ),
            (
                "fix",
                "set health_watchdog.enabled=True (scheduler rides its tick)",
            ),
        ]));
    }
    if let Some(found) = engine.store.embedding_mismatch() {
        let flag = |name: &str| found.get(name).and_then(Value::as_bool) == Some(true);
        let only_policy =
            flag("policy_mismatch") && !flag("dimension_mismatch") && !flag("model_mismatch");
        let kind = if only_policy {
            "embedding_policy_mismatch"
        } else {
            "embedding_dim_mismatch"
        };
        let chunks = store.chunks;
        let again = if chunks == 0 {
            "no chunks to re-index.".to_owned()
        } else {
            format!("{chunks} chunk(s) stay but need `mm index --force <path>` to re-embed.")
        };
        out.push(Json::dict([
            ("kind", Json::str(kind)),
            ("stored", side(&found["stored"])),
            ("configured", side(&found["configured"])),
            ("chunks", Json::Int(chunks)),
            ("vectors", Json::Int(store.vectors)),
            (
                "detail",
                Json::Str(format!(
                    "Reset drops {} vector row(s); {again}",
                    store.vectors
                )),
            ),
            (
                "fix",
                Json::Str(reset_fix.unwrap_or_else(|| {
                    "uv run mm embedding-reset --mode apply-current".to_owned()
                })),
            ),
            ("doc", Json::str("docs/guides/configuration.md#reset-flow")),
        ]));
    }
    if store.legacy_keyword_index && store.chunks >= PREFIX_INDEX_NOTICE_MIN_CHUNKS {
        out.push(Json::dict([
            ("kind", Json::str("keyword_index_no_prefix_index")),
            ("chunks", Json::Int(store.chunks)),
            (
                "detail",
                Json::str(
                    "This store's keyword index has no prefix index. Search still works, but \
                     keyword matching can be slower, especially for long queries.",
                ),
            ),
            (
                "fix",
                Json::str(
                    "rebuild the keyword index once, following the steps in the guide: before \
                     rebuilding, check the store and the intended tokenizer, and afterwards the \
                     tokenizer the rebuild reports. The rebuild holds the store's write lock \
                     while it runs",
                ),
            ),
            (
                "doc",
                Json::str("docs/guides/configuration.md#prefix-index-of-the-keyword-table"),
            ),
        ]));
    }
    if config.mmr.enabled && !config.search.enable_dense {
        out.push(warning(&[
            ("kind", "mmr_disabled_no_dense"),
            (
                "detail",
                "mmr.enabled=True but search.enable_dense=False — diversity re-ranking is skipped",
            ),
            (
                "fix",
                "set search.enable_dense=True (needs an embedding provider) or set \
                 mmr.enabled=False",
            ),
        ]));
    }
    if config.entity_boost.enabled && !store.has_entities {
        out.push(warning(&[
            ("kind", "entity_boost_no_entities"),
            (
                "detail",
                "entity_boost.enabled=True but no entities have been extracted — the boost is \
                 inert until this store is indexed by a build that extracts entities, or a scan \
                 runs",
            ),
            (
                "fix",
                "run mem_do(action=\"entity_scan\") to populate entities (with an LLM provider \
                 configured it must be reachable: a chunk whose LLM call fails is left as it is; \
                 with llm.enabled=false the scan uses the regex extractor), or re-index with mm \
                 index --force <path> (with indexing.extract_entities on, the default)",
            ),
        ]));
    }
    out
}

/// `collect_runtime_profile`. The model runtime is a part of this program, so it is always
/// available and has no version of its own; the Korean tokenizer is not in it.
pub fn profile(config: &Config) -> Json {
    let (search, embedding) = (&config.search, &config.embedding);
    let mode = match (
        search.enable_bm25,
        search.enable_dense && embedding.provider != "none",
    ) {
        (true, true) => "hybrid",
        (true, false) => "bm25_only",
        (false, true) => "dense_only",
        (false, false) => "disabled",
    };
    let korean = search.tokenizer == "kiwipiepy";
    let fastembed = [
        ("embedding", embedding.provider == "onnx"),
        (
            "rerank",
            config.rerank.enabled && config.rerank.provider == "fastembed",
        ),
    ];
    let named = |names: &[(&str, bool)]| {
        let names = names.iter().filter(|(_, on)| *on);
        Json::List(names.map(|(name, _)| Json::str(*name)).collect())
    };
    let dependency = |available, needed: &[(&str, bool)]| {
        Json::dict([
            ("available", Json::Bool(available)),
            ("version", Json::Null),
            ("required_for", named(needed)),
        ])
    };
    let weights = search.rrf_weights.iter().map(|w| Json::Float(*w));
    Json::dict([
        ("schema_version", Json::Int(1)),
        ("config_state", Json::str("ok")),
        (
            "embedding",
            Json::dict([
                ("provider", Json::str(&*embedding.provider)),
                ("model", Json::str(&*embedding.model)),
                ("dimension", Json::Int(embedding.dimension)),
            ]),
        ),
        (
            "search",
            Json::dict([
                ("rrf_k", Json::Int(search.rrf_k)),
                ("rrf_weights", Json::List(weights.collect())),
                ("bm25_candidates", Json::Int(search.bm25_candidates)),
                ("dense_candidates", Json::Int(search.dense_candidates)),
                ("enable_bm25", Json::Bool(search.enable_bm25)),
                ("enable_dense", Json::Bool(search.enable_dense)),
                ("tokenizer", Json::str(&*search.tokenizer)),
                ("configured_mode", Json::str(mode)),
                ("effective_mode", Json::str(mode)),
            ]),
        ),
        (
            "rerank",
            Json::dict([
                ("enabled", Json::Bool(config.rerank.enabled)),
                ("provider", Json::str(&*config.rerank.provider)),
            ]),
        ),
        (
            "dependencies",
            Json::dict([
                ("fastembed", dependency(true, &fastembed)),
                ("kiwipiepy", dependency(false, &[("tokenizer", korean)])),
            ]),
        ),
        ("missing_extras", named(&[("korean", korean)])),
    ])
}
