//! Answers searches for `native/tests/parity-search`: one JSON request per input line, one JSON
//! answer per output line.

use std::collections::HashMap;
use std::io::{BufRead, Write};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use mm_core::embed::{Embedder, EmbeddingIdentity};
use mm_core::isotime::parse_iso;
use mm_core::labels::Labels;
use mm_core::model::{Chunk, SearchResult};
use mm_core::py;
use mm_core::pyjson::Val;
use mm_core::sources::{
    match_source_filter_value, norm_path, normalize_source_roots, source_is_excluded,
};
use mm_core::stats::RetrievalStats;
use mm_search::pipeline::PublicError;
use mm_search::{
    NamesArg, PipelineConfig, RerankError, Reranker, SearchError, SearchOutcome, SearchPipeline,
    SearchRequest, ServiceRequest, run_search,
};
use mm_store::{Desk, Scan, Store, StoreConfig, StoreError};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

/// The driver's embedder: given vectors, else one made of the text's digest.
struct Vectors {
    identity: EmbeddingIdentity,
    known: HashMap<String, Vec<f32>>,
    fails: bool,
}

impl Embedder for Vectors {
    fn identity(&self) -> &EmbeddingIdentity {
        &self.identity
    }

    fn embed_query(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        if self.fails {
            return Err(PublicError {
                class: "RuntimeError",
                retryable: false,
                message: None,
            }
            .into());
        }
        if let Some(vector) = self.known.get(text) {
            return Ok(vector.clone());
        }
        let digest = Sha256::digest(text.as_bytes());
        Ok((0..self.identity.dimension)
            .map(|i| (f32::from(digest[i % 32] % 5) - 2.0) / 2.0)
            .collect())
    }

    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>> {
        texts.iter().map(|t| self.embed_query(t)).collect()
    }

    fn embed_probe(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        self.embed_query(text)
    }
}

/// The driver's reranker: a signed score out of the digest of query and content.
struct Digests(String);

impl Reranker for Digests {
    fn rerank(
        &self,
        query: &str,
        mut results: Vec<SearchResult>,
        top_k: i64,
        _timeout: Duration,
    ) -> Result<Vec<SearchResult>, RerankError> {
        match self.0.as_str() {
            "fail" => return Err(RerankError::Failed("boom".into())),
            "quiet" => return Ok(results),
            _ => {}
        }
        for r in &mut results {
            let digest = Sha256::digest(format!("{query}|{}", r.chunk.content).as_bytes());
            r.score = (f64::from(digest[0] % 16) - 8.0) / 3.0;
            r.source = "reranked";
        }
        results.sort_by(|a, b| {
            b.score
                .partial_cmp(&a.score)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        results.truncate(usize::try_from(top_k).unwrap_or(0));
        for (i, r) in results.iter_mut().enumerate() {
            r.rank = i + 1;
        }
        Ok(results)
    }
}

fn text(v: &Value, key: &str) -> Option<String> {
    v[key].as_str().map(str::to_owned)
}

fn texts(v: &Value) -> Vec<String> {
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(|x| x.as_str().map(str::to_owned))
        .collect()
}

fn floats(v: &Value) -> Vec<f64> {
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_f64)
        .collect()
}

fn store_config(v: &Value) -> StoreConfig {
    StoreConfig {
        sqlite_path: text(v, "path").unwrap_or_default(),
        dimension: v["dimension"].as_u64().unwrap_or(0) as usize,
        embedding_provider: text(v, "provider").unwrap_or_default(),
        embedding_model: text(v, "model").unwrap_or_default(),
        embedding_policy_fingerprint: text(v, "policy").unwrap_or_default(),
        embedding_max_sequence_tokens: v["max_tokens"].as_i64(),
        fts_tokenizer: text(v, "tokenizer").unwrap_or_else(|| "unicode61".into()),
        bm25_path_fallback: v["path_fallback"].as_bool().unwrap_or(true),
        extract_entities: v["extract_entities"].as_bool().unwrap_or(false),
    }
}

/// Overrides of the default config, by the section and field names of `Mem2MemConfig`.
fn pipeline_config(v: &Value) -> PipelineConfig {
    let mut cfg = PipelineConfig::default();
    let int = |slot: &mut i64, v: &Value| *slot = v.as_i64().unwrap_or(*slot);
    let num = |slot: &mut f64, v: &Value| *slot = v.as_f64().unwrap_or(*slot);
    let flag = |slot: &mut bool, v: &Value| *slot = v.as_bool().unwrap_or(*slot);
    let s = &v["search"];
    int(&mut cfg.search.default_top_k, &s["default_top_k"]);
    int(&mut cfg.search.bm25_candidates, &s["bm25_candidates"]);
    int(&mut cfg.search.dense_candidates, &s["dense_candidates"]);
    int(&mut cfg.search.rrf_k, &s["rrf_k"]);
    flag(&mut cfg.search.enable_bm25, &s["enable_bm25"]);
    flag(&mut cfg.search.enable_dense, &s["enable_dense"]);
    if s["rrf_weights"].is_array() {
        cfg.search.rrf_weights = floats(&s["rrf_weights"]);
    }
    if s["system_namespace_prefixes"].is_array() {
        cfg.search.system_namespace_prefixes = texts(&s["system_namespace_prefixes"]);
    }
    flag(&mut cfg.decay.enabled, &v["decay"]["enabled"]);
    num(&mut cfg.decay.half_life_days, &v["decay"]["half_life_days"]);
    flag(&mut cfg.mmr.enabled, &v["mmr"]["enabled"]);
    num(&mut cfg.mmr.lambda_param, &v["mmr"]["lambda_param"]);
    for (slot, name) in [
        (&mut cfg.access, "access"),
        (&mut cfg.importance, "importance"),
    ] {
        flag(&mut slot.enabled, &v[name]["enabled"]);
        num(&mut slot.max_boost, &v[name]["max_boost"]);
    }
    let e = &v["entity_boost"];
    flag(&mut cfg.entity_boost.enabled, &e["enabled"]);
    num(&mut cfg.entity_boost.max_boost, &e["max_boost"]);
    num(&mut cfg.entity_boost.min_confidence, &e["min_confidence"]);
    if e["query_entity_types"].is_array() {
        cfg.entity_boost.query_entity_types = texts(&e["query_entity_types"]);
    }
    let r = &v["rerank"];
    if let Some(model) = text(r, "model") {
        cfg.rerank.model = model;
    }
    num(&mut cfg.rerank.oversample, &r["oversample"]);
    int(&mut cfg.rerank.min_pool, &r["min_pool"]);
    int(&mut cfg.rerank.max_pool, &r["max_pool"]);
    let x = &v["query_expansion"];
    flag(&mut cfg.expansion.enabled, &x["enabled"]);
    int(&mut cfg.expansion.max_terms, &x["max_terms"]);
    if let Some(strategy) = text(x, "strategy") {
        cfg.expansion.strategy = strategy;
    }
    flag(
        &mut cfg.context_window.enabled,
        &v["context_window"]["enabled"],
    );
    int(
        &mut cfg.context_window.window_size,
        &v["context_window"]["window_size"],
    );
    let q = &v["session_summary"];
    int(
        &mut cfg.rescue.expansion_lookup_top_k,
        &q["expansion_lookup_top_k"],
    );
    num(
        &mut cfg.rescue.expansion_score_threshold,
        &q["expansion_score_threshold"],
    );
    num(
        &mut cfg.rescue.expansion_rescue_weight,
        &q["expansion_rescue_weight"],
    );
    cfg
}

fn names(v: &Value) -> NamesArg {
    match v {
        Value::String(s) => NamesArg::One(s.clone()),
        Value::Array(_) => NamesArg::List(texts(v)),
        _ => NamesArg::Unset,
    }
}

fn request(v: &Value) -> SearchRequest {
    let instant = |key: &str| v[key].as_str().and_then(parse_iso);
    SearchRequest {
        query: text(v, "query").unwrap_or_default(),
        top_k: v["top_k"].as_i64(),
        source_filter: text(v, "source_filter"),
        tag_filter: text(v, "tag_filter"),
        namespace: names(&v["namespace"]),
        rrf_weights: v["rrf_weights"]
            .is_array()
            .then(|| floats(&v["rrf_weights"])),
        context_window: v["context_window"].as_i64(),
        as_of_unix: v["as_of_unix"].as_i64(),
        scope: names(&v["scope"]),
        project_root: text(v, "project_root"),
        source_exact: texts(&v["source_exact"]),
        chunk_types: texts(&v["chunk_types"]),
        created_from: instant("created_from"),
        created_before: instant("created_before"),
        exclude_source_roots: texts(&v["exclude_source_roots"]),
        rerank: v["rerank"].as_bool(),
        origin: text(v, "origin").unwrap_or_else(|| "internal".into()),
        record: v["record"].as_bool().unwrap_or(false),
        exhaustive: v["exhaustive"].as_bool().unwrap_or(false),
        deadline: None,
    }
}

fn service_request(v: &Value) -> ServiceRequest {
    ServiceRequest {
        query: text(v, "query").unwrap_or_default(),
        top_k: v["top_k"].as_i64().unwrap_or(10),
        source_filter: text(v, "source_filter"),
        tag_filter: text(v, "tag_filter"),
        namespace: text(v, "namespace"),
        current_namespace: text(v, "current_namespace"),
        as_of: text(v, "as_of"),
        bm25_weight: v["bm25_weight"].as_f64(),
        dense_weight: v["dense_weight"].as_f64(),
        context_window: v["context_window"].as_i64().unwrap_or(0),
        scope: text(v, "scope"),
        rerank: v["rerank"].as_bool(),
        record: v["record"].as_bool().unwrap_or(false),
        project_root: text(v, "project_root"),
        origin: text(v, "origin").unwrap_or_else(|| "internal".into()),
        deadline: None,
    }
}

fn labels(labels: &Labels) -> Vec<String> {
    match labels.values() {
        Ok(values) => values.iter().map(Val::py_repr).collect(),
        Err(_) => vec!["for Python".into()],
    }
}

fn result_json(r: &SearchResult) -> Value {
    let ids = |chunks: &[Chunk]| chunks.iter().map(|c| c.id.clone()).collect::<Vec<_>>();
    let m = &r.chunk.metadata;
    json!({
        "id": r.chunk.id,
        "score": py::repr_float(r.score),
        "rank": r.rank,
        "source": r.source,
        "via": r.via_session_summary,
        "context": r.context.as_ref().map(|c| json!([
            ids(&c.window_before), ids(&c.window_after), c.chunk_position, c.total_chunks_in_file
        ])),
        "chunk": [
            r.chunk.content, r.chunk.content_hash, m.source_file, labels(&m.heading_hierarchy),
            m.chunk_type, m.start_line, m.end_line, m.language, labels(&m.tags), m.namespace,
            m.overlap_before, m.overlap_after, m.valid_from_unix, m.valid_to_unix, m.scope,
            m.project_root, m.origin, m.source_span_hash, m.retrieval_context,
            m.redaction_count, m.source_read_only
        ],
    })
}

fn stats_json(s: &RetrievalStats) -> Value {
    json!({
        "bm25_candidates": s.bm25_candidates,
        "dense_candidates": s.dense_candidates,
        "fused_total": s.fused_total,
        "final_total": s.final_total,
        "bm25_error": s.bm25_error,
        "dense_error": s.dense_error,
        "dense_error_code": s.dense_error_code,
        "hidden_system_ns": s.hidden_system_ns,
        "hidden_by_prefix": s.hidden_by_prefix,
        "rerank_applied": s.rerank_applied,
        "score_scale": s.score_scale,
        "reranker_model": s.reranker_model,
        "has_run_id": s.query_run_id.is_some(),
        "has_latency": s.latency_ms.is_some(),
        "cache_hit": s.cache_hit,
        "expansion_failed": s.expansion_failed,
        "rescue_failed": s.rescue_failed,
        "dense_suppressed_mismatch": s.dense_suppressed_mismatch,
        "mismatch_detail": s.mismatch_detail,
    })
}

fn error_json(kind: &str, message: String) -> Value {
    json!({"error": kind, "message": message})
}

fn search_error(e: &SearchError) -> Value {
    let kind = match e {
        SearchError::Store(StoreError::Raised(class, text)) => {
            return error_json("crash", format!("{class}({})", py::repr_str(text)));
        }
        SearchError::Filter(_) => "filter",
        SearchError::Weight(_) => "weight",
        SearchError::Argument(_) => "argument",
        SearchError::Deadline(_) => "deadline",
        SearchError::NeedsPython(_) => "needs_python",
        SearchError::Store(_) => "store",
    };
    error_json(kind, e.to_string())
}

fn store_error(e: &StoreError) -> Value {
    let kind = match e {
        StoreError::NeedsPython(_) => "needs_python",
        other => other.python_type(),
    };
    error_json(kind, e.to_string())
}

#[derive(Default)]
struct Session {
    stores: HashMap<String, Store>,
    /// How many reads the desk made, and how many it left to the store.
    desk: Arc<(Desk, AtomicUsize, AtomicUsize)>,
}

impl Session {
    fn store(&mut self, v: &Value) -> Result<&Store, StoreError> {
        let key = v.to_string();
        if !self.stores.contains_key(&key) {
            let scan = match v["scan"].as_str() {
                Some("sql") => Scan::Sql,
                _ => Scan::Parallel,
            };
            let mut store = Store::open(&store_config(v))?.with_scan(scan);
            // With MM_DESK the large reads are made as the resident process makes them.
            if std::env::var_os("MM_DESK").is_some() {
                let desk = self.desk.clone();
                store = store.with_messenger(Box::new(move |question| {
                    let answer = desk.0.answer(question);
                    let count = [&desk.1, &desk.2][usize::from(answer.is_empty())];
                    count.fetch_add(1, Ordering::Relaxed);
                    (!answer.is_empty()).then_some(answer)
                }));
            }
            self.stores.insert(key.clone(), store);
        }
        Ok(&self.stores[&key])
    }

    fn search(&mut self, v: &Value) -> Value {
        let store = match self.store(&v["store"]) {
            Ok(store) => store,
            Err(e) => return store_error(&e),
        };
        let spec = &v["embedder"];
        let vectors = spec.is_object().then(|| Vectors {
            identity: EmbeddingIdentity {
                provider: text(spec, "provider").unwrap_or_default(),
                model: text(spec, "model").unwrap_or_default(),
                dimension: spec["dimension"].as_u64().unwrap_or(0) as usize,
                policy: text(spec, "policy").unwrap_or_default(),
            },
            known: spec["vectors"]
                .as_object()
                .into_iter()
                .flatten()
                .map(|(k, v)| (k.clone(), floats(v).into_iter().map(|x| x as f32).collect()))
                .collect(),
            fails: spec["fails"].as_bool().unwrap_or(false),
        });
        let config = pipeline_config(&v["config"]);
        let reranker = text(v, "reranker").map(Digests);
        let pipeline = SearchPipeline {
            store,
            config: &config,
            embedder: vectors.as_ref().map(|e| e as &dyn Embedder),
            reranker: reranker.as_ref().map(|r| r as &dyn Reranker),
        };
        let (outcome, hints): (SearchOutcome, Option<Vec<String>>) = if v["service"].is_object() {
            match run_search(&pipeline, &service_request(&v["service"])) {
                Ok(done) => (done.search, Some(done.hints)),
                Err(e) => return search_error(&e),
            }
        } else {
            match pipeline.search(&request(&v["request"])) {
                Ok(outcome) => (outcome, None),
                Err(e) => return search_error(&e),
            }
        };
        let answer = json!({
            "results": outcome.results.iter().map(result_json).collect::<Vec<_>>(),
            "stats": stats_json(&outcome.stats),
            "hints": hints,
        });
        let mut log = outcome.writes.settle(store, Duration::from_secs(10));
        // The rows left behind tell of these, and Python only logs them.
        log.retain(|line| !line.starts_with("search observation persistence failed"));
        if log.is_empty() {
            answer
        } else {
            error_json("settle", log.join("\n"))
        }
    }
}

fn helper(v: &Value) -> Value {
    let (a, b) = (
        text(v, "a").unwrap_or_default(),
        text(v, "b").unwrap_or_default(),
    );
    match v["name"].as_str() {
        Some("source_match") => json!(match_source_filter_value(&a, &b)),
        Some("norm_path") => json!(norm_path(&a)),
        Some("excluded") => json!(source_is_excluded(
            &a,
            &normalize_source_roots(&texts(&v["roots"]))
        )),
        Some("iso") => json!(parse_iso(&a).map(|t| (t.utc_us, t.naive))),
        _ => Value::Null,
    }
}

fn main() {
    let mut session = Session::default();
    let mut out = std::io::stdout().lock();
    for line in std::io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        let v: Value = match serde_json::from_str(&line) {
            Ok(v) => v,
            Err(e) => error_json("input", e.to_string()),
        };
        let answer = match v["op"].as_str() {
            Some("search") => session.search(&v),
            Some("open") => match session.store(&v["store"]) {
                Ok(store) => json!({"mismatch": store.embedding_mismatch()}),
                Err(e) => store_error(&e),
            },
            Some("close") => {
                for (_, store) in session.stores.drain() {
                    store.close();
                }
                json!("closed")
            }
            Some("helper") => helper(&v),
            _ => error_json("input", "unknown op".into()),
        };
        if writeln!(out, "{answer}")
            .and_then(|()| out.flush())
            .is_err()
        {
            break;
        }
    }
    let (made, left) = (&session.desk.1, &session.desk.2);
    if std::env::var_os("MM_DESK").is_some() {
        eprintln!("desk: {made:?} reads made, {left:?} left");
    }
}
