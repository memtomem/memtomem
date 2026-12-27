//! One server process: which calls it answers itself, which go to Python, and what it holds
//! while its store is open.

use crate::args::{self, Unfit};
use crate::backend::{Answer, Backend, Cancel, Duties, Failure, Undone};
use crate::dates::DateTime;
use crate::forward::{Forwarder, Reply, Ticket};
use crate::json::Json;
use crate::state::{Ambient, State};
use crate::surface::{Exposure, surface};
use crate::tools::{self, Context, ResourceError, meta};
use mm_core::instance::{self, Barrier, Claims, Registered};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU8, Ordering};
use std::sync::{Arc, Mutex, PoisonError};

/// Actions that leave something in the memory of the process that ran them: a session, the
/// current namespace, a bound project, a changed setting. After the Python server ran one, only
/// it knows where a note belongs or what a caller may read, so it answers every call.
const STATEFUL: &[&str] = &[
    "config",
    "embedding_reset",
    "ns_set",
    "project_bind",
    "reset",
    "session_end",
    "session_start",
];

/// Calls that add chunks and can be told the namespace to add them to.
const NAMES_ITS_NAMESPACE: &[&str] = &["batch_add", "fetch", "mem_add", "procedure_save"];
/// Calls that add chunks where the session's agent says, with no argument to say it with.
const ADDS_WITHOUT_NAMING: &[&str] = &[
    "candidate_review",
    "mem_index",
    "reflect_save",
    "scratch_promote",
];
/// Calls that change chunks and leave no event of their own in a session (`untracked_write`), and
/// those whose event the Python server cannot write into a session it does not know.
const UNTRACKED: &[&str] = &[
    "agent_share",
    "cleanup_orphans",
    "consolidate_apply",
    "decay_expire",
    "decision_record",
    "dedup_merge",
    "dedup_remove",
    "delete",
    "edit",
    "hermes_mirror_apply",
    "import",
    "import_notion",
    "import_obsidian",
    "ingest",
    "ns_assign",
    "ns_delete",
    "ns_rename",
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
    forwarder: Arc<Forwarder>,
    home: Arc<AtomicU8>,
    state: Arc<State>,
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
    Call(Call),
    Resource(String),
}

pub struct Call {
    run: Run,
    /// The tool the client named, and its arguments as they came.
    tool: &'static str,
    given: Vec<(String, Json)>,
    args: args::Args,
    ambient: Ambient,
}

#[derive(Clone, Copy)]
enum Run {
    Core(&'static str),
    Action(&'static str),
}

impl Run {
    fn name(self) -> &'static str {
        match self {
            Run::Core(name) | Run::Action(name) => name,
        }
    }
}

impl Work {
    /// Changes what the calls after it see, so they may not start before it is done.
    pub fn is_in_order(&self) -> bool {
        matches!(self, Work::Call(Call { run: Run::Action(name), .. }) if STATEFUL.contains(name))
    }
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
            forwarder: Arc::new(Forwarder::new(python, lost)),
            home,
            state: Arc::default(),
            open: Mutex::new(None),
            claims: Mutex::new(None),
            mismatch_announced: AtomicBool::new(false),
        }
    }

    /// Record the process and take the store's pid file. A server without a store of its own
    /// leaves both to the Python server.
    pub fn claim(&self, started: &DateTime) -> std::io::Result<()> {
        if let Some(store) = self.backend.store_path() {
            let claims = instance::claim_store(Some(&store), &started.isoformat())?;
            *self.claims.lock().unwrap_or_else(PoisonError::into_inner) = Some(claims);
        }
        Ok(())
    }

    /// Close what the process holds, in the order Python closes it.
    pub fn close(&self) {
        self.backend.stop();
        *self.open.lock().unwrap_or_else(PoisonError::into_inner) = None;
        *self.claims.lock().unwrap_or_else(PoisonError::into_inner) = None;
    }

    /// Opens the store before the first call when the backend has work to do by then.
    pub fn open_early(&self) {
        if self.backend.opens_early() && self.at(home::HERE) {
            // The call that needs the store meets the same failure and answers with it.
            let _ = self.open_store();
        }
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
        let child = self.forwarder.pid().map(u64::from);
        let store = self.backend.open_path();
        out.extend(store.and_then(|store| concurrent_writers(&store, child)));
        for duty in self.missing_duties() {
            out.push(Json::dict([
                ("kind", Json::str(duty.kind)),
                ("detail", Json::Str(duty.detail)),
                ("fix", Json::Str(duty.fix)),
            ]));
        }
        out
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
                if !self.runs_here(action) {
                    return Route::Sent(self.leave(&tool.name, action, given, finish));
                }
                return match args::check(tool, &given) {
                    Ok(args) => self.work_on(Run::Action(action), &tool.name, args, given, finish),
                    Err(text) => {
                        finish(Outcome::Refused(text));
                        Route::Sent(None)
                    }
                };
            }
        };
        if name == "mem_do" {
            let action = match meta::mem_do(&args) {
                meta::Do::Reply(text) => {
                    finish(Outcome::Text(text));
                    return Route::Sent(None);
                }
                meta::Do::Run(action) => action,
            };
            let run = &action.name;
            if !self.runs_here(run) {
                return Route::Sent(self.leave(&tool.name, run, given, finish));
            }
            let params = args.dict("params").unwrap_or_default();
            return match args::for_action(action, params) {
                Ok(args) => self.work_on(Run::Action(run), &tool.name, args, given, finish),
                Err(Unfit::Reply(text)) => {
                    finish(Outcome::Text(text));
                    Route::Sent(None)
                }
                Err(Unfit::Python(why)) => {
                    Route::Sent(self.hand_over(&tool.name, run, given, &why, finish))
                }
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
            return Route::Sent(self.leave(&tool.name, &tool.name, given, finish));
        }
        self.work_on(Run::Core(&tool.name), &tool.name, args, given, finish)
    }

    fn runs_here(&self, action: &str) -> bool {
        self.at(home::HERE) && tools::is_native(action)
    }

    fn work_on(
        &self,
        run: Run,
        tool: &'static str,
        args: args::Args,
        given: Vec<(String, Json)>,
        finish: Finish,
    ) -> Route {
        let writes = matches!(run.name(), "mem_add" | "mem_index" | "batch_add");
        let call = Call {
            run,
            tool,
            given,
            args,
            ambient: self.state.ambient(writes),
        };
        Route::Work(Work::Call(call), finish)
    }

    /// A call this process cannot answer after all: Python's answer, or `why` without one.
    fn hand_over(
        &self,
        tool: &str,
        name: &str,
        given: Vec<(String, Json)>,
        why: &str,
        finish: Finish,
    ) -> Option<Ticket> {
        if self.forwarder.available() {
            return self.leave(tool, name, given, finish);
        }
        finish(Outcome::Text(format!(
            "Error: {name}: {why}. {PYTHON_HELP}"
        )));
        None
    }

    /// Send a call to the Python server. `name` is the action, or the tool of a core call.
    fn leave(
        &self,
        tool: &str,
        name: &str,
        given: Vec<(String, Json)>,
        finish: Finish,
    ) -> Option<Ticket> {
        if !self.forwarder.available() {
            finish(Outcome::Text(no_python(name)));
            return None;
        }
        if !STATEFUL.contains(&name) {
            if self.at(home::LOST) {
                finish(Outcome::Text(LOST.into()));
                return None;
            }
            return match self.carry_session(tool, name, given, finish) {
                Ok((given, finish)) => self.forward_tool(tool, given, finish),
                Err(finish) => {
                    finish(Outcome::Text(session_stays(name)));
                    None
                }
            };
        }
        if self.at(home::HERE) && self.state.session().is_some() {
            finish(Outcome::Text(session_stays(name)));
            return None;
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
        self.forward_tool(tool, given, arrived)
    }

    /// The Python server does not know a session that was opened here. What the session does for
    /// a call is done to the call instead: its agent's namespace is named in it, and the session
    /// is told that its record is short. `Err` when a call cannot name the namespace.
    fn carry_session(
        &self,
        tool: &str,
        name: &str,
        mut given: Vec<(String, Json)>,
        finish: Finish,
    ) -> Result<(Vec<(String, Json)>, Finish), Finish> {
        let ambient = self.state.ambient(false);
        if !self.at(home::HERE) || ambient.session.is_none() {
            return Ok((given, finish));
        }
        let names = NAMES_ITS_NAMESPACE.contains(&name);
        let agent = ambient.agent_namespace();
        if agent.is_some() && !names && ADDS_WITHOUT_NAMING.contains(&name) {
            return Err(finish);
        }
        if let Some(agent) = agent.filter(|_| names) {
            let params = if tool == "mem_do" {
                let params = given.iter_mut().find(|(key, _)| key == "params");
                params.and_then(|(_, params)| match params {
                    Json::Dict(items) => Some(items),
                    _ => None,
                })
            } else {
                Some(&mut given)
            };
            if let Some(params) = params {
                let named = |v: &Json| !v.is_null() && v.as_str() != Some("");
                let own = params.iter().any(|(k, v)| k == "namespace" && named(v));
                if !own {
                    params.retain(|(k, _)| k != "namespace");
                    params.push(("namespace".into(), Json::Str(agent)));
                }
            }
        }
        let changes = names || ADDS_WITHOUT_NAMING.contains(&name) || UNTRACKED.contains(&name);
        let Some(session) = changes.then(|| self.state.begin_untracked()).flatten() else {
            return Ok((given, finish));
        };
        let (state, backend) = (Arc::clone(&self.state), Arc::clone(&self.backend));
        let told = move |outcome| {
            if let Ok(store) = backend.store() {
                state.mark_incomplete(store, &session);
            }
            state.end_untracked(&session);
            finish(outcome);
        };
        Ok((given, Box::new(told)))
    }

    /// The project and the namespace that were set here, as the calls that set them.
    fn state_to_carry(&self) -> Vec<Json> {
        let call = |action: &str, key: &str, value: String| {
            let params = Json::dict([(key, Json::Str(value))]);
            let given = Json::dict([("action", Json::str(action)), ("params", params)]);
            Json::dict([("name", Json::str("mem_do")), ("arguments", given)])
        };
        if self.at(home::THERE) {
            return Vec::new();
        }
        let bound = self.backend.bound_project();
        let bound = bound.map(|root| call("project_bind", "project_root", root));
        let namespace = self.state.namespace();
        let namespace = namespace.map(|name| call("ns_set", "namespace", name));
        namespace.into_iter().chain(bound).collect()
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
        let before = self.state_to_carry();
        send_after(&self.forwarder, before, params, Box::new(done))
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
        let ambient = match &work {
            Work::Call(call) => call.ambient.clone(),
            Work::Resource(_) => self.state.ambient(false),
        };
        let cx = Context {
            backend: &*self.backend,
            cancel,
            open: &open,
            mismatch_announced: &self.mismatch_announced,
            status_warnings: &warnings,
            state: &self.state,
            ambient: &ambient,
        };
        match work {
            Work::Call(call) => {
                let name = call.run.name();
                let done = match call.run {
                    Run::Core(name) => tools::call(name, &call.args, &cx),
                    Run::Action(name) => tools::action(name, &call.args, &cx),
                };
                match done.unwrap_or_else(|| {
                    Err(Failure::NotServed(format!(
                        "{name} is not built into this server"
                    )))
                }) {
                    Ok(text) => finish(Outcome::Text(text)),
                    Err(Failure::NotServed(why)) => {
                        self.hand_over(call.tool, name, call.given, &why, finish)
                            .inspect(|t| sent(*t));
                    }
                    // `mem_do` takes a `TypeError` for one about the parameters it passed on.
                    Err(Failure::Type(why)) if call.tool == "mem_do" => {
                        finish(Outcome::Text(args::bad_parameter(name, &why)));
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

/// `_collect_concurrent_writers`. `child` is the Python server that the
/// asking one started, and a part of it.
pub fn concurrent_writers(store: &Path, child: Option<u64>) -> Option<Json> {
    let mut found = instance::live_instances(store)?;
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

/// One request after the other: the Python server runs the calls of a client side by side.
fn send_after(
    forwarder: &Arc<Forwarder>,
    mut before: Vec<Json>,
    params: Json,
    done: Box<dyn FnOnce(Reply) + Send>,
) -> Option<Ticket> {
    let Some(first) = before.pop() else {
        return forwarder.request("tools/call", params, done);
    };
    let again = Arc::clone(forwarder);
    let next = move |reply| {
        let refused = match &reply {
            Reply::Result(result) => is_error_text(result),
            Reply::Error(_) | Reply::Lost(_) => true,
        };
        if refused {
            return done(reply);
        }
        send_after(&again, before, params, done);
    };
    forwarder.request("tools/call", first, Box::new(next))
}

/// Whether a tool's reply is one of memtomem's `Error` texts.
fn is_error_text(result: &Json) -> bool {
    let text = match result.get("content") {
        Some(Json::List(blocks)) => blocks.first().and_then(|b| b.get("text")),
        _ => None,
    };
    text.and_then(Json::as_str)
        .is_none_or(|text| text.starts_with("Error"))
}

fn session_stays(name: &str) -> String {
    format!(
        "Error: {name} is run by the Python memtomem server, which does not know the session that \
         is open here. Nothing was read or written. End the session \
         (mem_do(action=\"session_end\")), then call it again."
    )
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
