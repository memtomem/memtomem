//! `indexing/debounce.py`: the queue behind `mm index --debounce-window`, `--flush` and
//! `--status`. The file and its lock are shared with Python.

use super::locks::queue_lock;
use mm_core::isotime::now_us;
use mm_core::paths::{Env, expanduser_in};
use mm_core::py;
use mm_core::pyjson::{self, JsonError};
use serde_json::{Map, Value, json};
use std::path::{Path, PathBuf};

const VERSION: i64 = 2;
pub const MAX_DRAIN_ATTEMPTS: i64 = 5;
const CLAIM_LEASE_S: f64 = 3600.0;
const CLAIM_FUTURE_SKEW_S: f64 = 5.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorKind {
    Unreadable,
    Corrupt,
    UnsupportedVersion,
    Claim,
}

impl ErrorKind {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Unreadable => "unreadable",
            Self::Corrupt => "corrupt",
            Self::UnsupportedVersion => "unsupported_version",
            Self::Claim => "claim",
        }
    }
}

/// `DebounceQueueError`: the queue cannot be read safely, and is left as it is.
#[derive(Debug, Clone, PartialEq, thiserror::Error)]
#[error("{message}")]
pub struct QueueError {
    pub message: String,
    pub kind: ErrorKind,
}

type Res<T> = Result<T, QueueError>;

fn error<T>(kind: ErrorKind, message: impl Into<String>) -> Res<T> {
    Err(QueueError {
        message: message.into(),
        kind,
    })
}

#[derive(Debug, Clone, PartialEq)]
struct Entry {
    first_seen: f64,
    last_seen: f64,
    namespace: Value,
    force: bool,
    attempts: i64,
    claim_id: Option<String>,
    claimed_at: Option<f64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Settled {
    Indexed,
    Skipped,
}

/// Why a queued path was not indexed. `message` is `repr(exc)`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Failure {
    pub message: String,
    pub retryable: bool,
}

/// `DrainResult`. Messages are `repr(exc)`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct DrainResult {
    pub indexed: Vec<String>,
    pub skipped: Vec<String>,
    /// Kept in the queue for another attempt.
    pub errors: Vec<(String, String)>,
    /// Given up on.
    pub dropped: Vec<(String, String)>,
    /// The part of `dropped` that ran out of attempts.
    pub retryable_dropped: Vec<(String, String)>,
    pub remaining: usize,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Status {
    pub depth: usize,
    pub oldest_first_seen: Option<f64>,
    pub oldest_path: Option<String>,
    pub queue_path: PathBuf,
}

/// `queue_path()`.
pub fn queue_path(env: &Env) -> mm_core::error::Result<PathBuf> {
    let set = env
        .get("MEMTOMEM_INDEX_DEBOUNCE_QUEUE")
        .filter(|v| !v.is_empty());
    match set {
        Some(path) => expanduser_in(env, Path::new(path)),
        None => expanduser_in(env, Path::new("~/.memtomem/index_debounce_queue.json")),
    }
}

fn now() -> f64 {
    now_us() as f64 / 1e6
}

fn type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(n) if n.is_f64() => "float",
        Value::Number(_) => "int",
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

/// `float(v)`.
fn float(v: &Value) -> Result<f64, String> {
    match v {
        Value::Number(n) => Ok(n.as_f64().unwrap_or(f64::INFINITY)),
        Value::Bool(b) => Ok(f64::from(u8::from(*b))),
        Value::String(s) => py::float_from_str(s)
            .ok_or_else(|| format!("could not convert string to float: {}", py::repr_str(s))),
        _ => Err(format!(
            "float() argument must be a string or a real number, not '{}'",
            type_name(v)
        )),
    }
}

/// `int(v)`.
fn int(v: &Value) -> Result<i64, String> {
    match v {
        Value::String(s) => py::int_from_str(s)
            .ok()
            .and_then(|n| i64::try_from(n).ok())
            .ok_or_else(|| {
                let shown = py::repr_str(s);
                format!("invalid literal for int() with base 10: {shown}")
            }),
        Value::Number(_) | Value::Bool(_) => Ok(float(v)?.trunc() as i64),
        _ => Err(format!(
            "int() argument must be a string, a bytes-like object or a real number, not '{}'",
            type_name(v)
        )),
    }
}

/// Why an entry is refused: an exception of the conversions, which the loader words, or its own.
enum Refused {
    Conversion(String),
    Rule(&'static str),
}

impl From<String> for Refused {
    fn from(message: String) -> Self {
        Self::Conversion(message)
    }
}

impl From<&'static str> for Refused {
    fn from(message: &'static str) -> Self {
        Self::Rule(message)
    }
}

impl Entry {
    fn read(v: &Value) -> Result<Entry, Refused> {
        let Value::Object(d) = v else {
            return Err("queue entry is not a JSON object".into());
        };
        let time = |key: &str| float(d.get(key).ok_or_else(|| py::repr_str(key))?);
        let (first_seen, last_seen) = (time("first_seen")?, time("last_seen")?);
        let attempts = d.get("attempts").map_or(Ok(0), int)?;
        let claimed_at = match d.get("claimed_at") {
            None | Some(Value::Null) => None,
            Some(v) => Some(float(v)?),
        };
        if !first_seen.is_finite() || !last_seen.is_finite() {
            return Err("queue timestamps must be finite".into());
        }
        if claimed_at.is_some_and(|c| !c.is_finite()) {
            return Err("claim timestamp must be finite".into());
        }
        if attempts < 0 {
            return Err("queue attempts must be non-negative".into());
        }
        let force = match d.get("force") {
            None => false,
            Some(Value::Bool(b)) => *b,
            Some(_) => return Err("queue force flag must be boolean".into()),
        };
        let claim_id = match d.get("claim_id") {
            None | Some(Value::Null) => None,
            Some(Value::String(s)) => Some(s.clone()),
            Some(_) => return Err("queue claim_id must be a string".into()),
        };
        let namespace = d.get("namespace").cloned().unwrap_or(Value::Null);
        Ok(Entry {
            first_seen,
            last_seen,
            namespace,
            force,
            attempts,
            claim_id,
            claimed_at,
        })
    }

    fn write(&self) -> Value {
        json!({
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "namespace": self.namespace,
            "force": self.force,
            "attempts": self.attempts,
            "claim_id": self.claim_id,
            "claimed_at": self.claimed_at,
        })
    }

    fn claimable(&self, now: f64) -> Res<bool> {
        if self.claim_id.is_none() {
            return Ok(true);
        }
        let Some(claimed_at) = self.claimed_at else {
            return error(
                ErrorKind::Claim,
                "claimed queue entry is missing claimed_at",
            );
        };
        if claimed_at > now + CLAIM_FUTURE_SKEW_S {
            return error(ErrorKind::Claim, "queue claim timestamp is in the future");
        }
        Ok(now - claimed_at >= CLAIM_LEASE_S)
    }

    fn unclaim(&mut self) {
        self.claim_id = None;
        self.claimed_at = None;
    }
}

type Entries = Vec<(String, Entry)>;

fn load(path: &Path) -> Res<Entries> {
    let shown = path.display();
    let bytes = match std::fs::read(path) {
        Ok(bytes) => bytes,
        Err(e) if mm_core::paths::means_absent(&e) => return Ok(Vec::new()),
        Err(e) => {
            let text = mm_core::error::open_error_text(&e, path);
            return error(
                ErrorKind::Unreadable,
                format!("debounce queue {shown} is unreadable: {text}"),
            );
        }
    };
    let corrupt = |e: &dyn std::fmt::Display| QueueError {
        message: format!("debounce queue {shown} is unreadable: {e}"),
        kind: ErrorKind::Corrupt,
    };
    let text = py::decode_utf8(&bytes).map_err(|e| corrupt(&e))?;
    // For its error text; what it accepts beyond JSON is no queue either.
    pyjson::loads(text).map_err(|e| match e {
        JsonError::Decode(why) => corrupt(&why),
        JsonError::Unsupported(what) => corrupt(&what),
    })?;
    let raw: Value = serde_json::from_str(text).map_err(|e| corrupt(&e))?;
    let Value::Object(root) = raw else {
        return error(
            ErrorKind::Corrupt,
            format!("debounce queue {shown} root is not a JSON object"),
        );
    };
    match root.get("version").map(|v| (v, v.as_i64())) {
        None => {}
        Some((_, Some(v))) if (1..=VERSION).contains(&v) => {}
        Some((_, Some(v))) if v > VERSION => {
            return error(
                ErrorKind::UnsupportedVersion,
                format!("debounce queue {shown} has unsupported version {v}; refusing data loss"),
            );
        }
        Some((v, _)) => {
            let v = match v {
                Value::String(s) => py::repr_str(s),
                Value::Bool(b) => if *b { "True" } else { "False" }.to_owned(),
                Value::Null => "None".to_owned(),
                v => v.to_string(),
            };
            return error(
                ErrorKind::Corrupt,
                format!("debounce queue {shown} has a malformed version {v}"),
            );
        }
    }
    let empty = Map::new();
    let entries = match root.get("entries") {
        None => &empty,
        Some(Value::Object(entries)) => entries,
        Some(_) => {
            return error(
                ErrorKind::Corrupt,
                format!("debounce queue {shown} entries are not a JSON object"),
            );
        }
    };
    entries
        .iter()
        .map(|(p, d)| match Entry::read(d) {
            Ok(entry) => Ok((p.clone(), entry)),
            Err(Refused::Rule(why)) => error(ErrorKind::Corrupt, why),
            Err(Refused::Conversion(why)) => error(
                ErrorKind::Corrupt,
                format!("debounce queue {shown} has an invalid entry: {why}"),
            ),
        })
        .collect()
}

fn random_hex() -> Res<String> {
    let mut bytes = [0u8; 16];
    match getrandom::fill(&mut bytes) {
        Ok(()) => Ok(bytes.iter().map(|b| format!("{b:02x}")).collect()),
        Err(e) => error(ErrorKind::Unreadable, format!("no random source: {e}")),
    }
}

fn save(path: &Path, entries: &Entries) -> Res<()> {
    let map: Map<String, Value> = entries
        .iter()
        .map(|(p, e)| (p.clone(), e.write()))
        .collect();
    let text = serde_json::to_string_pretty(&json!({ "version": VERSION, "entries": map }))
        .unwrap_or_default();
    let text = ascii_only(&text);
    let temp = path.with_file_name(format!(".debounce.{}.tmp", &random_hex()?[..12]));
    let written = write_private(&temp, &text).and_then(|()| std::fs::rename(&temp, path));
    written.or_else(|e| {
        let _ = std::fs::remove_file(&temp);
        let text = mm_core::error::open_error_text(&e, path);
        error(
            ErrorKind::Unreadable,
            format!("debounce queue {} not saved: {text}", path.display()),
        )
    })
}

/// `ensure_ascii`: outside strings the text has none of the characters this escapes.
fn ascii_only(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        if matches!(c, ' '..='~' | '\n') {
            out.push(c);
        } else {
            for unit in c.encode_utf16(&mut [0; 2]) {
                out += &format!("\\u{unit:04x}");
            }
        }
    }
    out
}

fn write_private(path: &Path, text: &str) -> std::io::Result<()> {
    use std::io::Write;
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    options.open(path)?.write_all(text.as_bytes())
}

/// `f` on the entries under the lock; they are saved if it says so.
fn locked<T>(path: &Path, f: impl FnOnce(&mut Entries) -> Res<(T, bool)>) -> Res<T> {
    let _lock = queue_lock(path).or_else(|e| {
        let text = mm_core::error::open_error_text(&e, path);
        error(
            ErrorKind::Unreadable,
            format!("debounce queue {} not locked: {text}", path.display()),
        )
    })?;
    let mut entries = load(path)?;
    let (out, changed) = f(&mut entries)?;
    if changed {
        save(path, &entries)?;
    }
    Ok(out)
}

/// Records one path's latest write. The latest caller's namespace and force apply, and a write
/// that lands while an older revision is being indexed is new work.
pub fn enqueue(queue: &Path, path: &str, namespace: Option<&str>, force: bool) -> Res<()> {
    let ts = now();
    let namespace = namespace.map_or(Value::Null, Value::from);
    locked(queue, |entries| {
        let first_seen = entries
            .iter()
            .find(|(p, _)| p == path)
            .map_or(ts, |(_, old)| old.first_seen);
        let entry = Entry {
            first_seen,
            last_seen: ts,
            namespace,
            force,
            attempts: 0,
            claim_id: None,
            claimed_at: None,
        };
        match entries.iter_mut().find(|(p, _)| p == path) {
            Some(slot) => slot.1 = entry,
            None => entries.push((path.to_string(), entry)),
        }
        Ok(((), true))
    })
}

type Indexer<'i> = &'i mut dyn FnMut(&str, Option<&str>, bool) -> Result<Settled, Failure>;

/// `drain_ready`: indexes the entries silent for at least `window` seconds.
pub fn drain_ready(queue: &Path, window: f64, indexer: Indexer) -> Res<DrainResult> {
    drain(queue, |e, now| now - e.last_seen >= window, indexer)
}

/// `drain_all`: indexes every entry.
pub fn drain_all(queue: &Path, indexer: Indexer) -> Res<DrainResult> {
    drain(queue, |_, _| true, indexer)
}

fn drain(queue: &Path, ready: impl Fn(&Entry, f64) -> bool, indexer: Indexer) -> Res<DrainResult> {
    let ts = now();
    let claims = locked(queue, |entries| {
        let mut claims = Vec::new();
        for (path, entry) in entries.iter_mut() {
            if ready(entry, ts) && entry.claimable(ts)? {
                let id = random_hex()?;
                entry.claim_id = Some(id.clone());
                entry.claimed_at = Some(ts);
                claims.push((path.clone(), id, entry.clone()));
            }
        }
        let any = !claims.is_empty();
        Ok((claims, any))
    })?;

    let mut result = DrainResult::default();
    let mut outcomes = Vec::new();
    for (path, id, entry) in &claims {
        // An earlier slow file may have outlived this entry's lease.
        let ours = locked(queue, |entries| {
            let current = entries.iter_mut().find(|(p, _)| p == path);
            match current.filter(|(_, e)| e.claim_id.as_deref() == Some(id)) {
                Some((_, e)) => {
                    e.claimed_at = Some(now());
                    Ok((true, true))
                }
                None => Ok((false, false)),
            }
        })?;
        if !ours {
            continue;
        }
        let outcome = indexer(path, entry.namespace.as_str(), entry.force);
        match &outcome {
            Ok(Settled::Indexed) => result.indexed.push(path.clone()),
            Ok(Settled::Skipped) => result.skipped.push(path.clone()),
            Err(_) => {}
        }
        outcomes.push((path, id, outcome));
    }

    locked(queue, |entries| {
        for (path, id, outcome) in outcomes {
            let at = entries
                .iter()
                .position(|(p, e)| p == path && e.claim_id.as_deref() == Some(id));
            let Some(at) = at else { continue };
            let Err(failure) = outcome else {
                entries.remove(at);
                continue;
            };
            let item = (path.clone(), failure.message);
            if !failure.retryable {
                entries.remove(at);
                result.dropped.push(item);
                continue;
            }
            let entry = &mut entries[at].1;
            entry.unclaim();
            entry.attempts += 1;
            if entry.attempts < MAX_DRAIN_ATTEMPTS {
                result.errors.push(item);
            } else {
                entries.remove(at);
                result.dropped.push(item.clone());
                result.retryable_dropped.push(item);
            }
        }
        result.remaining = entries.len();
        Ok((result, true))
    })
}

/// The queued paths a drain that begins now indexes: all of them, or with `written` those silent
/// for its window once its path has been queued again. One that another drain has claimed is left
/// to it. Read without the lock; an entry that is due soon is counted.
pub fn due(queue: &Path, written: Option<(f64, &str)>) -> Res<Vec<String>> {
    const SOON_S: f64 = 2.0;
    let mut entries = load(queue)?;
    let now = now();
    entries.retain(|(path, e)| match written {
        Some((window, written)) if path == written => SOON_S >= window,
        _ if !e.claimable(now + SOON_S).unwrap_or(true) => false,
        Some((window, _)) => now + SOON_S - e.last_seen >= window,
        None => true,
    });
    Ok(entries.into_iter().map(|(path, _)| path).collect())
}

/// `status_snapshot`: read without the lock, for display only.
pub fn status(queue: &Path) -> Res<Status> {
    let entries = load(queue)?;
    let mut oldest: Option<&(String, Entry)> = None;
    for e in &entries {
        if oldest.is_none_or(|o| e.1.first_seen < o.1.first_seen) {
            oldest = Some(e);
        }
    }
    Ok(Status {
        depth: entries.len(),
        oldest_first_seen: oldest.map(|o| o.1.first_seen),
        oldest_path: oldest.map(|o| o.0.clone()),
        queue_path: queue.to_owned(),
    })
}

#[cfg(test)]
mod tests {
    use super::{due, now};
    use serde_json::{Map, json};

    #[test]
    fn a_queued_path_is_due_when_a_drain_would_index_it() {
        let queue = std::env::temp_dir().join(format!("mm-due-{}.json", std::process::id()));
        let written = |ages: &[(&str, f64)]| {
            let entries: Map<_, _> = ages
                .iter()
                .map(|(path, age)| {
                    let at = now() - age;
                    (
                        (*path).to_owned(),
                        json!({"first_seen": at, "last_seen": at}),
                    )
                })
                .collect();
            let text = json!({"version": 2, "entries": entries}).to_string();
            std::fs::write(&queue, text).unwrap();
        };
        written(&[
            ("/old", 60.0),
            ("/soon", 4.0),
            ("/new", 0.5),
            ("/again", 60.0),
        ]);
        assert_eq!(due(&queue, None).unwrap().len(), 4);
        // Queueing `/again` starts its time anew.
        let found = |window| due(&queue, Some((window, "/again"))).unwrap();
        assert_eq!(found(5.0), ["/old", "/soon"]);
        assert_eq!(found(3600.0), [""; 0]);
        assert_eq!(found(0.0).len(), 4);
        let claimed = |ago: f64| {
            let at = now() - ago;
            let entry =
                json!({"first_seen": 1.0, "last_seen": 1.0, "claim_id": "x", "claimed_at": at});
            let text = json!({"version": 2, "entries": {"/a": entry}}).to_string();
            std::fs::write(&queue, text).unwrap();
            due(&queue, None).unwrap().len()
        };
        assert_eq!(claimed(10.0), 0);
        assert_eq!(claimed(3599.0), 1);
        // A claim from the future is for the drain to refuse.
        assert_eq!(claimed(-60.0), 1);
        std::fs::remove_file(&queue).unwrap();
        assert!(due(&queue, None).unwrap().is_empty());
    }
}
