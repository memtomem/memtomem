//! What one server process remembers between calls: the current namespace and the session, and
//! what a session is told about its writes (`AppContext`, `server/tools/_provenance.py`).
//!
//! Only the thread that reads requests changes it, and a call gets its [`Ambient`] there too, so
//! every call sees the state its place in the input gives it.

use crate::names::AGENT_PREFIX;
use mm_core::pyjson::Val;
use mm_store::Store;
use mm_store::sessions::{Document, PROVENANCE_KIND};
use mm_store::write::WriteResult;
use sha2::{Digest, Sha256};
use std::collections::{BTreeSet, HashMap};
use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

/// `_WRITE_DRAIN_TIMEOUT_S`.
const DRAIN: Duration = Duration::from_secs(2);
const MAX_IDS_PER_EVENT: usize = 10_000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Session {
    pub id: String,
    /// `None` for a session without an agent of its own.
    pub agent: Option<String>,
}

#[derive(Default)]
struct Inner {
    namespace: Option<String>,
    session: Option<Session>,
    next_ticket: u64,
    tickets: BTreeSet<u64>,
    /// Sessions with a running call that changes chunks and records no event, once per call.
    untracked: Vec<String>,
    /// Sessions whose flag could not be written.
    unflagged: Vec<String>,
}

#[derive(Default)]
pub struct State {
    inner: Mutex<Inner>,
    landed: Condvar,
}

/// The state a call runs under.
#[derive(Clone, Default)]
pub struct Ambient {
    pub namespace: Option<String>,
    pub session: Option<Session>,
    _ticket: Option<Arc<Ticket>>,
}

struct Ticket {
    state: Arc<State>,
    number: u64,
}

impl Drop for Ticket {
    fn drop(&mut self) {
        self.state.lock().tickets.remove(&self.number);
        self.state.landed.notify_all();
    }
}

impl Ambient {
    pub fn agent_namespace(&self) -> Option<String> {
        let agent = self.session.as_ref()?.agent.as_ref()?;
        Some(format!("{AGENT_PREFIX}{agent}"))
    }

    /// `_resolve_agent_namespace` without an agent argument.
    pub fn write_namespace(&self) -> Option<String> {
        self.agent_namespace().or_else(|| self.namespace.clone())
    }

    pub fn session_id(&self) -> Option<&str> {
        self.session.as_ref().map(|session| session.id.as_str())
    }
}

/// What a write tells its session.
pub struct Written<'a> {
    /// The tool, as `event_type` names it.
    pub kind: &'a str,
    pub chunk_ids: &'a [String],
    /// [`mm_store`]'s chunk contexts by chunk id.
    pub contexts: &'a [(String, String)],
    /// The ids do not describe this write alone.
    pub imprecise: bool,
}

fn document<const N: usize>(items: [(&str, Val); N]) -> Document {
    items.map(|(key, value)| (key.to_owned(), value)).into()
}

fn incomplete() -> Document {
    document([("provenance_incomplete", Val::Bool(true))])
}

impl State {
    fn lock(&self) -> MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// The state for one call. A write also holds a ticket, which the end of a session waits for.
    pub fn ambient(self: &Arc<Self>, writes: bool) -> Ambient {
        let mut inner = self.lock();
        let ticket = writes.then(|| {
            inner.next_ticket += 1;
            let number = inner.next_ticket;
            inner.tickets.insert(number);
            Arc::new(Ticket {
                state: Arc::clone(self),
                number,
            })
        });
        Ambient {
            namespace: inner.namespace.clone(),
            session: inner.session.clone(),
            _ticket: ticket,
        }
    }

    pub fn namespace(&self) -> Option<String> {
        self.lock().namespace.clone()
    }

    pub fn session(&self) -> Option<Session> {
        self.lock().session.clone()
    }

    pub fn set_namespace(&self, namespace: &str) {
        self.lock().namespace = Some(namespace.to_owned());
    }

    pub fn set_session(&self, session: Option<Session>) {
        self.lock().session = session;
    }

    /// `wait_writes_drained`: whether the writes that were running have landed.
    pub fn drained(&self) -> bool {
        let deadline = Instant::now() + DRAIN;
        let mut inner = self.lock();
        let last = inner.next_ticket;
        while inner.tickets.first().is_some_and(|first| *first <= last) {
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return false;
            }
            let waited = self.landed.wait_timeout(inner, left);
            inner = waited.unwrap_or_else(PoisonError::into_inner).0;
        }
        true
    }

    /// `provenance_gap_at_end`.
    pub fn has_gap(&self, session: &str) -> bool {
        let inner = self.lock();
        let named = |sessions: &[String]| sessions.iter().any(|id| id == session);
        named(&inner.unflagged) || named(&inner.untracked)
    }

    pub fn forget_flag(&self, session: &str) {
        self.lock().unflagged.retain(|id| id != session);
    }

    /// `untracked_write`: a call that changes chunks and says nothing about them has begun.
    pub fn begin_untracked(&self) -> Option<String> {
        let mut inner = self.lock();
        let id = inner.session.as_ref()?.id.clone();
        inner.untracked.push(id.clone());
        Some(id)
    }

    pub fn end_untracked(&self, session: &str) {
        let mut inner = self.lock();
        if let Some(at) = inner.untracked.iter().position(|id| id == session) {
            inner.untracked.swap_remove(at);
        }
    }

    /// `mark_provenance_incomplete`. Never fails the write it speaks of.
    pub fn mark_incomplete(&self, store: &Store, session: &str) {
        if let Err(error) = store.patch_session(session, incomplete()) {
            let mut inner = self.lock();
            if inner
                .session
                .as_ref()
                .is_some_and(|open| open.id == session)
            {
                inner.unflagged.push(session.to_owned());
            }
            drop(inner);
            eprintln!("memtomem: provenance_flag_write_failed session_id={session}: {error}");
        }
    }

    /// `record_write_provenance`, after `_flag_imprecise_write`.
    pub fn record(&self, store: &Store, ambient: &Ambient, written: &Written) {
        let Some(session) = ambient.session_id() else {
            return;
        };
        if written.imprecise {
            self.mark_incomplete(store, session);
        }
        if written.chunk_ids.is_empty() {
            return;
        }
        let truncated = written.chunk_ids.len() > MAX_IDS_PER_EVENT;
        if let Err(error) = event(store, session, written, truncated) {
            eprintln!("memtomem: provenance_event_write_failed session_id={session}: {error}");
            self.mark_incomplete(store, session);
            return;
        }
        // The session ended while this ran, so its end may not have counted the event.
        let open = self.session().is_some_and(|open| open.id == session);
        if truncated || !open {
            self.mark_incomplete(store, session);
        }
    }
}

fn event(store: &Store, session: &str, written: &Written, truncated: bool) -> WriteResult<()> {
    let ids = written.chunk_ids;
    let count = ids.len();
    let mut content = format!("{PROVENANCE_KIND} {} chunks={count}", written.kind);
    let mut metadata = document([
        ("provenance", Val::Str(PROVENANCE_KIND.into())),
        ("chunk_count", Val::Int(count as i128)),
    ]);
    if truncated {
        content += &format!(" truncated={MAX_IDS_PER_EVENT}");
        metadata.extend(document([("truncated", Val::Bool(true))]));
    } else if !written.contexts.is_empty() {
        let known: HashMap<&str, &str> = written
            .contexts
            .iter()
            .map(|(id, context)| (id.as_str(), context.as_str()))
            .collect();
        let mut digest = Sha256::new();
        for id in ids {
            digest.update(known.get(id.as_str()).copied().unwrap_or_default());
        }
        let hex: String = digest
            .finalize()
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        metadata.extend(document([("context_sha256", Val::Str(hex))]));
    }
    let kept = &ids[..count.min(MAX_IDS_PER_EVENT)];
    store.add_session_event(session, written.kind, &content, kept, metadata)
}

/// The metadata that ends a session: how many events of each kind it has, in the order they
/// first came.
pub fn end_metadata(kinds: &[String], complete: bool) -> (Vec<(String, i64)>, Document) {
    let mut counts: Vec<(String, i64)> = Vec::new();
    for kind in kinds {
        match counts.iter_mut().find(|(known, _)| known == kind) {
            Some((_, count)) => *count += 1,
            None => counts.push((kind.clone(), 1)),
        }
    }
    let shown = counts
        .iter()
        .map(|(kind, count)| (kind.clone(), Val::Int((*count).into())))
        .collect();
    let mut metadata = document([("event_counts", Val::Dict(shown))]);
    if !complete {
        metadata.extend(incomplete());
    }
    (counts, metadata)
}
