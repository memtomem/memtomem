//! `create_components` as far as a search needs it: the configuration, the store and the models,
//! and the refusals of the parts that are not here yet.

use std::path::PathBuf;
use std::sync::{Arc, Mutex, PoisonError, mpsc};
use std::time::Duration;

use mm_core::config::profiles::E5_TOKENIZER;
use mm_core::config::{self, Config, embedding_policy_fingerprint, override_path};
use mm_core::embed::{Embedder, EmbeddingIdentity};
use mm_core::error::CoreError;
use mm_core::model::{Chunk, SearchResult};
use mm_core::paths::{Env, stat_if_present};
use mm_embed::catalog::{self, ModelFiles};
use mm_embed::config::{EmbeddingSettings, RerankSettings, ResidentOptions};
use mm_embed::error::{EmbedError, Kind};
use mm_search::config::{
    BoostSection, ContextWindowSection, DecaySection, EntityBoostSection, ExpansionSection,
    MmrSection, RerankSection, RescueSection, SearchSection,
};
use mm_search::{PipelineConfig, PublicError, RerankError, Reranker, SearchPipeline};
use mm_store::{Store, StoreConfig, StoreError};

/// The hidden command that runs the process which keeps a model loaded.
pub const RESIDENT_COMMAND: &str = "__resident";
/// Where that process keeps its socket, instead of the per-user default.
const RUNTIME_DIR: &str = "MEMTOMEM_NATIVE_RUNTIME_DIR";
/// How long it stays without a request, in seconds.
const IDLE: &str = "MEMTOMEM_NATIVE_IDLE_SECONDS";

#[derive(Debug)]
pub enum OpenError {
    /// There is no configuration file.
    NotConfigured,
    NeedsPython(String),
    Core(CoreError),
    Store(StoreError),
}

impl From<CoreError> for OpenError {
    fn from(error: CoreError) -> Self {
        Self::Core(error)
    }
}

impl From<StoreError> for OpenError {
    fn from(error: StoreError) -> Self {
        Self::Store(error)
    }
}

pub struct Engine {
    pub env: Env,
    pub config: Config,
    pub store: Arc<Store>,
    pipeline_config: PipelineConfig,
    embedder: Option<Arc<QueryEmbedder>>,
    reranker: Option<ModelReranker>,
    refusal: Refusal,
}

/// Reads the configuration. Its warnings are added to `log` even when it cannot be used.
pub fn configuration(env: &Env, log: &mut Vec<String>) -> Result<Config, OpenError> {
    if stat_if_present(&override_path(env)?)?.is_none() {
        return Err(OpenError::NotConfigured);
    }
    let loaded = config::load(env, true);
    log.extend(loaded.warnings);
    Ok(loaded.config?)
}

impl Engine {
    pub fn open(env: Env, config: Config) -> Result<Self, OpenError> {
        let needs = |what: &str| Err(OpenError::NeedsPython(what.into()));
        if !chunk_budget_is_known(&config) {
            return needs("the configured chunk budget is checked with its tokenizer");
        }
        if config.llm.enabled && config.query_expansion.enabled {
            return needs("query expansion can ask the configured LLM");
        }
        let refusal = Refusal::default();
        let policy = embedding_policy_fingerprint(&env, &config.embedding)?;
        let embedder = embedder(&config, &policy, &refusal)?;
        let reranker = reranker(&config, &refusal)?;
        let mut store = Store::open(&store_config(&config, policy))?;
        mm_index::backfill_entities(&store, config.indexing.extract_entities);
        if embedder.is_some()
            && let Some(messenger) = messenger(&config)
            && !store.is_small()?
        {
            store = store.with_messenger(messenger);
        }
        Ok(Self {
            pipeline_config: pipeline_config(&config),
            env,
            config,
            store: Arc::new(store),
            embedder: embedder.map(Arc::new),
            reranker,
            refusal,
        })
    }

    pub fn pipeline(&self) -> SearchPipeline<'_> {
        SearchPipeline {
            store: &self.store,
            config: &self.pipeline_config,
            embedder: self.embedder.as_deref().map(|e| e as &dyn Embedder),
            reranker: self.reranker.as_ref().map(|r| r as &dyn Reranker),
        }
    }

    pub fn reranks(&self) -> bool {
        self.reranker.is_some()
    }

    /// The same open store and models under other settings, with or without a reranker. One that
    /// was not there is loaded first. `Err` is why only the Python program can go on.
    pub fn with_config(&self, config: Config, rerank: bool) -> Result<Self, String> {
        let reranker = match &self.reranker {
            Some(model) if rerank => Some(model.clone()),
            None if rerank => {
                let made = reranker(&config, &self.refusal).map_err(|error| match error {
                    OpenError::NeedsPython(why) => why,
                    _ => "the reranker cannot be made".to_owned(),
                })?;
                if let Some(made) = &made
                    && mm_core::py::lower(&config.rerank.provider) == "fastembed"
                {
                    made.load().map_err(|error| error.to_string())?;
                }
                made
            }
            _ => None,
        };
        Ok(Self {
            env: self.env.clone(),
            pipeline_config: pipeline_config(&config),
            config,
            store: self.store.clone(),
            embedder: self.embedder.clone(),
            reranker,
            refusal: self.refusal.clone(),
        })
    }

    /// Loads the models now when `warmup.enabled` asks for it.
    pub fn warm_up(&self, log: impl Fn(&str) + Send + 'static) {
        let embedder = self.embedder.clone().map(|e| e as Arc<dyn Embedder>);
        let reranker = self.reranker.as_ref().map(|r| {
            let model = r.clone();
            let load = move || model.load().map_err(|error| error.to_string());
            Box::new(load) as mm_watch::Loader
        });
        mm_watch::warm_up(&self.config, embedder, reranker, log);
    }

    /// Why a model said during the last search that only the Python program can run it. The
    /// pipeline takes such an answer for a failed model and goes on without it.
    pub fn refused(&self) -> Option<String> {
        self.refusal.take()
    }
}

/// The configured store alone, without the models.
pub fn open_store(env: &Env, config: &Config) -> Result<Store, StoreError> {
    let policy = embedding_policy_fingerprint(env, &config.embedding);
    let policy = policy.map_err(|error| StoreError::Config(error.to_string()))?;
    Store::open(&store_config(config, policy))
}

/// `validate_budget_configuration` for the tokenizer this program knows by its digest. A search
/// never splits text, so the file itself is left to the index engine and the model loader, which
/// both check it.
fn chunk_budget_is_known(config: &Config) -> bool {
    let (embedding, indexing) = (&config.embedding, &config.indexing);
    let fits = mm_core::py::lower(&embedding.provider) != "onnx"
        || embedding.max_sequence_tokens <= 0
        || embedding.max_sequence_tokens >= indexing.chunk_model_tokens;
    indexing.hard_max_chunk_tokens == 0
        || (indexing.hard_max_chunk_tokens > 0
            && indexing.chunk_tokenizer_path == E5_TOKENIZER
            && fits)
}

pub fn store_config(config: &Config, policy: String) -> StoreConfig {
    let embedding = &config.embedding;
    StoreConfig {
        sqlite_path: config.storage.sqlite_path.clone(),
        dimension: usize::try_from(embedding.dimension).unwrap_or(0),
        embedding_provider: embedding.provider.clone(),
        embedding_model: embedding.model.clone(),
        embedding_policy_fingerprint: policy,
        embedding_max_sequence_tokens: Some(embedding.max_sequence_tokens),
        fts_tokenizer: config.search.tokenizer.clone(),
        bm25_path_fallback: true,
        extract_entities: config.indexing.extract_entities,
    }
}

#[derive(Clone, Default)]
struct Refusal(Arc<Mutex<Option<String>>>);

impl Refusal {
    fn note(&self, error: &anyhow::Error) {
        if let Some(error) = error.downcast_ref::<EmbedError>()
            && error.kind == Kind::NotSupportedNatively
        {
            *self.0.lock().unwrap_or_else(PoisonError::into_inner) = Some(error.message.clone());
        }
    }

    fn take(&self) -> Option<String> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner).take()
    }
}

fn resident() -> Option<ResidentOptions> {
    let mut options = ResidentOptions::current_exe(&[RESIDENT_COMMAND]).ok()?;
    options.runtime_dir = std::env::var_os(RUNTIME_DIR)
        .filter(|dir| !dir.is_empty())
        .map(Into::into);
    if let Some(seconds) = std::env::var(IDLE).ok().and_then(|text| text.parse().ok()) {
        options.idle_exit = Duration::from_secs(seconds);
    }
    Some(options)
}

/// Runs the process that keeps a model loaded. It also makes the large reads of the stores that
/// are searched with that model.
pub fn serve_resident() -> std::io::Result<()> {
    let desk = mm_store::Desk::default();
    mm_embed::resident::serve_stdin(Box::new(move |question| desk.answer(question)))
}

/// Has the model of the configuration loaded by the time of the first search, if it is a local one.
pub fn prepare(env: &Env) {
    let Ok(config) = configuration(env, &mut Vec::new()) else {
        return;
    };
    let settings = embedding_settings(&config);
    if !settings.is_onnx() || !config.search.enable_dense {
        return;
    }
    // Whatever fails here fails again, with a reader for the reason, in the first search.
    if let Some(options) = resident()
        && let Ok(model) =
            mm_embed::resident::ResidentEmbedder::new(settings, options, no_progress())
    {
        let _ = model.prepare();
    }
}

/// Reaches the process that has the model of `config`, when that is a local one.
fn messenger(config: &Config) -> Option<mm_store::Messenger> {
    let settings = embedding_settings(config);
    if !cfg!(unix) || !settings.is_onnx() {
        return None;
    }
    let client = mm_embed::resident::Client::embedding(&settings, resident()?).ok()?;
    Some(Box::new(move |question| client.other(question)))
}

fn no_progress() -> Box<mm_embed::Progress> {
    Box::new(|_, _, _| {})
}

fn unsigned(value: i64) -> usize {
    usize::try_from(value).unwrap_or(0)
}

/// The embedder of an index run. `Err` is why only the Python program can run it.
pub fn document_embedder(config: &Config, policy: &str) -> Result<Box<dyn Embedder>, String> {
    let unavailable = || "embedding.provider has no embedder here".to_owned();
    match embedder(config, policy, &Refusal::default()) {
        // An index run writes, so a model this program cannot run stops it before it starts.
        Ok(Some(found)) => found.model.map_err(|error| error.message),
        Ok(None) => Err(unavailable()),
        Err(OpenError::NeedsPython(why)) => Err(why),
        Err(_) => Err(unavailable()),
    }
}

/// The tokenizer file of [`E5_TOKENIZER`], downloaded when it is missing. The rest of the model
/// is not looked at: checking half a gigabyte takes longer than indexing a note.
pub fn e5_tokenizer() -> Result<PathBuf, String> {
    const TOKENIZER: ModelFiles = ModelFiles {
        repo: catalog::E5_MODEL,
        revision: Some(catalog::E5_REVISION),
        graph: "tokenizer.json",
        external: None,
        files: &[("tokenizer.json", Some(catalog::E5_TOKENIZER_SHA256))],
    };
    let cache = mm_embed::cache::cache_dir()?;
    let snapshot = mm_embed::cache::snapshot(&TOKENIZER, &cache, &no_progress())?;
    Ok(snapshot.join("tokenizer.json"))
}

/// A model that cannot run fails when a search first needs it, as in Python. One that does not
/// match the store is never needed.
struct QueryEmbedder {
    identity: EmbeddingIdentity,
    model: Result<Box<dyn Embedder>, EmbedError>,
    refusal: Refusal,
}

fn embedding_settings(config: &Config) -> EmbeddingSettings {
    let c = &config.embedding;
    EmbeddingSettings {
        provider: c.provider.clone(),
        model: c.model.clone(),
        dimension: unsigned(c.dimension),
        onnx_variant: c.onnx_variant.clone(),
        onnx_artifact_path: c.onnx_artifact_path.clone(),
        base_url: c.base_url.clone(),
        api_key: c.api_key.clone(),
        batch_size: unsigned(c.batch_size),
        onnx_batch_size: unsigned(c.onnx_batch_size),
        max_concurrent_batches: unsigned(c.max_concurrent_batches),
        max_sequence_tokens: unsigned(c.max_sequence_tokens),
        onnx_cpu_mem_arena: c.onnx_cpu_mem_arena,
        threads: unsigned(c.threads),
    }
}

fn embedder(
    config: &Config,
    policy: &str,
    refusal: &Refusal,
) -> Result<Option<QueryEmbedder>, OpenError> {
    let c = &config.embedding;
    let provider = mm_core::py::lower(&c.provider);
    if provider == "none" {
        return Ok(None);
    }
    if provider == "onnx" && !mm_embed::has_runtime() {
        return Err(OpenError::NeedsPython(
            "this build has no runtime for local models".into(),
        ));
    }
    let settings = embedding_settings(config);
    let identity = EmbeddingIdentity {
        provider: c.provider.clone(),
        model: c.model.clone(),
        dimension: settings.dimension,
        policy: policy.to_owned(),
    };
    let model = match mm_embed::create_embedder(settings, resident(), no_progress()) {
        Err(error) if error.kind == Kind::Config => {
            return Err(OpenError::NeedsPython(error.message));
        }
        created => created,
    };
    Ok(Some(QueryEmbedder {
        identity,
        model,
        refusal: refusal.clone(),
    }))
}

impl QueryEmbedder {
    fn run<T>(&self, work: impl FnOnce(&dyn Embedder) -> anyhow::Result<T>) -> anyhow::Result<T> {
        let model = self.model.as_ref().map_err(|e| e.clone().into());
        model.and_then(|m| work(m.as_ref())).map_err(|error| {
            self.refusal.note(&error);
            match error.downcast::<EmbedError>() {
                Ok(error) => PublicError {
                    class: error.class_name(),
                    retryable: error.kind == Kind::Retryable,
                    message: error.public_message,
                }
                .into(),
                Err(other) => other,
            }
        })
    }
}

impl Embedder for QueryEmbedder {
    fn identity(&self) -> &EmbeddingIdentity {
        &self.identity
    }

    fn embed_query(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        self.run(|m| m.embed_query(text))
    }

    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>> {
        self.run(|m| m.embed_documents(texts))
    }

    fn embed_probe(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        self.run(|m| m.embed_probe(text))
    }
}

#[derive(Clone)]
struct ModelReranker {
    model: Arc<dyn mm_core::embed::Reranker>,
    refusal: Refusal,
}

fn reranker(config: &Config, refusal: &Refusal) -> Result<Option<ModelReranker>, OpenError> {
    let c = &config.rerank;
    if !c.enabled {
        return Ok(None);
    }
    if mm_core::py::lower(&c.provider) == "fastembed" && !mm_embed::has_runtime() {
        return Err(OpenError::NeedsPython(
            "this build has no runtime for local models".into(),
        ));
    }
    let settings = RerankSettings {
        provider: c.provider.clone(),
        model: c.model.clone(),
        api_key: c.api_key.clone(),
    };
    match mm_embed::create_reranker(settings, resident(), no_progress()) {
        Ok(model) => Ok(Some(ModelReranker {
            model: Arc::from(model),
            refusal: refusal.clone(),
        })),
        Err(error) => Err(OpenError::NeedsPython(error.message)),
    }
}

impl ModelReranker {
    /// Scores one text, which loads the model.
    fn load(&self) -> anyhow::Result<()> {
        let one = SearchResult {
            chunk: Chunk {
                content: "warmup".into(),
                ..Chunk::default()
            },
            score: 0.0,
            rank: 1,
            source: "fused",
            context: None,
            via_session_summary: false,
        };
        let scored = self.model.rerank("warmup", &[one], 1)?;
        // A model that is not there leaves the results as they were.
        anyhow::ensure!(
            scored.iter().all(|result| result.source == "reranked"),
            "the reranker model could not be loaded"
        );
        Ok(())
    }
}

impl Reranker for ModelReranker {
    fn rerank(
        &self,
        query: &str,
        results: Vec<SearchResult>,
        top_k: i64,
        timeout: Duration,
    ) -> Result<Vec<SearchResult>, RerankError> {
        let (send, receive) = mpsc::channel();
        let (model, query) = (self.model.clone(), query.to_owned());
        // `[:top_k]`, where a negative count leaves that many off the end.
        let keep = if top_k < 0 {
            results
                .len()
                .saturating_sub(unsigned(top_k.saturating_neg()))
        } else {
            unsigned(top_k)
        };
        // A model cannot be interrupted; one that is late is left behind.
        std::thread::spawn(move || {
            let _ = send.send(model.rerank(&query, &results, keep));
        });
        match receive.recv_timeout(timeout) {
            Ok(Ok(ranked)) => Ok(ranked),
            Ok(Err(error)) => {
                self.refusal.note(&error);
                Err(RerankError::Failed(error.to_string()))
            }
            Err(mpsc::RecvTimeoutError::Timeout) => Err(RerankError::Timeout),
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                Err(RerankError::Failed("the reranker ended".into()))
            }
        }
    }
}

fn pipeline_config(config: &Config) -> PipelineConfig {
    let c = &config.sections;
    PipelineConfig {
        search: SearchSection {
            default_top_k: c.search.default_top_k,
            bm25_candidates: c.search.bm25_candidates,
            dense_candidates: c.search.dense_candidates,
            rrf_k: c.search.rrf_k,
            enable_bm25: c.search.enable_bm25,
            enable_dense: c.search.enable_dense,
            rrf_weights: c.search.rrf_weights.clone(),
            system_namespace_prefixes: c.search.system_namespace_prefixes.clone(),
        },
        decay: DecaySection {
            enabled: c.decay.enabled,
            half_life_days: c.decay.half_life_days,
        },
        mmr: MmrSection {
            enabled: c.mmr.enabled,
            lambda_param: c.mmr.lambda_param,
        },
        access: BoostSection {
            enabled: c.access.enabled,
            max_boost: c.access.max_boost,
        },
        importance: BoostSection {
            enabled: c.importance.enabled,
            max_boost: c.importance.max_boost,
        },
        entity_boost: EntityBoostSection {
            enabled: c.entity_boost.enabled,
            max_boost: c.entity_boost.max_boost,
            query_entity_types: c.entity_boost.query_entity_types.clone(),
            min_confidence: c.entity_boost.min_confidence,
        },
        rerank: RerankSection {
            enabled: c.rerank.enabled,
            provider: c.rerank.provider.clone(),
            model: c.rerank.model.clone(),
            timeout_s: c.rerank.timeout_s,
            oversample: c.rerank.oversample,
            min_pool: c.rerank.min_pool,
            max_pool: c.rerank.max_pool,
        },
        expansion: ExpansionSection {
            enabled: c.query_expansion.enabled,
            max_terms: c.query_expansion.max_terms,
            strategy: c.query_expansion.strategy.clone(),
        },
        context_window: ContextWindowSection {
            enabled: c.context_window.enabled,
            window_size: c.context_window.window_size,
        },
        rescue: RescueSection {
            expansion_lookup_top_k: c.session_summary.expansion_lookup_top_k,
            expansion_score_threshold: c.session_summary.expansion_score_threshold,
            expansion_rescue_weight: c.session_summary.expansion_rescue_weight,
        },
        llm_enabled: c.llm.enabled,
    }
}
