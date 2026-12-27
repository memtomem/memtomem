//! `mm search`.

use std::time::Duration;

use mm_core::error::{Class, CoreError};
use mm_core::filter::{NamespaceFilter, ScopeFilter, parse_as_of_bound, validate_scope_vocabulary};
use mm_core::labels::LabelError;
use mm_core::paths::Env;
use mm_core::project_context::resolve_project_context_root;
use mm_search::{PendingWrites, SearchError, ServiceRequest, run_search};
use mm_store::StoreError;

use crate::click::{Format, SearchArgs};
use crate::engine::{self, Engine, OpenError};
use crate::{empty, output, render};

/// Why a search printed no results.
#[derive(Debug)]
pub enum Failure {
    /// The command fails as Python fails it. `handled` failures are an object on stdout with
    /// `--json`; anything else stays on stderr.
    Command { message: String, handled: bool },
    /// Python has to run this one.
    NeedsPython(String),
}

const CONFIG_HINT: &str = "check the active configuration with `mm config show`, then edit \
    ~/.memtomem/config.json or re-run `mm init`.";
const STORAGE_HINT: &str =
    "storage backend error — run `mm status` to check the DB path and health.";
const LOCKED_HINT: &str = "another process is writing to the database (MCP server, mm web, or the \
    watchdog) — stop it and retry. On POSIX, `ps aux | grep memtomem` finds live writers.";
const BLOCKED_HINT: &str =
    "an older memtomem server may still have this database open — stop it, then retry.";
const DOWNGRADE_HINT: &str = "the database was written by a newer memtomem — upgrade this binary \
    (`mm upgrade`) instead of downgrading the data.";
const NO_TABLE_HINT: &str = "the database looks uninitialized — run `mm init`, then \
    `mm index <path>`.";

impl Failure {
    /// A `ClickException`.
    pub fn told(message: impl Into<String>) -> Self {
        Failure::Command {
            message: message.into(),
            handled: true,
        }
    }

    fn hinted(message: impl std::fmt::Display, hint: &str) -> Self {
        Failure::told(format!("{message}\n  Hint: {hint}"))
    }

    pub fn defect(message: impl Into<String>) -> Self {
        Failure::Command {
            message: message.into(),
            handled: false,
        }
    }
}

impl From<CoreError> for Failure {
    fn from(error: CoreError) -> Self {
        match error {
            CoreError::Unsupported(reason) => Failure::NeedsPython(reason),
            CoreError::Raised {
                class: Class::Config,
                message,
            } => Failure::hinted(message, CONFIG_HINT),
            CoreError::Raised {
                class: Class::ProjectDirUnavailable | Class::ProjectContextUnresolved,
                message,
            } => Failure::told(message),
            CoreError::Raised { message, .. } => Failure::defect(message),
        }
    }
}

impl From<StoreError> for Failure {
    fn from(error: StoreError) -> Self {
        match &error {
            StoreError::NeedsPython(why) => Failure::NeedsPython(why.clone()),
            StoreError::Config(_) => Failure::hinted(error, CONFIG_HINT),
            StoreError::SchemaDowngrade(_) => Failure::hinted(error, DOWNGRADE_HINT),
            StoreError::MigrationBlocked(_) => Failure::hinted(error, BLOCKED_HINT),
            StoreError::Startup {
                reason_code: "storage_locked",
                ..
            } => Failure::hinted(error, LOCKED_HINT),
            StoreError::Startup { .. }
            | StoreError::QueryDimension { .. }
            | StoreError::ExhaustiveLimit { .. }
            | StoreError::StaleQuery(_) => Failure::hinted(error, STORAGE_HINT),
            StoreError::Value(message) | StoreError::Raised(_, message) => {
                Failure::defect(message.clone())
            }
            StoreError::Sqlite(sqlite) => {
                let message = error.to_string();
                let lowered = message.to_lowercase();
                let hint = if lowered.contains("database is locked") {
                    Some(LOCKED_HINT)
                } else if lowered.contains("no such table") {
                    Some(NO_TABLE_HINT)
                } else {
                    None
                };
                Failure::Command {
                    message: hint.map_or(message.clone(), |h| format!("{message}\n  Hint: {h}")),
                    handled: is_environmental(sqlite),
                }
            }
        }
    }
}

/// `_ENVIRONMENTAL_SQLITE_CODES`: the database's surroundings failed, not a query.
fn is_environmental(error: &rusqlite::Error) -> bool {
    use rusqlite::ErrorCode as Code;
    let rusqlite::Error::SqliteFailure(failure, _) = error else {
        return false;
    };
    matches!(
        failure.code,
        Code::PermissionDenied
            | Code::DatabaseBusy
            | Code::DatabaseLocked
            | Code::ReadOnly
            | Code::SystemIoFailure
            | Code::DiskFull
            | Code::CannotOpen
    )
}

impl From<SearchError> for Failure {
    fn from(error: SearchError) -> Self {
        match error {
            SearchError::NeedsPython(why) => Failure::NeedsPython(why),
            SearchError::Store(error) => error.into(),
            SearchError::Filter(_)
            | SearchError::Weight(_)
            | SearchError::Argument(_)
            | SearchError::Deadline(_) => Failure::defect(error.to_string()),
        }
    }
}

impl From<OpenError> for Failure {
    fn from(error: OpenError) -> Self {
        match error {
            OpenError::NotConfigured => {
                Failure::told("memtomem is not configured. Run 'mm init' to set up.")
            }
            OpenError::NeedsPython(why) => Failure::NeedsPython(why),
            OpenError::Core(error) => error.into(),
            OpenError::Store(error) => error.into(),
        }
    }
}

/// A search that ran: what it prints, and the writes to make after that.
pub struct Found {
    /// What Python raises where it cannot print a result.
    pub text: Result<String, String>,
    notices: Vec<String>,
    engine: Engine,
    writes: PendingWrites,
}

/// The busy timeout Python opens its writer with.
pub const WRITE_WAIT: Duration = Duration::from_secs(10);

impl Found {
    /// Makes the writes and returns what Python would log about the ones that failed. The process
    /// has to end after this.
    ///
    /// The store is left open: closing the last connection folds the write-ahead log into the
    /// database and waits for the disk, which on a large store takes as long as the search. The
    /// log holds the same rows, and SQLite folds it itself when it reaches a thousand pages.
    ///
    /// `wait` bounds the time spent on another process's lock.
    pub fn settle(self, wait: Duration) -> Vec<String> {
        let log = self.writes.settle(&self.engine.store, wait);
        std::mem::forget(self.engine);
        log
    }
}

/// Runs the command and returns its exit code. `Err` means nothing was printed.
pub fn run(args: &SearchArgs) -> Result<i32, String> {
    mm_embed::warn::set_sink(|line| write_log(&[line.to_owned()]));
    let mut log = Vec::new();
    match find(args, &mut log) {
        Ok(found) => {
            write_log(&log);
            for notice in &found.notices {
                output::stderr(&format!("{}\n", output::yellow(notice)));
            }
            // Click ends quietly with 1 when the reader of a pipe has gone.
            let failed = match &found.text {
                Ok(text) if text.is_empty() => false,
                Ok(text) => output::stdout(text).is_err(),
                Err(message) => {
                    output::stderr(&format!("Error: {message}\n"));
                    true
                }
            };
            write_log(&found.settle(WRITE_WAIT));
            Ok(i32::from(failed))
        }
        Err(Failure::NeedsPython(why)) => Err(why),
        Err(Failure::Command { message, handled }) => {
            write_log(&log);
            if handled && args.format == Format::Json {
                let mut line = String::from("{\"error\": ");
                mm_core::py::push_json_str(&mut line, &message, true);
                let _ = output::stdout(&(line + "}\n"));
            } else {
                output::stderr(&format!("Error: {message}\n"));
            }
            Ok(1)
        }
    }
}

/// What Python logs as warnings. The mark keeps them apart from the hints a program may read.
pub fn write_log(log: &[String]) {
    for line in log {
        output::stderr(&format!("warning: {line}\n"));
    }
}

/// The checks made before anything is opened.
fn check(args: &SearchArgs) -> Result<Option<&str>, Failure> {
    if let Some(as_of) = &args.as_of
        && parse_as_of_bound(Some(as_of)).is_err()
    {
        return Err(Failure::told(format!(
            "invalid --as-of value '{as_of}'. Accepted formats: 'YYYY-MM-DD' (date) or 'YYYY-QN' \
             (quarter, N in 1-4)."
        )));
    }
    let namespace = args.namespace.as_deref();
    NamespaceFilter::parse(namespace, &[]).map_err(|error| {
        let typed = namespace.unwrap_or("None");
        Failure::told(format!("invalid --namespace value '{typed}': {error}"))
    })?;
    let scope = args.scope.as_deref();
    let refused = |error| {
        let typed = scope.unwrap_or("None");
        Failure::told(format!("invalid --scope value '{typed}': {error}"))
    };
    let effective = validate_scope_vocabulary(scope).map_err(refused)?;
    ScopeFilter::parse(effective).map_err(refused)?;
    Ok(effective)
}

pub fn find(args: &SearchArgs, log: &mut Vec<String>) -> Result<Found, Failure> {
    let scope = check(args)?;
    let env = Env::process();
    let config = engine::configuration(&env, log)?;
    let engine = Engine::open(env, config)?;
    let (env, config, store) = (&engine.env, &engine.config, &engine.store);
    let project = resolve_project_context_root(env, &config.indexing.project_memory_dirs, scope)?;
    let project = match project.map(|root| root.into_os_string().into_string()) {
        None => None,
        Some(Ok(root)) => Some(root),
        Some(Err(_)) => {
            return Err(Failure::NeedsPython(
                "the project path is not Unicode".into(),
            ));
        }
    };
    if args.translate && config.llm.enabled {
        return Err(Failure::NeedsPython(
            "--translate asks the configured LLM".into(),
        ));
    }
    let outcome = run_search(
        &engine.pipeline(),
        &ServiceRequest {
            query: args.query.clone(),
            top_k: args.top_k,
            source_filter: args.source_filter.clone(),
            tag_filter: args.tag_filter.clone(),
            namespace: args.namespace.clone(),
            as_of: args.as_of.clone(),
            scope: scope.map(str::to_owned),
            rerank: args.no_rerank.then_some(false),
            project_root: project,
            origin: "cli".into(),
            ..ServiceRequest::default()
        },
    );
    if let Some(why) = engine.refused() {
        return Err(Failure::NeedsPython(why));
    }
    let outcome = outcome?;
    let found = outcome.search;
    let mut hints = outcome.hints;
    if args.translate && !mm_core::py::strip(&args.query).is_empty() {
        hints.push(
            "--translate en requires a configured LLM; showing original-query results.".into(),
        );
    }
    let mut notices: Vec<String> = hints.iter().map(|hint| format!("({hint})")).collect();
    if found.results.is_empty() && matches!(args.format, Format::Table | Format::Plain) {
        let typed = [
            ("--source-filter", &args.source_filter),
            ("--tag-filter", &args.tag_filter),
            ("--namespace", &args.namespace),
            ("--scope", &args.scope),
            ("--as-of", &args.as_of),
        ];
        let typed: Vec<_> = typed
            .iter()
            .filter_map(|(flag, value)| Some((*flag, value.as_deref()?)))
            .collect();
        let namespace = args.namespace.as_deref().filter(|name| !name.is_empty());
        notices.push(empty::explain(
            namespace,
            &store.list_listed_namespaces()?,
            &typed,
            "-k",
        ));
    }

    let text = match render::render(&args.query, args.format, &found.results, &found.stats) {
        Ok(text) => Ok(text),
        Err(LabelError::Raised(_, message)) => Err(message),
        Err(LabelError::NeedsPython(why)) => return Err(Failure::NeedsPython(why)),
    };
    log.extend(found.log);
    Ok(Found {
        text,
        notices,
        writes: found.writes,
        engine,
    })
}
