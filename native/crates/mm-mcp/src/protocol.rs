//! JSON-RPC over stdio in the two eras the MCP SDK serves: the `initialize` handshake, and
//! 2026-07-28, where every request carries its own envelope. The client's first request decides.

use crate::backend::Cancel;
use crate::forward::Ticket;
use crate::json::{Json, Reader, integer, string};
use crate::schema::{self, CAPABILITIES_KEY, Fit, PROTOCOL_KEY};
use crate::server::{Finish, Outcome, Route, Server, error, server_info};
use crate::surface::surface;
use std::collections::{BTreeMap, HashMap, VecDeque};
use std::fs::File;
use std::io::{BufRead, Write};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

const HANDSHAKE_VERSIONS: [&str; 4] = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"];
const MODERN_VERSION: &str = "2026-07-28";

const INVALID_REQUEST: i64 = -32600;
const METHOD_NOT_FOUND: i64 = -32601;
const INVALID_PARAMS: i64 = -32602;
const INTERNAL_ERROR: i64 = -32603;
const UNSUPPORTED_VERSION: i64 = -32022;
const CONNECTION_CLOSED: i64 = -32000;

/// Frames kept from before the first request.
const LEAD_LIMIT: usize = 8;
const MAX_WORKERS: usize = 32;
const MAX_SUBSCRIPTIONS: usize = 1024;
/// How long the end of the input waits for a write that is under way.
const DRAIN: Duration = Duration::from_secs(10);

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The output, written by one thread so that a client that reads slowly holds up no reader.
struct Output {
    lines: Mutex<Option<Sender<String>>>,
    writer: Mutex<Option<JoinHandle<()>>>,
}

impl Output {
    fn new(mut to: File) -> Output {
        let (lines, queue): (Sender<String>, Receiver<String>) = channel();
        let writer = thread::spawn(move || {
            for line in queue {
                if to
                    .write_all(line.as_bytes())
                    .and_then(|()| to.flush())
                    .is_err()
                {
                    return;
                }
            }
        });
        Output {
            lines: Mutex::new(Some(lines)),
            writer: Mutex::new(Some(writer)),
        }
    }

    fn line(&self, mut text: String) {
        text.push('\n');
        if let Some(lines) = &*lock(&self.lines) {
            let _ = lines.send(text);
        }
    }

    /// Write what is queued, for at most a second: the client may be gone.
    fn close(&self) {
        *lock(&self.lines) = None;
        if let Some(writer) = lock(&self.writer).take() {
            let until = Instant::now() + Duration::from_secs(1);
            while !writer.is_finished() && Instant::now() < until {
                thread::sleep(Duration::from_millis(1));
            }
        }
    }
}

/// A request that has not been answered.
struct Pending {
    id: Json,
    cancel: Cancel,
    /// Taken by whoever answers, or by a cancellation, which answers nothing.
    settled: AtomicBool,
    ticket: Mutex<Option<Ticket>>,
}

/// `"7"` and `7` are one id when requests are matched with their cancellation.
#[derive(PartialEq, Eq, Hash, Clone)]
enum Key {
    Number(String),
    Text(String),
}

fn key(id: &Json) -> Option<Key> {
    match id {
        Json::Int(i) => Some(Key::Number(i.to_string())),
        Json::Big(s) => Some(Key::Number(s.clone())),
        Json::Str(s) => Some(match crate::args::python_int(s) {
            Some(digits) => Key::Number(integer(&digits).repr()),
            None => Key::Text(s.clone()),
        }),
        _ => None,
    }
}

#[derive(Default)]
struct InFlight {
    next: u64,
    pending: BTreeMap<u64, Arc<Pending>>,
    newest: HashMap<Key, u64>,
}

struct Shared {
    server: Server,
    output: Output,
    in_flight: Mutex<InFlight>,
}

impl Shared {
    fn begin(&self, id: &Json) -> (u64, Arc<Pending>) {
        let pending = Arc::new(Pending {
            id: id.clone(),
            cancel: Cancel::default(),
            settled: AtomicBool::new(false),
            ticket: Mutex::new(None),
        });
        let mut all = lock(&self.in_flight);
        all.next += 1;
        let serial = all.next;
        all.pending.insert(serial, Arc::clone(&pending));
        if let Some(key) = key(id) {
            all.newest.insert(key, serial);
        }
        (serial, pending)
    }

    fn end(&self, serial: u64) {
        let mut all = lock(&self.in_flight);
        if let Some(pending) = all.pending.remove(&serial)
            && let Some(key) = key(&pending.id)
            && all.newest.get(&key) == Some(&serial)
        {
            all.newest.remove(&key);
        }
    }

    fn answer(&self, serial: u64, pending: &Pending, member: &str, body: &str) {
        self.end(serial);
        if !pending.settled.swap(true, Ordering::SeqCst) {
            self.reply(&pending.id, member, body);
        }
    }

    fn reply(&self, id: &Json, member: &str, body: &str) {
        self.output.line(format!(
            "{{\"jsonrpc\":\"2.0\",\"id\":{},\"{member}\":{body}}}",
            id.compact()
        ));
    }

    fn cancel(&self, params: Option<&Json>) {
        let Some(key) = params.and_then(|p| p.get("requestId")).and_then(key) else {
            return;
        };
        let found = {
            let all = lock(&self.in_flight);
            all.newest
                .get(&key)
                .and_then(|serial| all.pending.get(serial))
                .cloned()
        };
        if let Some(pending) = found {
            pending.settled.store(true, Ordering::SeqCst);
            self.stop(&pending);
        }
    }

    fn stop(&self, pending: &Pending) {
        pending.cancel.set();
        if let Some(ticket) = *lock(&pending.ticket) {
            self.server.cancel_forwarded(ticket);
        }
    }

    fn note_ticket(&self, pending: &Pending, ticket: Ticket) {
        *lock(&pending.ticket) = Some(ticket);
        // The cancellation may have come before there was anything to cancel over there.
        if pending.cancel.is_set() {
            self.server.cancel_forwarded(ticket);
        }
    }
}

type Job = Box<dyn FnOnce() + Send>;

#[derive(Default)]
struct Queue {
    jobs: VecDeque<Job>,
    idle: usize,
    workers: usize,
    busy: usize,
}

/// Threads started as calls need them.
#[derive(Default)]
struct Workers {
    queue: Mutex<Queue>,
    changed: Condvar,
}

impl Workers {
    fn run(self: &Arc<Self>, job: Job) {
        let mut queue = lock(&self.queue);
        queue.jobs.push_back(job);
        if queue.idle < queue.jobs.len() && queue.workers < MAX_WORKERS {
            queue.workers += 1;
            let own = Arc::clone(self);
            thread::spawn(move || own.work());
        }
        drop(queue);
        self.changed.notify_all();
    }

    fn work(&self) {
        let mut queue = lock(&self.queue);
        loop {
            if let Some(job) = queue.jobs.pop_front() {
                queue.busy += 1;
                drop(queue);
                job();
                queue = lock(&self.queue);
                queue.busy -= 1;
                self.changed.notify_all();
            } else {
                queue.idle += 1;
                queue = self
                    .changed
                    .wait(queue)
                    .unwrap_or_else(PoisonError::into_inner);
                queue.idle -= 1;
            }
        }
    }

    /// Drop what has not started and wait for what has.
    fn drain(&self, budget: Duration) {
        let until = Instant::now() + budget;
        let mut queue = lock(&self.queue);
        queue.jobs.clear();
        while queue.busy > 0 {
            let left = until.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return;
            }
            queue = self
                .changed
                .wait_timeout(queue, left)
                .unwrap_or_else(PoisonError::into_inner)
                .0;
        }
    }
}

enum Message {
    Request {
        id: Json,
        method: String,
        params: Option<Json>,
    },
    Notification {
        method: String,
        params: Option<Json>,
    },
}

/// One frame, or `None` for what the SDK's transport logs and drops: text that is not JSON,
/// a batch, a reply to a request nobody sent.
fn frame(line: &str) -> Option<Message> {
    let Json::Dict(items) = Reader::WIRE.parse(line)? else {
        return None;
    };
    let (mut version, mut id, mut method, mut params) = (None, None, None, None);
    for (key, value) in items {
        match key.as_str() {
            "jsonrpc" => version = Some(value),
            "id" => id = Some(value),
            "method" => method = Some(value),
            "params" => params = Some(value),
            _ => {}
        }
    }
    if version?.as_str() != Some("2.0") {
        return None;
    }
    let Json::Str(method) = method? else {
        return None;
    };
    let params = match params {
        None | Some(Json::Null) => None,
        Some(found @ Json::Dict(_)) => Some(found),
        Some(_) => return None,
    };
    Some(match id {
        Some(id @ (Json::Str(_) | Json::Int(_) | Json::Big(_))) => {
            Message::Request { id, method, params }
        }
        // An id of any other type is not one, which leaves a notification.
        _ => Message::Notification { method, params },
    })
}

fn has_envelope(params: Option<&Json>) -> bool {
    params
        .and_then(|p| p.get("_meta"))
        .and_then(|m| m.get(PROTOCOL_KEY))
        .is_some()
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Era {
    Handshake,
    Modern,
}

struct Connection {
    shared: Arc<Shared>,
    workers: Arc<Workers>,
    era: Option<Era>,
    lead: Vec<(String, Option<Json>)>,
    accepted: bool,
    listening: usize,
}

/// Serve until the input ends, then answer what is left and return.
pub fn serve(server: Server, mut input: impl BufRead, output: File) {
    let shared = Arc::new(Shared {
        server,
        output: Output::new(output),
        in_flight: Mutex::default(),
    });
    let early = Arc::clone(&shared);
    std::thread::spawn(move || early.server.open_early());
    let mut connection = Connection {
        shared: Arc::clone(&shared),
        workers: Arc::default(),
        era: None,
        lead: Vec::new(),
        accepted: false,
        listening: 0,
    };
    let mut line = Vec::new();
    loop {
        line.clear();
        match input.read_until(b'\n', &mut line) {
            Ok(n) if n > 0 => {}
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            _ => break,
        }
        // Text mode ends a line at a bare carriage return too.
        for part in line.split(|b| *b == b'\r') {
            if let Some(message) = frame(&String::from_utf8_lossy(part)) {
                connection.receive(message);
            }
        }
        if line.capacity() > 1 << 20 {
            line = Vec::new();
        }
    }
    let left: Vec<Arc<Pending>> = lock(&shared.in_flight).pending.values().cloned().collect();
    let closed = error(CONNECTION_CLOSED, "Connection closed", None).compact();
    for pending in left {
        if !pending.settled.swap(true, Ordering::SeqCst) {
            shared.reply(&pending.id, "error", &closed);
        }
        shared.stop(&pending);
    }
    shared.output.close();
    connection.workers.drain(DRAIN);
    shared.server.close();
}

impl Connection {
    fn receive(&mut self, message: Message) {
        match message {
            Message::Notification { method, params } => {
                if self.era.is_some() {
                    self.notified(&method, params.as_ref());
                } else if self.lead.len() < LEAD_LIMIT {
                    self.lead.push((method, params));
                }
            }
            Message::Request { id, method, params } => {
                if self.era.is_none() {
                    let modern = method != "initialize" && has_envelope(params.as_ref());
                    self.era = Some(if modern { Era::Modern } else { Era::Handshake });
                    for (method, params) in std::mem::take(&mut self.lead) {
                        self.notified(&method, params.as_ref());
                    }
                }
                self.requested(id, &method, params);
            }
        }
    }

    fn notified(&mut self, method: &str, params: Option<&Json>) {
        match method {
            "notifications/cancelled" => self.shared.cancel(params),
            "notifications/initialized" if self.era == Some(Era::Handshake) => {
                self.accepted |= schema::handshake("ping", params) == Fit::Good;
            }
            _ => {}
        }
    }

    fn requested(&mut self, id: Json, method: &str, params: Option<Json>) {
        let modern = self.era == Some(Era::Modern);
        let checked = if modern {
            self.check_modern(method, params.as_ref())
        } else {
            self.check_handshake(method, params.as_ref())
        };
        match checked {
            Err(refusal) => self.shared.reply(&id, "error", &refusal.compact()),
            Ok(()) => self.handle(id, method, params, modern),
        }
    }

    fn check_handshake(&self, method: &str, params: Option<&Json>) -> Result<(), Json> {
        if method != "initialize" && has_envelope(params) {
            let text = "this connection serves the handshake protocol era; requests carrying the \
                        2026-07-28 envelope are not accepted on it";
            return Err(error(INVALID_REQUEST, text, None));
        }
        no_state(method, params)?;
        fits(schema::handshake(method, params), method)?;
        if [
            "completion/complete",
            "logging/setLevel",
            "resources/subscribe",
            "resources/unsubscribe",
        ]
        .contains(&method)
        {
            return Err(not_found(method));
        }
        if !self.accepted && !["initialize", "ping"].contains(&method) {
            return Err(bad_params());
        }
        Ok(())
    }

    fn check_modern(&self, method: &str, params: Option<&Json>) -> Result<(), Json> {
        let supported = || ("supported", Json::List(vec![Json::str(MODERN_VERSION)]));
        if method == "initialize" {
            let mut data = vec![supported()];
            if let Some(asked @ Json::Str(_)) = params.and_then(|p| p.get("protocolVersion")) {
                data.push(("requested", asked.clone()));
            }
            let text = "connection is serving the 2026-07-28 protocol; the initialize handshake \
                        is not accepted";
            let data = Json::Dict(data.into_iter().map(|(k, v)| (k.to_owned(), v)).collect());
            return Err(error(UNSUPPORTED_VERSION, text, Some(data)));
        }
        let Some(meta @ Json::Dict(_)) = params.and_then(|p| p.get("_meta")) else {
            let text = format!(
                "params._meta must be an object carrying the required '{PROTOCOL_KEY}' and \
                 '{CAPABILITIES_KEY}' envelope keys"
            );
            return Err(error(INVALID_PARAMS, &text, None));
        };
        let missing: Vec<&str> = [PROTOCOL_KEY, CAPABILITIES_KEY]
            .into_iter()
            .filter(|k| meta.get(k).is_none())
            .collect();
        if !missing.is_empty() {
            let names = missing.join(", ");
            let text = format!("params._meta is missing the required envelope key(s): {names}");
            return Err(error(INVALID_PARAMS, &text, None));
        }
        match meta.get(PROTOCOL_KEY) {
            Some(Json::Str(version)) if version == MODERN_VERSION => {}
            Some(asked @ Json::Str(_)) => {
                let data = Json::dict([supported(), ("requested", asked.clone())]);
                return Err(error(
                    UNSUPPORTED_VERSION,
                    "Unsupported protocol version",
                    Some(data),
                ));
            }
            _ => {
                let text = "the protocol-version envelope value must be a string";
                return Err(error(INVALID_PARAMS, text, None));
            }
        }
        no_state(method, params)?;
        fits(schema::modern(method, params), method)?;
        if method == "completion/complete" {
            Err(not_found(method))
        } else {
            Ok(())
        }
    }

    fn handle(&mut self, id: Json, method: &str, params: Option<Json>, modern: bool) {
        let field = |name: &str| params.as_ref().and_then(|p| p.get(name));
        let text = |name: &str| {
            field(name)
                .and_then(Json::as_str)
                .unwrap_or_default()
                .to_owned()
        };
        let result = match method {
            "initialize" => {
                self.accepted = true;
                self.initialize(&text("protocolVersion"))
            }
            "ping" => "{}".into(),
            "server/discover" => self.discover(),
            "tools/list" => listing("tools", self.shared.server.exposure.list(modern), modern),
            "resources/list" => listing("resources", surface().resources.clone(), modern),
            "resources/templates/list" => {
                listing("resourceTemplates", surface().templates.clone(), modern)
            }
            "prompts/list" => listing("prompts", "[]".into(), modern),
            "prompts/get" => {
                let unknown = format!("Unknown prompt: {}", text("name"));
                let (code, text) = if modern {
                    (INTERNAL_ERROR, "Internal server error")
                } else {
                    (0, &*unknown)
                };
                return self
                    .shared
                    .reply(&id, "error", &error(code, text, None).compact());
            }
            "subscriptions/listen" => return self.listen(&id, field("notifications")),
            "tools/call" => {
                let given = match field("arguments") {
                    Some(Json::Dict(items)) => items.clone(),
                    _ => Vec::new(),
                };
                let name = text("name");
                return self.dispatch(&id, modern, None, |server, finish| {
                    server.call(&name, given, finish)
                });
            }
            "resources/read" => {
                let uri = text("uri");
                return self.dispatch(&id, modern, Some(uri.clone()), |server, finish| {
                    server.read(&uri, finish)
                });
            }
            _ => {
                return self
                    .shared
                    .reply(&id, "error", &not_found(method).compact());
            }
        };
        self.shared.reply(&id, "result", &result);
    }

    fn initialize(&self, asked: &str) -> String {
        let version = HANDSHAKE_VERSIONS
            .iter()
            .find(|v| **v == asked)
            .unwrap_or(&"2025-11-25");
        format!(
            "{{\"capabilities\":{{\"experimental\":{{}},\"prompts\":{{\"listChanged\":false}},\
             \"resources\":{{\"listChanged\":false,\"subscribe\":false}},\
             \"tools\":{{\"listChanged\":false}}}},\"instructions\":{},\
             \"protocolVersion\":\"{version}\",\"serverInfo\":{}}}",
            self.instructions(),
            server_info().compact()
        )
    }

    fn discover(&self) -> String {
        format!(
            "{{\"cacheScope\":\"private\",\"capabilities\":{{\"prompts\":{{\"listChanged\":true}},\
             \"resources\":{{\"listChanged\":true,\"subscribe\":true}},\
             \"tools\":{{\"listChanged\":true}}}},\"instructions\":{},\
             \"resultType\":\"complete\",\"supportedVersions\":[\"{MODERN_VERSION}\"],\
             \"ttlMs\":0,{}}}",
            self.instructions(),
            stamp()
        )
    }

    fn instructions(&self) -> String {
        string(
            surface().instructions(&self.shared.server.exposure.mode),
            false,
        )
    }

    /// `subscriptions/listen`. The server publishes nothing, so the stream is acknowledged and
    /// then stays open until the client cancels it or leaves.
    fn listen(&mut self, id: &Json, wanted: Option<&Json>) {
        if self.listening >= MAX_SUBSCRIPTIONS {
            let full = error(INTERNAL_ERROR, "Subscription limit reached", None);
            return self.shared.reply(id, "error", &full.compact());
        }
        self.listening += 1;
        let mut honored = Vec::new();
        if let Some(Json::Dict(items)) = wanted {
            for name in [
                "toolsListChanged",
                "promptsListChanged",
                "resourcesListChanged",
            ] {
                let on = items
                    .iter()
                    .find(|(k, _)| k == name)
                    .is_some_and(|(_, v)| crate::args::is_true(v));
                if on {
                    honored.push((name.to_owned(), Json::Bool(true)));
                }
            }
            if let Some((name, Json::List(uris))) =
                items.iter().find(|(k, _)| k == "resourceSubscriptions")
                && !uris.is_empty()
            {
                honored.push((name.clone(), Json::List(uris.clone())));
            }
        }
        self.shared.begin(id);
        let params = Json::dict([
            (
                "_meta",
                Json::dict([("io.modelcontextprotocol/subscriptionId", id.clone())]),
            ),
            ("notifications", Json::Dict(honored)),
        ]);
        self.shared.output.line(format!(
            "{{\"jsonrpc\":\"2.0\",\"method\":\"notifications/subscriptions/acknowledged\",\
             \"params\":{}}}",
            params.compact()
        ));
    }

    fn dispatch(
        &self,
        id: &Json,
        modern: bool,
        uri: Option<String>,
        start: impl FnOnce(&Server, Finish) -> Route,
    ) {
        let (serial, pending) = self.shared.begin(id);
        let (shared, own) = (Arc::clone(&self.shared), Arc::clone(&pending));
        let finish: Finish = Box::new(move |outcome| {
            let (member, body) = dress(outcome, modern, uri.as_deref());
            shared.answer(serial, &own, member, &body);
        });
        match start(&self.shared.server, finish) {
            Route::Sent(ticket) => {
                if let Some(ticket) = ticket {
                    self.shared.note_ticket(&pending, ticket);
                }
            }
            Route::Work(work, finish) if work.is_in_order() => {
                let sent = |ticket| self.shared.note_ticket(&pending, ticket);
                let server = &self.shared.server;
                server.work(work, &pending.cancel, finish, &sent);
            }
            Route::Work(work, finish) => {
                let shared = Arc::clone(&self.shared);
                self.workers.run(Box::new(move || {
                    if pending.cancel.is_set() {
                        return shared.end(serial);
                    }
                    let sent = |ticket| shared.note_ticket(&pending, ticket);
                    shared.server.work(work, &pending.cancel, finish, &sent);
                }));
            }
        }
    }
}

fn not_found(method: &str) -> Json {
    error(
        METHOD_NOT_FOUND,
        "Method not found",
        Some(Json::str(method)),
    )
}

fn bad_params() -> Json {
    error(
        INVALID_PARAMS,
        "Invalid request parameters",
        Some(Json::str("")),
    )
}

/// `requestState` is a token a server seals into an unfinished answer. This one never gives one
/// out, so whatever comes back under the name is not its own.
fn no_state(method: &str, params: Option<&Json>) -> Result<(), Json> {
    let state = params
        .and_then(|p| p.get("requestState"))
        .is_some_and(|s| !s.is_null());
    if !state || !["prompts/get", "resources/read", "tools/call"].contains(&method) {
        return Ok(());
    }
    let data = Json::dict([("reason", Json::str("invalid_request_state"))]);
    Err(error(
        INVALID_PARAMS,
        "Invalid or expired requestState",
        Some(data),
    ))
}

fn fits(fit: Fit, method: &str) -> Result<(), Json> {
    match fit {
        Fit::Good => Ok(()),
        Fit::Bad => Err(bad_params()),
        Fit::Unknown | Fit::OtherEra => Err(not_found(method)),
    }
}

/// The `_meta` member of every 2026-07-28 result.
fn stamp() -> String {
    format!(
        "\"_meta\":{{\"io.modelcontextprotocol/serverInfo\":{}}}",
        server_info().compact()
    )
}

fn listing(name: &str, items: String, modern: bool) -> String {
    let mut out: Vec<(String, Json)> = vec![(name.to_owned(), Json::Raw(items.into()))];
    if modern {
        out.extend(cache_members());
    }
    finish_result(out, modern)
}

fn cache_members() -> [(String, Json); 2] {
    [
        ("cacheScope".into(), Json::str("private")),
        ("ttlMs".into(), Json::Int(0)),
    ]
}

/// Result members go out in alphabetical order, and `_meta` last.
fn finish_result(mut members: Vec<(String, Json)>, modern: bool) -> String {
    if modern {
        members.push(("resultType".into(), Json::str("complete")));
        members.sort_by(|a, b| a.0.cmp(&b.0));
    }
    let mut out = Json::Dict(members).compact();
    if modern {
        out.pop();
        out += &format!(",{}}}", stamp());
    }
    out
}

fn dress(outcome: Outcome, modern: bool, uri: Option<&str>) -> (&'static str, String) {
    let block = |text: &str| {
        Json::List(vec![Json::dict([
            ("text", Json::str(text)),
            ("type", Json::str("text")),
        ])])
    };
    let members: Vec<(String, Json)> = match outcome {
        Outcome::Error(error) => return ("error", error.compact()),
        Outcome::Text(text) => vec![
            ("content".into(), block(&text)),
            ("isError".into(), Json::Bool(false)),
            (
                "structuredContent".into(),
                Json::dict([("result", Json::Str(text))]),
            ),
        ],
        Outcome::Refused(text) => {
            vec![
                ("content".into(), block(&text)),
                ("isError".into(), Json::Bool(true)),
            ]
        }
        Outcome::Content(text) => vec![(
            "contents".into(),
            Json::List(vec![Json::dict([
                ("mimeType", Json::str("text/plain")),
                ("text", Json::Str(text)),
                ("uri", Json::str(uri.unwrap_or_default())),
            ])]),
        )],
        Outcome::Result(Json::Dict(members)) => members,
        Outcome::Result(other) => return ("result", other.compact()),
    };
    let mut members = members;
    if modern && uri.is_some() {
        members.extend(cache_members());
    }
    ("result", finish_result(members, modern))
}
