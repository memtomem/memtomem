//! `memtomem-server` and `mm serve-stdio`: mm-mcp over the native store and search.
//!
//! What this program cannot do exactly as the Python server does is answered with
//! [`Failure::NotServed`], and mm-mcp then asks the Python server.

use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError, RwLock};
use std::time::SystemTime;

use mm_core::config::embedding_policy_fingerprint;
use mm_core::config::{self, Config, IndexingConfig, Sections, override_path};
use mm_core::embed::Embedder;
use mm_core::error::CoreError;
use mm_core::filter::{
    InvalidFilter, NON_SYSTEM_NAMESPACES, NamespaceFilter, ScopeFilter, SearchMetadataFilter,
    parse_as_of_bound, validate_scope_vocabulary,
};
use mm_core::isotime::parse_iso;
use mm_core::labels::LabelError;
use mm_core::model::{Chunk, ContextInfo, SearchResult};
use mm_core::paths::{Env, expanduser_in, realpath, resolve};
use mm_core::project_context::{
    Lookup, WORKTREE_OWNER_AMBIGUOUS, WORKTREES_UNREADABLE, linked_worktree_owner,
    resolve_project_context_from_dirs, resolve_project_context_root,
};
use mm_core::py;
use mm_core::pyjson::{self, Val};
use mm_index::add::summary::{Archive, Summary};
use mm_index::add::{self, Adder, rewrite};
use mm_index::engine::namespace::Request;
use mm_index::engine::reassign::Refused;
use mm_index::engine::{EngineError, EngineOptions, RunOptions};
use mm_index::privacy::{enforce_write_guard, exemption_covers};
use mm_mcp::backend::{
    AddOutcome, AddRequest, Added, Answer, Attribution, Backend, BatchAdded, BatchOutcome,
    BatchRequest, Cancel, Change, DirectoryProject, Duties, Embedding, EntityRequest, Failure,
    FoundProject, GuardedSummary, IndexOutcome, IndexRequest, IndexStats, Mismatch, NamespaceMove,
    NamespaceMoved, RecallOutcome, RecallRequest, SearchOutcome, SearchRequest, SearchStats,
    ServerProject, SourcePage, SourcePageRequest, SourceRow, SummaryArchive, SummaryJob,
    TopicRequest, Totals, Undone,
};
use mm_mcp::json::Json;
use mm_search::{
    Deadline, SearchError, ServiceRequest, hidden_namespace_hint, run_search, service::rrf_weights,
};
use mm_store::actions::FoundEntity;
use mm_store::write::namespaces::Move;
use mm_store::{Filters, Store, StoreError};
use mm_watch::FileWatcher;
use serde_json::Value;

use crate::engine::{self, Engine, OpenError};
use crate::output;

mod settings;

/// `STALE_PROCESS_FIX`.
const STALE_PROCESS_FIX: &str = "restart this process after checking its configuration against \
    the stored embedding settings, which changed while it was running; a reset from this process \
    could delete existing vectors";

pub fn run(args: Vec<OsString>) -> ExitCode {
    mm_embed::warn::set_sink(|line| output::stderr(&format!("memtomem: {line}\n")));
    let env = Env::process();
    let config = configuration(&env);
    let roots = config.as_ref().map(|config| Roots {
        read_from: signature(&env),
        indexing: config.indexing.clone(),
    });
    let native = Native {
        roots: Mutex::new(roots.ok()),
        env,
        config,
        engine: RwLock::default(),
        store: OnceLock::new(),
        bound: OnceLock::new(),
        watcher: Mutex::default(),
        changing: Mutex::default(),
    };
    mm_mcp::entry::main(args, Arc::new(native))
}

/// The backend of one command, over the store it opened. Nothing runs beside it.
pub fn opened(engine: Engine) -> impl Backend {
    let roots = Roots {
        read_from: signature(&engine.env),
        indexing: engine.config.indexing.clone(),
    };
    Native {
        roots: Mutex::new(Some(roots)),
        env: engine.env.clone(),
        config: Ok(engine.config.clone()),
        store: OnceLock::from(engine.store.clone()),
        engine: RwLock::new(Some(Arc::new(engine))),
        bound: OnceLock::new(),
        watcher: Mutex::default(),
        changing: Mutex::default(),
    }
}

/// The configuration a server starts with. Unlike `mm`, it needs no file.
fn configuration(env: &Env) -> Result<Config, String> {
    if dotenv_has_settings(env) {
        return Err("~/.env has MEMTOMEM_ settings, which only the Python server reads".to_owned());
    }
    config::load(env, true)
        .config
        .map_err(|error| error.to_string())
}

/// The Python server applies the `MEMTOMEM_*` lines of the `.env` above its installed package,
/// which is the one in the home directory.
fn dotenv_has_settings(env: &Env) -> bool {
    let off = env
        .get("PYTHON_DOTENV_DISABLED")
        .and_then(|value| value.to_str())
        .is_some_and(|value| {
            ["1", "true", "t", "yes", "y"].contains(&py::casefold(value).as_str())
        });
    let file = expanduser_in(env, "~/.env".as_ref());
    let Some(bytes) = file
        .ok()
        .filter(|_| !off)
        .and_then(|p| std::fs::read(p).ok())
    else {
        return false;
    };
    String::from_utf8_lossy(&bytes)
        .to_ascii_uppercase()
        .contains("MEMTOMEM_")
}

/// The configuration files and when each was last changed (`current_signature`).
type Signature = Vec<(PathBuf, Option<SystemTime>)>;

fn signature(env: &Env) -> Signature {
    let changed = |path: &Path| std::fs::metadata(path).and_then(|m| m.modified()).ok();
    let Ok(file) = override_path(env) else {
        return Vec::new();
    };
    let fragments = file.with_file_name("config.d");
    let mut found: Vec<PathBuf> = std::fs::read_dir(&fragments)
        .into_iter()
        .flatten()
        .filter_map(|entry| Some(entry.ok()?.path()))
        .filter(|path| path.extension().is_some_and(|ext| ext == "json") && path.is_file())
        .collect();
    found.sort();
    [file, fragments]
        .into_iter()
        .chain(found)
        .map(|path| (path.clone(), changed(&path)))
        .collect()
}

/// The part of the configuration that follows its files while the server runs.
struct Roots {
    read_from: Signature,
    indexing: IndexingConfig,
}

struct Native {
    roots: Mutex<Option<Roots>>,
    env: Env,
    /// The configuration the server started with.
    config: Result<Config, String>,
    /// The open store under the settings that hold now.
    engine: RwLock<Option<Arc<Engine>>>,
    store: OnceLock<Arc<Store>>,
    /// `bound_project_root`: set once.
    bound: OnceLock<PathBuf>,
    watcher: Mutex<Watcher>,
    /// Held while a setting is changed.
    changing: Mutex<()>,
}

/// The work between calls.
#[derive(Default)]
enum Watcher {
    #[default]
    NotStarted,
    Runs(FileWatcher),
    /// Why it does not run.
    Refused(String),
}

fn log(line: &str) {
    output::stderr(&format!("memtomem: {line}\n"));
}

fn not_served<T>(why: impl ToString) -> Answer<T> {
    Err(Failure::NotServed(why.to_string()))
}

fn invalid(error: InvalidFilter) -> Failure {
    Failure::Known(error.0)
}

/// The Python server meets the same store and says itself what is wrong with it.
fn store_failure(error: StoreError) -> Failure {
    match error {
        StoreError::Raised(class, text) => LabelError::Raised(class, text).into(),
        other => Failure::NotServed(other.to_string()),
    }
}

fn search_failure(error: SearchError) -> Failure {
    match error {
        SearchError::Filter(_) | SearchError::Weight(_) | SearchError::Argument(_) => {
            Failure::Known(error.to_string())
        }
        SearchError::Deadline(message) => Failure::Retryable(message),
        SearchError::NeedsPython(why) => Failure::NotServed(why),
        SearchError::Store(error) => store_failure(error),
    }
}

impl Native {
    fn config(&self) -> Answer<Config> {
        if let Ok(engine) = self.engine() {
            return Ok(engine.config.clone());
        }
        self.config.clone().map_err(Failure::NotServed)
    }

    fn engine(&self) -> Answer<Arc<Engine>> {
        let engine = self.engine.read().unwrap_or_else(PoisonError::into_inner);
        engine
            .clone()
            .ok_or_else(|| Failure::NotServed("the store is not open".into()))
    }

    fn publish(&self, engine: Engine) {
        let _ = self.store.set(engine.store.clone());
        let mut held = self.engine.write().unwrap_or_else(PoisonError::into_inner);
        *held = Some(Arc::new(engine));
    }

    /// `reconcile_watched_roots`: the indexing section with the directories the files name now.
    /// Files that cannot be used leave the directories as they were.
    fn indexing(&self) -> Answer<IndexingConfig> {
        let mut roots = self.roots.lock().unwrap_or_else(PoisonError::into_inner);
        let Some(roots) = roots.as_mut() else {
            return not_served("the configuration cannot be used");
        };
        let now = signature(&self.env);
        let changed = now != roots.read_from;
        if changed {
            roots.read_from = now;
            let fresh = config::load(&self.env, false).config;
            if let Some(fresh) = fresh.ok().filter(|c| c.load_diagnostics.is_empty()) {
                let (live, fresh) = (&mut roots.indexing, &fresh.indexing);
                live.memory_dirs = fresh.memory_dirs.clone();
                live.project_memory_dirs = fresh.project_memory_dirs.clone();
                live.read_only_memory_dirs = fresh.read_only_memory_dirs.clone();
                live.retain_missing_dirs = fresh.retain_missing_dirs.clone();
                live.watcher_backend = fresh.watcher_backend.clone();
            }
        }
        let live = roots.indexing.clone();
        if changed && let Watcher::Runs(watcher) = &*self.watcher() {
            let mut sections = self.config()?.sections;
            sections.indexing = live.clone();
            if let Err(why) = watcher.reconfigure(&sections) {
                log(&format!("the watched directories stay as they were: {why}"));
            }
        }
        Ok(live)
    }

    fn watcher(&self) -> MutexGuard<'_, Watcher> {
        self.watcher.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Starts the work between calls. Python leaves it out too while the store's vectors belong
    /// to another model.
    fn watch(&self) {
        let started = self.engine().and_then(|engine| {
            if engine.store.embedding_mismatch().is_some() {
                return not_served("the store belongs to another embedding model");
            }
            let parts = self.index_parts()?;
            let watched = mm_watch::Parts {
                env: self.env.clone(),
                store: engine.store.clone(),
                embedder: parts.embedder.map(Arc::from),
                tokenizer: parts.tokenizer,
                cache: Box::new(mm_watch::NoCache),
                log: Box::new(log),
            };
            FileWatcher::start(watched, &parts.sections).map_err(Failure::NotServed)
        });
        *self.watcher() = match started {
            Ok(watcher) => Watcher::Runs(watcher),
            Err(Failure::NotServed(why)) => Watcher::Refused(why),
            Err(other) => Watcher::Refused(other.reply()),
        };
    }

    /// The bound project, or the one of the server's working directory.
    fn project(&self, scope: Option<&str>) -> Answer<Option<String>> {
        if let Some(bound) = self.bound_project() {
            return Ok(Some(bound));
        }
        let dirs = self.indexing()?.project_memory_dirs;
        let root = resolve_project_context_root(&self.env, &dirs, scope)
            .map_err(|error: CoreError| Failure::NotServed(error.to_string()))?;
        root.map(|root| root.into_os_string().into_string())
            .transpose()
            .or_else(|_| not_served("the project path is not Unicode"))
    }

    /// Runs `f` with what adds entries to the open store, and prints the warnings it leaves.
    fn with_adder<T>(
        &self,
        cancel: Option<&AtomicBool>,
        appended: Option<&AtomicBool>,
        f: impl FnOnce(&Adder, &mut Vec<String>) -> T,
    ) -> Answer<T> {
        let store = self.store()?;
        let parts = self.index_parts()?;
        let indexer = parts.indexer(&self.env, store)?;
        let adder = Adder {
            env: &self.env,
            config: &parts.sections,
            store,
            engine: &indexer,
            tokenizer: parts.tokenizer.as_deref(),
            sources: crate::add::sources(),
            cancel,
            bound: self.bound.get().map(PathBuf::as_path),
            appended,
        };
        let mut log = Vec::new();
        let done = f(&adder, &mut log);
        for line in &log {
            output::stderr(&format!("memtomem: {line}\n"));
        }
        Ok(done)
    }

    fn index_parts(&self) -> Answer<IndexParts> {
        let open = self.engine()?;
        let mut sections = open.config.sections.clone();
        sections.indexing = self.indexing()?;
        let policy = embedding_policy_fingerprint(&self.env, &sections.embedding);
        let policy = policy.map_err(|error| Failure::NotServed(error.to_string()))?;
        let embedder = if py::lower(&sections.embedding.provider) == "none" {
            None
        } else {
            let made = engine::document_embedder(&open.config, &policy);
            Some(made.map_err(Failure::NotServed)?)
        };
        let tokenizer = match sections.indexing.chunk_tokenizer_path.as_str() {
            "" => None,
            // The only one a configuration opened here can name.
            _ => Some(engine::e5_tokenizer().map_err(Failure::NotServed)?),
        };
        Ok(IndexParts {
            sections,
            embedder,
            tokenizer,
        })
    }
}

impl Backend for Native {
    fn store_path(&self) -> Option<PathBuf> {
        let path = &self.config.as_ref().ok()?.storage.sqlite_path;
        if path == ":memory:" || path.starts_with("file:") {
            return None;
        }
        resolve(&expanduser_in(&self.env, path.as_ref()).ok()?).ok()
    }

    fn open(&self) -> Answer<()> {
        if self.store.get().is_some() {
            return Ok(());
        }
        let opened = Engine::open(self.env.clone(), self.config()?);
        let engine = opened.map_err(|error| {
            Failure::NotServed(match error {
                OpenError::NotConfigured => "memtomem is not configured".into(),
                OpenError::NeedsPython(why) => why,
                OpenError::Core(error) => error.to_string(),
                OpenError::Store(error) => error.to_string(),
            })
        })?;
        engine
            .store
            .settle_source_keys()
            .map_err(|error| Failure::NotServed(error.to_string()))?;
        self.publish(engine);
        self.watch();
        self.engine()?.warm_up(log);
        Ok(())
    }

    fn opens_early(&self) -> bool {
        self.config.as_ref().is_ok_and(|c| c.warmup.enabled)
    }

    fn stop(&self) {
        let ended = std::mem::take(&mut *self.watcher());
        drop(ended);
    }

    fn undone(&self) -> Option<Vec<Undone>> {
        let config = self.config.as_ref().ok()?;
        let watcher = self.watcher();
        let gaps = match &*watcher {
            Watcher::Runs(watcher) => watcher.gaps(),
            _ => mm_watch::gaps(config, None),
        };
        let undone = gaps.into_iter().map(|gap| Undone {
            kind: gap.kind,
            detail: match &*watcher {
                Watcher::Refused(why) if gap.kind == "native_no_watcher" => {
                    format!("{} ({why})", gap.detail)
                }
                _ => gap.detail,
            },
            fix: gap.fix,
        });
        Some(undone.collect())
    }

    fn open_path(&self) -> Option<PathBuf> {
        self.store.get().map(|store| store.path().into())
    }

    fn duties(&self) -> Duties {
        let Ok(config) = &self.config else {
            return Duties::default();
        };
        Duties {
            consolidation: config.consolidation_schedule.enabled,
            policy: config.policy.enabled,
            health_watchdog: config.health_watchdog.enabled,
            scheduler: config.scheduler.enabled,
            webhook: config.webhook.enabled && !config.webhook.url.is_empty(),
            warmup: false,
        }
    }

    fn store(&self) -> Answer<&Store> {
        match self.store.get() {
            Some(store) => Ok(store),
            None => not_served("the store is not open"),
        }
    }

    fn check_directory(&self, value: &str, name: &str) -> Answer<()> {
        directory_argument(value, name).map(drop)
    }

    fn boundary(&self) -> Answer<Option<String>> {
        self.project(None)
    }

    fn expand(&self, source: &str, id: &str, window: i64) -> Answer<Option<ContextInfo>> {
        let engine = self.engine()?;
        let hidden = &engine.config.search.system_namespace_prefixes;
        let project = self.project(None)?;
        let project = project.as_deref();
        mm_search::neighbors(&engine.store, (source, id), window, hidden, project)
            .map_err(|error| Failure::NotServed(error.to_string()))
    }

    fn settings(&self) -> Answer<Val> {
        let mut shown = self.engine()?.config.dumped.clone();
        let live = self.indexing()?;
        let Val::Dict(sections) = &mut shown else {
            return Ok(shown);
        };
        let indexing = sections.iter_mut().find(|(name, _)| name == "indexing");
        if let Some((_, Val::Dict(fields))) = indexing {
            let paths = |dirs: &[String]| Val::List(dirs.iter().cloned().map(Val::Path).collect());
            for (name, value) in [
                ("memory_dirs", paths(&live.memory_dirs)),
                ("project_memory_dirs", paths(&live.project_memory_dirs)),
                ("read_only_memory_dirs", paths(&live.read_only_memory_dirs)),
                ("retain_missing_dirs", paths(&live.retain_missing_dirs)),
                ("watcher_backend", Val::Str(live.watcher_backend)),
            ] {
                pyjson::set(fields, name, value);
            }
        }
        Ok(shown)
    }

    fn set_config(&self, key: &str, value: &Val, persist: bool) -> Answer<String> {
        self.change_setting(key, value, persist)
    }

    fn runtime_profile(&self) -> Answer<Json> {
        let fresh = config::load_to_show(&self.env).config;
        Ok(fresh.map_or_else(
            |_| {
                Json::dict([
                    ("schema_version", Json::Int(1)),
                    ("config_state", Json::str("error")),
                ])
            },
            |config| crate::status::profile(&config),
        ))
    }

    fn guard_label(&self, text: &str, surface: &str) -> Answer<()> {
        let verdict = enforce_write_guard(text, surface, false, "user", false, &[]);
        if verdict.hits.is_empty() {
            return Ok(());
        }
        let hint = if exemption_covers(&verdict.hits) {
            ". Every match is a credential label before ':' or '=' (such as 'password:' or \
             'api_key='); spaces before the ':' or '=' and a label inside a longer word match too. \
             Reword it, for example 'password rotation' instead of 'password: rotation'. A real \
             credential does not belong in a description."
        } else {
            ""
        };
        Err(Failure::Known(format!(
            "Namespace description matches {} privacy pattern(s); not saved{hint}",
            verdict.hits.len()
        )))
    }

    fn importance_weights(&self) -> Answer<[f64; 4]> {
        Ok(match self.config()?.importance.weights.as_slice() {
            [a, b, c, d, ..] => [*a, *b, *c, *d],
            _ => [0.3, 0.2, 0.3, 0.2],
        })
    }

    fn bound_project(&self) -> Option<String> {
        let bound = self.bound.get()?;
        Some(bound.to_string_lossy().into_owned())
    }

    fn bind_project(&self, directory: &str) -> Answer<String> {
        const READABLE: &str = "the .git directory of every registered project, and each linked \
            worktree it lists with the .git file in it, readable to memtomem and try again.";
        const KEEP_ONE: &str =
            "Keep one of those projects in indexing.project_memory_dirs and try again.";
        let here = directory_argument(directory, "project_root")?;
        unicode(&here)?;
        let dirs = self.indexing()?.project_memory_dirs;
        let ambiguous = |error: &CoreError| error.to_string() == WORKTREE_OWNER_AMBIGUOUS;
        let unknown =
            |error: &CoreError| ambiguous(error) || error.to_string() == WORKTREES_UNREADABLE;
        let failed = |error: CoreError| Failure::NotServed(error.to_string());
        let find = |anchor| {
            let lookup = Lookup {
                anchor,
                strict_worktrees: true,
                ..Lookup::default()
            };
            resolve_project_context_from_dirs(&self.env, &dirs, lookup)
        };
        let shown = |path: &Path| one_line(path.to_string_lossy().into_owned());
        let through = |root: &Path| match linked_worktree_owner(&here, &[root]) {
            Ok(Some((owner, top))) if owner == root && top == here && here != root => {
                format!("\nLinked worktree: {}", here.display())
            }
            _ => String::new(),
        };
        let bound = self.bound.get();
        let inside = bound.is_some_and(|bound| here.starts_with(bound));
        let root = match find(Some(&here)) {
            Ok(root) => root,
            Err(error) if unknown(&error) && inside => None,
            Err(error) if ambiguous(&error) => {
                return Ok(format!(
                    "Error: two registered projects list the same git worktree, so which of them \
                     {directory} belongs to is unknown, and nothing was bound. {KEEP_ONE}"
                ));
            }
            Err(error) if unknown(&error) => {
                return Ok(format!(
                    "Error: a registered project's list of git worktrees could not be read, so \
                     {directory} may be one of that project's worktrees, and nothing was bound. \
                     Make {READABLE}"
                ));
            }
            Err(error) => return Err(failed(error)),
        };
        if let Some(bound) = bound {
            let above = root.as_ref().is_none_or(|root| bound.starts_with(root));
            if root.as_ref() == Some(bound) || (inside && above) {
                return Ok(format!(
                    "Project root already bound: {}{}",
                    shown(bound)?,
                    through(bound)
                ));
            }
            return Ok(format!(
                "Error: this server is already bound to {}; restart the server to bind {} instead.",
                shown(bound)?,
                shown(root.as_deref().unwrap_or(&here))?
            ));
        }
        let Some(root) = root else {
            return Ok(format!(
                "Error: no registered project tier covers {}. Register one with mm mem init \
                 --scope project_local, run in the repository's main checkout, not in a linked \
                 git worktree.",
                here.display()
            ));
        };
        unicode(&root)?;
        match find(None) {
            Ok(Some(own)) if own != root => {
                return Ok(format!(
                    "Error: this server's working directory is already in project {}; start the \
                     server outside it to bind {}.",
                    shown(&own)?,
                    shown(&root)?
                ));
            }
            Ok(_) => {}
            Err(error) if ambiguous(&error) => {
                return Ok(format!(
                    "Error: two registered projects list the same git worktree, so which of them \
                     this server's working directory belongs to is unknown, and {} was not bound. \
                     {KEEP_ONE}",
                    shown(&root)?
                ));
            }
            Err(error) if unknown(&error) => {
                return Ok(format!(
                    "Error: a registered project's list of git worktrees could not be read, so \
                     this server's working directory may be one of that project's worktrees, and \
                     {} was not bound. Make {READABLE}",
                    shown(&root)?
                ));
            }
            Err(error) => return Err(failed(error)),
        }
        let reply = format!(
            "Bound project root: {}{}\nProject-scoped memory now resolves against it for the \
             rest of this server process.",
            shown(&root)?,
            through(&root)
        );
        // Binds come one after the other, from the thread that reads requests.
        let _ = self.bound.set(root);
        Ok(reply)
    }

    fn auto_summary(&self) -> Answer<&'static str> {
        let config = self.config()?;
        if !config.session_summary.auto {
            Ok("disabled")
        } else if config.llm.enabled {
            not_served("the configured LLM writes the summary of a session")
        } else {
            Ok("no llm")
        }
    }

    fn guard_summary(&self, job: &SummaryJob) -> Answer<GuardedSummary> {
        if !cfg!(unix) {
            return not_served("a session summary cannot be filed on this system yet");
        }
        let summary = Summary {
            session: job.session,
            agent: job.agent,
            text: job.summary,
            events: job.events,
        };
        let force = job.force_unsafe;
        let (blocked, archive) = self.with_adder(None, None, |adder, log| {
            adder.guard_summary(&summary, force, log)
        })?;
        Ok(GuardedSummary {
            blocked,
            archive: archive.map(|archive| SummaryArchive {
                content: archive.content,
                target: archive.target,
                namespace: archive.namespace,
            }),
        })
    }

    fn write_summary(&self, archive: &SummaryArchive, force: bool) -> Answer<Option<i64>> {
        let archive = Archive {
            content: archive.content.clone(),
            target: archive.target.clone(),
            namespace: archive.namespace.clone(),
        };
        let written = self.with_adder(None, None, |adder, log| {
            adder.write_summary(&archive, force, log)
        })?;
        let chunks = written.map_err(|why| Failure::Internal("Exception".into(), why))?;
        Ok(chunks.map(count))
    }

    fn search(&self, request: &SearchRequest, cancel: &Cancel) -> Answer<SearchOutcome> {
        let engine = self.engine()?;
        let scope = validate_scope_vocabulary(request.scope.as_deref()).map_err(invalid)?;
        let deadline = match request.deadline_ms.map(u64::try_from) {
            None => None,
            Some(Ok(budget)) => Some(Deadline::from_ms(budget)),
            Some(Err(_)) => return not_served("deadline_ms is negative"),
        };
        let found = run_search(
            &engine.pipeline(),
            &ServiceRequest {
                query: request.query.clone(),
                top_k: i64::try_from(request.top_k).unwrap_or(i64::MAX),
                source_filter: request.source_filter.clone(),
                tag_filter: request.tag_filter.clone(),
                namespace: request.namespace.clone(),
                current_namespace: request.current_namespace.clone(),
                as_of: request.as_of.clone(),
                bm25_weight: request.bm25_weight,
                dense_weight: request.dense_weight,
                context_window: request.context_window,
                scope: scope.map(str::to_owned),
                rerank: request.rerank,
                record: request.record,
                project_root: self.project(scope)?,
                origin: "mcp".into(),
                deadline,
            },
        );
        if let Some(why) = engine.refused() {
            return not_served(why);
        }
        let found = found.map_err(search_failure)?;
        if cancel.is_set() {
            return not_served("the request was cancelled");
        }
        let (search, hints) = (found.search, found.hints);
        for line in search.log.iter().chain(
            &search
                .writes
                .settle(&engine.store, crate::search::WRITE_WAIT),
        ) {
            output::stderr(&format!("memtomem: {line}\n"));
        }
        let stats = search.stats;
        Ok(SearchOutcome {
            results: search.results,
            stats: SearchStats {
                bm25_candidates: stats.bm25_candidates,
                dense_candidates: stats.dense_candidates,
                fused_total: stats.fused_total,
                final_total: stats.final_total,
                bm25_error: stats.bm25_error,
                dense_error: stats.dense_error,
                score_scale: stats.score_scale.map(str::to_owned),
                reranker_model: stats.reranker_model,
                query_run_id: stats.query_run_id,
                dense_suppressed_mismatch: stats.dense_suppressed_mismatch,
            },
            hints,
        })
    }

    fn topic(&self, request: &TopicRequest) -> Answer<Vec<SearchResult>> {
        let engine = self.engine()?;
        let scope = validate_scope_vocabulary(request.scope.as_deref()).map_err(invalid)?;
        let bound = |at: &Option<String>| at.as_deref().and_then(parse_iso);
        let found = engine.pipeline().search(&mm_search::SearchRequest {
            query: request.topic.clone(),
            top_k: Some(request.top_k),
            namespace: request.namespace.clone().into(),
            scope: scope.map(str::to_owned).into(),
            project_root: self.project(scope)?,
            created_from: bound(&request.since),
            created_before: bound(&request.until),
            ..Default::default()
        });
        if let Some(why) = engine.refused() {
            return not_served(why);
        }
        let found = found.map_err(search_failure)?;
        let late = found
            .writes
            .settle(&engine.store, crate::search::WRITE_WAIT);
        for line in found.log.iter().chain(&late) {
            log(line);
        }
        Ok(found.results)
    }

    fn check_search(&self, request: &SearchRequest) -> Answer<()> {
        parse_as_of_bound(request.as_of.as_deref()).map_err(invalid)?;
        rrf_weights(request.bm25_weight, request.dense_weight)
            .map_err(|error| Failure::Known(error.to_string()))?;
        NamespaceFilter::parse(request.namespace.as_deref(), &[]).map_err(invalid)?;
        self.check_scope(request.scope.as_deref())
    }

    fn recall(&self, request: &RecallRequest) -> Answer<RecallOutcome> {
        let engine = self.engine()?;
        let hidden = &engine.config.search.system_namespace_prefixes;
        let scope = validate_scope_vocabulary(request.scope.as_deref()).map_err(invalid)?;
        let scopes = ScopeFilter::parse(scope).map_err(invalid)?;
        let namespace = request.namespace.as_deref();
        let namespaces = NamespaceFilter::parse(namespace, hidden).map_err(invalid)?;
        let project = self.project(scope)?;
        let dates = SearchMetadataFilter {
            created_from: request.since.clone(),
            created_before: request.until.clone(),
            ..Default::default()
        };
        let filters = Filters {
            namespace: namespaces.as_ref(),
            scope: scopes.as_ref(),
            project_root: project.as_deref(),
            metadata: Some(&dates),
            source_filter: request.source_filter.as_deref(),
        };
        let limit = i64::try_from(request.limit).unwrap_or(i64::MAX);
        let chunks = engine
            .store
            .recall_chunks(&filters, request.tag_filter.as_deref(), None, limit)
            .map_err(store_failure)?;
        let mut hidden_hint = None;
        if namespace.is_none_or(|name| name == NON_SYSTEM_NAMESPACES) {
            let (total, by_prefix) = engine
                .store
                .count_hidden(hidden, scopes.as_ref(), project.as_deref())
                .map_err(store_failure)?;
            if total > 0 {
                let noun = if total == 1 { "memory" } else { "memories" };
                hidden_hint = Some(hidden_namespace_hint(total, &by_prefix, noun));
            }
        }
        Ok(RecallOutcome {
            chunks,
            hidden_hint,
        })
    }

    fn check_filters(&self, namespace: Option<&str>, scope: Option<&str>) -> Answer<()> {
        NamespaceFilter::parse(namespace, &[]).map_err(invalid)?;
        self.check_scope(scope)
    }

    fn entities(&self, request: &EntityRequest) -> Answer<Vec<FoundEntity>> {
        let engine = self.engine()?;
        let hidden = &engine.config.search.system_namespace_prefixes;
        let scope = validate_scope_vocabulary(request.scope.as_deref()).map_err(invalid)?;
        let scopes = ScopeFilter::parse(scope).map_err(invalid)?;
        let namespace = NamespaceFilter::parse(request.namespace.as_deref(), hidden);
        let namespace = namespace.map_err(invalid)?;
        let project = self.project(scope)?;
        let filters = Filters {
            namespace: namespace.as_ref(),
            scope: scopes.as_ref(),
            project_root: project.as_deref(),
            metadata: None,
            source_filter: None,
        };
        engine
            .store
            .search_entities(
                request.kind.as_deref(),
                request.value.as_deref(),
                &filters,
                request.limit,
            )
            .map_err(store_failure)
    }

    fn check_scope(&self, scope: Option<&str>) -> Answer<()> {
        let scope = validate_scope_vocabulary(scope).map_err(invalid)?;
        ScopeFilter::parse(scope).map_err(invalid)?;
        Ok(())
    }

    fn source_page(&self, request: &SourcePageRequest) -> Answer<SourcePage> {
        let engine = self.engine()?;
        let hidden: &[String] = if request.hide_system {
            &engine.config.search.system_namespace_prefixes
        } else {
            &[]
        };
        let (rows, next) = engine
            .store
            .source_files_page(
                request.after.as_deref(),
                request.limit,
                request.source_filter.as_deref(),
                request.namespace.as_deref(),
                hidden,
            )
            .map_err(store_failure)?;
        let rows = rows.into_iter().map(|row| SourceRow {
            path: mm_core::paths::py_path(&row.path),
            chunks: row.chunks,
            updated: row.updated,
            namespaces: row.namespaces,
            avg_tokens: row.avg_tokens,
        });
        Ok(SourcePage {
            rows: rows.collect(),
            next,
        })
    }

    fn read_chunk(&self, id: &str) -> Answer<Option<Chunk>> {
        let project = self.project(None)?;
        self.engine()?
            .store
            .visible_chunk(id, project.as_deref())
            .map_err(store_failure)
    }

    fn totals(&self) -> Answer<Totals> {
        let engine = self.engine()?;
        let (chunks, sources) = engine.store.totals().map_err(store_failure)?;
        Ok(Totals {
            chunks,
            sources,
            backend: engine.config.storage.backend.clone(),
        })
    }

    fn mismatch(&self) -> Answer<Option<Mismatch>> {
        let Some(found) = self.engine()?.store.embedding_mismatch() else {
            return Ok(None);
        };
        let side = |name: &str| {
            let side = &found[name];
            let text = |key: &str| side[key].as_str().unwrap_or_default().to_owned();
            Embedding {
                provider: text("provider"),
                model: text("model"),
                dimension: side["dimension"].as_i64().unwrap_or(0),
            }
        };
        let configured = side("configured");
        let changed_while_open = found
            .get("changed_while_open")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let config_fix = if changed_while_open {
            Some(STALE_PROCESS_FIX.to_owned())
        } else {
            identity_config_fix(&configured)
        };
        Ok(Some(Mismatch {
            stored: side("stored"),
            configured,
            changed_while_open,
            config_fix,
        }))
    }

    fn status(&self) -> Answer<Json> {
        let fix = self.mismatch()?.and_then(|found| found.config_fix);
        let bound = self.bound.get().map(PathBuf::as_path);
        crate::status::report(&*self.engine()?, &self.indexing()?, bound, fix)
    }

    fn directory_project(&self, directory: &str) -> Answer<DirectoryProject> {
        let here = directory_argument(directory, "project_dir")?;
        let dirs = self.indexing()?.project_memory_dirs;
        let lookup = Lookup {
            anchor: Some(&here),
            strict_worktrees: true,
            ..Lookup::default()
        };
        let unknown = |error: CoreError| Failure::NotServed(error.to_string());
        let root = resolve_project_context_from_dirs(&self.env, &dirs, lookup).map_err(unknown)?;
        let directory = here.to_string_lossy().into_owned();
        let Some(root) = root else {
            return Ok(DirectoryProject {
                directory,
                project: FoundProject::None,
            });
        };
        let relation = if root == here {
            "root"
        } else {
            match linked_worktree_owner(&here, &[&root]) {
                Ok(Some((_, top))) if top == here => "linked_worktree",
                Ok(_) => "inside",
                Err(_) => return not_served("the project's worktrees cannot be read"),
            }
        };
        let server = match self.project(Some("project_local"))? {
            None => ServerProject::None,
            Some(own) if Path::new(&own) == root => ServerProject::Same,
            Some(own) => ServerProject::Different(one_line(own)?),
        };
        let name = root.file_name().unwrap_or_default().to_string_lossy();
        Ok(DirectoryProject {
            directory,
            project: FoundProject::Root {
                slug: project_slug(&name),
                relation: relation.to_owned(),
                server,
                root: one_line(root.to_string_lossy().into_owned())?,
            },
        })
    }

    fn namespaces(&self) -> Answer<Vec<(String, i64)>> {
        let store = self.store()?;
        store.list_listed_namespaces().map_err(store_failure)
    }

    fn tags(&self) -> Answer<Vec<(Val, i64)>> {
        let project = self.project(None)?;
        self.engine()?
            .store
            .tag_counts(None, project.as_deref(), None)
            .map_err(store_failure)
    }

    fn index(&self, request: &IndexRequest, _: &Cancel) -> Answer<IndexOutcome> {
        if request.auto_tag {
            return not_served("auto_tag is not in the native server yet");
        }
        let failed = |error: CoreError| Failure::NotServed(error.to_string());
        let run_failed = |error: EngineError| Failure::NotServed(error.to_string());
        let parts = self.index_parts()?;
        let sections = &parts.sections;
        let indexer = parts.indexer(&self.env, self.store()?)?;
        let path = expanduser_in(&self.env, request.path.as_ref()).and_then(|p| resolve(&p));
        let path = path.map_err(failed)?;
        // Asked before the run: two programs must not share one.
        let foreign = indexer.needs_python(&path, request.recursive);
        if let Some((file, why)) = foreign.map_err(run_failed)? {
            return not_served(format!("{}: {why}", file.display()));
        }
        let run = RunOptions {
            no_recursive: !request.recursive,
            request: Request {
                explicit: request.namespace.clone(),
                new_source: request
                    .session_namespace
                    .clone()
                    .filter(|_| request.namespace.is_none()),
                force: request.force,
                ..Request::default()
            },
            ..RunOptions::default()
        };
        let stats = indexer
            .index_path(&path, &run, &mut |_| {})
            .map_err(run_failed)?;
        for line in &stats.warnings {
            output::stderr(&format!("memtomem: {line}\n"));
        }
        let roots = [
            &sections.indexing.memory_dirs,
            &sections.indexing.project_memory_dirs,
        ];
        let within_memory_dirs = roots.into_iter().flatten().any(|root| {
            let root = expanduser_in(&self.env, root.as_ref()).and_then(|root| resolve(&root));
            root.is_ok_and(|root| path.starts_with(root))
        });
        Ok(IndexOutcome {
            target: path.to_string_lossy().into_owned(),
            within_memory_dirs,
            stats: IndexStats {
                total_files: count(stats.total_files),
                total_chunks: count(stats.total_chunks),
                indexed_chunks: count(stats.indexed_chunks),
                skipped_chunks: count(stats.skipped_chunks),
                deleted_chunks: count(stats.deleted_chunks),
                duration_ms: stats.duration_ms,
                errors: stats.errors,
                retryable_errors: stats.retryable_errors,
                blocked_files: count(stats.blocked_paths.len()),
                blocked_paths: stats.blocked_paths,
                blocked_project_shared_files: count(stats.blocked_project_shared),
                namespaces_preserved_against_rules: count(stats.namespaces.preserved_against_rules),
                namespaces_restored_from_name: count(stats.namespaces.restored_from_name),
                day_file_names_undecoded: count(stats.namespaces.undecoded_names),
                chunks_missing_vectors: count(stats.chunks_missing_vectors),
                exempted_files: count(stats.exempted_paths.len()),
                exempted_paths: stats.exempted_paths,
            },
            auto_tagged: None,
            new_chunk_ids: stats.new_chunk_ids,
            contexts: stats.write_contexts,
        })
    }

    fn add(
        &self,
        request: &AddRequest,
        cancel: &Cancel,
        appended: &AtomicBool,
    ) -> Answer<AddOutcome> {
        let request = add::AddRequest {
            content: request.content.clone(),
            title: request.title.clone(),
            tags: request.tags.clone().unwrap_or_default(),
            file: request.file.clone(),
            namespace: request.namespace.clone(),
            template: request.template.clone(),
            force_unsafe: request.force_unsafe,
            scope: request.scope.clone(),
            confirm_project_shared: request.confirm_project_shared,
            idempotency_key: request.idempotency_key.clone(),
            allow_namespace_mix: request.allow_namespace_mix,
        };
        let done = self.with_adder(Some(cancel.flag()), Some(appended), |adder, log| {
            adder.add(&request, log)
        })?;
        match done {
            Ok(add::Outcome::Added(added)) => Ok(AddOutcome::Added(Added {
                target: added.target,
                namespace: added.namespace,
                indexed_chunks: count(added.indexed_chunks),
                indexed: added.indexed,
                entry_chunks: added.entry_chunk_ids.len(),
                attribution: match added.attribution {
                    mm_index::engine::Attribution::Exact => Attribution::Exact,
                    mm_index::engine::Attribution::Merged => Attribution::Merged,
                    mm_index::engine::Attribution::Unverified => Attribution::Unverified,
                },
                recorded_ids: match added.attribution {
                    mm_index::engine::Attribution::Unverified => added.new_chunk_ids,
                    _ => added.entry_chunk_ids,
                },
                contexts: added.contexts,
                imprecise: added.imprecise,
                notices: added.notices,
                similar: added.similar,
            })),
            Ok(add::Outcome::Refused(text)) => Ok(AddOutcome::Refused(text)),
            Ok(add::Outcome::Replayed(stored)) => Ok(AddOutcome::Replayed(stored)),
            Err(failed) => failed_write(failed),
        }
    }

    fn change(&self, change: &Change, cancel: &Cancel, touched: &AtomicBool) -> Answer<String> {
        let done = self.with_adder(
            Some(cancel.flag()),
            Some(touched),
            |adder, log| match change {
                Change::Edit {
                    id,
                    shown,
                    content,
                    base_hash,
                    force_unsafe,
                    confirm_project_shared,
                } => {
                    let edit = rewrite::Edit {
                        content,
                        base_hash: base_hash.as_deref(),
                        force_unsafe: *force_unsafe,
                    };
                    adder.edit(id, shown, &edit, *confirm_project_shared, log)
                }
                Change::DeleteChunk {
                    id,
                    shown,
                    confirm_project_shared,
                } => adder.delete_chunk(id, shown, *confirm_project_shared, log),
                Change::DeleteSource {
                    path,
                    confirm_project_shared,
                } => adder.delete_source(path, *confirm_project_shared, log),
                Change::DeleteNamespace {
                    namespace,
                    confirm_project_shared,
                } => adder.delete_namespace(namespace, *confirm_project_shared, log),
            },
        )?;
        done.or_else(failed_write)
    }

    fn move_namespace(
        &self,
        what: &NamespaceMove,
        merge: bool,
    ) -> Answer<Result<NamespaceMoved, String>> {
        let store = self.store()?;
        let parts = self.index_parts()?;
        let indexer = parts.indexer(&self.env, store)?;
        let what = match what {
            NamespaceMove::Rename { old, new } => Move::Rename { old, new },
            NamespaceMove::Assign {
                to,
                source_filter,
                from,
            } => Move::Assign {
                to,
                source_filter: source_filter.as_deref(),
                from: from.as_deref(),
            },
        };
        match indexer.move_namespace(&what, merge) {
            Ok(moved) => Ok(Ok(NamespaceMoved {
                chunks: moved.chunks,
                duplicates: moved.duplicates,
                metadata_renamed: moved.metadata_renamed,
                merged: moved.merged,
            })),
            Err(Refused::Conflict {
                text,
                mergeable: true,
            }) => Ok(Err(text)),
            Err(Refused::Conflict { text, .. } | Refused::Storage(text)) => {
                Err(Failure::Known(text))
            }
            Err(Refused::Busy(text)) => Err(Failure::Retryable(text)),
            Err(Refused::NeedsPython(why)) => not_served(why),
        }
    }

    fn batch_add(
        &self,
        request: &BatchRequest,
        cancel: &Cancel,
        appended: &AtomicBool,
    ) -> Answer<BatchOutcome> {
        let items = request.items.iter().map(|item| add::Item {
            title: item.title.clone(),
            content: item.content.clone(),
            tags: item.tags.clone(),
        });
        let request = add::BatchRequest {
            items: items.collect(),
            file: request.file.clone(),
            namespace: request.namespace.clone(),
            force_unsafe: request.force_unsafe,
            scope: request.scope.clone(),
            confirm_project_shared: request.confirm_project_shared,
            idempotency_key: request.idempotency_key.clone(),
            allow_namespace_mix: request.allow_namespace_mix,
        };
        let done = self.with_adder(Some(cancel.flag()), Some(appended), |adder, log| {
            adder.add_batch(&request, log)
        })?;
        match done {
            Ok(add::Outcome::Added(added)) => Ok(BatchOutcome::Added(BatchAdded {
                reply: added.base_reply(),
                wrote: added.batch.is_some_and(|(_, written)| written > 0),
                recorded_ids: match added.attribution {
                    mm_index::engine::Attribution::Unverified => added.new_chunk_ids,
                    _ => added.entry_chunk_ids,
                },
                contexts: added.contexts,
                imprecise: added.imprecise,
            })),
            Ok(add::Outcome::Refused(text)) => Ok(BatchOutcome::Refused(text)),
            Ok(add::Outcome::Replayed(stored)) => Ok(BatchOutcome::Replayed(stored)),
            Err(failed) => failed_write(failed),
        }
    }
}

/// A write without an answer.
fn failed_write<T>(failed: add::Failed) -> Answer<T> {
    match failed {
        add::Failed::NeedsPython(why) => not_served(why),
        // The file may hold the write, so this call must not reach the Python server.
        add::Failed::Raised { class, message } => Err(raised(class, message)),
        add::Failed::Cancelled => Err(Failure::Retryable("the request was cancelled".into())),
    }
}

/// What an index run of this server works with.
struct IndexParts {
    sections: Sections,
    embedder: Option<Box<dyn Embedder>>,
    tokenizer: Option<PathBuf>,
}

impl IndexParts {
    fn indexer<'a>(
        &'a self,
        env: &'a Env,
        store: &'a Store,
    ) -> Answer<mm_index::engine::Engine<'a>> {
        mm_index::engine::Engine::new(
            env,
            EngineOptions::from_config(&self.sections),
            store,
            self.embedder.as_deref(),
            self.tokenizer.as_deref(),
        )
        .map_err(|error: EngineError| Failure::NotServed(error.to_string()))
    }
}

fn count(n: usize) -> i64 {
    i64::try_from(n).unwrap_or(i64::MAX)
}

/// `error_handler.public_error_reply` for an exception of the write path, by its class.
fn raised(class: String, message: String) -> Failure {
    match class.as_str() {
        "RetryableError"
        | "NamespaceMutationBusyError"
        | "NamespaceResolutionError"
        | "RetryableEmbeddingError"
        | "SourceRelinkedError" => Failure::Retryable(message),
        "PermanentError" | "NamespaceMutationLockError" => Failure::Permanent(message),
        "ValueError"
        | "StorageError"
        | "EmbeddingDimensionMismatchError"
        | "EmbeddingPolicyChangedError"
        | "EmbeddingError"
        | "IndexingError"
        | "NamespaceMixedUnderForceError"
        | "ChunkingError"
        | "ConfigError"
        | "ProjectContextUnresolved"
        | "ProjectWorktreesUnreadable"
        | "ProjectDirUnavailable"
        | "KeyError"
        | "FileNotFoundError"
        | "TypeError"
        | "ConnectionError"
        | "TimeoutError"
        | "PermissionError" => Failure::Known(message),
        _ => Failure::Internal(class, message),
    }
}

/// `has_control_character`: categories Cc, Zl and Zp.
fn has_control_character(text: &str) -> bool {
    text.contains(|c: char| c.is_control() || matches!(c, '\u{2028}' | '\u{2029}'))
}

/// A path that cannot be a store's or a reply's text is Python's to name.
fn unicode(path: &Path) -> Answer<()> {
    match path.to_str() {
        Some(_) => Ok(()),
        None => not_served("the project path is not Unicode"),
    }
}

/// `one_line_path`, but for a path that Python would have to escape.
fn one_line(path: String) -> Answer<String> {
    if has_control_character(&path) {
        return not_served("a project path has a control character");
    }
    Ok(path)
}

/// `resolve_directory_argument`.
fn directory_argument(value: &str, name: &str) -> Answer<PathBuf> {
    let refuse = |what: String| Err(Failure::Known(format!("{name} {what}")));
    if py::strip(value).is_empty() {
        return refuse("must be a non-empty absolute path.".into());
    }
    if has_control_character(value) {
        return refuse("has a line break or another control character in it.".into());
    }
    if !Path::new(value).is_absolute() {
        return refuse(format!(
            "must be an absolute path, got {}.",
            py::repr_str(value)
        ));
    }
    let Ok(resolved) = realpath(Path::new(value), true) else {
        return refuse(format!("does not exist: {value}"));
    };
    if has_control_character(&resolved.to_string_lossy()) {
        return refuse("leads to a path with a control character in it.".into());
    }
    if !resolved.is_dir() {
        return refuse(format!("is not a directory: {value}"));
    }
    Ok(resolved)
}

/// `project_slug`.
fn project_slug(name: &str) -> Option<String> {
    let mut slug = String::new();
    for c in name.chars() {
        if c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-') {
            slug.push(c);
        } else if !slug.ends_with('\0') {
            slug.push('\0');
        }
    }
    let slug = slug.replace('\0', "-");
    let slug = slug.trim_start_matches('-');
    (!matches!(slug, "" | "." | "..")).then(|| slug.to_owned())
}

/// `identity_config_fix`.
fn identity_config_fix(identity: &Embedding) -> Option<String> {
    let provider = py::strip(&identity.provider);
    let complete = !provider.is_empty()
        && (py::lower(&identity.provider) == "none" || !py::strip(&identity.model).is_empty());
    if complete {
        return None;
    }
    let key = if provider.is_empty() {
        "embedding.provider"
    } else {
        "embedding.model"
    };
    Some(format!(
        "set {key} in your configuration, then restart any running MCP server and `mm web`"
    ))
}
