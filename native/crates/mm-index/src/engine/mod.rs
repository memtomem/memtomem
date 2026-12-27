//! `indexing/engine.py` for `mm index` and the hooks: which files, under which namespace and
//! scope, and what of them is written.
//!
//! What Python would do differently is never guessed. A configuration this engine does not cover
//! is refused by [`Engine::new`], and a file it does not cover is listed in
//! [`RunStats::unsupported`] with nothing written for it.

pub mod debounce;
pub mod differ;
pub mod gitignore;
pub mod locks;
pub mod namespace;
mod pass;
pub mod reassign;
pub mod roots;
mod written;

pub use pass::{FileError, FileOutcome};
pub use written::{Attribution, FileIdentity, Written, file_identity};

use crate::chunking::bounded::TokenBudget;
use crate::chunking::{ChunkOptions, Draft};
use gitignore::ExcludeSpec;
use mm_core::config::Sections;
use mm_core::embed::Embedder;
use mm_core::error::{Class, CoreError, exception_repr, os_class_of};
use mm_core::paths::{Env, expanduser_in, is_link_loop, means_absent, norm_path};
use mm_core::py::repr_str;
use mm_store::Store;
use namespace::{NamespaceOptions, Request, Resolver, Tally};
use roots::{Roots, resolve_path};
use std::cell::RefCell;
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};

/// The settings an index run reads.
#[derive(Debug, Clone, Default)]
pub struct EngineOptions {
    pub memory_dirs: Vec<String>,
    pub project_memory_dirs: Vec<String>,
    pub read_only_memory_dirs: Vec<String>,
    pub retain_missing_dirs: Vec<String>,
    pub exclude_patterns: Vec<String>,
    pub chunks: ChunkOptions,
    pub extract_entities: bool,
    pub namespace: NamespaceOptions,
    /// Settings whose effect exists only in Python, if any are on.
    pub unsupported: Vec<String>,
}

fn size(n: i64) -> usize {
    usize::try_from(n).unwrap_or(0)
}

impl EngineOptions {
    pub fn from_config(config: &Sections) -> Self {
        let i = &config.indexing;
        let mut unsupported = Vec::new();
        if !i.index_masking_manifest_path.is_empty() {
            unsupported.push("indexing.index_masking_manifest_path".to_string());
        }
        if config.llm.enabled && i.enrich_chunk_context {
            unsupported.push("indexing.enrich_chunk_context with an LLM".to_string());
        }
        if config.llm.enabled && i.auto_summarize {
            unsupported.push("indexing.auto_summarize with an LLM".to_string());
        }
        if config.search.tokenizer != "unicode61" {
            unsupported.push(format!("search.tokenizer = {}", config.search.tokenizer));
        }
        Self {
            memory_dirs: i.memory_dirs.clone(),
            project_memory_dirs: i.project_memory_dirs.clone(),
            read_only_memory_dirs: i.read_only_memory_dirs.clone(),
            retain_missing_dirs: i.retain_missing_dirs.clone(),
            exclude_patterns: i.exclude_patterns.clone(),
            chunks: ChunkOptions {
                max_chunk_tokens: size(i.max_chunk_tokens),
                min_chunk_tokens: size(i.min_chunk_tokens),
                target_chunk_tokens: size(i.target_chunk_tokens),
                chunk_overlap_tokens: size(i.chunk_overlap_tokens),
                paragraph_split_threshold: size(i.paragraph_split_threshold),
                hard_max_chunk_tokens: size(i.hard_max_chunk_tokens),
                chunk_context_tokens: size(i.chunk_context_tokens),
                chunk_model_tokens: size(i.chunk_model_tokens),
                chunk_input_prefix: i.chunk_input_prefix.clone(),
                recursive_structured: i.structured_chunk_mode == "recursive",
                supported_extensions: i.supported_extensions.iter().cloned().collect(),
            },
            extract_entities: i.extract_entities,
            namespace: NamespaceOptions {
                default_namespace: config.namespace.default_namespace.clone(),
                enable_auto_ns: config.namespace.enable_auto_ns,
                rules: config
                    .namespace
                    .rules
                    .iter()
                    .map(|r| (r.path_glob.clone(), r.namespace.clone()))
                    .collect(),
            },
            unsupported,
        }
    }

    /// Why this engine cannot run under these settings, if it cannot.
    pub fn refusal(&self) -> Option<String> {
        (!self.unsupported.is_empty()).then(|| {
            let settings = self.unsupported.join(", ");
            format!("the native indexer does not cover {settings}")
        })
    }

    fn index_roots(&self) -> Vec<String> {
        [
            &self.memory_dirs,
            &self.project_memory_dirs,
            &self.read_only_memory_dirs,
        ]
        .into_iter()
        .flatten()
        .cloned()
        .collect()
    }
}

/// Why a run did not start, or stopped before any write.
#[derive(Debug, Clone, PartialEq, thiserror::Error)]
pub enum EngineError {
    /// The Python program covers this configuration and this one does not.
    #[error("{0}")]
    NeedsPython(String),
    /// Python fails here too.
    #[error("{0}")]
    Failed(String),
    /// The store could not answer. Worth retrying.
    #[error("{0}")]
    Retryable(String),
    #[error("cancelled")]
    Cancelled,
    /// A configured project directory cannot be reached.
    #[error("{0}")]
    ProjectDir(String),
}

impl From<CoreError> for EngineError {
    fn from(e: CoreError) -> Self {
        match e {
            CoreError::Unsupported(reason) => Self::NeedsPython(reason),
            CoreError::Raised {
                class: Class::ProjectDirUnavailable,
                message,
            } => Self::ProjectDir(message),
            CoreError::Raised { message, .. } => Self::Failed(message),
        }
    }
}

/// The flags of one run.
#[derive(Debug, Clone, Default)]
pub struct RunOptions {
    pub no_recursive: bool,
    /// `force`, `namespace`, `reassign_namespaces` and the session's binding.
    pub request: Request,
    pub force_unsafe: bool,
    /// `path_scope="configured"`: refuse a path outside the memory directories.
    pub configured_only: bool,
    /// Set from elsewhere, it ends the run with [`EngineError::Cancelled`]. A file whose write
    /// has not begun by then stays as it was.
    pub cancel: Option<&'static AtomicBool>,
}

impl RunOptions {
    fn cancelled(&self) -> bool {
        self.cancel.is_some_and(|c| c.load(Ordering::Relaxed))
    }
}

/// `IndexingStats`, plus what this engine left to Python.
#[derive(Debug, Clone, Default)]
pub struct RunStats {
    pub total_files: usize,
    pub total_chunks: usize,
    pub indexed_chunks: usize,
    pub skipped_chunks: usize,
    pub deleted_chunks: usize,
    pub duration_ms: f64,
    pub errors: Vec<String>,
    pub retryable_errors: Vec<String>,
    pub blocked_paths: Vec<String>,
    pub blocked_project_shared: usize,
    pub exempted_paths: Vec<String>,
    pub excluded_files: usize,
    /// Distinct namespaces the files are stored under, `None` (untagged) last.
    pub resolved_namespaces: Vec<Option<String>>,
    pub applied_namespaces: Vec<Option<String>>,
    pub namespaces: Tally,
    pub chunks_missing_vectors: usize,
    pub mutated: bool,
    pub scope_held: bool,
    pub new_chunk_ids: Vec<String>,
    /// Files with an outcome only Python produces, and why. Nothing was written for them.
    pub unsupported: Vec<(String, String)>,
    /// Audit warnings of the redaction gate, in order.
    pub warnings: Vec<String>,
    /// What [`Engine::index_file`] raises in Python instead of returning.
    pub raised: Option<debounce::Failure>,
    /// Files whose stored chunks describe the content this run read.
    pub current_files: usize,
    /// Written files whose path leads elsewhere now ([`Engine::index_written`]).
    pub relinked_files: usize,
    /// The chunks the append of [`Written::append_region`] became.
    pub appended_chunk_ids: Vec<String>,
    pub appended_attribution: Attribution,
    /// `write_contexts`: a digest of the body and headings of each chunk that was written.
    pub write_contexts: Vec<(String, String)>,
}

/// How far a run is, for a progress display.
#[derive(Debug)]
pub enum Event<'p> {
    /// The walk ended with this many files. Sent once, unless the path cannot be walked.
    Discovered(usize),
    /// A file is finished.
    File(&'p Path),
}

pub struct Engine<'e> {
    env: &'e Env,
    options: EngineOptions,
    store: &'e Store,
    /// `None` for the keyword-only provider.
    embedder: Option<&'e dyn Embedder>,
    budget: Option<TokenBudget>,
    user_spec: ExcludeSpec,
    resolver: Resolver,
    /// Chunks made by a check, for the pass that follows it: content hash and chunks by path.
    chunked: RefCell<HashMap<PathBuf, (String, Vec<Draft>)>>,
}

impl<'e> Engine<'e> {
    /// `tokenizer` is the resolved `indexing.chunk_tokenizer_path`; it is read when an exact
    /// token budget is configured.
    pub fn new(
        env: &'e Env,
        options: EngineOptions,
        store: &'e Store,
        embedder: Option<&'e dyn Embedder>,
        tokenizer: Option<&Path>,
    ) -> Result<Self, EngineError> {
        let engine = Self::before_keys(env, options, store, embedder, tokenizer)?;
        engine.check_keys()?;
        Ok(engine)
    }

    /// An engine for [`Engine::needs_python`]. It must not index before [`Engine::check_keys`],
    /// which reads every source key of the store.
    pub(crate) fn before_keys(
        env: &'e Env,
        options: EngineOptions,
        store: &'e Store,
        embedder: Option<&'e dyn Embedder>,
        tokenizer: Option<&Path>,
    ) -> Result<Self, EngineError> {
        if let Some(why) = options.refusal() {
            return Err(EngineError::NeedsPython(why));
        }
        let budget = match (options.chunks.hard_max_chunk_tokens, tokenizer) {
            (0, _) => None,
            (_, None) => {
                return Err(EngineError::Failed(
                    "hard_max_chunk_tokens requires chunk_tokenizer_path".into(),
                ));
            }
            (_, Some(path)) => Some(
                TokenBudget::load(path, &options.chunks)
                    .map_err(|e| EngineError::Failed(e.to_string()))?,
            ),
        };
        let user_spec =
            ExcludeSpec::new(&options.exclude_patterns).map_err(EngineError::NeedsPython)?;
        let resolver =
            Resolver::new(options.namespace.clone()).map_err(EngineError::NeedsPython)?;
        Ok(Self {
            env,
            options,
            store,
            embedder,
            budget,
            user_spec,
            resolver,
            chunked: RefCell::default(),
        })
    }

    pub(crate) fn check_keys(&self) -> Result<(), EngineError> {
        self.store
            .settle_source_keys()
            .map(|_| ())
            .map_err(|e| EngineError::Failed(e.to_string()))
    }

    fn roots(&self) -> Roots<'_> {
        Roots::new(self.env, self.options.index_roots(), &self.user_spec)
    }

    /// `is_excluded`: whether indexing this one file would skip it.
    pub fn is_excluded(&self, path: &Path) -> Result<bool, EngineError> {
        Ok(self.roots().excludes(path, &resolve_path(path)?, None)?)
    }

    /// The first file under `path` that needs the Python program, and why. Asked before a run,
    /// it keeps the two programs from sharing one.
    pub fn needs_python(
        &self,
        path: &Path,
        recursive: bool,
    ) -> Result<Option<(PathBuf, String)>, EngineError> {
        let path = resolve_path(&expanduser_in(self.env, path)?)?;
        let roots = self.roots();
        let walk_root = path.is_dir().then_some(path.as_path());
        let files = roots.discover(&path, recursive, &self.options.chunks)?;
        Ok(files.into_iter().find_map(|file| {
            let why = self.file_needs_python(&file, &roots, walk_root)?;
            Some((file, why))
        }))
    }

    /// [`Engine::needs_python`] for a path that is only being queued. Whether a file is excluded
    /// takes a look at every root, so it is asked only about one that needs Python.
    pub(crate) fn queued_needs_python(
        &self,
        path: &Path,
    ) -> Result<Option<(PathBuf, String)>, EngineError> {
        if path.is_file() && !self.content_needs_python(path) {
            return Ok(None);
        }
        self.needs_python(path, false)
    }

    /// `index_path_stream`. Files are indexed one after another.
    pub fn index_path(
        &self,
        path: &Path,
        run: &RunOptions,
        progress: &mut dyn FnMut(Event),
    ) -> Result<RunStats, EngineError> {
        let started = std::time::Instant::now();
        let path = resolve_path(&expanduser_in(self.env, path)?)?;
        let roots = self.roots();
        let refused = |message: String| RunStats {
            errors: vec![message],
            ..RunStats::default()
        };
        if run.configured_only && !roots.contains(&path)? {
            return Ok(refused(format!(
                "path is outside configured memory directories: {}",
                path.display()
            )));
        }
        let walk_root = match std::fs::metadata(&path) {
            Ok(m) if m.is_dir() => Some(path.as_path()),
            Ok(m) if m.is_file() => None,
            Err(e) if !means_absent(&e) => return Err(CoreError::os(&e, &path).into()),
            _ => {
                return Ok(refused(format!(
                    "index path does not exist: {}",
                    path.display()
                )));
            }
        };
        let files = roots.discover(&path, !run.no_recursive, &self.options.chunks)?;
        let mut request = run.request.clone();
        request.force |= request.reassign;

        progress(Event::Discovered(files.len()));
        // Before any write: a store that cannot answer fails the whole run here.
        let mut echo = Vec::with_capacity(files.len());
        for file in &files {
            let decided = resolve_path(file)?;
            echo.push(self.preview_namespace(&decided, &roots, &request)?);
        }
        let mut stats = RunStats {
            total_files: files.len(),
            ..RunStats::default()
        };
        let mut applied = Vec::new();
        let mut unchanged = Vec::new();
        for (i, file) in files.iter().enumerate() {
            let name = file
                .file_name()
                .map(|n| n.to_string_lossy())
                .unwrap_or_default();
            let done = self.index_one(file, &roots, &request, run, walk_root);
            if run.cancelled() {
                return Err(EngineError::Cancelled);
            }
            match done {
                Ok(outcome) => {
                    if let Some(ns) = &outcome.applied_namespace {
                        echo[i] = ns.clone();
                        applied.push(ns.clone());
                    }
                    if outcome.exempted {
                        stats
                            .exempted_paths
                            .push(file.to_string_lossy().into_owned());
                    }
                    stats.absorb(outcome, &mut unchanged);
                }
                Err(e) => stats.fail(&file.to_string_lossy(), &name, e),
            }
            progress(Event::File(file));
        }
        stats.finish(echo, applied);
        stats.chunks_missing_vectors = self.count_missing(&unchanged);
        stats.duration_ms = started.elapsed().as_secs_f64() * 1000.0;
        Ok(stats)
    }

    /// `index_file(path, path_scope="explicit")`: one file wherever it lies, or the removal of a
    /// vanished one from search.
    pub fn index_file(&self, path: &Path, run: &RunOptions) -> Result<RunStats, EngineError> {
        self.one_file(path, run, false)
    }

    /// [`Self::index_file`] for a caller that holds the file's runtime lock and sidecar.
    pub fn index_file_held(&self, path: &Path, run: &RunOptions) -> Result<RunStats, EngineError> {
        self.one_file(path, run, true)
    }

    fn one_file(&self, path: &Path, run: &RunOptions, held: bool) -> Result<RunStats, EngineError> {
        let started = std::time::Instant::now();
        let given = expanduser_in(self.env, path)?;
        roots::unicode(&given)?;
        let roots = self.roots();
        let mut request = run.request.clone();
        request.force |= request.reassign;
        let mut stats = RunStats::default();
        if std::fs::metadata(&given).is_ok_and(|m| m.is_file())
            && roots.excludes(&given, &resolve_path(&given)?, None)?
        {
            stats.excluded_files = 1;
            return Ok(stats);
        }
        let work = resolve_path(&given)?;
        let done = if held {
            self.index_held(&work, &roots, &request, run)
        } else {
            self.index_one(&work, &roots, &request, run, None)
        };
        Ok(self.single(done, &work, &given, started))
    }

    /// `index_file(..., lock_held=True, ingress_guarded=True, written_source=...)`: the pass that
    /// follows a memory tool's own write. The caller holds the file's runtime lock and sidecar;
    /// none is taken here. Only the file that was written is read: when the path leads to
    /// another one, the written file's chunks are hidden and nothing is indexed.
    pub fn index_written(&self, w: &Written, run: &RunOptions) -> Result<RunStats, EngineError> {
        let started = std::time::Instant::now();
        let roots = self.roots();
        let mut request = run.request.clone();
        request.force |= request.reassign;
        let done = self.index_written_file(w, &roots, &request, run);
        let (ids, how) = done
            .as_ref()
            .map(|o| o.appended.clone())
            .unwrap_or_default();
        let mut stats = self.single(done, &w.source_path, &w.source_path, started);
        stats.appended_chunk_ids = ids;
        stats.appended_attribution = how;
        Ok(stats)
    }

    fn single(
        &self,
        done: Result<FileOutcome, FileError>,
        work: &Path,
        given: &Path,
        started: std::time::Instant,
    ) -> RunStats {
        let mut stats = RunStats {
            total_files: 1,
            ..RunStats::default()
        };
        let name = work.file_name().unwrap_or_default().to_string_lossy();
        let mut unchanged = Vec::new();
        let mut applied = Vec::new();
        match done {
            Ok(outcome) => {
                applied.extend(outcome.applied_namespace.clone());
                if outcome.exempted {
                    let shown = given.to_string_lossy().into_owned();
                    stats.exempted_paths.push(shown);
                }
                stats.absorb(outcome, &mut unchanged);
            }
            Err(e) => {
                stats.raised = raised(&e, &name);
                stats.fail(&work.to_string_lossy(), &name, e);
            }
        }
        stats.finish(applied.clone(), applied);
        stats.chunks_missing_vectors = self.count_missing(&unchanged);
        stats.duration_ms = started.elapsed().as_secs_f64() * 1000.0;
        stats
    }

    /// The namespace an unforced pass over `path` would store it under, `None` for untagged.
    pub fn effective_namespace_for(
        &self,
        path: &Path,
        explicit: Option<&str>,
    ) -> Result<Option<String>, EngineError> {
        let request = Request {
            explicit: explicit.map(str::to_owned),
            ..Request::default()
        };
        let key = norm_path(path)?;
        let decision = self.decide_namespace(path, &key, &self.roots(), &request)?;
        Ok(decision.target)
    }

    /// Whether `path` lies in a directory configured as read-only.
    pub fn is_read_only_source(&self, path: &Path) -> Result<bool, EngineError> {
        let dirs = &self.options.read_only_memory_dirs;
        Ok(roots::protected_by(self.env, path, dirs)?)
    }

    /// What a debounced entry runs (`cli/indexing._make_indexer`).
    pub fn index_queued(
        &self,
        path: &str,
        namespace: Option<&str>,
        force: bool,
    ) -> Result<debounce::Settled, debounce::Failure> {
        let fail = |message: String, retryable| debounce::Failure {
            message: format!("_IndexingStatsError({})", repr_str(&message)),
            retryable,
        };
        let from_engine = |e: EngineError| {
            let class = match &e {
                EngineError::Failed(message) if message.starts_with("[Errno ") => {
                    os_class_of(message)
                }
                EngineError::Retryable(_) => "NamespaceResolutionError",
                EngineError::ProjectDir(_) => "ProjectDirUnavailable",
                EngineError::Failed(_) | EngineError::NeedsPython(_) | EngineError::Cancelled => {
                    "RuntimeError"
                }
            };
            debounce::Failure {
                message: exception_repr(class, &e.to_string()),
                retryable: true,
            }
        };
        self.check_keys().map_err(from_engine)?;
        let target = expanduser_in(self.env, Path::new(path))
            .and_then(|p| resolve_path(&p))
            .map_err(|e| from_engine(e.into()))?;
        if is_link_loop(&target) {
            return Err(fail("the source is a symbolic link loop".into(), true));
        }
        let kind = std::fs::metadata(&target);
        let was_file = kind.as_ref().is_ok_and(|m| m.is_file());
        let is_dir = kind.is_ok_and(|m| m.is_dir());
        let run = RunOptions {
            no_recursive: true,
            request: Request {
                explicit: namespace.map(str::to_string),
                force,
                ..Request::default()
            },
            ..RunOptions::default()
        };
        let stats = if is_dir {
            self.index_path(&target, &run, &mut |_| {})
        } else {
            self.index_file(&target, &run)
        }
        .map_err(from_engine)?;
        if let Some(raised) = stats.raised {
            return Err(raised);
        }
        if let Some((_, reason)) = stats.unsupported.first() {
            return Err(fail(format!("needs the Python program: {reason}"), true));
        }
        if !stats.blocked_paths.is_empty() || !stats.errors.is_empty() {
            let message = if stats.errors.is_empty() {
                "indexing blocked".to_string()
            } else {
                stats.errors.join("; ")
            };
            return Err(fail(message, !stats.retryable_errors.is_empty()));
        }
        let nothing = !was_file && stats.deleted_chunks == 0 && !is_dir;
        Ok(if stats.total_files == 0 || nothing {
            debounce::Settled::Skipped
        } else {
            debounce::Settled::Indexed
        })
    }

    fn count_missing(&self, unchanged: &[String]) -> usize {
        if unchanged.is_empty() || self.embedder.is_none() {
            return 0;
        }
        let ids: Vec<&str> = unchanged.iter().map(String::as_str).collect();
        // A count that cannot be taken is no reason to advise a re-embed.
        self.store
            .with_writer(|w| w.missing_vectors(&ids))
            .unwrap_or(0)
    }
}

/// Resolved paths as Python's `Path` values, for the roots a namespace rule compares with.
fn root_paths(roots: &Roots) -> mm_core::error::Result<Vec<PathBuf>> {
    roots.all()
}

fn push_new(list: &mut Vec<String>, items: impl IntoIterator<Item = String>) {
    for item in items {
        if !list.contains(&item) {
            list.push(item);
        }
    }
}

/// How a debounce queue records an exception: one of no known kind may still pass on a retry.
fn raised(error: &FileError, name: &str) -> Option<debounce::Failure> {
    match error {
        FileError::Unsupported(_) => None,
        FileError::Failed { class, message, .. } => Some(debounce::Failure {
            message: exception_repr(class, message),
            retryable: *class != pass::MIXED,
        }),
        FileError::Blocked {
            hits,
            decision,
            held,
            ..
        } => {
            let mut message =
                format!("redaction_blocked: {name} (hits={hits}, decision={decision})");
            if !held {
                message = format!("{message}; {UNHIDDEN}");
            }
            Some(debounce::Failure {
                message: format!("PrivacyRejection({})", repr_str(&message)),
                retryable: !held,
            })
        }
    }
}

/// `_UNHIDDEN_BLOCKED_ERROR`.
const UNHIDDEN: &str = "could not hide the indexed chunks of this blocked file; retry";

/// `_distinct_sorted`.
fn distinct(mut names: Vec<Option<String>>) -> Vec<Option<String>> {
    names.sort_by(|a, b| (a.is_none(), a).cmp(&(b.is_none(), b)));
    names.dedup();
    names
}

impl RunStats {
    fn absorb(&mut self, o: FileOutcome, unchanged: &mut Vec<String>) {
        self.total_chunks += o.total;
        self.indexed_chunks += o.indexed;
        self.skipped_chunks += o.skipped;
        self.deleted_chunks += o.deleted;
        self.excluded_files += usize::from(o.excluded);
        self.mutated |= o.mutated;
        self.scope_held |= o.scope_held;
        self.current_files += usize::from(o.current);
        self.relinked_files += usize::from(o.relinked);
        self.new_chunk_ids.extend(o.new_chunk_ids);
        self.write_contexts.extend(o.contexts);
        self.warnings.extend(o.warnings);
        unchanged.extend(o.unchanged_ids);
        if o.retryable {
            push_new(&mut self.retryable_errors, o.errors.clone());
        }
        push_new(&mut self.errors, o.errors);
        if let Some(decision) = &o.decision {
            self.namespaces.record(decision, o.namespace_written);
        }
    }

    fn fail(&mut self, path: &str, name: &str, error: FileError) {
        match error {
            FileError::Unsupported(reason) => self.unsupported.push((path.to_string(), reason)),
            FileError::Failed {
                message, retryable, ..
            } => {
                let line = format!("{name}: {message}");
                if retryable {
                    push_new(&mut self.retryable_errors, [line.clone()]);
                }
                push_new(&mut self.errors, [line]);
            }
            FileError::Blocked {
                hits,
                scope,
                decision,
                held,
                warnings,
            } => {
                self.warnings.extend(warnings);
                self.blocked_paths.push(path.to_string());
                self.blocked_project_shared += usize::from(scope == "project_shared");
                let detail = format!(
                    "{name}: redaction_blocked (hits={hits}, scope={scope}, decision={decision})"
                );
                push_new(&mut self.errors, [detail]);
                if !held {
                    let line = format!("{name}: {UNHIDDEN}");
                    push_new(&mut self.retryable_errors, [line.clone()]);
                    push_new(&mut self.errors, [line]);
                }
            }
        }
    }

    fn finish(&mut self, echo: Vec<Option<String>>, applied: Vec<Option<String>>) {
        self.resolved_namespaces = distinct(echo);
        self.applied_namespaces = distinct(applied);
    }
}
