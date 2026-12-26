//! `memtomem-server` and `mm serve-stdio`: mm-mcp over the native store and search.
//!
//! What this program cannot do exactly as the Python server does is answered with
//! [`Failure::NotServed`], and mm-mcp then asks the Python server.

use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::sync::{Arc, Mutex, OnceLock, PoisonError};
use std::time::SystemTime;

use mm_core::config::embedding_policy_fingerprint;
use mm_core::config::{self, Config, IndexingConfig, override_path};
use mm_core::error::CoreError;
use mm_core::filter::{
    InvalidFilter, NON_SYSTEM_NAMESPACES, NamespaceFilter, ScopeFilter, SearchMetadataFilter,
    parse_as_of_bound, validate_scope_vocabulary,
};
use mm_core::model::Chunk;
use mm_core::paths::{Env, expanduser_in, realpath, resolve};
use mm_core::project_context::{
    Lookup, linked_worktree_owner, resolve_project_context_from_dirs, resolve_project_context_root,
};
use mm_core::py;
use mm_index::engine::namespace::{Request, is_writable};
use mm_index::engine::{EngineError, EngineOptions, RunOptions};
use mm_mcp::backend::{
    AddOutcome, AddRequest, Answer, Backend, Cancel, DirectoryProject, Duties, Embedding, Failure,
    FoundProject, IndexOutcome, IndexRequest, IndexStats, Mismatch, RecallOutcome, RecallRequest,
    SearchOutcome, SearchRequest, SearchStats, ServerProject, SourcePage, SourcePageRequest,
    SourceRow, Totals,
};
use mm_mcp::json::Json;
use mm_search::{
    Deadline, SearchError, ServiceRequest, hidden_namespace_hint, run_search, service::rrf_weights,
};
use mm_store::{Filters, StoreError};
use serde_json::Value;

use crate::engine::{self, Engine, OpenError};
use crate::output;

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
        engine: OnceLock::new(),
    };
    mm_mcp::entry::main(args, Arc::new(native))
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
    config: Result<Config, String>,
    engine: OnceLock<Engine>,
}

fn not_served<T>(why: impl ToString) -> Answer<T> {
    Err(Failure::NotServed(why.to_string()))
}

fn invalid(error: InvalidFilter) -> Failure {
    Failure::Known(error.0)
}

/// The Python server meets the same store and says itself what is wrong with it.
fn store_failure(error: StoreError) -> Failure {
    Failure::NotServed(error.to_string())
}

impl Native {
    fn config(&self) -> Answer<&Config> {
        self.config
            .as_ref()
            .map_err(|why| Failure::NotServed(why.clone()))
    }

    fn engine(&self) -> Answer<&Engine> {
        match self.engine.get() {
            Some(engine) => Ok(engine),
            None => not_served("the store is not open"),
        }
    }

    /// `reconcile_watched_roots`: the indexing section with the directories the files name now.
    /// Files that cannot be used leave the directories as they were.
    fn indexing(&self) -> Answer<IndexingConfig> {
        let mut roots = self.roots.lock().unwrap_or_else(PoisonError::into_inner);
        let Some(roots) = roots.as_mut() else {
            return not_served("the configuration cannot be used");
        };
        let now = signature(&self.env);
        if now != roots.read_from {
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
        Ok(roots.indexing.clone())
    }

    /// The project of the server's working directory.
    fn project(&self, scope: Option<&str>) -> Answer<Option<String>> {
        let dirs = self.indexing()?.project_memory_dirs;
        let root = resolve_project_context_root(&self.env, &dirs, scope)
            .map_err(|error: CoreError| Failure::NotServed(error.to_string()))?;
        root.map(|root| root.into_os_string().into_string())
            .transpose()
            .or_else(|_| not_served("the project path is not Unicode"))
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
        if self.engine.get().is_some() {
            return Ok(());
        }
        let opened = Engine::open(self.env.clone(), self.config()?.clone());
        let engine = opened.map_err(|error| {
            Failure::NotServed(match error {
                OpenError::NotConfigured => "memtomem is not configured".into(),
                OpenError::NeedsPython(why) => why,
                OpenError::Core(error) => error.to_string(),
                OpenError::Store(error) => error.to_string(),
            })
        })?;
        let _ = self.engine.set(engine);
        Ok(())
    }

    fn open_path(&self) -> Option<PathBuf> {
        self.engine.get().map(|engine| engine.store.path().into())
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
            warmup: config.warmup.enabled,
        }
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
                current_namespace: None,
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
        let found = found.map_err(|error| match error {
            SearchError::Filter(_) | SearchError::Weight(_) | SearchError::Argument(_) => {
                Failure::Known(error.to_string())
            }
            SearchError::Deadline(message) => Failure::Retryable(message),
            SearchError::NeedsPython(why) => Failure::NotServed(why),
            SearchError::Store(error) => store_failure(error),
        })?;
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
        crate::status::report(self.engine()?, &self.indexing()?, fix)
    }

    fn directory_project(&self, directory: &str) -> Answer<DirectoryProject> {
        let here = directory_argument(directory)?;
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
        let store = &self.engine()?.store;
        store.list_listed_namespaces().map_err(store_failure)
    }

    fn tags(&self) -> Answer<Vec<(String, i64)>> {
        let project = self.project(None)?;
        self.engine()?
            .store
            .tag_counts(None, project.as_deref(), None)
            .map_err(store_failure)
    }

    fn writable_namespace(&self, namespace: Option<&str>) -> Answer<Option<String>> {
        match namespace.filter(|name| !name.is_empty()) {
            None => Ok(None),
            Some(name) if is_writable(name) => Ok(Some(name.to_owned())),
            Some(_) => not_served("the Python server says why the namespace is refused"),
        }
    }

    fn index(&self, request: &IndexRequest, _: &Cancel) -> Answer<IndexOutcome> {
        let open = self.engine()?;
        if request.auto_tag {
            return not_served("auto_tag is not in the native server yet");
        }
        let failed = |error: CoreError| Failure::NotServed(error.to_string());
        let run_failed = |error: EngineError| Failure::NotServed(error.to_string());
        let mut sections = open.config.sections.clone();
        sections.indexing = self.indexing()?;
        let policy = embedding_policy_fingerprint(&self.env, &sections.embedding);
        let policy = policy.map_err(failed)?;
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
        let indexer = mm_index::engine::Engine::new(
            &self.env,
            EngineOptions::from_config(&sections),
            &open.store,
            embedder.as_deref(),
            tokenizer.as_deref(),
        )
        .map_err(run_failed)?;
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
        let count = |n: usize| i64::try_from(n).unwrap_or(i64::MAX);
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
        })
    }

    fn add(&self, _: &AddRequest, _: &Cancel) -> Answer<AddOutcome> {
        not_served("mem_add is not in the native server yet")
    }
}

/// `has_control_character`: categories Cc, Zl and Zp.
fn has_control_character(text: &str) -> bool {
    text.contains(|c: char| c.is_control() || matches!(c, '\u{2028}' | '\u{2029}'))
}

/// `one_line_path`, but for a path that Python would have to escape.
fn one_line(path: String) -> Answer<String> {
    if has_control_character(&path) {
        return not_served("a project path has a control character");
    }
    Ok(path)
}

/// `resolve_directory_argument` for `project_dir`.
fn directory_argument(value: &str) -> Answer<PathBuf> {
    let refuse = |what: String| Err(Failure::Known(format!("project_dir {what}")));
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
