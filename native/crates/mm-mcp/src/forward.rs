//! The Python memtomem server that runs what this one does not have yet. It is started by the
//! first call that needs it, speaks the same protocol over its own stdio, and ends with this
//! process because its input closes.

use crate::json::{Json, Reader};
use mm_core::paths::Env;
use mm_core::python::installed;
use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::thread;

pub const SERVER_VARIABLE: &str = "MEMTOMEM_PYTHON_SERVER";
/// Set for the child. A native server that finds it was itself started as the Python server, and
/// refuses instead of starting another.
pub const PARENT_VARIABLE: &str = "MEMTOMEM_NATIVE_PARENT";

/// How a forwarded request ended.
pub enum Reply {
    Result(Json),
    /// The JSON-RPC error object.
    Error(Json),
    /// No answer: why.
    Lost(String),
}

type Done = Box<dyn FnOnce(Reply) + Send>;

struct Link {
    child: Child,
    lines: Sender<String>,
    waiting: BTreeMap<i64, Done>,
    next_id: i64,
}

#[derive(Default)]
struct State {
    link: Option<Link>,
    /// Counts the starts, so that a reader of an ended child cannot touch its successor.
    generation: u64,
}

pub struct Forwarder {
    program: Option<PathBuf>,
    state: Arc<Mutex<State>>,
    /// Called when a child ends that nobody asked to end.
    lost: Arc<dyn Fn() + Send + Sync>,
}

fn lock(state: &Mutex<State>) -> MutexGuard<'_, State> {
    state.lock().unwrap_or_else(PoisonError::into_inner)
}

/// A request in the child, for a later cancellation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Ticket {
    generation: u64,
    id: i64,
}

impl Forwarder {
    pub fn new(program: Option<PathBuf>, lost: Arc<dyn Fn() + Send + Sync>) -> Forwarder {
        Forwarder {
            program,
            state: Arc::default(),
            lost,
        }
    }

    pub fn available(&self) -> bool {
        self.program.is_some()
    }

    /// The child's pid while it runs.
    pub fn pid(&self) -> Option<u32> {
        lock(&self.state).link.as_ref().map(|l| l.child.id())
    }

    /// Send a request; `done` runs on another thread, or here when the child cannot be started.
    /// Requests reach the child in the order of the calls.
    pub fn request(&self, method: &str, params: Json, done: Done) -> Option<Ticket> {
        let mut state = lock(&self.state);
        if state.link.is_none()
            && let Err(why) = self.start(&mut state)
        {
            drop(state);
            (self.lost)();
            done(Reply::Lost(why));
            return None;
        }
        let generation = state.generation;
        let link = state.link.as_mut()?;
        link.next_id += 1;
        let id = link.next_id;
        link.waiting.insert(id, done);
        // A closed channel means the child is ending; its reader answers what is waiting.
        let _ = link.lines.send(message(Some(id), method, params));
        Some(Ticket { generation, id })
    }

    pub fn cancel(&self, ticket: Ticket) {
        let state = lock(&self.state);
        if let Some(link) = &state.link
            && state.generation == ticket.generation
        {
            let params = Json::dict([("requestId", Json::Int(ticket.id))]);
            let _ = link
                .lines
                .send(message(None, "notifications/cancelled", params));
        }
    }

    fn start(&self, state: &mut State) -> Result<(), String> {
        let program = self
            .program
            .as_deref()
            .ok_or("no Python memtomem server was found")?;
        let mut child = Command::new(program)
            .env("MEMTOMEM_TOOL_MODE", "full")
            .env(PARENT_VARIABLE, std::process::id().to_string())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .map_err(|e| format!("the Python server {} did not start: {e}", program.display()))?;
        let (Some(mut stdin), Some(stdout)) = (child.stdin.take(), child.stdout.take()) else {
            return Err("the Python server has no pipes".into());
        };
        let (lines, queue): (Sender<String>, Receiver<String>) = channel();
        thread::spawn(move || {
            for line in queue {
                if stdin
                    .write_all(line.as_bytes())
                    .and_then(|()| stdin.flush())
                    .is_err()
                {
                    break;
                }
            }
        });
        let hello = Json::dict([
            ("protocolVersion", Json::str("2025-11-25")),
            ("capabilities", Json::Dict(Vec::new())),
            (
                "clientInfo",
                Json::dict([
                    ("name", Json::str("memtomem-native")),
                    ("version", Json::str(env!("CARGO_PKG_VERSION"))),
                ]),
            ),
        ]);
        let _ = lines.send(message(Some(0), "initialize", hello));
        let _ = lines.send(message(
            None,
            "notifications/initialized",
            Json::Dict(Vec::new()),
        ));
        state.generation += 1;
        let generation = state.generation;
        state.link = Some(Link {
            child,
            lines,
            waiting: BTreeMap::new(),
            next_id: 0,
        });
        let (shared, lost) = (Arc::clone(&self.state), Arc::clone(&self.lost));
        thread::spawn(move || {
            read_replies(BufReader::new(stdout), &shared, generation);
            let ended = {
                let mut state = lock(&shared);
                if state.generation == generation {
                    state.link.take()
                } else {
                    None
                }
            };
            let Some(mut link) = ended else { return };
            lost();
            let status = link
                .child
                .wait()
                .map_or_else(|e| e.to_string(), |s| s.to_string());
            for done in link.waiting.into_values() {
                done(Reply::Lost(format!(
                    "the Python server ended ({status}) before it answered"
                )));
            }
        });
        Ok(())
    }
}

fn message(id: Option<i64>, method: &str, params: Json) -> String {
    let mut items = vec![("jsonrpc".to_owned(), Json::str("2.0"))];
    items.extend(id.map(|id| ("id".to_owned(), Json::Int(id))));
    items.push(("method".into(), Json::str(method)));
    items.push(("params".into(), params));
    Json::Dict(items).compact() + "\n"
}

fn read_replies(mut from: impl BufRead, state: &Mutex<State>, generation: u64) {
    let mut line = Vec::new();
    loop {
        line.clear();
        if !matches!(from.read_until(b'\n', &mut line), Ok(n) if n > 0) {
            return;
        }
        let Some(Json::Dict(items)) = Reader::WIRE.parse(&String::from_utf8_lossy(&line)) else {
            continue;
        };
        let mut id = None;
        let mut reply = None;
        for (key, value) in items {
            match key.as_str() {
                "id" => id = value.as_i64(),
                "result" => reply = Some(Reply::Result(value)),
                "error" => reply = Some(Reply::Error(value)),
                _ => {}
            }
        }
        let (Some(id), Some(reply)) = (id, reply) else {
            continue;
        };
        let done = {
            let mut state = lock(state);
            if state.generation != generation {
                return;
            }
            state.link.as_mut().and_then(|l| l.waiting.remove(&id))
        };
        if let Some(done) = done {
            done(reply);
        }
    }
}

/// The Python server: `MEMTOMEM_PYTHON_SERVER`, or the first `memtomem-server` on `PATH` that is
/// not this program under another name, or the one uv or pipx installed.
pub fn find() -> Option<PathBuf> {
    if std::env::var_os(PARENT_VARIABLE).is_some() {
        return None;
    }
    if let Some(named) = std::env::var_os(SERVER_VARIABLE).filter(|v| !v.is_empty()) {
        return Some(named.into());
    }
    let own = std::env::current_exe().and_then(|p| p.canonicalize()).ok();
    let names: &[&str] = if cfg!(windows) {
        &[
            "memtomem-server.exe",
            "memtomem-server.cmd",
            "memtomem-server.bat",
        ]
    } else {
        &["memtomem-server"]
    };
    let path = std::env::var_os("PATH")?;
    std::env::split_paths(&path)
        .filter(|dir| dir.is_absolute())
        .flat_map(|dir| names.iter().map(move |n| dir.join(n)))
        .find(|p| is_program(p) && p.canonicalize().ok() != own && !is_native(p))
        .or_else(|| installed(&Env::process(), "memtomem-server"))
}

/// Whether a file is a copy of this program: the installer may link or copy it to this name.
fn is_native(path: &Path) -> bool {
    let size = |p: &Path| p.metadata().ok().map(|m| m.len());
    let own = std::env::current_exe().ok();
    own.is_some_and(|own| {
        size(&own) == size(path) && std::fs::read(&own).ok() == std::fs::read(path).ok()
    })
}

#[cfg(unix)]
fn is_program(path: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    path.metadata()
        .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
}

#[cfg(not(unix))]
fn is_program(path: &Path) -> bool {
    path.is_file()
}
