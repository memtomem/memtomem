//! `mm index` (`cli/indexing.py` and `cli/_index_progress.py`): the text, the JSON lines and the
//! exit codes.
//!
//! [`run`] answers `Err(why)` when the Python program has to run the command instead. Nothing has
//! been printed or written then, apart from a store created or a configuration migrated as Python
//! would have.

pub mod args;
mod bar;
pub mod interrupt;
mod report;

pub use args::{IndexArgs, Stop, parse};

use crate::backfill_entities;
use crate::engine::debounce::{self, DrainResult, ErrorKind, QueueError};
use crate::engine::{Engine, EngineError, EngineOptions, Event, RunOptions, RunStats};
use bar::Bar;
use mm_core::config::{self, Config, embedding_policy_fingerprint, override_path};
use mm_core::embed::Embedder;
use mm_core::error::{Class, CoreError};
use mm_core::paths::{Env, expanduser_in, resolve, stat_if_present};
use mm_core::py;
use mm_store::{Store, StoreConfig, StoreError};
use report::{dumps_str, secho, yellow};
use std::path::{Path, PathBuf};

/// Where the command prints. The text carries Click's colours; a console that is not a terminal
/// leaves them out, as `click.echo` does.
pub trait Console {
    fn out(&mut self, text: &str);
    fn err(&mut self, text: &str);
    fn out_is_terminal(&self) -> bool;
    /// `shutil.get_terminal_size().columns`.
    fn columns(&self) -> usize;
}

/// Where the models come from. An error is the reason to leave the command to Python.
pub trait Models {
    /// The document embedder of the configuration, given `embedding_policy_fingerprint`. Not
    /// asked for with the keyword-only provider.
    fn embedder(
        &self,
        env: &Env,
        config: &Config,
        policy: &str,
    ) -> Result<Box<dyn Embedder>, String>;

    /// The file of a tokenizer configured by its model id (`resolve_tokenizer`).
    fn tokenizer(&self, env: &Env, id: &str) -> Result<PathBuf, String>;
}

/// A command that ends with a message.
#[derive(Debug)]
pub enum Fail {
    NeedsPython(String),
    /// A `ClickException`. `handled`: an object on stdout with `--json`.
    Told {
        message: String,
        handled: bool,
    },
    Queue(QueueError),
}

const CONFIG_HINT: &str = "check the active configuration with `mm config show`, then edit \
    ~/.memtomem/config.json or re-run `mm init`.";
pub(crate) const STORAGE_HINT: &str =
    "storage backend error — run `mm status` to check the DB path and health.";
pub(crate) const LOCKED_HINT: &str = "another process is writing to the database (MCP server, mm web, or the \
    watchdog) — stop it and retry. On POSIX, `ps aux | grep memtomem` finds live writers.";
const BLOCKED_HINT: &str =
    "an older memtomem server may still have this database open — stop it, then retry.";
const DOWNGRADE_HINT: &str = "the database was written by a newer memtomem — upgrade this binary \
    (`mm upgrade`) instead of downgrading the data.";
pub(crate) const RETRY_HINT: &str =
    "transient failure — retry the same command once the chunk store is reachable.";

impl Fail {
    pub(crate) fn told(message: impl Into<String>) -> Self {
        Self::Told {
            message: message.into(),
            handled: true,
        }
    }

    pub(crate) fn hinted(message: impl std::fmt::Display, hint: &str) -> Self {
        Self::told(format!("{message}\n  Hint: {hint}"))
    }

    pub(crate) fn defect(message: impl Into<String>) -> Self {
        Self::Told {
            message: message.into(),
            handled: false,
        }
    }
}

impl From<CoreError> for Fail {
    fn from(e: CoreError) -> Self {
        match e {
            CoreError::Unsupported(why) => Self::NeedsPython(why),
            CoreError::Raised { class, message } => match class {
                Class::Config => Self::hinted(message, CONFIG_HINT),
                Class::ProjectDirUnavailable | Class::ProjectContextUnresolved => {
                    Self::told(message)
                }
                Class::Os | Class::Runtime | Class::Value => Self::defect(message),
            },
        }
    }
}

impl From<StoreError> for Fail {
    fn from(e: StoreError) -> Self {
        match &e {
            StoreError::NeedsPython(why) => Self::NeedsPython(why.clone()),
            StoreError::Config(_) => Self::hinted(e, CONFIG_HINT),
            StoreError::SchemaDowngrade(_) => Self::hinted(e, DOWNGRADE_HINT),
            StoreError::MigrationBlocked(_) => Self::hinted(e, BLOCKED_HINT),
            _ if e.retryable() => Self::hinted(e, LOCKED_HINT),
            StoreError::Startup { .. } => Self::hinted(e, STORAGE_HINT),
            _ => Self::defect(e.to_string()),
        }
    }
}

impl From<EngineError> for Fail {
    fn from(e: EngineError) -> Self {
        match e {
            EngineError::NeedsPython(why) => Self::NeedsPython(why),
            EngineError::Retryable(message) => Self::hinted(message, RETRY_HINT),
            EngineError::ProjectDir(message) => Self::told(message),
            EngineError::Failed(message) => Self::defect(message),
            EngineError::Cancelled => Self::defect("cancelled"),
        }
    }
}

impl From<QueueError> for Fail {
    fn from(e: QueueError) -> Self {
        Self::Queue(e)
    }
}

/// Runs the command and returns its exit code.
pub fn run(
    env: &Env,
    args: &IndexArgs,
    models: &dyn Models,
    console: &mut dyn Console,
) -> Result<i32, String> {
    let mut log = Vec::new();
    let ended = if args.status {
        status(env, args, console)
    } else if args.flush || args.debounce_window.is_some() {
        drain(env, args, models, console, &mut log)
    } else {
        index(env, args, models, console, &mut log)
    };
    let failure = match ended {
        Err(Fail::NeedsPython(why)) => return Err(why),
        ended => {
            write_log(console, &mut log);
            match ended {
                Ok(code) => return Ok(code),
                Err(failure) => failure,
            }
        }
    };
    let as_json = args.json && (args.status || args.flush || args.debounce_window.is_some());
    match failure {
        Fail::Told { message, handled } if handled && as_json => {
            console.out(&format!("{{\"error\": {}}}\n", dumps_str(&message)));
        }
        Fail::Told { message, .. } => console.err(&format!("Error: {message}\n")),
        Fail::Queue(e) => queue_failure(env, &e, as_json, console).map_err(|e| e.to_string())?,
        Fail::NeedsPython(why) => return Err(why),
    }
    Ok(1)
}

/// What Python logs as warnings. The mark keeps them apart from the command's own notices.
pub(crate) fn write_log(console: &mut dyn Console, log: &mut Vec<String>) {
    for line in log.drain(..) {
        console.err(&format!("warning: {line}\n"));
    }
}

/// `_QUEUE_REMEDIES`.
fn remedy(kind: ErrorKind, queue: &Path) -> String {
    let path = queue.display();
    match kind {
        ErrorKind::Unreadable => format!(
            "The queue file could not be read. Check its permissions and ownership ({path}); its \
             contents are intact, so do not delete it."
        ),
        ErrorKind::Corrupt => format!(
            "The queue file does not parse. Rename it to reset the queue — it is at {path}, and \
             any name outside that path will do — then re-run `mm index` over the paths edited \
             since the last successful run, because the reset drops whatever was still queued."
        ),
        ErrorKind::UnsupportedVersion => format!(
            "The queue was written by a newer memtomem and is being refused rather than rewritten \
             in an older shape. Upgrade memtomem; do not delete {path}, which would discard the \
             queued paths this refusal protects."
        ),
        ErrorKind::Claim => format!(
            "A queue claim is missing or dated ahead of this clock. If the system clock stepped \
             backwards, re-run once it has settled; otherwise rename {path} and re-run `mm index` \
             over the paths edited since the last successful run."
        ),
    }
}

fn queue_failure(
    env: &Env,
    e: &QueueError,
    as_json: bool,
    console: &mut dyn Console,
) -> Result<(), CoreError> {
    let queue = debounce::queue_path(env)?;
    let remedy = remedy(e.kind, &queue);
    if as_json {
        console.out(&format!(
            "{{\"error\": {}, \"error_kind\": {}, \"queue_path\": {}, \"remediation\": {}}}\n",
            dumps_str(&e.message),
            dumps_str(e.kind.as_str()),
            dumps_str(&queue.to_string_lossy()),
            dumps_str(&remedy)
        ));
    } else {
        console.err(&format!("Error: {}\n{remedy}\n", e.message));
    }
    Ok(())
}

fn status(env: &Env, args: &IndexArgs, console: &mut dyn Console) -> Result<i32, Fail> {
    let snap = debounce::status(&debounce::queue_path(env)?)?;
    let queue = snap.queue_path.to_string_lossy();
    let seen = snap.oldest_first_seen.map(py::repr_float);
    if args.json {
        console.out(&format!(
            "{{\"depth\": {}, \"oldest_first_seen\": {}, \"oldest_path\": {}, \
             \"queue_path\": {}}}\n",
            snap.depth,
            seen.unwrap_or_else(|| "null".into()),
            snap.oldest_path.as_deref().map_or("null".into(), dumps_str),
            dumps_str(&queue)
        ));
        return Ok(0);
    }
    console.out(&format!(
        "Debounce queue: {queue}\n  Depth: {}\n",
        snap.depth
    ));
    if let (Some(path), Some(seen)) = (&snap.oldest_path, seen) {
        console.out(&format!("  Oldest: {path} (first seen {seen})\n"));
    }
    Ok(0)
}

/// `create_components` as far as indexing needs it.
pub struct Components {
    pub config: Config,
    pub store: Store,
    pub embedder: Option<Box<dyn Embedder>>,
    options: EngineOptions,
    pub tokenizer: Option<PathBuf>,
}

impl Components {
    /// `log` gets what loading the configuration warns of.
    pub fn open(env: &Env, models: &dyn Models, log: &mut Vec<String>) -> Result<Self, Fail> {
        if stat_if_present(&override_path(env)?)?.is_none() {
            return Err(Fail::told(
                "memtomem is not configured. Run 'mm init' to set up.",
            ));
        }
        let loaded = config::load(env, true);
        log.extend(loaded.warnings);
        let config = loaded.config?;
        let options = EngineOptions::from_config(&config);
        if let Some(why) = options.refusal() {
            return Err(Fail::NeedsPython(why));
        }
        let tokenizer = match config.indexing.chunk_tokenizer_path.as_str() {
            "" => None,
            id if config::profiles::is_tokenizer_identifier(id) => {
                Some(models.tokenizer(env, id).map_err(Fail::NeedsPython)?)
            }
            path => Some(expanduser_in(env, Path::new(path))?),
        };
        check_budget(&config, &options, tokenizer.as_deref())?;
        let policy = embedding_policy_fingerprint(env, &config.embedding)?;
        let embedder = if config.embedding.provider.to_lowercase() == "none" {
            None
        } else {
            Some(
                models
                    .embedder(env, &config, &policy)
                    .map_err(Fail::NeedsPython)?,
            )
        };
        let store = Store::open(&store_config(&config, policy))?;
        store.check_write_lock()?;
        backfill_entities(&store, config.indexing.extract_entities);
        if store.embedding_mismatch().is_some() {
            return Err(Fail::NeedsPython(
                "the store's embedding settings differ from the configured ones".into(),
            ));
        }
        Ok(Self {
            config,
            store,
            embedder,
            options,
            tokenizer,
        })
    }

    pub fn engine<'e>(&'e self, env: &'e Env) -> Result<Engine<'e>, Fail> {
        let engine = self.engine_before_keys(env)?;
        engine.check_keys()?;
        Ok(engine)
    }

    fn engine_before_keys<'e>(&'e self, env: &'e Env) -> Result<Engine<'e>, Fail> {
        Ok(Engine::before_keys(
            env,
            self.options.clone(),
            &self.store,
            self.embedder.as_deref(),
            self.tokenizer.as_deref(),
        )?)
    }
}

/// `validate_budget_configuration`, whose own failures Python words.
fn check_budget(
    config: &Config,
    options: &EngineOptions,
    tokenizer: Option<&Path>,
) -> Result<(), Fail> {
    if options.chunks.hard_max_chunk_tokens == 0 {
        return Ok(());
    }
    let refuse = |why: &str| Err(Fail::NeedsPython(why.into()));
    let Some(path) = tokenizer else {
        return refuse("a chunk budget without a tokenizer");
    };
    let Ok(budget) = crate::chunking::bounded::TokenBudget::load(path, &options.chunks) else {
        return refuse("the chunk tokenizer cannot be read");
    };
    let embedding = &config.embedding;
    if embedding.provider.to_lowercase() != "onnx" {
        return Ok(());
    }
    if config::profiles::is_e5(&embedding.model)
        && budget.fingerprint != config::profiles::E5_TOKENIZER_SHA256
    {
        return refuse("the chunk tokenizer is not the pinned one of the model");
    }
    if (1..config.indexing.chunk_model_tokens).contains(&embedding.max_sequence_tokens) {
        return refuse("chunk_model_tokens is more than the model reads");
    }
    Ok(())
}

fn store_config(config: &Config, policy: String) -> StoreConfig {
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

fn index(
    env: &Env,
    args: &IndexArgs,
    models: &dyn Models,
    console: &mut dyn Console,
    log: &mut Vec<String>,
) -> Result<i32, Fail> {
    let given = Path::new(args.path.as_deref().unwrap_or("."));
    let implicit = match args.path {
        Some(_) => None,
        None => Some(resolve(given)?),
    };
    let resolved = crate::engine::roots::resolve_path(&expanduser_in(env, given)?)?;
    let shown = resolved.display();
    let opened = Components::open(env, models, log);
    let ready = match &opened {
        Ok(parts) => {
            let engine = parts.engine(env)?;
            if let Some((file, why)) = engine.needs_python(&resolved, args.recursive)? {
                return Err(Fail::NeedsPython(format!("{}: {why}", file.display())));
            }
            Some((engine, parts))
        }
        Err(Fail::NeedsPython(why)) => return Err(Fail::NeedsPython(why.clone())),
        Err(_) => None,
    };
    if let Some(dir) = implicit {
        console.err(&format!(
            "Indexing {} (no PATH given, so the current directory).\n  → to index your memory \
             directory instead, name it: mm index <path>  (mm status lists the configured ones)\n",
            dir.display()
        ));
    }
    if args.reassign_namespaces {
        secho(
            console,
            yellow("  --reassign-namespaces implies --force: every chunk will be re-embedded."),
        );
    }
    let Some((engine, parts)) = ready else {
        return opened.map(|_| 1);
    };
    write_log(console, log);

    let run = RunOptions {
        no_recursive: !args.recursive,
        request: crate::engine::namespace::Request {
            explicit: args.namespace.clone(),
            force: args.force,
            reassign: args.reassign_namespaces,
            ..Default::default()
        },
        force_unsafe: args.force_unsafe,
        configured_only: false,
        cancel: Some(interrupt::watch()),
    };
    let mut bar: Option<Bar> = None;
    let outcome = engine.index_path(&resolved, &run, &mut |event| match event {
        Event::Discovered(files) => bar = Some(Bar::start(files, console)),
        Event::File(file) => {
            if let Some(bar) = &mut bar {
                bar.advance(file, console);
            }
        }
    });
    let drawn = bar.is_some();
    if let Some(bar) = bar {
        bar.end(console);
    }
    let stats = match outcome {
        // The event loop takes the interrupt before the command's own handler can, so Python
        // ends as Click ends any interrupted command.
        Err(EngineError::Cancelled) => {
            console.err("\nAborted!\n");
            return Ok(1);
        }
        outcome => outcome?,
    };
    log.extend(stats.warnings.iter().cloned());
    if drawn {
        console.out("\n");
    }
    report::run(
        console,
        &stats,
        &shown.to_string(),
        &parts.config.search.system_namespace_prefixes,
    );
    // The check before the run found none, so these changed since. The next run's check does.
    for (path, why) in &stats.unsupported {
        console.err(&format!(
            "Error: {} was not indexed: it changed during the run and now needs the Python \
             program ({why}). Run the same command again.\n",
            py::scrub_text(path)
        ));
    }
    let failed = !stats.errors.is_empty()
        || !stats.blocked_paths.is_empty()
        || !stats.unsupported.is_empty();
    Ok(i32::from(failed))
}

fn drain(
    env: &Env,
    args: &IndexArgs,
    models: &dyn Models,
    console: &mut dyn Console,
    log: &mut Vec<String>,
) -> Result<i32, Fail> {
    let queue = debounce::queue_path(env)?;
    let queued = match args.debounce_window {
        Some(window) => {
            let given = Path::new(args.path.as_deref().unwrap_or("."));
            let path = resolve(&expanduser_in(env, given)?)?;
            let path = crate::engine::roots::unicode(&path)?.to_owned();
            Some((window, path))
        }
        None => None,
    };
    let opened = Components::open(env, models, log);
    let ready = match &opened {
        Ok(parts) => {
            let engine = parts.engine_before_keys(env)?;
            let written = queued
                .as_ref()
                .map(|(window, path)| (*window, path.as_str()));
            // Most hooks find nothing to index yet. What waits is checked when its time comes; a
            // new path at once, because one that only Python can index would hold up the others.
            let due = debounce::due(&queue, written).unwrap_or_default();
            if !due.is_empty() {
                engine.check_keys()?;
            }
            let due = due
                .iter()
                .map(|path| engine.needs_python(Path::new(path), false));
            let new = queued
                .iter()
                .map(|(_, path)| engine.queued_needs_python(Path::new(path)));
            for asked in due.chain(new) {
                // A path that cannot be looked at fails in the drain, which records why.
                if let Ok(Some((file, why))) = asked {
                    return Err(Fail::NeedsPython(format!("{}: {why}", file.display())));
                }
            }
            Some(engine)
        }
        Err(Fail::NeedsPython(why)) => return Err(Fail::NeedsPython(why.clone())),
        Err(_) => None,
    };
    if let Some((_, path)) = &queued {
        debounce::enqueue(&queue, path, args.namespace.as_deref(), args.force)?;
    }
    let Some(engine) = ready else {
        return opened.map(|_| 1);
    };
    let mut indexer = |path: &str, namespace: Option<&str>, force: bool| {
        engine.index_queued(path, namespace, force)
    };
    let (result, label) = match &queued {
        Some((window, path)) => (
            debounce::drain_ready(&queue, *window, &mut indexer)?,
            format!(
                "Debounced (window={}s, queued={path})",
                py::repr_float(*window)
            ),
        ),
        None => (
            debounce::drain_all(&queue, &mut indexer)?,
            "Flushed".to_owned(),
        ),
    };
    report::drained(console, &result, args.json, &label);
    Ok(i32::from(
        !result.errors.is_empty() || !result.dropped.is_empty(),
    ))
}
