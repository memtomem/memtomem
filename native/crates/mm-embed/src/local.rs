//! Models that run in this process: `OnnxEmbedder` and `FastEmbedReranker`.

use crate::artifact;
use crate::cache;
use crate::catalog::{self, EmbedderSpec, RerankerSpec, TokenizerSource};
use crate::config::{EmbeddingSettings, RerankSettings};
use crate::download::Progress;
use crate::error::{EmbedError, Kind, Result};
use crate::identity;
use crate::ort::{self, Input, Session, SessionOptions};
use crate::pool;
use crate::tokenizer::TextTokenizer;
use crate::warn::warn;
use mm_core::embed::{Embedder, EmbeddingIdentity, Reranker};
use mm_core::model::SearchResult;
use mm_core::py;
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::Instant;

/// FastEmbed's `rerank` default.
const RERANK_BATCH: usize = 64;
const MODALITIES: [&str; 3] = ["image_features", "video_features", "audio_features"];
const MODALITY_WIDTH: usize = 512;

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    // A panic while loading leaves no model behind, so the value is still sound.
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Runs one inference at a time, and lets a waiting query go before the next bulk slice.
#[derive(Default)]
struct Turn {
    busy: Mutex<bool>,
    freed: Condvar,
    queries: AtomicUsize,
}

struct TurnGuard<'a>(&'a Turn);

impl Turn {
    fn take(&self, query: bool, deadline: Option<Instant>) -> Result<TurnGuard<'_>> {
        if query {
            self.queries.fetch_add(1, Ordering::SeqCst);
        }
        let mut busy = lock(&self.busy);
        while *busy || (!query && self.queries.load(Ordering::SeqCst) > 0) {
            let left = deadline.map(|at| at.saturating_duration_since(Instant::now()));
            busy = match left {
                Some(left) if left.is_zero() => break,
                Some(left) => {
                    self.freed
                        .wait_timeout(busy, left)
                        .unwrap_or_else(PoisonError::into_inner)
                        .0
                }
                None => self
                    .freed
                    .wait(busy)
                    .unwrap_or_else(PoisonError::into_inner),
            };
        }
        if query {
            self.queries.fetch_sub(1, Ordering::SeqCst);
        }
        if deadline.is_some_and(|at| Instant::now() >= at) {
            self.freed.notify_all();
            return Err(EmbedError::new(
                Kind::Deadline,
                "search deadline exceeded before the query embedding started; no results were returned",
            ));
        }
        *busy = true;
        Ok(TurnGuard(self))
    }
}

impl Drop for TurnGuard<'_> {
    fn drop(&mut self) {
        *lock(&self.0.busy) = false;
        self.0.freed.notify_all();
    }
}

struct Loaded {
    session: Session,
    tokenizer: TextTokenizer,
}

fn needs_runtime() -> Result<()> {
    if ort::available() {
        Ok(())
    } else {
        Err(EmbedError::unsupported(
            "this build of mm runs no local models",
        ))
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Role {
    Query,
    Document,
    Probe,
}

pub struct LocalEmbedder {
    settings: EmbeddingSettings,
    spec: &'static EmbedderSpec,
    identity: EmbeddingIdentity,
    progress: Box<Progress>,
    loaded: Mutex<Option<Arc<Loaded>>>,
    turn: Turn,
}

impl LocalEmbedder {
    /// Checks the settings. The model loads at first use.
    pub fn new(settings: EmbeddingSettings, progress: Box<Progress>) -> Result<Self> {
        let spec = catalog::embedder(&settings.model).ok_or_else(|| {
            EmbedError::unsupported(format!(
                "embedding model {} is not one of the models mm runs itself",
                settings.model
            ))
        })?;
        needs_runtime()?;
        let identity = identity::identity(&settings)?;
        Ok(Self {
            settings,
            spec,
            identity,
            progress,
            loaded: Mutex::default(),
            turn: Turn::default(),
        })
    }

    /// Whether the next load needs no download.
    pub fn is_downloaded(&self) -> bool {
        self.settings.onnx_variant != "fp32"
            || cache::cache_dir().is_ok_and(|dir| cache::is_present(&self.spec.files, &dir))
    }

    pub fn load(&self) -> Result<()> {
        self.model().map(drop)
    }

    fn model(&self) -> Result<Arc<Loaded>> {
        let mut slot = lock(&self.loaded);
        if let Some(loaded) = &*slot {
            return Ok(loaded.clone());
        }
        self.settings.check_contract()?;
        // `OnnxEmbedder.embed_texts` puts this in front of whatever the load raised.
        let loaded = self
            .open()
            .map_err(|e| EmbedError::embedding(format!("ONNX embedding failed: {e}")))?;
        let loaded = Arc::new(loaded);
        *slot = Some(loaded.clone());
        Ok(loaded)
    }

    fn open(&self) -> std::result::Result<Loaded, String> {
        let (dir, graph) = if self.settings.onnx_variant == "fp32" {
            let cache = cache::cache_dir()?;
            let snapshot = cache::snapshot(&self.spec.files, &cache, &*self.progress)?;
            let graph = cache::loadable_graph(&snapshot, &self.spec.files)?;
            (snapshot, graph)
        } else {
            let digest = self.identity.policy.rsplit(':').next().unwrap_or_default();
            let dir = artifact::verify(
                &self.settings.onnx_artifact_path,
                self.spec.id,
                &self.settings.onnx_variant,
                digest,
            )?;
            let graph = dir.join("model.onnx");
            (dir, graph)
        };
        let options = SessionOptions {
            threads: self.threads(),
            cpu_mem_arena: self.settings.onnx_cpu_mem_arena,
        };
        load(
            &dir,
            &graph,
            options,
            self.spec.tokenizer,
            self.settings.max_sequence_tokens,
        )
    }

    /// The runtime's own choice is every core, which is slower for a text as short as E5 takes:
    /// the threads wait for the last of them, all the more on a busy machine. How the work is
    /// split could change the last bits of a sum, so this stays with the model and the platform
    /// whose vectors were compared for every count from 1 to 8 and the runtime's choice.
    fn threads(&self) -> usize {
        const ENOUGH: usize = 6;
        let compared = cfg!(all(target_os = "macos", target_arch = "aarch64"))
            && self.spec.id == catalog::E5_MODEL
            && self.settings.onnx_variant == "fp32";
        let cores = std::thread::available_parallelism().map_or(1, usize::from);
        if self.settings.threads == 0 && compared && cores > ENOUGH {
            return ENOUGH;
        }
        self.settings.threads
    }

    fn embed(
        &self,
        texts: &[&str],
        role: Role,
        deadline: Option<Instant>,
    ) -> Result<Vec<Vec<f32>>> {
        let prefix = if role == Role::Query {
            self.spec.query_prefix
        } else {
            self.spec.document_prefix
        };
        let is_e5 = self.spec.id == catalog::E5_MODEL;
        let batch = self.settings.onnx_batch_size.max(1);
        // Slices are whole batches, so where a slice ends never changes a batch's padding.
        let slice = batch * (if is_e5 { 8 / batch } else { 32 / batch }).max(1);
        let mut out = Vec::with_capacity(texts.len());
        for (index, slice_texts) in texts.chunks(slice).enumerate() {
            let _turn = self.turn.take(role == Role::Query, deadline)?;
            let model = self.model()?;
            let failed = |e: String| EmbedError::embedding(format!("ONNX embedding failed: {e}"));
            let mut encodings = Vec::with_capacity(slice_texts.len());
            let mut truncated = Vec::new();
            for (offset, text) in slice_texts.iter().enumerate() {
                let (encoding, cut) = model
                    .tokenizer
                    .encode(format!("{prefix}{text}"))
                    .map_err(failed)?;
                if cut {
                    truncated.push(index * slice + offset + 1);
                }
                encodings.push(encoding);
            }
            if !truncated.is_empty() && is_e5 && role == Role::Document {
                return Err(EmbedError::vetted(
                    Kind::Embedding,
                    format!(
                        "E5 input exceeds 512 tokens including its role prefix ({} inputs); \
                         split/reindex the source using the model chunk profile",
                        truncated.len()
                    ),
                ));
            }
            if !truncated.is_empty() {
                warn(&truncation_warning(&truncated, model.tokenizer.limit()));
            }
            for batch in encodings.chunks_mut(batch) {
                out.extend(self.run(&model, batch).map_err(failed)?);
            }
        }
        Ok(out)
    }

    fn run(
        &self,
        model: &Loaded,
        encodings: &mut [tokenizers::Encoding],
    ) -> std::result::Result<Vec<Vec<f32>>, String> {
        let mut batch = model.tokenizer.batch(encodings)?;
        // The embedders pass zeros whatever the tokenizer's own type ids are.
        batch.type_ids.fill(0);
        let mask = batch.mask.clone();
        let output = run_text(
            &model.session,
            &mut batch,
            self.spec.modalities,
            self.spec.output,
        )?;
        let vectors = pool::vectors(&output, &mask, self.spec.pooling)?;
        if vectors.len() != batch.rows {
            return Err(format!(
                "the model returned {} vectors for {} inputs",
                vectors.len(),
                batch.rows
            ));
        }
        Ok(vectors)
    }
}

/// The warning `_embed_sync` logs, for a call that names no source file.
fn truncation_warning(labels: &[usize], limit: Option<usize>) -> String {
    let shown: Vec<String> = labels.iter().take(20).map(usize::to_string).collect();
    let mut summary = format!("[{}]", shown.join(", "));
    if labels.len() > shown.len() {
        summary += &format!(" (+{} more)", labels.len() - shown.len());
    }
    let limit = limit.map_or("model limit".into(), |l| l.to_string());
    format!(
        "ONNX embedding truncated {} input(s) to {limit} tokens (source=<direct>, inputs={summary})",
        labels.len()
    )
}

fn load(
    dir: &Path,
    graph: &Path,
    options: SessionOptions,
    tokenizer: TokenizerSource,
    cap: usize,
) -> std::result::Result<Loaded, String> {
    std::thread::scope(|scope| {
        let session = scope.spawn(|| Session::open(graph, options));
        let tokenizer = TextTokenizer::load(dir, tokenizer, cap);
        let session = session
            .join()
            .unwrap_or_else(|_| Err("loading the model panicked".into()));
        let loaded = Loaded {
            session: session?,
            tokenizer: tokenizer?,
        };
        crate::memory::release_freed();
        Ok(loaded)
    })
}

fn run_text(
    session: &Session,
    batch: &mut crate::tokenizer::Batch,
    modalities: bool,
    output: Option<&str>,
) -> std::result::Result<ort::Tensor, String> {
    let (rows, cols) = (batch.rows, batch.cols);
    let mut inputs = vec![Input::Int64 {
        name: "input_ids",
        data: &mut batch.ids,
        rows,
        cols,
    }];
    if session.has_input("attention_mask") {
        inputs.push(Input::Int64 {
            name: "attention_mask",
            data: &mut batch.mask,
            rows,
            cols,
        });
    }
    if session.has_input("token_type_ids") {
        inputs.push(Input::Int64 {
            name: "token_type_ids",
            data: &mut batch.type_ids,
            rows,
            cols,
        });
    }
    if modalities {
        inputs.extend(MODALITIES.map(|name| Input::EmptyFloat {
            name,
            cols: MODALITY_WIDTH,
        }));
    }
    session.run(&mut inputs, output)
}

fn refuse_blank(text: &str, what: &str) -> Result<()> {
    if py::strip(text).is_empty() {
        return Err(EmbedError::vetted(
            Kind::Embedding,
            format!("{what} text cannot be empty"),
        ));
    }
    Ok(())
}

fn only(vectors: Vec<Vec<f32>>, what: &str) -> Result<Vec<f32>> {
    vectors.into_iter().next().ok_or_else(|| {
        EmbedError::vetted(
            Kind::Embedding,
            format!("No embeddings returned for {what}"),
        )
    })
}

impl Embedder for LocalEmbedder {
    fn identity(&self) -> &EmbeddingIdentity {
        &self.identity
    }

    fn embed_query(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        self.embed_query_by(text, None)
    }

    fn embed_query_by(&self, text: &str, deadline: Option<Instant>) -> anyhow::Result<Vec<f32>> {
        refuse_blank(text, "Query")?;
        Ok(only(self.embed(&[text], Role::Query, deadline)?, "query")?)
    }

    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>> {
        let texts: Vec<&str> = texts.iter().map(String::as_str).collect();
        Ok(self.embed(&texts, Role::Document, None)?)
    }

    fn embed_probe(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        refuse_blank(text, "Probe")?;
        Ok(only(self.embed(&[text], Role::Probe, None)?, "probe")?)
    }
}

/// Scores query and document pairs. The ordering of results is [`order`]'s.
pub trait Scorer: Send + Sync {
    fn score(&self, query: &str, documents: &[&str]) -> Result<Vec<f32>>;
}

pub struct LocalScorer {
    spec: &'static RerankerSpec,
    progress: Box<Progress>,
    loaded: Mutex<Option<Arc<Loaded>>>,
}

impl LocalScorer {
    pub fn new(settings: &RerankSettings, progress: Box<Progress>) -> Result<Self> {
        let spec = catalog::reranker(&settings.model).ok_or_else(|| {
            EmbedError::unsupported(format!(
                "reranker model {} is not one of the models mm runs itself",
                settings.model
            ))
        })?;
        needs_runtime()?;
        Ok(Self {
            spec,
            progress,
            loaded: Mutex::default(),
        })
    }

    fn model(&self) -> Result<Arc<Loaded>> {
        let mut slot = lock(&self.loaded);
        if let Some(loaded) = &*slot {
            return Ok(loaded.clone());
        }
        let open = || {
            let snapshot =
                cache::snapshot(&self.spec.files, &cache::cache_dir()?, &*self.progress)?;
            let graph = cache::loadable_graph(&snapshot, &self.spec.files)?;
            // FastEmbed's own defaults: every core, and the arena on.
            let options = SessionOptions {
                threads: 0,
                cpu_mem_arena: true,
            };
            load(&snapshot, &graph, options, TokenizerSource::Config, 0)
        };
        let loaded = Arc::new(open().map_err(EmbedError::embedding)?);
        *slot = Some(loaded.clone());
        Ok(loaded)
    }
}

impl Scorer for LocalScorer {
    fn score(&self, query: &str, documents: &[&str]) -> Result<Vec<f32>> {
        let model = self.model()?;
        let run = || {
            let mut scores = Vec::with_capacity(documents.len());
            for documents in documents.chunks(RERANK_BATCH) {
                let mut encodings = documents
                    .iter()
                    .map(|d| {
                        model
                            .tokenizer
                            .encode((query, *d))
                            .map(|(encoding, _)| encoding)
                    })
                    .collect::<std::result::Result<Vec<_>, _>>()?;
                let mut batch = model.tokenizer.batch(&mut encodings)?;
                let output = run_text(&model.session, &mut batch, false, None)?;
                let [rows, columns] = output.shape[..] else {
                    return Err(format!("unexpected model output shape {:?}", output.shape));
                };
                if rows != documents.len() || columns == 0 {
                    return Err(format!(
                        "the model returned {rows} scores for {} documents",
                        documents.len()
                    ));
                }
                scores.extend(output.data.chunks_exact(columns).map(|row| row[0]));
            }
            Ok(scores)
        };
        run().map_err(EmbedError::embedding)
    }
}

/// `sorted(zip(scores, results), reverse=True)[:top_k]`: ties keep their earlier order.
pub fn order(results: &[SearchResult], scores: &[f32], top_k: usize) -> Vec<SearchResult> {
    let mut scored: Vec<(f32, &SearchResult)> = scores.iter().copied().zip(results).collect();
    scored.sort_by(|a, b| b.0.partial_cmp(&a.0).unwrap_or(std::cmp::Ordering::Equal));
    scored
        .into_iter()
        .take(top_k)
        .enumerate()
        .map(|(i, (score, result))| SearchResult {
            chunk: result.chunk.clone(),
            score: f64::from(score),
            rank: i + 1,
            source: "reranked",
            context: None,
            via_session_summary: false,
        })
        .collect()
}

/// `FastEmbedReranker.rerank` over any scorer.
pub struct FastEmbedReranker<S>(pub S);

impl<S: Scorer> Reranker for FastEmbedReranker<S> {
    fn rerank(
        &self,
        query: &str,
        results: &[SearchResult],
        top_k: usize,
    ) -> anyhow::Result<Vec<SearchResult>> {
        if results.is_empty() {
            return Ok(Vec::new());
        }
        let documents: Vec<&str> = results.iter().map(|r| r.chunk.content.as_str()).collect();
        match self.0.score(query, &documents) {
            Ok(scores) => Ok(order(results, &scores, top_k)),
            // Settings the native program cannot serve belong to the caller, who hands off.
            Err(e) if matches!(e.kind, Kind::NotSupportedNatively | Kind::Config) => Err(e.into()),
            Err(e) => {
                warn(&format!(
                    "FastEmbed rerank failed, returning original order: {e}"
                ));
                Ok(results.iter().take(top_k).cloned().collect())
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pool::Pooling;

    fn result(id: &str) -> SearchResult {
        SearchResult {
            chunk: mm_core::model::Chunk {
                id: id.into(),
                ..Default::default()
            },
            score: 0.0,
            rank: 0,
            source: "fused",
            context: None,
            via_session_summary: false,
        }
    }

    #[test]
    fn ties_keep_the_fused_order() {
        let results = [result("a"), result("b"), result("c"), result("d")];
        let ordered = order(&results, &[1.0, 2.0, 1.0, 2.0], 3);
        let ids: Vec<&str> = ordered.iter().map(|r| r.chunk.id.as_str()).collect();
        assert_eq!(ids, ["b", "d", "a"]);
        assert_eq!(ordered[2].rank, 3);
    }

    #[test]
    fn a_long_list_of_cut_inputs_is_shortened() {
        let labels: Vec<usize> = (1..=22).collect();
        assert!(truncation_warning(&labels, Some(512)).ends_with("19, 20] (+2 more))"));
    }

    #[test]
    fn a_query_past_its_deadline_never_runs() {
        let turn = Turn::default();
        let held = turn.take(false, None).unwrap();
        let soon = Instant::now() + std::time::Duration::from_millis(20);
        assert_eq!(
            turn.take(true, Some(soon)).err().unwrap().kind,
            Kind::Deadline
        );
        drop(held);
        // The expired query no longer holds bulk work back.
        assert!(turn.take(false, None).is_ok());
    }

    #[test]
    fn mean_and_cls_models_are_told_apart() {
        assert_eq!(catalog::embedder("bge-m3").unwrap().pooling, Pooling::Cls);
        assert_eq!(
            catalog::embedder("multilingual-e5-small").unwrap().pooling,
            Pooling::Mean
        );
    }
}
