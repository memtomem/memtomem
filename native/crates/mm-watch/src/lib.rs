//! What the MCP server does between calls: the file watcher (`indexing/watcher.py`), the health
//! watchdog with the scheduled jobs, and loading the models early.

pub mod cron;
mod events;
mod inbox;
mod keeper;
mod native;
mod poll;
mod probe;
mod process;
mod snapshot;
mod upkeep;

use events::{Events, Sink};
use inbox::Inbox;
use keeper::Wake;
use mm_core::config::Sections;
use mm_core::embed::Embedder;
use mm_core::paths::{Env, expanduser_in, fold_path_form};
use mm_index::engine::roots::resolve_path;
use mm_index::engine::{Engine, EngineError, EngineOptions};
use mm_store::Store;
use native::Native;
use poll::Poller;
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, channel};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::Duration;

pub(crate) fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The cached search results of the server.
pub trait ResultCache: Send + Sync {
    /// Drops them all. Called after every write that changes what is found.
    fn clear(&self);

    fn len(&self) -> usize;

    fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Drops the oldest until `keep` are left.
    fn trim(&self, keep: usize);
}

/// For a server that caches nothing.
pub struct NoCache;

impl ResultCache for NoCache {
    fn clear(&self) {}

    fn len(&self) -> usize {
        0
    }

    fn trim(&self, _: usize) {}
}

/// What the watcher works with. The store and the embedder are the server's own.
pub struct Parts {
    pub env: Env,
    pub store: Arc<Store>,
    /// `None` for the keyword-only provider.
    pub embedder: Option<Arc<dyn Embedder>>,
    /// The resolved `indexing.chunk_tokenizer_path`.
    pub tokenizer: Option<PathBuf>,
    pub cache: Box<dyn ResultCache>,
    /// Takes one line for the server's log.
    pub log: Box<dyn Fn(&str) + Send + Sync>,
}

/// Which configured root a path is watched under, and which file it was then.
type Identity = (u64, u64);

/// The configuration in force.
pub(crate) struct Live {
    config: Sections,
    options: EngineOptions,
    /// `all_index_roots()` as configured.
    roots: Vec<String>,
    /// The same, resolved: the paths that are watched.
    resolved: Vec<String>,
}

impl Live {
    fn new(env: &Env, config: Sections) -> Result<Self, String> {
        let options = EngineOptions::from_config(&config);
        if let Some(why) = options.refusal() {
            return Err(why);
        }
        let i = &config.indexing;
        let roots: Vec<String> = [
            &i.memory_dirs,
            &i.project_memory_dirs,
            &i.read_only_memory_dirs,
        ]
        .into_iter()
        .flatten()
        .cloned()
        .collect();
        let mut resolved = Vec::new();
        for root in &roots {
            let path = expanduser_in(env, Path::new(root))
                .and_then(|p| resolve_path(&p))
                .map_err(|e| e.to_string())?;
            match path.to_str() {
                Some(text) if !resolved.iter().any(|r| r == text) => resolved.push(text.into()),
                Some(_) => {}
                None => return Err("a memory directory whose name is not Unicode".into()),
            }
        }
        Ok(Self {
            config,
            options,
            roots,
            resolved,
        })
    }

    /// `effective_watcher_backend`. On macOS "auto" is polling: FSEvents can merge or drop
    /// short-lived edits on synchronised trees.
    fn polls(&self) -> bool {
        match self.config.indexing.watcher_backend.as_str() {
            "polling" => true,
            "native" => false,
            _ => cfg!(target_os = "macos"),
        }
    }

    fn poll_interval(&self) -> Duration {
        millis(self.config.indexing.watcher_poll_interval_ms)
    }
}

fn millis(n: i64) -> Duration {
    Duration::from_millis(u64::try_from(n).unwrap_or(0))
}

pub(crate) enum Observer {
    Poll(Poller),
    Native(Box<Native>),
}

impl Observer {
    fn start(shared: &Arc<Shared>, live: &Live, roots: &[String]) -> Result<Self, String> {
        let sink: Arc<dyn Sink> = Arc::new(Events::new(shared.clone()));
        if live.polls() {
            let options = Arc::new(live.options.chunks.clone());
            Poller::start(roots, live.poll_interval(), options, sink)
                .map(Self::Poll)
                .map_err(|e| e.to_string())
        } else {
            Native::start(shared, roots, sink)
                .map(|n| Self::Native(Box::new(n)))
                .map_err(|e| e.to_string())
        }
    }

    fn is_live(&self, root: &str) -> bool {
        match self {
            Self::Poll(p) => p.is_live(root),
            Self::Native(n) => n.is_live(root),
        }
    }

    fn watch(&self, root: &str) -> Result<(), String> {
        match self {
            Self::Poll(p) => {
                p.watch(root);
                Ok(())
            }
            Self::Native(n) => n.watch(root),
        }
    }
}

/// The observer and the roots it was asked to watch, with `None` for one that is not there.
#[derive(Default)]
pub(crate) struct Watching {
    observer: Option<Observer>,
    roots: BTreeMap<String, Option<Identity>>,
}

/// What `mem_status` tells of the watcher.
#[derive(Debug, Clone, Default)]
pub struct Report {
    /// `"polling"` or `"native"`.
    pub backend: &'static str,
    /// Why no file event arrives, if none does.
    pub observer_error: Option<String>,
    /// Configured directories that are not there now.
    pub absent_roots: Vec<String>,
    /// Edited files that only the Python program can index, and why. They stay recorded in the
    /// store for the next server that can.
    pub refused: BTreeMap<String, String>,
    /// Files waiting for another attempt.
    pub retrying: usize,
    /// Schedules that only the Python program can run, and what of them it is.
    pub refused_schedules: BTreeMap<String, String>,
    /// Changed paths the observer reported since the start.
    pub events: u64,
}

pub(crate) struct Shared {
    parts: Parts,
    live: Mutex<Arc<Live>>,
    inbox: Inbox,
    watching: Mutex<Watching>,
    wake: Wake,
    report: Mutex<Report>,
    /// Ends the index run in progress. Leaked, as a run borrows it for `'static`.
    cancel: &'static AtomicBool,
    stopping: AtomicBool,
}

impl Shared {
    fn live(&self) -> Arc<Live> {
        lock(&self.live).clone()
    }

    fn log(&self, line: &str) {
        (self.parts.log)(line);
    }

    fn stopping(&self) -> bool {
        self.stopping.load(Ordering::SeqCst)
    }

    fn engine(&self, live: &Live) -> Result<Engine<'_>, EngineError> {
        Engine::new(
            &self.parts.env,
            live.options.clone(),
            &self.parts.store,
            self.parts.embedder.as_deref(),
            self.parts.tokenizer.as_deref(),
        )
    }

    /// The system dropped events. Without a path they can lie under any root.
    fn rescan_lost(&self, paths: &[PathBuf]) {
        for root in &self.live().resolved {
            let touches = |p: &PathBuf| p.starts_with(root) || Path::new(root).starts_with(p);
            if paths.is_empty() || paths.iter().any(touches) {
                self.inbox.rescan(root.clone(), true);
            }
        }
    }

    fn watch_error(&self, error: &notify::Error) {
        self.log(&format!("the file watcher reported an error: {error}"));
        // The watch limit is met here when a directory is created later on.
        if matches!(error.kind, notify::ErrorKind::MaxFilesWatch) {
            lock(&self.report).observer_error = Some(error.to_string());
        }
    }
}

/// Work of the Python server that this one does not do, as a warning of `mem_status`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Gap {
    pub kind: &'static str,
    pub detail: String,
    pub fix: String,
}

/// `report` is `None` while no watcher runs.
pub fn gaps(config: &Sections, report: Option<&Report>) -> Vec<Gap> {
    let python = "run the Python memtomem-server if you rely on it, or turn the setting off";
    let mut out = Vec::new();
    let mut gap = |kind, detail: String, fix: &str| {
        out.push(Gap {
            kind,
            detail,
            fix: fix.to_owned(),
        });
    };
    match report {
        None => gap(
            "native_no_watcher",
            "this native server has no file watcher: notes edited outside its tools are searched \
             as they were last indexed"
                .into(),
            "call mem_index (or run mm index) after editing files by hand",
        ),
        Some(report) => {
            if let Some(e) = &report.observer_error {
                gap(
                    "watcher_unavailable",
                    format!(
                        "The file watcher could not start ({e}): file edits are not picked up \
                         live; source checks keep running."
                    ),
                    "call mem_index (or run mm index) after editing files by hand; to watch \
                     again, raise the limit or set indexing.watcher_backend to polling, then \
                     restart the server",
                );
            }
            if let Some((path, why)) = report.refused.first_key_value() {
                gap(
                    "native_refused_files",
                    format!(
                        "{} edited file(s) were not indexed, as only the Python program covers \
                         them, among them {path}: {why}",
                        report.refused.len()
                    ),
                    "run the Python memtomem-server once on this store, or change the files",
                );
            }
            if let Some((id, why)) = report.refused_schedules.first_key_value() {
                gap(
                    "native_refused_schedules",
                    format!(
                        "{} schedule(s) are left to the Python server, among them {id}: this \
                         native server does not cover {why}",
                        report.refused_schedules.len()
                    ),
                    "run the Python memtomem-server if you rely on them, or disable them",
                );
            }
        }
    }
    if config.consolidation_schedule.enabled {
        let why = "consolidation_schedule.enabled=True, but this native server does not run \
                   scheduled consolidation: it writes summaries with a language model";
        gap("native_no_consolidation", why.into(), python);
    }
    if config.policy.enabled {
        let why = "policy.enabled=True, but this native server does not run lifecycle policies: \
                   they are not ported, and some of them consolidate";
        gap("native_no_policy", why.into(), python);
    }
    if report.is_none() {
        if config.health_watchdog.enabled {
            let why = "health_watchdog.enabled=True, but no health check runs";
            gap("native_no_health_watchdog", why.into(), python);
        }
        if config.scheduler.enabled {
            let why = "scheduler.enabled=True, but no scheduled job runs";
            gap("native_no_scheduler", why.into(), python);
        }
    }
    out
}

/// Makes the reranker load its model, for instance by scoring one text.
pub type Loader = Box<dyn FnOnce() -> Result<(), String> + Send>;

/// `spawn_warmup`: loads the local models now instead of on the first search. Called at the
/// handshake when `warmup.enabled` is on, after the store was opened. A failure is only logged.
pub fn warm_up(
    config: &Sections,
    embedder: Option<Arc<dyn Embedder>>,
    reranker: Option<Loader>,
    log: impl Fn(&str) + Send + 'static,
) {
    // A remote provider has no model here, and asking it would cost a request.
    let is = |provider: &str, names: &[&str]| names.contains(&&*provider.to_lowercase());
    let embedder = embedder.filter(|_| is(&config.embedding.provider, &["onnx"]));
    let rerank = &config.rerank;
    let reranker =
        reranker.filter(|_| rerank.enabled && is(&rerank.provider, &["fastembed", "local"]));
    if !config.warmup.enabled || (embedder.is_none() && reranker.is_none()) {
        return;
    }
    let _ = spawn("mm-warmup", move || {
        if let Some(embedder) = embedder
            && let Err(e) = embedder.embed_query("warmup")
        {
            log(&format!("the embedding model was not loaded early: {e}"));
        }
        if let Some(load) = reranker
            && let Err(e) = load()
        {
            log(&format!("the reranking model was not loaded early: {e}"));
        }
    });
}

/// How long `stop` waits for the last batch before it cancels it.
const STOP_WAIT: Duration = Duration::from_secs(5);

/// A running watcher. Dropping it stops it.
pub struct FileWatcher {
    shared: Arc<Shared>,
    /// Answers when the processor has ended.
    ended: Option<Receiver<()>>,
}

fn spawn(name: &str, f: impl FnOnce() + Send + 'static) -> Result<(), String> {
    std::thread::Builder::new()
        .name(name.into())
        .spawn(f)
        .map(drop)
        .map_err(|e| format!("could not start a thread: {e}"))
}

impl FileWatcher {
    /// `FileWatcher.start`. An observer that cannot start is no failure: the checks of stored
    /// files run without it, and [`Report::observer_error`] says why no edit is seen. `Err` is a
    /// configuration that only the Python program covers. Not to be called for a store whose
    /// vectors belong to another model ([`Store::embedding_mismatch`]).
    pub fn start(parts: Parts, config: &Sections) -> Result<Self, String> {
        let live = Arc::new(Live::new(&parts.env, config.clone())?);
        let cancel: &'static AtomicBool = Box::leak(Box::new(AtomicBool::new(false)));
        let shared = Arc::new(Shared {
            parts,
            live: Mutex::new(live.clone()),
            inbox: Inbox::default(),
            watching: Mutex::default(),
            wake: Wake::default(),
            report: Mutex::default(),
            cancel,
            stopping: AtomicBool::new(false),
        });
        shared.engine(&live).map_err(|e| e.to_string())?;

        let roots: BTreeMap<String, Option<Identity>> = live
            .resolved
            .iter()
            .map(|r| (r.clone(), keeper::identity(Path::new(r))))
            .collect();
        let present: Vec<String> = roots
            .iter()
            .filter(|(_, id)| id.is_some())
            .map(|(r, _)| r.clone())
            .collect();
        let observer = match Observer::start(&shared, &live, &present) {
            Ok(observer) => Some(observer),
            Err(e) => {
                shared.log(&format!(
                    "the {} file watcher could not start ({e}): file edits are not picked up live \
                     until the server restarts; source checks keep running",
                    backend_name(&live)
                ));
                lock(&shared.report).observer_error = Some(e);
                None
            }
        };
        lock(&shared.report).backend = backend_name(&live);
        *lock(&shared.watching) = Watching { observer, roots };

        let (end, ended) = channel();
        let watcher = Self {
            shared: shared.clone(),
            ended: Some(ended),
        };
        let s = shared.clone();
        spawn("mm-watch-index", move || {
            let _end = end;
            process::run(&s);
        })?;
        let s = shared.clone();
        spawn("mm-watch-keeper", move || keeper::run(&s))?;
        let s = shared.clone();
        spawn("mm-watch-links", move || keeper::journal_relinked(&s))?;
        if live.config.health_watchdog.enabled {
            let s = shared.clone();
            spawn("mm-watch-health", move || upkeep::run(&s))?;
        } else if live.config.scheduler.enabled {
            shared.log(
                "scheduler.enabled=True but health_watchdog.enabled=False: no schedule is \
                 dispatched, as the scheduler rides on the watchdog",
            );
        }
        if live.config.indexing.startup_backfill && !present.is_empty() {
            spawn("mm-watch-backfill", move || {
                process::backfill(&shared, &present);
            })?;
        }
        Ok(watcher)
    }

    /// `FileWatcher.reconfigure`. On an error the old configuration stays in force.
    pub fn reconfigure(&self, config: &Sections) -> Result<(), String> {
        let shared = &self.shared;
        let new = Arc::new(Live::new(&shared.parts.env, config.clone())?);
        shared.engine(&new).map_err(|e| e.to_string())?;
        let mut watching = lock(&shared.watching);
        if watching.observer.is_none() {
            *lock(&shared.live) = new;
            shared.wake.held();
            return Ok(());
        }
        let old = shared.live();
        let mut roots: BTreeMap<String, Option<Identity>> = new
            .resolved
            .iter()
            .map(|r| (r.clone(), keeper::identity(Path::new(r))))
            .collect();
        let present: Vec<String> = roots
            .iter()
            .filter(|(_, id)| id.is_some())
            .map(|(r, _)| r.clone())
            .collect();
        let was_live = |r: &str| watching.observer.as_ref().is_some_and(|o| o.is_live(r));
        // A root that was configured all along and is only now there, or another directory.
        let recovered: Vec<String> = present
            .iter()
            .filter(|r| {
                watching
                    .roots
                    .get(*r)
                    .is_some_and(|id| !was_live(r) || *id != roots[*r])
            })
            .cloned()
            .collect();
        match &watching.observer {
            Some(Observer::Poll(poller)) if new.polls() => {
                poller.set_options(Arc::new(new.options.chunks.clone()));
                for root in &old.resolved {
                    if !new.resolved.contains(root) {
                        poller.unwatch(root);
                    }
                }
                for root in &present {
                    // The keeper finds a directory that was replaced: its identity stays.
                    if poller.is_live(root) {
                        if let Some(id) = watching.roots.get(root) {
                            roots.insert(root.clone(), *id);
                        }
                    } else {
                        poller.watch(root);
                    }
                }
            }
            _ => watching.observer = Some(Observer::start(shared, &new, &present)?),
        }
        watching.roots = roots;
        lock(&shared.report).backend = backend_name(&new);
        *lock(&shared.live) = new;
        for root in recovered {
            shared.inbox.rescan(root, false);
        }
        shared.wake.held();
        Ok(())
    }

    /// What this server leaves undone, for [`gaps`].
    pub fn gaps(&self) -> Vec<Gap> {
        gaps(&self.shared.live().config, Some(&self.report()))
    }

    pub fn report(&self) -> Report {
        let mut report = lock(&self.shared.report).clone();
        report.absent_roots = lock(&self.shared.watching)
            .roots
            .iter()
            .filter(|(_, id)| id.is_none())
            .map(|(r, _)| r.clone())
            .collect();
        report
    }

    /// Records every edit that is not indexed yet, then gives the last batch a few seconds.
    pub fn stop(&mut self) {
        let Some(ended) = self.ended.take() else {
            return;
        };
        let shared = &self.shared;
        // First: the host may end the process while the last batch waits for a lock.
        process::record(shared, &shared.inbox.unsettled());
        shared.stopping.store(true, Ordering::SeqCst);
        shared.wake.stop();
        lock(&shared.watching).observer = None;
        shared.inbox.stop();
        if ended.recv_timeout(STOP_WAIT) == Err(std::sync::mpsc::RecvTimeoutError::Timeout) {
            shared.cancel.store(true, Ordering::SeqCst);
            let _ = ended.recv_timeout(Duration::from_millis(500));
        }
        let left: BTreeSet<String> = shared.inbox.rescans_left().into_iter().collect();
        if !left.is_empty() {
            shared.log(&format!(
                "stopped before rescanning {}; run `mm index <root>` on each to pick up changes \
                 it missed",
                left.into_iter().collect::<Vec<_>>().join(", ")
            ));
        }
    }
}

impl Drop for FileWatcher {
    fn drop(&mut self) {
        self.stop();
    }
}

fn backend_name(live: &Live) -> &'static str {
    if live.polls() { "polling" } else { "native" }
}

/// `_present_root_prefixes`: the spellings under which a present root may have been watched.
pub(crate) fn root_spellings(shared: &Shared) -> BTreeSet<String> {
    let live = shared.live();
    let watching = lock(&shared.watching);
    let mut out = BTreeSet::new();
    for root in &live.roots {
        let Ok(spelled) = expanduser_in(&shared.parts.env, Path::new(root)) else {
            continue;
        };
        let Some(watched) = resolve_path(&spelled)
            .ok()
            .and_then(|p| p.to_str().map(str::to_owned))
        else {
            continue;
        };
        if watching.roots.get(&watched).is_none_or(Option::is_none) {
            continue;
        }
        if let (Some(parent), Some(name)) = (spelled.parent(), spelled.file_name())
            && let Ok(parent) = resolve_path(parent)
        {
            out.insert(parent.join(name).to_string_lossy().into_owned());
        }
        if !spelled.components().any(|c| c.as_os_str() == "..")
            && let Ok(full) = std::path::absolute(&spelled)
        {
            out.insert(full.to_string_lossy().into_owned());
        }
        out.insert(watched);
    }
    out
}

/// The stored key of a path, or its folded spelling when it cannot be resolved.
pub(crate) fn key(path: &Path) -> String {
    mm_core::paths::norm_path(path)
        .unwrap_or_else(|_| fold_path_form(&path.to_string_lossy()).into_owned())
}
