//! One server process: which calls it answers itself, which go to Python, and what it holds
//! while its store is open.

use crate::args;
use crate::backend::{Answer, Backend, Cancel, Duties, Failure, Undone};
use crate::dates::DateTime;
use crate::forward::{Forwarder, Reply, Ticket};
use crate::instance::{self, Barrier, Claims, Registered};
use crate::json::Json;
use crate::surface::{Exposure, surface};
use crate::tools::{self, Context, ResourceError, meta};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};
use std::sync::{Arc, Mutex, PoisonError};

/// Actions that leave something in the memory of the process that ran them: a session, the
/// current namespace, a bound project, a changed setting. After one of them only the Python
/// server knows where a note belongs or what a caller may read, so it answers every call.
const STATEFUL: &[&str] = &[
    "config",
    "embedding_reset",
    "ns_set",
    "project_bind",
    "reset",
    "session_end",
    "session_start",
];

/// Where calls go, given the state above.
mod home {
    /// This process has everything a call needs.
    pub const HERE: u8 = 0;
    /// A stateful action is on its way to the Python server.
    pub const LEAVING: u8 = 1;
    /// The Python server holds a session or a changed setting.
    pub const THERE: u8 = 2;
    /// It held one, and ended.
    pub const LOST: u8 = 3;
}

const LOST: &str = "Error: the Python server that held this session ended, and its session, \
    current namespace and bound project went with it. Nothing was read or written. Start the \
    session again (mem_do(action=\"session_start\")), or go on without one \
    (mem_do(action=\"session_end\")).";

struct Open {
    // Dropped in this order: the store stops being advertised, then the barrier falls.
    entry: Option<Registered>,
    _barrier: Barrier,
}

pub struct Server {
    backend: Arc<dyn Backend>,
    pub exposure: Exposure,
    forwarder: Forwarder,
    home: Arc<AtomicU8>,
    open: Mutex<Option<Open>>,
    claims: Mutex<Option<Claims>>,
    mismatch_announced: AtomicBool,
}

/// The outcome of a call, before the protocol era dresses it.
pub enum Outcome {
    /// Tool output.
    Text(String),
    /// A tool result that is an error: a bad argument or an unknown tool.
    Refused(String),
    /// Resource content.
    Content(String),
    /// A result object from the Python server.
    Result(Json),
    /// A JSON-RPC error object.
    Error(Json),
}

pub type Finish = Box<dyn FnOnce(Outcome) + Send>;

/// What the caller has to do with a call.
pub enum Route {
    /// Finished, or on its way to Python and cancellable there.
    Sent(Option<Ticket>),
    /// Takes time: run on a worker.
    Work(Work, Finish),
}

pub enum Work {
    Tool(&'static str, args::Args, Vec<(String, Json)>),
    Resource(String),
}

pub fn error(code: i64, message: &str, data: Option<Json>) -> Json {
    let mut items = vec![
        ("code".to_owned(), Json::Int(code)),
        ("message".to_owned(), Json::str(message)),
    ];
    items.extend(data.map(|d| ("data".to_owned(), d)));
    Json::Dict(items)
}

impl Server {
    pub fn new(backend: Arc<dyn Backend>, exposure: Exposure, python: Option<PathBuf>) -> Server {
        let home = Arc::new(AtomicU8::new(home::HERE));
        let end = Arc::clone(&home);
        let lost = Arc::new(move || {
            if end.load(Ordering::SeqCst) == home::THERE {
                end.store(home::LOST, Ordering::SeqCst);
            } else {
                end.store(home::HERE, Ordering::SeqCst);
            }
        });
        Server {
            backend,
            exposure,
            forwarder: Forwarder::new(python, lost),
            home,
            open: Mutex::new(None),
            claims: Mutex::new(None),
            mismatch_announced: AtomicBool::new(false),
        }
    }

    /// Record the process and take the store's pid file. A server without a store of its own
    /// leaves both to the Python server.
    pub fn claim(&self, started: &DateTime) -> std::io::Result<()> {
        if let Some(store) = self.backend.store_path() {
            let claims = instance::claim_store(Some(&store), started)?;
            *self.claims.lock().unwrap_or_else(PoisonError::into_inner) = Some(claims);
        }
        Ok(())
    }

    /// Close what the process holds, in the order Python closes it.
    pub fn close(&self) {
        *self.open.lock().unwrap_or_else(PoisonError::into_inner) = None;
        *self.claims.lock().unwrap_or_else(PoisonError::into_inner) = None;
    }

    fn open_store(&self) -> Answer<()> {
        let mut open = self.open.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(open) = open.as_mut() {
            if open.entry.is_none() && self.at(home::HERE) {
                open.entry = self.advertise();
            }
            return Ok(());
        }
        if self.backend.store_path().is_none() {
            return self.backend.open();
        }
        let barrier = instance::acquire_barrier().map_err(|e| match e.kind() {
            std::io::ErrorKind::WouldBlock => {
                Failure::Internal("BarrierTimeout".into(), e.to_string())
            }
            std::io::ErrorKind::PermissionDenied => Failure::Known(e.to_string()),
            _ => Failure::Internal("OSError".into(), e.to_string()),
        })?;
        self.backend.open()?;
        *open = Some(Open {
            entry: self.at(home::HERE).then(|| self.advertise()).flatten(),
            _barrier: barrier,
        });
        drop(open);
        for line in self.missing_duties() {
            eprintln!("memtomem: {}", line.detail);
        }
        Ok(())
    }

    fn at(&self, place: u8) -> bool {
        self.home.load(Ordering::SeqCst) == place
    }

    fn advertise(&self) -> Option<Registered> {
        self.backend
            .open_path()
            .and_then(|p| instance::register_store(&p))
    }

    /// Send the session to the Python server. It advertises the store from here on: two entries
    /// for one client would read as two registrations.
    fn delegate(&self) {
        if !self.at(home::THERE) {
            self.home.store(home::LEAVING, Ordering::SeqCst);
        }
        // A store that is opening on another thread looks at the place itself.
        if let Ok(mut open) = self.open.try_lock()
            && let Some(open) = open.as_mut()
        {
            open.entry = None;
        }
    }

    /// What the Python server does between calls and this one does not: a name, what is missed,
    /// and what to do about it.
    fn missing_duties(&self) -> Vec<Undone> {
        let Duties {
            consolidation,
            policy,
            health_watchdog,
            scheduler,
            webhook,
            warmup,
        } = self.backend.duties();
        let python = self.forwarder.available();
        let run_python =
            "run the Python memtomem-server if you rely on it, or turn the setting off";
        let undone = |kind, detail: &str, fix: &str| Undone {
            kind,
            detail: detail.to_owned(),
            fix: fix.to_owned(),
        };
        let told = self.backend.undone();
        let own = told.is_none();
        let mut out = told.unwrap_or_else(|| {
            vec![undone(
                "native_no_watcher",
                "this native server has no file watcher: notes edited outside its tools are \
                 searched as they were last indexed",
                "call mem_index (or run mm index) after editing files by hand",
            )]
        });
        for (on, kind, what) in [
            (
                consolidation,
                "native_no_consolidation",
                "consolidation_schedule.enabled=True, but this native server does not run scheduled consolidation",
            ),
            (
                policy,
                "native_no_policy",
                "policy.enabled=True, but this native server does not run lifecycle policies",
            ),
            (
                health_watchdog,
                "native_no_health_watchdog",
                "health_watchdog.enabled=True, but this native server does not run health checks",
            ),
            (
                scheduler,
                "native_no_scheduler",
                "scheduler.enabled=True, but this native server does not run scheduled jobs",
            ),
        ] {
            if on && own {
                out.push(undone(kind, what, run_python));
            }
        }
        if webhook && !python {
            let what = "webhook.enabled=True, but this native server sends no webhooks";
            out.push(undone("native_no_webhook", what, run_python));
        }
        if warmup {
            let what = "warmup.enabled=True, but this native server loads models on first use";
            out.push(undone("native_no_warmup", what, "no action needed"));
        }
        out
    }

    fn status_warnings(&self) -> Vec<Json> {
        let mut out = Vec::new();
        out.extend(self.concurrent_writers());
        for duty in self.missing_duties() {
            out.push(Json::dict([
                ("kind", Json::str(duty.kind)),
                ("detail", Json::Str(duty.detail)),
                ("fix", Json::Str(duty.fix)),
            ]));
        }
        out
    }

    /// `_collect_concurrent_writers`. The Python server this one started is part of it.
    fn concurrent_writers(&self) -> Option<Json> {
        let mut found = instance::live_instances(&self.backend.open_path()?)?;
        let child = self.forwarder.pid().map(u64::from);
        found.retain(|e| Some(e.pid) != child);
        found.dedup_by(|a, b| a.procid == b.procid);
        let web = instance::web_ui();
        let before = found.len();
        found.retain(|e| {
            Some((e.pid, e.procid.as_str())) != web.as_ref().map(|(p, i)| (*p, i.as_str()))
        });
        let web = web.filter(|_| found.len() < before);
        if found.len() < 2 {
            return None;
        }
        let pids: Vec<String> = found.iter().map(|e| e.pid.to_string()).collect();
        let mut detail = format!(
            "{} live memtomem-server processes (pids {}) have this store open. Expected when \
             multiple editor sessions are open; with a single session it often means one client \
             has two memtomem registrations (e.g. manual + plugin).",
            found.len(),
            pids.join(", ")
        );
        if let Some((pid, _)) = web {
            detail += &format!(" The Web UI (pid {pid}) also has it open.");
        }
        let same_parent = found.iter().all(|e| e.ppid == found[0].ppid);
        if same_parent {
            detail += " All entries recorded the same parent PID.";
        }
        let mut items = vec![
            ("kind".to_owned(), Json::str("concurrent_server_writers")),
            ("detail".to_owned(), Json::Str(detail)),
            (
                "fix".to_owned(),
                Json::str(
                    "If unintended, keep exactly one memtomem registration in your MCP client and \
                     restart it — see the coexistence guide.",
                ),
            ),
            (
                "doc".to_owned(),
                Json::str("docs/guides/mcp-clients.md#one-server-at-a-time"),
            ),
        ];
        if same_parent {
            items.push(("same_parent".into(), Json::str("true")));
        }
        Some(Json::Dict(items))
    }

    /// Route `tools/call`. Runs on the reading thread, so that calls after a stateful one go
    /// where that one went.
    pub fn call(&self, name: &str, given: Vec<(String, Json)>, finish: Finish) -> Route {
        let Some(tool) = self.exposure.tool(name) else {
            finish(Outcome::Refused(format!("Unknown tool: {name}")));
            return Route::Sent(None);
        };
        let native = tool.pack == crate::surface::Pack::Core;
        let checked = if native {
            Some(args::check(tool, &given))
        } else {
            None
        };
        let args = match checked {
            Some(Err(text)) => {
                finish(Outcome::Refused(text));
                return Route::Sent(None);
            }
            Some(Ok(args)) => args,
            None => {
                let action = tool.name.strip_prefix("mem_").unwrap_or(&tool.name);
                return self.run_action(&tool.name, action, given, finish);
            }
        };
        if name == "mem_do" {
            return match meta::mem_do(&args) {
                meta::Do::Reply(text) => {
                    finish(Outcome::Text(text));
                    Route::Sent(None)
                }
                meta::Do::Run(action) => self.run_action(name, action, given, finish),
            };
        }
        let webhook = self.forwarder.available()
            && ["mem_search", "mem_add"].contains(&name)
            && self.backend.duties().webhook;
        if self.at(home::LOST) {
            finish(Outcome::Text(LOST.into()));
            return Route::Sent(None);
        }
        if !self.at(home::HERE) || webhook {
            return Route::Sent(self.forward_tool(&tool.name, given, finish));
        }
        Route::Work(Work::Tool(&tool.name, args, given), finish)
    }

    fn run_action(
        &self,
        tool: &str,
        action: &str,
        given: Vec<(String, Json)>,
        finish: Finish,
    ) -> Route {
        if !self.forwarder.available() {
            finish(Outcome::Text(no_python(action)));
            return Route::Sent(None);
        }
        if !STATEFUL.contains(&action) {
            if self.at(home::LOST) {
                finish(Outcome::Text(LOST.into()));
                return Route::Sent(None);
            }
            return Route::Sent(self.forward_tool(tool, given, finish));
        }
        self.delegate();
        let home = Arc::clone(&self.home);
        let arrived = Box::new(move |outcome| {
            if matches!(outcome, Outcome::Result(_)) {
                let (from, to) = (home::LEAVING, home::THERE);
                let _ = home.compare_exchange(from, to, Ordering::SeqCst, Ordering::SeqCst);
            }
            finish(outcome);
        });
        Route::Sent(self.forward_tool(tool, given, arrived))
    }

    fn forward_tool(
        &self,
        tool: &str,
        given: Vec<(String, Json)>,
        finish: Finish,
    ) -> Option<Ticket> {
        let params = Json::dict([("name", Json::str(tool)), ("arguments", Json::Dict(given))]);
        let backend = Arc::clone(&self.backend);
        let done = move |reply| {
            backend.invalidate();
            finish(match reply {
                Reply::Result(result) => Outcome::Result(result),
                Reply::Error(error) => Outcome::Error(error),
                Reply::Lost(why) => Outcome::Text(format!("Error (retryable): {why}")),
            });
        };
        self.forwarder.request("tools/call", params, Box::new(done))
    }

    pub fn read(&self, uri: &str, finish: Finish) -> Route {
        if self.at(home::LOST) {
            finish(Outcome::Error(resource_error(-32603, LOST, uri)));
            return Route::Sent(None);
        }
        if !self.at(home::HERE) {
            return Route::Sent(self.forward_resource(uri, finish));
        }
        Route::Work(Work::Resource(uri.to_owned()), finish)
    }

    fn forward_resource(&self, uri: &str, finish: Finish) -> Option<Ticket> {
        let params = Json::dict([("uri", Json::str(uri))]);
        let uri = uri.to_owned();
        let done = move |reply| {
            finish(match reply {
                Reply::Result(result) => Outcome::Result(result),
                Reply::Error(error) => Outcome::Error(error),
                Reply::Lost(why) => Outcome::Error(resource_error(-32603, &why, &uri)),
            });
        };
        self.forwarder
            .request("resources/read", params, Box::new(done))
    }

    /// Run a call on a worker thread. `sent` learns of a hand-off to Python.
    pub fn work(&self, work: Work, cancel: &Cancel, finish: Finish, sent: &dyn Fn(Ticket)) {
        let open = || self.open_store();
        let warnings = || self.status_warnings();
        let cx = Context {
            backend: &*self.backend,
            cancel,
            open: &open,
            mismatch_announced: &self.mismatch_announced,
            status_warnings: &warnings,
        };
        match work {
            Work::Tool(name, args, given) => {
                match tools::call(name, &args, &cx).unwrap_or_else(|| {
                    Err(Failure::NotServed(format!(
                        "{name} is not built into this server"
                    )))
                }) {
                    Ok(text) => finish(Outcome::Text(text)),
                    Err(Failure::NotServed(_)) if self.forwarder.available() => {
                        self.forward_tool(name, given, finish).inspect(|t| sent(*t));
                    }
                    Err(Failure::NotServed(why)) => {
                        finish(Outcome::Text(format!(
                            "Error: {name}: {why}. {PYTHON_HELP}"
                        )));
                    }
                    Err(failure) => finish(Outcome::Text(failure.reply())),
                }
            }
            Work::Resource(uri) => match tools::resource(&uri, &cx) {
                Ok(text) => finish(Outcome::Content(text)),
                Err(ResourceError::Failed(Failure::NotServed(_))) if self.forwarder.available() => {
                    self.forward_resource(&uri, finish).inspect(|t| sent(*t));
                }
                Err(ResourceError::Failed(failure)) => {
                    let text = format!("Error reading resource {uri}: {}", failure.reply());
                    finish(Outcome::Error(resource_error(-32603, &text, &uri)));
                }
                Err(ResourceError::Refused(code, text)) => {
                    finish(Outcome::Error(resource_error(code, &text, &uri)));
                }
            },
        }
    }

    pub fn cancel_forwarded(&self, ticket: Ticket) {
        self.forwarder.cancel(ticket);
    }
}

fn resource_error(code: i64, text: &str, uri: &str) -> Json {
    error(code, text, Some(Json::dict([("uri", Json::str(uri))])))
}

const PYTHON_HELP: &str = "Install the Python package (uv tool install memtomem) or set \
    MEMTOMEM_PYTHON_SERVER to the path of its memtomem-server, then restart this server";

fn no_python(action: &str) -> String {
    format!(
        "Error: action '{action}' is not built into this native server yet, and no Python \
         memtomem server was found to run it. {PYTHON_HELP}."
    )
}

/// `serverInfo`.
pub fn server_info() -> Json {
    Json::dict([
        ("name", Json::str("memtomem")),
        ("version", Json::str(&surface().version)),
    ])
}
