//! `SearchPipeline.search`.
//!
//! Stage order: expansion, BM25 + dense (the scope context, tags and source filter with them),
//! RRF fusion, cross-encoder rerank, source filter (a recheck), validity filter, time decay,
//! access boost, importance boost, entity-match boost, MMR, context window.
//!
//! There is no result cache: a search reads the store as it is now, which is what Python answers
//! when its entry has expired.

use std::collections::{HashMap, HashSet};
use std::time::{Duration, Instant};

use mm_core::embed::Embedder;
use mm_core::filter::{NamespaceFilter, ScopeFilter, SearchMetadataFilter, parse_tag_filter};
use mm_core::isotime::{IsoDateTime, now_unix, now_us, parse_iso};
use mm_core::model::{Chunk, ContextInfo, SearchResult};
use mm_core::py;
use mm_core::sources::{
    match_source_filter_value, norm_path, normalize_source_roots, source_is_excluded, utc_bound,
};
use mm_core::stats::RetrievalStats;
use mm_store::{Filters, KnnRequest, Store, StoreError};

use crate::config::{EmbedderInfo, PipelineConfig};
use crate::error::{Deadline, SearchError, SearchResultOf, check};
use crate::fusion::{head, reciprocal_rank_fusion, sort_by_score};
use crate::observe::{PendingWrites, Ran, observe};
use crate::rerank::{RerankError, Reranker, reads_query};
use crate::visibility::{neighbor_visible, valid_at};
use crate::{entities, expansion, mmr, modifiers};

/// `MAX_CONTEXT_WINDOW_CHUNKS`.
const MAX_CONTEXT_WINDOW: i64 = 10;

/// A `namespace` or `scope` argument.
#[derive(Debug, Clone, Default, PartialEq)]
pub enum NamesArg {
    #[default]
    Unset,
    /// One name, a comma list or a glob.
    One(String),
    /// Exact names.
    List(Vec<String>),
}

impl From<Option<String>> for NamesArg {
    fn from(value: Option<String>) -> Self {
        value.map_or(Self::Unset, Self::One)
    }
}

/// The arguments of `SearchPipeline.search`.
#[derive(Debug, Clone)]
pub struct SearchRequest {
    pub query: String,
    /// `None` takes `search.default_top_k`.
    pub top_k: Option<i64>,
    pub source_filter: Option<String>,
    pub tag_filter: Option<String>,
    pub namespace: NamesArg,
    pub rrf_weights: Option<Vec<f64>>,
    pub context_window: Option<i64>,
    pub as_of_unix: Option<i64>,
    pub scope: NamesArg,
    /// `str(project_context_root)`.
    pub project_root: Option<String>,
    pub source_exact: Vec<String>,
    pub chunk_types: Vec<String>,
    pub created_from: Option<IsoDateTime>,
    pub created_before: Option<IsoDateTime>,
    pub exclude_source_roots: Vec<String>,
    pub rerank: Option<bool>,
    pub origin: String,
    pub record: bool,
    pub exhaustive: bool,
    pub deadline: Option<Deadline>,
}

impl Default for SearchRequest {
    fn default() -> Self {
        Self {
            query: String::new(),
            top_k: None,
            source_filter: None,
            tag_filter: None,
            namespace: NamesArg::Unset,
            rrf_weights: None,
            context_window: None,
            as_of_unix: None,
            scope: NamesArg::Unset,
            project_root: None,
            source_exact: Vec::new(),
            chunk_types: Vec::new(),
            created_from: None,
            created_before: None,
            exclude_source_roots: Vec::new(),
            rerank: None,
            origin: "internal".into(),
            record: true,
            exhaustive: false,
            deadline: None,
        }
    }
}

#[derive(Debug, Default)]
pub struct SearchOutcome {
    pub results: Vec<SearchResult>,
    pub stats: RetrievalStats,
    /// To be settled after the output is written.
    pub writes: PendingWrites,
    /// What Python logs at WARNING while it searches.
    pub log: Vec<String>,
}

pub struct SearchPipeline<'a> {
    pub store: &'a Store,
    pub config: &'a PipelineConfig,
    /// `None` when `embedding.provider` is "none".
    pub embedder: Option<&'a dyn Embedder>,
    /// `None` when reranking is off.
    pub reranker: Option<&'a dyn Reranker>,
}

/// The parsed restrictions of one search.
struct Scope {
    namespace: Option<NamespaceFilter>,
    scope: Option<ScopeFilter>,
    project_root: Option<String>,
    /// What the caller asked for; `None` when it named no such restriction.
    metadata: Option<SearchMetadataFilter>,
    /// The same with the tags, as the retrievers apply it.
    retrieval: Option<SearchMetadataFilter>,
    source_filter: Option<String>,
    excluded_roots: Vec<String>,
}

impl Scope {
    fn filters(&self) -> Filters<'_> {
        Filters {
            namespace: self.namespace.as_ref(),
            scope: self.scope.as_ref(),
            project_root: self.project_root.as_deref(),
            metadata: self.retrieval.as_ref(),
            source_filter: self.source_filter.as_deref(),
        }
    }

    fn exclude(&self, mut results: Vec<SearchResult>) -> Vec<SearchResult> {
        if !self.excluded_roots.is_empty() {
            results.retain(|r| {
                !source_is_excluded(&r.chunk.metadata.source_file, &self.excluded_roots)
            });
        }
        results
    }
}

fn sorted_set(values: &[String]) -> Vec<String> {
    let mut out = values.to_vec();
    out.sort();
    out.dedup();
    out
}

fn ids(results: &[SearchResult]) -> Vec<String> {
    results.iter().map(|r| r.chunk.id.clone()).collect()
}

/// `_coerce_weight_pair`; the neutral pair for one fusion cannot use.
fn weight_pair(raw: &[f64], log: &mut Vec<String>) -> [f64; 2] {
    let pair = [0, 1].map(|i| raw.get(i).copied().unwrap_or(1.0));
    let usable = pair.iter().all(|w| w.is_finite() && *w >= 0.0) && pair.iter().any(|w| *w != 0.0);
    if usable {
        return pair;
    }
    log.push(format!(
        "Ignoring invalid rrf_weights {raw:?} (weights must be finite, >= 0, and not all zero); \
         using [1.0, 1.0]. Fix search.rrf_weights in config."
    ));
    [1.0, 1.0]
}

/// The Python program is asked to run the search rather than a leg being reported as failed.
fn leg<T>(result: Result<T, StoreError>) -> SearchResultOf<Result<T, StoreError>> {
    match result {
        Err(StoreError::NeedsPython(why)) => Err(SearchError::NeedsPython(why)),
        other => Ok(other),
    }
}

fn join<T>(thread: std::thread::ScopedJoinHandle<'_, T>) -> T {
    thread
        .join()
        .unwrap_or_else(|panic| std::panic::resume_unwind(panic))
}

/// The outcome of the dense leg.
#[derive(Default)]
struct Dense {
    results: Vec<SearchResult>,
    embedding: Vec<f32>,
    error: Option<String>,
    error_code: Option<&'static str>,
    /// The store's vectors turned out to be another model's.
    stale: Option<serde_json::Value>,
}

struct Rescue {
    results: Vec<SearchResult>,
    failed: bool,
}

impl SearchPipeline<'_> {
    /// `SearchPipeline.search`. The results are ready to print when this returns; the writes it
    /// causes are in the outcome.
    pub fn search(&self, req: &SearchRequest) -> SearchResultOf<SearchOutcome> {
        if req.exhaustive && req.record {
            return Err(SearchError::Argument(
                "exhaustive=True requires record=False".into(),
            ));
        }
        let cfg = self.config;
        let scope_filter = match &req.scope {
            NamesArg::Unset => None,
            NamesArg::One(value) => ScopeFilter::parse(Some(value))?,
            NamesArg::List(names) => Some(ScopeFilter {
                scopes: names.clone(),
                ..Default::default()
            }),
        };
        let metadata = SearchMetadataFilter {
            source_exact: sorted_set(&req.source_exact),
            chunk_types: sorted_set(&req.chunk_types),
            created_from: req.created_from.map(utc_bound),
            created_before: req.created_before.map(utc_bound),
            tags_any: Vec::new(),
        };
        let metadata = (metadata != SearchMetadataFilter::default()).then_some(metadata);
        let query = py::strip(&req.query);
        let given = |s: &Option<String>| s.as_ref().is_some_and(|s| !s.is_empty());
        if query.is_empty()
            && !(given(&req.tag_filter) || given(&req.source_filter) || metadata.is_some())
        {
            return Ok(SearchOutcome::default());
        }
        let prefixes = &cfg.search.system_namespace_prefixes;
        let namespace = match &req.namespace {
            NamesArg::Unset => NamespaceFilter::parse(None, prefixes)?,
            NamesArg::One(value) => NamespaceFilter::parse(Some(value), prefixes)?,
            NamesArg::List(names) => NamespaceFilter::parse_list(names, prefixes)?,
        };
        let tags = parse_tag_filter(req.tag_filter.as_deref());
        let retrieval = if tags.is_empty() {
            metadata.clone()
        } else {
            Some(SearchMetadataFilter {
                tags_any: tags,
                ..metadata.clone().unwrap_or_default()
            })
        };
        let scope = Scope {
            namespace,
            scope: scope_filter,
            project_root: req.project_root.clone(),
            metadata,
            retrieval,
            source_filter: req.source_filter.clone(),
            excluded_roots: normalize_source_roots(&req.exclude_source_roots),
        };
        let top_k = req.top_k.unwrap_or(cfg.search.default_top_k);
        if query.is_empty() {
            self.filter_only(req, &scope, top_k)
        } else {
            loop {
                if let Some(outcome) = self.ranked(req, &scope, query, top_k)? {
                    return Ok(outcome);
                }
            }
        }
    }

    /// `_filter_only_search`: without a query the filters select, newest first, and the
    /// modifiers rank.
    fn filter_only(
        &self,
        req: &SearchRequest,
        scope: &Scope,
        top_k: i64,
    ) -> SearchResultOf<SearchOutcome> {
        self.store.settle_source_keys()?;
        let limit = top_k.saturating_mul(5).max(100);
        let filters = Filters {
            metadata: scope.metadata.as_ref(),
            ..scope.filters()
        };
        let chunks = self
            .store
            .recall_chunks(&filters, req.tag_filter.as_deref(), None, limit)?;
        let fused = chunks
            .into_iter()
            .enumerate()
            .map(|(i, chunk)| SearchResult {
                chunk,
                score: 1.0,
                rank: i + 1,
                source: "recall",
                context: None,
                via_session_summary: false,
            })
            .collect();
        let mut fused = scope.exclude(fused);
        let mut stats = RetrievalStats {
            fused_total: fused.len(),
            score_scale: Some("none"),
            ..Default::default()
        };
        let as_of = req.as_of_unix.unwrap_or_else(now_unix);
        fused.retain(|r| valid_at(&r.chunk.metadata, as_of));
        fused = self.decay_access_importance(fused, as_of)?;
        sort_by_score(&mut fused);
        fused = head(fused, top_k);
        let window = self.context_window(req.context_window);
        if window > 0 && !fused.is_empty() {
            fused = scope.exclude(self.expand_context(fused, window, scope, as_of)?);
        }
        stats.final_total = fused.len();
        let accessed = if req.record { ids(&fused) } else { Vec::new() };
        Ok(SearchOutcome {
            results: fused,
            stats,
            writes: PendingWrites {
                accessed,
                observation: None,
            },
            log: Vec::new(),
        })
    }

    /// `None` when the store moved sources to another key meanwhile, which happens once: what was
    /// read then mixes the two.
    fn ranked(
        &self,
        req: &SearchRequest,
        scope: &Scope,
        original_query: &str,
        top_k: i64,
    ) -> SearchResultOf<Option<SearchOutcome>> {
        let started = Instant::now();
        let cfg = self.config;
        let deadline = req.deadline.as_ref();
        let mut log: Vec<String> = Vec::new();
        let weights = weight_pair(
            req.rrf_weights
                .as_deref()
                .unwrap_or(&cfg.search.rrf_weights),
            &mut log,
        );
        let [bm25_weight, dense_weight] = weights;
        // Decided on the caller's text, before expansion adds stored tags to it.
        let reranker = self
            .reranker
            .filter(|_| req.rerank != Some(false) && reads_query(&cfg.rerank, original_query));
        check(deadline, "start")?;
        self.store.source_visibility_epoch()?;

        let mismatch = self.store.embedding_mismatch();
        // A zero weight leaves the leg out altogether, so it cannot have been degraded.
        let wants_dense = cfg.search.enable_dense && dense_weight > 0.0;
        let use_bm25 = cfg.search.enable_bm25 && bm25_weight > 0.0;
        let mut use_dense = wants_dense && mismatch.is_none();
        let mut suppressed = wants_dense && mismatch.is_some();
        let mut mismatch_detail = mismatch.filter(|_| suppressed);
        let mut any_leg = use_bm25 || use_dense;

        // Stage 0: query expansion.
        check(deadline, "expansion")?;
        let mut expansion_failed = false;
        let mut query = original_query.to_owned();
        if any_leg && cfg.expansion.enabled {
            let (expanded, failed) = self.expand(query, scope, req.exhaustive, &mut log)?;
            query = expanded;
            expansion_failed = failed;
        }

        // Stages 1 and 2: the retrievers, side by side.
        check(deadline, "retrieval")?;
        let bm25_k = cfg.search.bm25_candidates.max(top_k);
        let dense_k = cfg.search.dense_candidates.max(top_k);
        let Some((bm25, dense, hidden)) = std::thread::scope(|threads| {
            let query = &query;
            let bm25 = move || match use_bm25 {
                true => self
                    .store
                    .bm25_search(query, size(bm25_k), &scope.filters(), false),
                false => Ok(Vec::new()),
            };
            let hidden = || self.count_hidden(scope);
            let keys = || self.store.settle_source_keys();
            // Each thread needs a connection, which costs more than these take on a small store.
            let aside: Box<dyn FnOnce() -> _ + Send> = if self.store.is_small()? {
                let all = threads.spawn(move || (bm25(), hidden(), keys()));
                Box::new(|| join(all))
            } else {
                let (bm25, hidden, keys) = (
                    threads.spawn(bm25),
                    threads.spawn(hidden),
                    threads.spawn(keys),
                );
                Box::new(|| (join(bm25), join(hidden), join(keys)))
            };
            let dense = if use_dense {
                self.dense_leg(query, dense_k, scope, req, &mut log)
            } else {
                Ok(Dense::default())
            };
            let (bm25, hidden, keys) = aside();
            if keys? {
                return Ok(None);
            }
            Ok::<_, SearchError>(Some((leg(bm25)?, dense?, hidden)))
        })?
        else {
            return Ok(None);
        };
        if let Some(stale) = dense.stale {
            suppressed = true;
            mismatch_detail = Some(stale);
            use_dense = false;
            any_leg = use_bm25;
        }
        let (bm25_results, bm25_error) = match bm25 {
            Ok(results) => (scope.exclude(results), None),
            Err(e) => {
                log.push(format!("BM25 search failed: {e}"));
                (Vec::new(), Some(e.leg_text()))
            }
        };
        let dense_results = scope.exclude(dense.results);
        for found in bm25_results.iter().chain(&dense_results) {
            log.extend_from_slice(&found.chunk.warnings);
        }
        let query_embedding = dense.embedding;
        let mut stats = RetrievalStats {
            bm25_candidates: bm25_results.len(),
            dense_candidates: dense_results.len(),
            bm25_error,
            dense_error: dense.error,
            dense_error_code: dense.error_code,
            hidden_system_ns: hidden.0,
            hidden_by_prefix: hidden.1,
            rerank_applied: reranker.is_some(),
            expansion_failed,
            dense_suppressed_mismatch: suppressed,
            mismatch_detail,
            ..Default::default()
        };

        // Stage 1 enrichment: sources that a matching session summary points at join the fusion
        // as a third list, when the caller named no namespace.
        let unpinned = scope.namespace.as_ref().is_none_or(|ns| {
            ns.namespaces.is_empty() && ns.pattern.as_ref().is_none_or(String::is_empty)
        });
        let mut rescue_results = Vec::new();
        let mut rescued: HashSet<String> = HashSet::new();
        if any_leg && unpinned && cfg.rescue.expansion_lookup_top_k > 0 {
            check(deadline, "rescue")?;
            let legs = (use_bm25, use_dense.then_some(query_embedding.as_slice()));
            let rescue = self.rescue(&query, legs, top_k, scope, req.exhaustive)?;
            stats.rescue_failed = rescue.failed;
            rescued = rescue.results.iter().map(|r| r.chunk.id.clone()).collect();
            rescue_results = scope.exclude(rescue.results);
            for r in &mut rescue_results {
                r.via_session_summary = true;
            }
        }

        // Stage 3: fusion, or the one retriever's own order. A reranker gets a wider pool.
        check(deadline, "fusion")?;
        let pool = match reranker {
            Some(_) => {
                let wide = (cfg.rerank.oversample * top_k as f64) as i64;
                top_k
                    .max(cfg.rerank.min_pool)
                    .max(cfg.rerank.max_pool.min(wide))
            }
            None => top_k,
        };
        let mut fused = {
            let mut lists: Vec<(&[SearchResult], f64, &'static str)> = Vec::new();
            if use_bm25 {
                lists.push((&bm25_results, bm25_weight, "bm25"));
            }
            if use_dense {
                lists.push((&dense_results, dense_weight, "dense"));
            }
            if lists.len() == 1 && rescue_results.is_empty() {
                stats.score_scale = Some(lists[0].2);
                head(lists[0].0.to_vec(), pool)
            } else if lists.is_empty() {
                Vec::new()
            } else {
                if !rescue_results.is_empty() {
                    let weight = cfg.rescue.expansion_rescue_weight;
                    lists.push((&rescue_results, weight, "session_rescue"));
                }
                stats.score_scale = Some("rrf");
                reciprocal_rank_fusion(
                    &lists.iter().map(|l| l.0).collect::<Vec<_>>(),
                    cfg.search.rrf_k,
                    pool,
                    &lists.iter().map(|l| l.1).collect::<Vec<_>>(),
                    &lists.iter().map(|l| l.2).collect::<Vec<_>>(),
                )
            }
        };
        stats.fused_total = fused.len();

        // Stage 3b: cross-encoder reranking.
        if let Some(reranker) = reranker.filter(|_| !fused.is_empty()) {
            check(deadline, "rerank")?;
            fused = self.rerank(
                reranker, &query, fused, top_k, deadline, &mut stats, &mut log,
            )?;
        }

        // Stage 3c: the source and metadata filters once more, over the text of each result.
        if let Some(filter) = scope.source_filter.as_ref().filter(|f| !f.is_empty()) {
            fused.retain(|r| match_source_filter_value(filter, &r.chunk.metadata.source_file));
        }
        let allowed: Option<HashSet<String>> = scope
            .metadata
            .as_ref()
            .filter(|m| !m.source_exact.is_empty())
            .map(|m| m.source_exact.iter().map(|s| norm_path(s)).collect());
        if let Some(filter) = &scope.metadata {
            let mut kept = Vec::with_capacity(fused.len());
            for r in fused {
                if matches_metadata(&r, filter, allowed.as_ref(), req)? {
                    kept.push(r);
                }
            }
            fused = kept;
        }

        // Validity filter.
        let as_of = req.as_of_unix.unwrap_or_else(now_unix);
        fused.retain(|r| valid_at(&r.chunk.metadata, as_of));

        // Stages 4, 6 and 7: decay, access and importance.
        check(deadline, "boosts")?;
        fused = self.decay_access_importance(fused, as_of)?;

        // Stage 7b: entity-match boost.
        let boost = &cfg.entity_boost;
        if boost.enabled && !fused.is_empty() {
            let keys = entities::query_entities(&query, &boost.query_entity_types);
            let matches =
                self.store
                    .matching_entities(&ids(&fused), &keys, boost.min_confidence)?;
            if !matches.is_empty() {
                fused = modifiers::entities(fused, &matches, keys.len(), boost.max_boost);
            }
        }

        // Stage 7c: MMR, last of the ranking stages because every other one re-sorts by score.
        if cfg.mmr.enabled && !fused.is_empty() && use_dense {
            let embeddings = self.store.embeddings(&ids(&fused))?;
            if !embeddings.is_empty() {
                fused = mmr::apply_mmr(fused, &embeddings, cfg.mmr.lambda_param);
            }
        }

        // Stage 8: context window. Neighbours inherit the visibility rules, not the filters that
        // say what was searched for.
        let window = self.context_window(req.context_window);
        if window > 0 && !fused.is_empty() {
            check(deadline, "context")?;
            fused = scope.exclude(self.expand_context(fused, window, scope, as_of)?);
            if let Some(allowed) = &allowed {
                fused.retain(|r| allowed.contains(&norm_path(&r.chunk.metadata.source_file)));
            }
        }
        for r in &mut fused {
            if rescued.contains(&r.chunk.id) {
                r.via_session_summary = true;
            }
        }
        stats.final_total = fused.len();
        check(deadline, "record")?;

        stats.latency_ms = Some(py::round(started.elapsed().as_secs_f64() * 1000.0, 3));
        let mut writes = PendingWrites::default();
        if req.record {
            writes.accessed = ids(&fused);
            let embedder = self.embedder.map_or_else(
                || EmbedderInfo {
                    class_name: "NoopEmbedder",
                    model_name: "none".into(),
                    dimension: 0,
                },
                |e| EmbedderInfo::of(e.identity()),
            );
            let ran = Ran {
                query: original_query,
                embedding: if use_dense {
                    query_embedding
                } else {
                    Vec::new()
                },
                results: &fused,
                stats: &stats,
                top_k,
                weights,
                has_metadata: scope.metadata.is_some(),
            };
            writes.observation = observe(ran, req, &cfg.search, &embedder);
            stats.query_run_id = writes.observation.as_ref().map(|o| o.run_id.clone());
        }
        Ok(Some(SearchOutcome {
            results: fused,
            stats,
            writes,
            log,
        }))
    }

    /// The count behind the hidden-namespace hint; a failure only loses the hint.
    fn count_hidden(&self, scope: &Scope) -> (i64, Vec<(String, i64)>) {
        let Some(ns) = scope
            .namespace
            .as_ref()
            .filter(|ns| !ns.exclude_prefixes.is_empty())
        else {
            return (0, Vec::new());
        };
        self.store
            .count_hidden(
                &ns.exclude_prefixes,
                scope.scope.as_ref(),
                scope.project_root.as_deref(),
            )
            .unwrap_or_default()
    }

    fn embed(&self, query: &str) -> anyhow::Result<Vec<f32>> {
        self.embedder
            .map_or_else(|| Ok(Vec::new()), |e| e.embed_query(query))
    }

    fn dense_leg(
        &self,
        query: &str,
        top_k: i64,
        scope: &Scope,
        req: &SearchRequest,
        log: &mut Vec<String>,
    ) -> SearchResultOf<Dense> {
        let mut out = Dense::default();
        match self.embed(query) {
            Ok(vector) => out.embedding = vector,
            Err(e) => {
                log.push(format!("Dense search unavailable: {e}"));
                out.error = Some(embedding_error_text(&e));
                return Ok(out);
            }
        }
        check(req.deadline.as_ref(), "dense retrieval")?;
        let found = self.store.dense_search(&KnnRequest {
            embedding: &out.embedding,
            top_k: size(top_k),
            filters: scope.filters(),
            exhaustive: req.exhaustive,
            escalate: true,
            probe: self.embedder.map(|e| e.identity()),
        });
        match leg(found)? {
            Ok(results) => out.results = results,
            Err(StoreError::StaleQuery(mismatch)) => {
                log.push(format!(
                    "Dense search suppressed: {}",
                    StoreError::StaleQuery(serde_json::Value::Null)
                ));
                out.stale = Some(mismatch);
            }
            Err(e) => {
                log.push(format!("Dense search unavailable: {e}"));
                out.error = Some(e.leg_text());
                if matches!(e, StoreError::ExhaustiveLimit { .. }) {
                    out.error_code = Some("dense_exhaustive_limit");
                }
            }
        }
        Ok(out)
    }

    /// Stage 0: the query with stored tags or headings appended, and whether a lookup failed.
    fn expand(
        &self,
        mut query: String,
        scope: &Scope,
        exhaustive: bool,
        log: &mut Vec<String>,
    ) -> SearchResultOf<(String, bool)> {
        let cfg = &self.config.expansion;
        let strategy = cfg.strategy.as_str();
        let mut failed = false;
        if matches!(strategy, "tags" | "both") {
            let tags = self.store.tags_by_count(
                scope.scope.as_ref(),
                scope.project_root.as_deref(),
                scope.namespace.as_ref(),
            );
            match leg(tags)? {
                Ok(tags) => {
                    query = expansion::with_tags(&query, tags, cfg.max_terms)
                        .map_err(StoreError::from)?
                }
                Err(_) => {
                    log.push("Tag expansion failed; returning original query".into());
                    failed = true;
                }
            }
        }
        if matches!(strategy, "headings" | "both") {
            let filters = Filters {
                metadata: None,
                source_filter: None,
                ..scope.filters()
            };
            let near = match self.embed(&query) {
                Ok(vector) => leg(self.store.dense_search(&KnnRequest {
                    embedding: &vector,
                    top_k: 3,
                    filters,
                    exhaustive,
                    escalate: false,
                    probe: self.embedder.map(|e| e.identity()),
                }))?
                .ok(),
                Err(_) => None,
            };
            match near {
                Some(near) => {
                    let headings = near.iter().map(|r| &r.chunk.metadata.heading_hierarchy);
                    query = expansion::with_headings(&query, headings, cfg.max_terms)
                        .map_err(StoreError::from)?;
                }
                None => {
                    log.push("Heading expansion failed; returning original query".into());
                    failed = true;
                }
            }
        }
        if strategy == "llm" && self.config.llm_enabled {
            return Err(SearchError::NeedsPython(
                "query_expansion.strategy is \"llm\", and language models are asked only by the \
                 Python program"
                    .into(),
            ));
        }
        Ok((query, failed))
    }

    /// Sources of the chunks that matching session summaries summarise, limited to chunks this
    /// search could return itself (`_session_summary_boost_sources`).
    fn boost_sources(&self, query: &str, scope: &Scope) -> Result<HashSet<String>, StoreError> {
        let cfg = &self.config.rescue;
        let archive = NamespaceFilter {
            pattern: Some("archive:session:*".into()),
            ..Default::default()
        };
        let hits = self.store.bm25_search(
            query,
            size(cfg.expansion_lookup_top_k),
            &Filters {
                namespace: Some(&archive),
                metadata: None,
                source_filter: None,
                ..scope.filters()
            },
            true,
        )?;
        let summaries: Vec<String> = hits
            .into_iter()
            .filter(|r| r.score >= cfg.expansion_score_threshold)
            .map(|r| r.chunk.id)
            .collect();
        let targets = self.store.summarized_targets(&summaries)?;
        if targets.is_empty() {
            return Ok(HashSet::new());
        }
        let limit = targets.len() as i64;
        let filters = Filters {
            metadata: None,
            source_filter: None,
            ..scope.filters()
        };
        let chunks = self
            .store
            .recall_chunks(&filters, None, Some(&targets), limit)?;
        Ok(chunks.into_iter().map(|c| c.metadata.source_file).collect())
    }

    /// `_rescue_retrieval` over the boost sources: both legs, best score per chunk.
    fn rescue(
        &self,
        query: &str,
        (use_bm25, embedding): (bool, Option<&[f32]>),
        top_k: i64,
        scope: &Scope,
        exhaustive: bool,
    ) -> SearchResultOf<Rescue> {
        let mut out = Rescue {
            results: Vec::new(),
            failed: false,
        };
        let boost = match leg(self.boost_sources(query, scope))? {
            Ok(boost) => boost,
            Err(_) => {
                out.failed = true;
                return Ok(out);
            }
        };
        if boost.is_empty() {
            return Ok(out);
        }
        let mut allowed: Vec<String> = boost.iter().map(|s| norm_path(s)).collect();
        if let Some(outer) = scope
            .retrieval
            .as_ref()
            .filter(|m| !m.source_exact.is_empty())
        {
            let outer: HashSet<String> = outer.source_exact.iter().map(|s| norm_path(s)).collect();
            allowed.retain(|s| outer.contains(s));
            if allowed.is_empty() {
                return Ok(out);
            }
        }
        let restricted = SearchMetadataFilter {
            source_exact: sorted_set(&allowed),
            ..scope.retrieval.clone().unwrap_or_default()
        };
        let oversample = size(self.config.search.bm25_candidates.max(top_k));
        let mut hits = Vec::new();
        if use_bm25 {
            let filters = Filters {
                metadata: Some(&restricted),
                ..scope.filters()
            };
            match leg(self.store.bm25_search(query, oversample, &filters, false))? {
                Ok(found) => hits.extend(found),
                Err(_) => out.failed = true,
            }
        }
        if let Some(embedding) = embedding.filter(|e| !e.is_empty()) {
            // The restriction stays out of the KNN: a sparse one would drive it to a full scan.
            let found = self.store.dense_search(&KnnRequest {
                embedding,
                top_k: oversample,
                filters: scope.filters(),
                exhaustive,
                escalate: true,
                probe: self.embedder.map(|e| e.identity()),
            });
            match leg(found)? {
                Ok(found) => hits.extend(
                    found
                        .into_iter()
                        .filter(|r| boost.contains(&r.chunk.metadata.source_file)),
                ),
                Err(_) => out.failed = true,
            }
        }
        let mut at: HashMap<String, usize> = HashMap::new();
        for hit in hits {
            match at.get(&hit.chunk.id) {
                None => {
                    at.insert(hit.chunk.id.clone(), out.results.len());
                    out.results.push(hit);
                }
                Some(&i) if hit.score > out.results[i].score => out.results[i] = hit,
                Some(_) => {}
            }
        }
        sort_by_score(&mut out.results);
        out.results.truncate(oversample);
        Ok(out)
    }

    #[allow(clippy::too_many_arguments)]
    fn rerank(
        &self,
        reranker: &dyn Reranker,
        query: &str,
        fused: Vec<SearchResult>,
        top_k: i64,
        deadline: Option<&Deadline>,
        stats: &mut RetrievalStats,
        log: &mut Vec<String>,
    ) -> SearchResultOf<Vec<SearchResult>> {
        let own = Duration::from_secs_f64(self.config.rerank.timeout_s);
        let budget = deadline.map(Deadline::remaining).filter(|left| *left < own);
        match reranker.rerank(query, fused.clone(), top_k, budget.unwrap_or(own)) {
            Ok(ranked) => {
                if !ranked.is_empty() && ranked.iter().all(|r| r.source == "reranked") {
                    stats.score_scale = Some("rerank");
                    stats.reranker_model = Some(self.config.rerank.model.clone());
                }
                Ok(ranked)
            }
            Err(RerankError::Timeout) => {
                if let (Some(_), Some(deadline)) = (budget, deadline) {
                    return Err(deadline.exceeded("rerank"));
                }
                log.push(format!(
                    "Reranking timed out after {:.1}s, using original order",
                    self.config.rerank.timeout_s
                ));
                Ok(head(fused, top_k))
            }
            Err(RerankError::Failed(why)) => {
                log.push(format!("Reranking failed, using original order: {why}"));
                Ok(head(fused, top_k))
            }
        }
    }

    fn decay_access_importance(
        &self,
        mut results: Vec<SearchResult>,
        as_of: i64,
    ) -> SearchResultOf<Vec<SearchResult>> {
        let cfg = self.config;
        if results.is_empty() {
            return Ok(results);
        }
        // Decay is measured at the validity instant, so a pinned search is stable in time.
        if cfg.decay.enabled {
            results = modifiers::decay(results, cfg.decay.half_life_days, as_of);
        }
        if cfg.access.enabled {
            let counts = self.store.access_counts(&ids(&results))?;
            results = modifiers::access(results, &counts, cfg.access.max_boost);
        }
        if cfg.importance.enabled {
            let scores = self.store.importance_scores(&ids(&results))?;
            results = modifiers::importance(results, &scores, cfg.importance.max_boost);
        }
        Ok(results)
    }

    /// `_resolve_context_window`: 0 is off.
    fn context_window(&self, asked: Option<i64>) -> i64 {
        let cfg = &self.config.context_window;
        asked
            .unwrap_or(if cfg.enabled { cfg.window_size } else { 0 })
            .clamp(0, MAX_CONTEXT_WINDOW)
    }

    /// `_expand_context`.
    fn expand_context(
        &self,
        results: Vec<SearchResult>,
        window: i64,
        scope: &Scope,
        as_of: i64,
    ) -> SearchResultOf<Vec<SearchResult>> {
        let prefixes = &self.config.search.system_namespace_prefixes;
        let root = scope.project_root.as_deref();
        let mut by_source: Vec<(&str, Vec<String>)> = Vec::new();
        for r in &results {
            let source = r.chunk.metadata.source_file.as_str();
            match by_source.iter_mut().find(|(s, _)| *s == source) {
                Some((_, anchors)) => anchors.push(r.chunk.id.clone()),
                None => by_source.push((source, vec![r.chunk.id.clone()])),
            }
        }
        let mut windows = HashMap::new();
        for (source, anchors) in by_source {
            windows.extend(self.store.context_windows(
                source,
                &anchors,
                size(window),
                scope.namespace.as_ref(),
                prefixes,
                scope.scope.as_ref(),
                root,
                Some(as_of),
                true,
            )?);
        }
        let shown = |chunks: Vec<_>| -> Vec<_> {
            chunks
                .into_iter()
                .filter(|c| {
                    let (ns, scope) = (scope.namespace.as_ref(), scope.scope.as_ref());
                    neighbor_visible(c, ns, prefixes, scope, root, as_of)
                })
                .collect()
        };
        Ok(results
            .into_iter()
            .map(|r| match windows.remove(&r.chunk.id).flatten() {
                None => r,
                // The match itself is counted whether or not the neighbour rules would hide it.
                Some(rows) => SearchResult {
                    context: Some(ContextInfo {
                        window_before: shown(rows.before),
                        window_after: shown(rows.after),
                        chunk_position: rows.visible_before + 1,
                        total_chunks_in_file: rows.visible_total_excluding_anchor + 1,
                        context_tier_used: Some("standard"),
                    }),
                    via_session_summary: false,
                    ..r
                },
            })
            .collect())
    }
}

/// The chunks around one that a caller named by its id (`mem_expand`), `None` when it is not in
/// the file. A neighbour that ranked search would hide is left out; the chunk itself never is.
pub fn neighbors(
    store: &Store,
    (source, id): (&str, &str),
    window: i64,
    system_prefixes: &[String],
    project_root: Option<&str>,
) -> SearchResultOf<Option<ContextInfo>> {
    let namespace = NamespaceFilter::parse(None, system_prefixes).map_err(SearchError::Filter)?;
    let as_of = now_unix();
    let mut windows = store.context_windows(
        source,
        &[id.to_owned()],
        size(window),
        namespace.as_ref(),
        system_prefixes,
        None,
        project_root,
        Some(as_of),
        false,
    )?;
    let shown = |mut chunks: Vec<Chunk>| {
        let ns = namespace.as_ref();
        chunks.retain(|c| neighbor_visible(c, ns, system_prefixes, None, project_root, as_of));
        chunks
    };
    Ok(windows.remove(id).flatten().map(|rows| ContextInfo {
        window_before: shown(rows.before),
        window_after: shown(rows.after),
        chunk_position: rows.visible_before + 1,
        total_chunks_in_file: rows.visible_total_excluding_anchor + 1,
        context_tier_used: None,
    }))
}

fn size(n: i64) -> usize {
    usize::try_from(n).unwrap_or(0)
}

/// `_matches_metadata`; an unreadable timestamp reads as the present.
fn matches_metadata(
    r: &SearchResult,
    filter: &SearchMetadataFilter,
    allowed: Option<&HashSet<String>>,
    req: &SearchRequest,
) -> Result<bool, StoreError> {
    let meta = &r.chunk.metadata;
    if allowed.is_some_and(|a| !a.contains(&norm_path(&meta.source_file))) {
        return Ok(false);
    }
    if !filter.chunk_types.is_empty() && !filter.chunk_types.contains(&meta.chunk_type) {
        return Ok(false);
    }
    if !filter.tags_any.is_empty() {
        meta.tags.check_set()?;
        if !filter.tags_any.iter().any(|tag| meta.tags.contains(tag)) {
            return Ok(false);
        }
    }
    let created = parse_iso(&r.chunk.created_at).map_or_else(now_us, |t| t.utc_us);
    Ok(req.created_from.is_none_or(|from| created >= from.utc_us)
        && req
            .created_before
            .is_none_or(|before| created < before.utc_us))
}

/// `_leg_error_text` for an embedder's failure, whose own message can carry an endpoint and its
/// credentials: only a [`PublicError`] is shown.
fn embedding_error_text(e: &anyhow::Error) -> String {
    match e.downcast_ref::<PublicError>() {
        Some(PublicError {
            message: Some(message),
            ..
        }) => message.clone(),
        Some(PublicError {
            class,
            retryable: true,
            ..
        }) => {
            format!("a transient failure ({class}) — retry shortly; details are in the server log")
        }
        Some(PublicError { class, .. }) => format!("{class} — details are in the server log"),
        None => "EmbeddingError — details are in the server log".into(),
    }
}

/// How an [`Embedder`] names its failure to callers, by the exception Python raises there.
#[derive(Debug, Clone)]
pub struct PublicError {
    pub class: &'static str,
    /// `isinstance(exc, RetryableError)`.
    pub retryable: bool,
    /// `public_message`, when the text is vetted for display.
    pub message: Option<String>,
}

impl std::fmt::Display for PublicError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.message.as_deref().unwrap_or(self.class))
    }
}

impl std::error::Error for PublicError {}
