//! The sections of `Mem2MemConfig`: fields, types, defaults and merge strategies, and the typed
//! structs the rest of the program reads.

use std::collections::BTreeSet;

use crate::error::{CoreError, Result};
use crate::pyjson::{Rule, Val};

#[derive(Debug, Clone, Copy, PartialEq)]
pub(crate) enum Ty {
    Str,
    Int,
    /// `ge`, `gt`, `le`.
    IntIn(Option<i128>, Option<i128>, Option<i128>),
    Float,
    /// `ge=0.0, le=1.0`.
    UnitFloat,
    Bool,
    Path,
    Literal(&'static [&'static str]),
    StrList,
    FloatList,
    PathList,
    RuleList,
    StrSet,
}

/// The `MergeStrategy` annotation. `Scalar` when a field has none.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Merge {
    Scalar,
    Append,
    Replace,
}

pub(crate) struct FieldSpec {
    pub name: &'static str,
    pub ty: Ty,
    pub merge: Merge,
    pub default: fn() -> Val,
}

pub(crate) struct SectionSpec {
    pub name: &'static str,
    pub class: &'static str,
    pub fields: &'static [FieldSpec],
}

impl SectionSpec {
    pub fn position(&self, field: &str) -> Option<usize> {
        self.fields.iter().position(|f| f.name == field)
    }
}

/// One section model: a value for each field, and `model_fields_set`. A value has the field's
/// type once validated; between a loader's assignment and its validation it is whatever the
/// file held.
#[derive(Clone)]
pub(crate) struct Section {
    pub spec: &'static SectionSpec,
    pub values: Vec<Val>,
    pub set: Vec<bool>,
}

impl std::fmt::Debug for Section {
    /// Names only: a value can be a credential.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.spec.name)
    }
}

impl Section {
    pub fn defaults(spec: &'static SectionSpec) -> Self {
        Section {
            spec,
            values: spec.fields.iter().map(|f| (f.default)()).collect(),
            set: vec![false; spec.fields.len()],
        }
    }

    /// `getattr(section, field)`.
    pub fn get(&self, field: &str) -> &Val {
        self.spec
            .position(field)
            .map_or(&Val::None, |at| &self.values[at])
    }

    /// `object.__setattr__(section, field, value)`: `model_fields_set` stays.
    pub fn put(&mut self, field: &str, value: Val) {
        if let Some(at) = self.spec.position(field) {
            self.values[at] = value;
        }
    }

    pub fn is_set(&self, field: &str) -> bool {
        self.spec.position(field).is_some_and(|at| self.set[at])
    }

    pub fn mark(&mut self, field: &str, set: bool) {
        if let Some(at) = self.spec.position(field) {
            self.set[at] = set;
        }
    }

    pub fn str(&self, field: &str) -> &str {
        match self.get(field) {
            Val::Str(s) | Val::Path(s) => s,
            _ => "",
        }
    }

    pub fn int(&self, field: &str) -> i128 {
        match self.get(field) {
            Val::Int(i) => *i,
            _ => 0,
        }
    }

    pub fn bool(&self, field: &str) -> bool {
        matches!(self.get(field), Val::Bool(true))
    }

    pub fn list(&self, field: &str) -> &[Val] {
        match self.get(field) {
            Val::List(items) => items,
            _ => &[],
        }
    }
}

trait Typed: Sized {
    fn from_val(value: &Val) -> Option<Self>;
    fn to_val(&self) -> Val;
}

impl Typed for String {
    fn from_val(value: &Val) -> Option<Self> {
        match value {
            Val::Str(s) | Val::Path(s) => Some(s.clone()),
            _ => None,
        }
    }

    fn to_val(&self) -> Val {
        Val::Str(self.clone())
    }
}

impl Typed for i64 {
    fn from_val(value: &Val) -> Option<Self> {
        match value {
            Val::Int(i) => i64::try_from(*i).ok(),
            _ => None,
        }
    }

    fn to_val(&self) -> Val {
        Val::Int((*self).into())
    }
}

impl Typed for f64 {
    fn from_val(value: &Val) -> Option<Self> {
        value.as_number()
    }

    fn to_val(&self) -> Val {
        Val::Float(*self)
    }
}

impl Typed for bool {
    fn from_val(value: &Val) -> Option<Self> {
        match value {
            Val::Bool(b) => Some(*b),
            _ => None,
        }
    }

    fn to_val(&self) -> Val {
        Val::Bool(*self)
    }
}

impl Typed for Rule {
    fn from_val(value: &Val) -> Option<Self> {
        match value {
            Val::Rule(rule) => Some(rule.clone()),
            _ => None,
        }
    }

    fn to_val(&self) -> Val {
        Val::Rule(self.clone())
    }
}

impl<T: Typed> Typed for Vec<T> {
    fn from_val(value: &Val) -> Option<Self> {
        match value {
            Val::List(items) => items.iter().map(T::from_val).collect(),
            _ => None,
        }
    }

    fn to_val(&self) -> Val {
        Val::List(self.iter().map(T::to_val).collect())
    }
}

impl Typed for BTreeSet<String> {
    fn from_val(value: &Val) -> Option<Self> {
        match value {
            Val::Set(items) => Some(items.clone()),
            _ => None,
        }
    }

    fn to_val(&self) -> Val {
        Val::Set(self.clone())
    }
}

fn typed<T: Typed>(section: &Section, field: &str) -> Result<T> {
    T::from_val(section.get(field)).ok_or_else(|| {
        CoreError::unsupported(format!("the value of {}.{field}", section.spec.name))
    })
}

fn s(text: &str) -> Val {
    Val::Str(text.into())
}

fn path(text: &str) -> Val {
    Val::Path(crate::paths::py_path(text))
}

fn list(items: impl IntoIterator<Item = Val>) -> Val {
    Val::List(items.into_iter().collect())
}

macro_rules! sections {
    ($($section:ident: $class:ident {
        $($field:ident: $rust:ty = $ty:expr, $default:expr $(, $merge:ident)?;)*
    })*) => {
        $(
            #[derive(Debug, Clone, PartialEq)]
            pub struct $class {
                $(pub $field: $rust,)*
            }

            impl $class {
                fn from_section(section: &Section) -> Result<Self> {
                    Ok(Self { $($field: typed(section, stringify!($field))?,)* })
                }
            }
        )*

        /// Every section, typed.
        #[derive(Debug, Clone, PartialEq)]
        pub struct Sections {
            $(pub $section: $class,)*
        }

        impl Sections {
            /// Every section and field by name, in declaration order. Paths are plain strings.
            pub fn to_val(&self) -> Val {
                Val::Dict(vec![$((
                    stringify!($section).to_owned(),
                    Val::Dict(vec![$((
                        stringify!($field).to_owned(),
                        self.$section.$field.to_val(),
                    ),)*]),
                ),)*])
            }

            pub(crate) fn from_raw(sections: &[Section]) -> Result<Self> {
                let mut sections = sections.iter();
                Ok(Self {
                    $($section: $class::from_section(
                        sections.next().ok_or_else(|| CoreError::unsupported("a section"))?
                    )?,)*
                })
            }
        }

        pub(crate) static SPECS: &[SectionSpec] = &[$(
            SectionSpec {
                name: stringify!($section),
                class: stringify!($class),
                fields: &[$(FieldSpec {
                    name: stringify!($field),
                    ty: $ty,
                    merge: merge!($($merge)?),
                    default: || $default,
                },)*],
            },
        )*];
    };
}

macro_rules! merge {
    () => {
        Merge::Scalar
    };
    ($merge:ident) => {
        Merge::$merge
    };
}

const fn at_least(low: i128) -> Ty {
    Ty::IntIn(Some(low), None, None)
}

const fn between(low: i128, high: i128) -> Ty {
    Ty::IntIn(Some(low), None, Some(high))
}

/// `DEFAULT_SUPPORTED_EXTENSIONS`.
pub(crate) const DEFAULT_EXTENSIONS: &[&str] = &[
    ".c", ".cjs", ".cpp", ".cs", ".cts", ".go", ".h", ".hpp", ".java", ".js", ".json", ".jsx",
    ".kt", ".md", ".mjs", ".mts", ".py", ".pyi", ".rb", ".rs", ".sh", ".swift", ".toml", ".ts",
    ".tsx", ".yaml", ".yml",
];

pub(crate) fn default_extensions() -> Val {
    Val::Set(DEFAULT_EXTENSIONS.iter().map(|&e| e.to_owned()).collect())
}

sections! {
    embedding: EmbeddingConfig {
        provider: String = Ty::Str, s("none");
        model: String = Ty::Str, s("");
        dimension: i64 = Ty::Int, Val::Int(0);
        onnx_variant: String = Ty::Literal(
            &["fp32", "int8-arm64", "int8-avx2", "int8-avx512", "int8-avx512-vnni"]), s("fp32");
        onnx_artifact_path: String = Ty::Str, s("");
        base_url: String = Ty::Str, s("");
        api_key: String = Ty::Str, s("");
        batch_size: i64 = Ty::Int, Val::Int(64);
        onnx_batch_size: i64 = Ty::Int, Val::Int(8);
        max_concurrent_batches: i64 = Ty::Int, Val::Int(4);
        max_sequence_tokens: i64 = Ty::Int, Val::Int(1024);
        onnx_cpu_mem_arena: bool = Ty::Bool, Val::Bool(false);
        threads: i64 = Ty::Int, Val::Int(4);
        progress_threshold: i64 = Ty::Int, Val::Int(32);
    }
    storage: StorageConfig {
        backend: String = Ty::Str, s("sqlite");
        sqlite_path: String = Ty::Path, path("~/.memtomem/memtomem.db");
        collection_name: String = Ty::Str, s("memories");
    }
    search: SearchConfig {
        default_top_k: i64 = Ty::Int, Val::Int(10);
        bm25_candidates: i64 = Ty::Int, Val::Int(50);
        dense_candidates: i64 = Ty::Int, Val::Int(50);
        rrf_k: i64 = Ty::Int, Val::Int(60);
        enable_bm25: bool = Ty::Bool, Val::Bool(true);
        enable_dense: bool = Ty::Bool, Val::Bool(true);
        tokenizer: String = Ty::Str, s("unicode61");
        rrf_weights: Vec<f64> = Ty::FloatList, list([Val::Float(1.0), Val::Float(1.0)]), Replace;
        cache_ttl: f64 = Ty::Float, Val::Float(30.0);
        system_namespace_prefixes: Vec<String> = Ty::StrList,
            list([s("archive:"), s("agent-runtime:")]), Append;
    }
    indexing: IndexingConfig {
        memory_dirs: Vec<String> = Ty::PathList, list([path("~/.memtomem/memories")]), Append;
        project_memory_dirs: Vec<String> = Ty::PathList, list([]), Append;
        read_only_memory_dirs: Vec<String> = Ty::PathList, list([]), Append;
        retain_missing_dirs: Vec<String> = Ty::PathList, list([]), Append;
        supported_extensions: BTreeSet<String> = Ty::StrSet, default_extensions();
        max_chunk_tokens: i64 = Ty::Int, Val::Int(512);
        hard_max_chunk_tokens: i64 = at_least(0), Val::Int(0);
        index_masking_manifest_path: String = Ty::Str, s("");
        chunk_input_prefix: String = Ty::Str, s("");
        chunk_tokenizer_path: String = Ty::Str, s("");
        chunk_context_tokens: i64 = at_least(1), Val::Int(512);
        chunk_model_tokens: i64 = at_least(1), Val::Int(8192);
        enrich_chunk_context: bool = Ty::Bool, Val::Bool(false);
        min_chunk_tokens: i64 = Ty::Int, Val::Int(128);
        target_chunk_tokens: i64 = Ty::Int, Val::Int(384);
        chunk_overlap_tokens: i64 = Ty::Int, Val::Int(0);
        structured_chunk_mode: String = Ty::Str, s("original");
        paragraph_split_threshold: i64 = Ty::Int, Val::Int(800);
        exclude_patterns: Vec<String> = Ty::StrList, list([]), Append;
        auto_discover: bool = Ty::Bool, Val::Bool(true);
        startup_backfill: bool = Ty::Bool, Val::Bool(false);
        watcher_backend: String = Ty::Literal(&["auto", "native", "polling"]), s("auto");
        watcher_poll_interval_ms: i64 = between(100, 60000), Val::Int(10000);
        watcher_debounce_ms: i64 = between(1, 30000), Val::Int(5000);
        watcher_max_wait_ms: i64 = between(1, 30000), Val::Int(30000);
        auto_summarize: bool = Ty::Bool, Val::Bool(false);
        summary_language: String = Ty::Str, s("en");
        summary_max_input_chars: i64 = Ty::Int, Val::Int(3000);
        summary_max_tokens: i64 = Ty::Int, Val::Int(256);
        extract_entities: bool = Ty::Bool, Val::Bool(true);
    }
    decay: DecayConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        half_life_days: f64 = Ty::Float, Val::Float(30.0);
    }
    mmr: MMRConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        lambda_param: f64 = Ty::Float, Val::Float(0.7);
    }
    access: AccessConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        max_boost: f64 = Ty::Float, Val::Float(1.5);
    }
    namespace: NamespaceConfig {
        default_namespace: String = Ty::Str, s("default");
        enable_auto_ns: bool = Ty::Bool, Val::Bool(false);
        rules: Vec<Rule> = Ty::RuleList, list([]), Append;
    }
    rerank: RerankConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        provider: String = Ty::Str, s("fastembed");
        model: String = Ty::Str, s("Xenova/ms-marco-MiniLM-L-6-v2");
        api_key: String = Ty::Str, s("");
        timeout_s: f64 = Ty::Float, Val::Float(30.0);
        oversample: f64 = Ty::Float, Val::Float(2.0);
        min_pool: i64 = Ty::Int, Val::Int(20);
        max_pool: i64 = Ty::Int, Val::Int(200);
        top_k: i64 = Ty::Int, Val::Int(20);
    }
    query_expansion: QueryExpansionConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        max_terms: i64 = Ty::Int, Val::Int(3);
        strategy: String = Ty::Str, s("tags");
    }
    importance: ImportanceConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        max_boost: f64 = Ty::Float, Val::Float(1.5);
        weights: Vec<f64> = Ty::FloatList, list([0.3, 0.2, 0.3, 0.2].map(Val::Float)), Replace;
    }
    entity_boost: EntityBoostConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        max_boost: f64 = Ty::Float, Val::Float(1.5);
        // The declared default is ["technology", "person", "date"]; its validator sorts it.
        query_entity_types: Vec<String> = Ty::StrList,
            list([s("date"), s("person"), s("technology")]), Replace;
        min_confidence: f64 = Ty::Float, Val::Float(0.0);
    }
    webhook: WebhookConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        url: String = Ty::Str, s("");
        events: Vec<String> = Ty::StrList, list([s("add"), s("delete"), s("search")]), Append;
        secret: String = Ty::Str, s("");
        timeout_seconds: f64 = Ty::Float, Val::Float(10.0);
        allow_private_hosts: bool = Ty::Bool, Val::Bool(false);
        proxy: String = Ty::Str, s("");
    }
    consolidation_schedule: ConsolidationScheduleConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        interval_hours: f64 = Ty::Float, Val::Float(24.0);
        min_group_size: i64 = Ty::Int, Val::Int(3);
        max_groups: i64 = Ty::Int, Val::Int(10);
    }
    warmup: WarmupConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
    }
    policy: PolicyConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        scheduler_interval_minutes: f64 = Ty::Float, Val::Float(60.0);
        max_actions_per_run: i64 = Ty::Int, Val::Int(100);
    }
    context_window: ContextWindowConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        window_size: i64 = Ty::Int, Val::Int(2);
    }
    health_watchdog: HealthWatchdogConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        heartbeat_interval_seconds: f64 = Ty::Float, Val::Float(60.0);
        diagnostic_interval_seconds: f64 = Ty::Float, Val::Float(300.0);
        deep_interval_seconds: f64 = Ty::Float, Val::Float(3600.0);
        max_snapshots: i64 = Ty::Int, Val::Int(1000);
        orphan_cleanup_threshold: i64 = Ty::Int, Val::Int(10);
        auto_maintenance: bool = Ty::Bool, Val::Bool(true);
    }
    scheduler: SchedulerConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        max_concurrent_jobs: i64 = Ty::Int, Val::Int(1);
        default_timezone: String = Ty::Str, s("utc");
        runner_timeout_seconds: f64 = Ty::Float, Val::Float(300.0);
    }
    llm: LLMConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        provider: String = Ty::Str, s("ollama");
        model: String = Ty::Str, s("");
        base_url: String = Ty::Str, s("http://localhost:11434");
        api_key: String = Ty::Str, s("");
        max_tokens: i64 = Ty::Int, Val::Int(1024);
        timeout: f64 = Ty::Float, Val::Float(60.0);
    }
    session_summary: SessionSummaryConfig {
        auto: bool = Ty::Bool, Val::Bool(true);
        min_chunks: i64 = Ty::Int, Val::Int(5);
        max_summary_tokens: i64 = Ty::Int, Val::Int(500);
        max_input_chars: i64 = Ty::Int, Val::Int(60000);
        max_summary_links: i64 = Ty::Int, Val::Int(50);
        expansion_lookup_top_k: i64 = Ty::Int, Val::Int(3);
        expansion_score_threshold: f64 = Ty::Float, Val::Float(0.3);
        expansion_rescue_weight: f64 = Ty::Float, Val::Float(0.5);
    }
    context_gateway: ContextGatewayConfig {
        known_projects_path: String = Ty::Path, path("~/.memtomem/known_projects.json");
        experimental_claude_projects_scan: bool = Ty::Bool, Val::Bool(false);
        auto_display_configured_projects: bool = Ty::Bool, Val::Bool(true);
    }
    hooks: HooksConfig {
        target_scope: String = Ty::Literal(&["user", "project_shared", "project_local"]), s("user");
    }
    maintenance: MaintenanceConfig {
        experimental_duplicate_brief: bool = Ty::Bool, Val::Bool(false);
    }
    session_trace: SessionTraceConfig {
        enabled: bool = Ty::Bool, Val::Bool(false);
        jsonl_enabled: bool = Ty::Bool, Val::Bool(true);
        jsonl_path: String = Ty::Path, path("~/.memtomem/traces/session-traces.jsonl");
        langfuse_enabled: bool = Ty::Bool, Val::Bool(false);
        langfuse_public_key: String = Ty::Str, s("");
        langfuse_secret_key: String = Ty::Str, s("");
        langfuse_host: String = Ty::Str, s("");
        sampling_rate: f64 = Ty::UnitFloat, Val::Float(1.0);
        payload_mode: String = Ty::Literal(&["metadata", "redacted", "full"]), s("metadata");
        max_payload_chars: i64 = Ty::IntIn(None, Some(0), None), Val::Int(10000);
    }
}
