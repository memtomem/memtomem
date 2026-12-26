//! What the tools need from the store, the search pipeline and the indexer.
//!
//! Tools own the argument checks, the wording and the layout; a backend owns the data. Every
//! method may answer [`Failure::NotServed`], and the call then goes to the Python server
//! unchanged, so a backend can be partial without ever being approximate.

use crate::json::Json;
use mm_core::model::{Chunk, SearchResult};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

/// Set when the client cancels the request or closes the connection. A search or an index run
/// checks it between units of work; an answer given after it is set is not sent.
#[derive(Clone, Default)]
pub struct Cancel(Arc<AtomicBool>);

impl Cancel {
    pub fn set(&self) {
        self.0.store(true, Ordering::SeqCst);
    }

    pub fn is_set(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

/// Why a call has no result. The first four are the prefixes of `public_error_reply`.
#[derive(Debug, Clone, PartialEq)]
pub enum Failure {
    /// `ValueError`, `StorageError`, `ConfigError` and the other types whose text is shown as is.
    Known(String),
    Retryable(String),
    Permanent(String),
    /// Any other exception: its class name and its text.
    Internal(String, String),
    /// This backend cannot answer exactly as the Python server does; the reason, for the case
    /// where there is no Python server either.
    NotServed(String),
}

impl Failure {
    /// The reply of `error_handler.public_error_reply`.
    pub fn reply(&self) -> String {
        match self {
            Failure::Known(text) => format!("Error: {text}"),
            Failure::Retryable(text) => format!("Error (retryable): {text}"),
            Failure::Permanent(text) => format!("Error (permanent): {text}"),
            Failure::Internal(class, text) => format!("Error: internal error ({class}: {text})"),
            Failure::NotServed(reason) => format!("Error: {reason}"),
        }
    }
}

pub type Answer<T> = Result<T, Failure>;

/// The arguments of `run_search`, unparsed: the backend validates `as_of`, the weights,
/// `namespace` and `scope` in that order before it opens anything, and answers a bad one with
/// [`Failure::Known`] holding the `ValueError` text.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct SearchRequest {
    pub query: String,
    pub top_k: usize,
    pub source_filter: Option<String>,
    pub tag_filter: Option<String>,
    pub namespace: Option<String>,
    pub as_of: Option<String>,
    pub bm25_weight: Option<f64>,
    pub dense_weight: Option<f64>,
    pub context_window: i64,
    pub scope: Option<String>,
    pub rerank: Option<bool>,
    pub record: bool,
    pub deadline_ms: Option<i64>,
}

/// The fields of `RetrievalStats` a reply shows.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct SearchStats {
    pub bm25_candidates: usize,
    pub dense_candidates: usize,
    pub fused_total: usize,
    pub final_total: usize,
    pub bm25_error: Option<String>,
    pub dense_error: Option<String>,
    pub score_scale: Option<String>,
    pub reranker_model: Option<String>,
    pub query_run_id: Option<String>,
    pub dense_suppressed_mismatch: bool,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct SearchOutcome {
    pub results: Vec<SearchResult>,
    pub stats: SearchStats,
    /// `run_search`'s hints, in emission order.
    pub hints: Vec<String>,
}

/// `storage.recall_chunks` with the filters `mem_recall` builds. `scope` is validated first.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct RecallRequest {
    /// UTC bounds in the text form of `created_at`; `until` is exclusive.
    pub since: Option<String>,
    pub until: Option<String>,
    pub source_filter: Option<String>,
    pub tag_filter: Option<String>,
    pub namespace: Option<String>,
    pub limit: usize,
    pub scope: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct RecallOutcome {
    pub chunks: Vec<Chunk>,
    /// `hidden_namespace_hint`, when no namespace was named and system namespaces hold matches.
    pub hidden_hint: Option<String>,
}

/// One row of `get_source_files_page`, without the per-chunk minimum and maximum.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct SourceRow {
    pub path: String,
    pub chunks: i64,
    pub updated: Option<String>,
    pub namespaces: Option<String>,
    pub avg_tokens: i64,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct SourcePageRequest {
    pub after: Option<String>,
    pub limit: usize,
    pub source_filter: Option<String>,
    pub namespace: Option<String>,
    /// Leave out files that live only in system namespaces, as `system_prefixes=` does.
    pub hide_system: bool,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct SourcePage {
    pub rows: Vec<SourceRow>,
    pub next: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct Totals {
    pub chunks: i64,
    pub sources: i64,
    /// `config.storage.backend`.
    pub backend: String,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct Embedding {
    pub provider: String,
    pub model: String,
    pub dimension: i64,
}

/// `storage.embedding_mismatch`.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Mismatch {
    pub stored: Embedding,
    pub configured: Embedding,
    pub changed_while_open: bool,
    /// `embedding_mismatch_config_fix(mismatch)`.
    pub config_fix: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct IndexRequest {
    pub path: String,
    pub recursive: bool,
    pub force: bool,
    /// Already passed through [`Backend::writable_namespace`].
    pub namespace: Option<String>,
    pub auto_tag: bool,
}

/// The fields of `IndexingStats` that `mem_index` shows.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct IndexStats {
    pub total_files: i64,
    pub total_chunks: i64,
    pub indexed_chunks: i64,
    pub skipped_chunks: i64,
    pub deleted_chunks: i64,
    pub duration_ms: f64,
    pub errors: Vec<String>,
    /// Each of these is also in `errors`.
    pub retryable_errors: Vec<String>,
    pub blocked_files: i64,
    pub blocked_paths: Vec<String>,
    pub blocked_project_shared_files: i64,
    pub namespaces_preserved_against_rules: i64,
    pub namespaces_restored_from_name: i64,
    pub day_file_names_undecoded: i64,
    pub chunks_missing_vectors: i64,
    pub exempted_files: i64,
    pub exempted_paths: Vec<String>,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct IndexOutcome {
    /// The resolved path that was indexed.
    pub target: String,
    pub within_memory_dirs: bool,
    pub stats: IndexStats,
    /// What tagging did, when `auto_tag` was asked for and something was indexed.
    pub auto_tagged: Option<AutoTagged>,
}

/// `AutoTagStats` of a run that writes, which keeps no samples.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct AutoTagged {
    pub total_chunks: i64,
    pub tagged_chunks: i64,
    pub skipped_chunks: i64,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct AddRequest {
    pub content: String,
    pub title: Option<String>,
    pub tags: Option<Vec<String>>,
    pub file: Option<String>,
    /// Already passed through [`Backend::writable_namespace`].
    pub namespace: Option<String>,
    pub template: Option<String>,
    pub force_unsafe: bool,
    pub scope: String,
    pub confirm_project_shared: bool,
    pub idempotency_key: Option<String>,
    pub allow_namespace_mix: bool,
}

/// How the appended entry maps to chunks (`IndexingStats.appended_attribution`).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum Attribution {
    Exact,
    Merged,
    #[default]
    Unverified,
}

/// A write that landed.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Added {
    pub target: String,
    /// The namespace the entry was stored under, as `_written_namespace_label` words it.
    pub namespace: String,
    pub indexed_chunks: i64,
    /// `stats.current_files != 0`.
    pub indexed: bool,
    pub entry_chunks: usize,
    pub attribution: Attribution,
    /// Facts of the write that follow the counts: an exclusion, a relink or an open fence.
    pub notices: Vec<String>,
    /// Near-duplicates, best first: the dense score and the chunk's content.
    pub similar: Vec<(f64, String)>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum AddOutcome {
    Added(Added),
    /// Nothing was written; the whole reply, prefix included.
    Refused(String),
    /// The ledger already held a result for the key.
    Replayed(String),
}

/// What `mem_status(project_dir=...)` adds.
#[derive(Debug, Clone, PartialEq)]
pub struct DirectoryProject {
    pub directory: String,
    pub project: FoundProject,
}

#[derive(Debug, Clone, PartialEq)]
pub enum FoundProject {
    /// The project cannot be told; why.
    Unknown(String),
    None,
    /// `root` is already on one line (`one_line_path`).
    Root {
        root: String,
        relation: String,
        slug: Option<String>,
        server: ServerProject,
    },
}

#[derive(Debug, Clone, PartialEq)]
pub enum ServerProject {
    Unknown(String),
    None,
    Same,
    Different(String),
}

/// Work the Python server does between calls. Each is `true` when the configuration asks for it.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Duties {
    pub consolidation: bool,
    pub policy: bool,
    pub health_watchdog: bool,
    pub scheduler: bool,
    pub webhook: bool,
    pub warmup: bool,
}

/// Work of the Python server that this one leaves undone, as a warning of `mem_status`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Undone {
    pub kind: &'static str,
    pub detail: String,
    pub fix: String,
}

/// One open store. Calls arrive on several threads at once.
///
/// The caller's project is the one of the server's working directory: a session, a current
/// namespace or a bound project only ever exists in the Python server, which then answers every
/// call.
pub trait Backend: Send + Sync {
    /// The configured store file with links resolved, for the pid file and the registry. `None`
    /// when it has no name. Called before the handshake, so it must not open or create it.
    fn store_path(&self) -> Option<PathBuf>;

    /// Open the store. Called once, after the lifecycle barrier is held; a failure is the reply
    /// to the call that caused it, and the next call tries again.
    fn open(&self) -> Answer<()>;

    /// The opened store's file, for the instance registry.
    fn open_path(&self) -> Option<PathBuf>;

    fn duties(&self) -> Duties;

    /// For a backend that watches files and runs scheduled work itself: what of it is left
    /// undone now. The list replaces the warnings that [`Duties`] leads to, except those on
    /// webhooks and warm-up. `None` is a backend that does none of this work.
    fn undone(&self) -> Option<Vec<Undone>> {
        None
    }

    fn search(&self, request: &SearchRequest, cancel: &Cancel) -> Answer<SearchOutcome>;
    fn check_search(&self, request: &SearchRequest) -> Answer<()>;
    fn recall(&self, request: &RecallRequest) -> Answer<RecallOutcome>;
    /// `validate_scope_vocabulary` and `ScopeFilter.parse`, without the store.
    fn check_scope(&self, scope: Option<&str>) -> Answer<()>;
    fn source_page(&self, request: &SourcePageRequest) -> Answer<SourcePage>;
    /// `resolve_chunk`: `None` for an id that does not exist and for one outside the caller's
    /// project or under a redaction hold alike. `id` is canonical.
    fn read_chunk(&self, id: &str) -> Answer<Option<Chunk>>;
    fn totals(&self) -> Answer<Totals>;
    fn mismatch(&self) -> Answer<Option<Mismatch>>;
    /// `collect_status_report`: the dict that `mm status --json` prints.
    fn status(&self) -> Answer<Json>;
    /// `ValueError` text of `resolve_directory_argument` as [`Failure::Known`].
    fn directory_project(&self, directory: &str) -> Answer<DirectoryProject>;
    /// `list_listed_namespaces`.
    fn namespaces(&self) -> Answer<Vec<(String, i64)>>;
    /// `get_tag_counts` inside the caller's project.
    fn tags(&self) -> Answer<Vec<(String, i64)>>;

    /// `writable_namespace_arg`.
    fn writable_namespace(&self, namespace: Option<&str>) -> Answer<Option<String>>;
    fn index(&self, request: &IndexRequest, cancel: &Cancel) -> Answer<IndexOutcome>;
    /// The write, from the redaction gate to the duplicate check. The ledger stores
    /// [`crate::tools::add::base_reply`] of the outcome.
    fn add(&self, request: &AddRequest, cancel: &Cancel) -> Answer<AddOutcome>;

    /// Another process wrote to the store on this server's behalf: drop cached results.
    fn invalidate(&self) {}
}

/// No native store: every call that needs one goes to the Python server.
pub struct Unserved(pub String);

impl Unserved {
    fn answer<T>(&self) -> Answer<T> {
        Err(Failure::NotServed(self.0.clone()))
    }
}

impl Backend for Unserved {
    fn store_path(&self) -> Option<PathBuf> {
        None
    }
    fn open(&self) -> Answer<()> {
        self.answer()
    }
    fn open_path(&self) -> Option<PathBuf> {
        None
    }
    fn duties(&self) -> Duties {
        Duties::default()
    }
    fn search(&self, _: &SearchRequest, _: &Cancel) -> Answer<SearchOutcome> {
        self.answer()
    }
    fn check_search(&self, _: &SearchRequest) -> Answer<()> {
        self.answer()
    }
    fn recall(&self, _: &RecallRequest) -> Answer<RecallOutcome> {
        self.answer()
    }
    fn check_scope(&self, _: Option<&str>) -> Answer<()> {
        self.answer()
    }
    fn source_page(&self, _: &SourcePageRequest) -> Answer<SourcePage> {
        self.answer()
    }
    fn read_chunk(&self, _: &str) -> Answer<Option<Chunk>> {
        self.answer()
    }
    fn totals(&self) -> Answer<Totals> {
        self.answer()
    }
    fn mismatch(&self) -> Answer<Option<Mismatch>> {
        self.answer()
    }
    fn status(&self) -> Answer<Json> {
        self.answer()
    }
    fn directory_project(&self, _: &str) -> Answer<DirectoryProject> {
        self.answer()
    }
    fn namespaces(&self) -> Answer<Vec<(String, i64)>> {
        self.answer()
    }
    fn tags(&self) -> Answer<Vec<(String, i64)>> {
        self.answer()
    }
    fn writable_namespace(&self, _: Option<&str>) -> Answer<Option<String>> {
        self.answer()
    }
    fn index(&self, _: &IndexRequest, _: &Cancel) -> Answer<IndexOutcome> {
        self.answer()
    }
    fn add(&self, _: &AddRequest, _: &Cancel) -> Answer<AddOutcome> {
        self.answer()
    }
}

/// `Path.as_posix()` on the text of a stored path.
pub fn as_posix(path: &str) -> String {
    if cfg!(windows) {
        path.replace('\\', "/")
    } else {
        path.to_owned()
    }
}

/// `_display_path`: on macOS the `/tmp` the user typed, not the `/private/tmp` behind it.
pub fn display_path(path: &str) -> String {
    let text = as_posix(path);
    match text.strip_prefix("/private") {
        Some(rest) if cfg!(target_os = "macos") && rest.starts_with("/tmp/") => rest.to_owned(),
        _ => text,
    }
}

/// `_short_path`: the file name.
pub fn short_path(path: &str) -> String {
    let text = display_path(path);
    let name = Path::new(&text).file_name();
    name.map_or_else(String::new, |n| n.to_string_lossy().into_owned())
}
