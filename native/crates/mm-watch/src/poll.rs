//! The polling backend: walks each root at an interval and reports what changed.
//!
//! One thread serves every root. When a walk hangs, another thread takes over the other roots.

use crate::events::Sink;
use crate::lock;
use crate::snapshot::{NoSnapshot, Snapshot};
use mm_index::chunking::ChunkOptions;
use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

const HUNG: Duration = Duration::from_secs(2);
const MAX_THREADS: usize = 8;

struct Root {
    /// `None` until the first walk ends.
    last: Option<(Snapshot, Arc<ChunkOptions>)>,
    next: Instant,
    busy_since: Option<Instant>,
    /// The root was there on the last walk.
    live: bool,
    /// Tells a walk that the root was registered again meanwhile.
    turn: u64,
}

struct State {
    roots: HashMap<String, Root>,
    options: Arc<ChunkOptions>,
    threads: usize,
    idle: usize,
    turns: u64,
    stop: bool,
}

struct Inner {
    state: Mutex<State>,
    changed: Condvar,
    interval: Duration,
    sink: Arc<dyn Sink>,
}

impl Inner {
    /// Waits until each root was walked with the options in force, or a walk hangs.
    fn walked(&self) {
        let give_up = Instant::now() + HUNG;
        let mut state = lock(&self.state);
        loop {
            let current = |r: &Root| {
                r.last
                    .as_ref()
                    .is_some_and(|(_, with)| Arc::ptr_eq(with, &state.options))
            };
            let left = give_up.saturating_duration_since(Instant::now());
            if left.is_zero() || state.roots.values().all(|r| !r.live || current(r)) {
                return;
            }
            let waited = self.changed.wait_timeout(state, left);
            state = waited.unwrap_or_else(|e| e.into_inner()).0;
        }
    }
}

pub struct Poller(Arc<Inner>);

impl Poller {
    /// Takes the first snapshot of every root before it returns, so a change made after that is
    /// seen. A root that does not answer in time is walked in the background.
    pub fn start(
        roots: &[String],
        interval: Duration,
        options: Arc<ChunkOptions>,
        sink: Arc<dyn Sink>,
    ) -> std::io::Result<Self> {
        let poller = Self(Arc::new(Inner {
            state: Mutex::new(State {
                roots: HashMap::new(),
                options,
                threads: 0,
                idle: 0,
                turns: 0,
                stop: false,
            }),
            changed: Condvar::new(),
            interval,
            sink,
        }));
        for root in roots {
            poller.watch(root);
        }
        spawn(&poller.0)?;
        poller.0.walked();
        Ok(poller)
    }

    /// Starts over with a new first snapshot.
    pub fn watch(&self, root: &str) {
        let mut state = lock(&self.0.state);
        state.turns += 1;
        let turn = state.turns;
        let fresh = Root {
            last: None,
            next: Instant::now(),
            busy_since: None,
            live: true,
            turn,
        };
        state.roots.insert(root.to_owned(), fresh);
        self.0.changed.notify_all();
    }

    pub fn unwatch(&self, root: &str) {
        lock(&self.0.state).roots.remove(root);
    }

    pub fn is_live(&self, root: &str) -> bool {
        lock(&self.0.state).roots.get(root).is_some_and(|r| r.live)
    }

    /// Walks from now on list these files. Every root is walked once before this returns, so that
    /// a file of a new extension counts as new only when it is made later.
    pub fn set_options(&self, options: Arc<ChunkOptions>) {
        let mut state = lock(&self.0.state);
        state.options = options;
        for root in state.roots.values_mut() {
            root.next = Instant::now();
        }
        drop(state);
        self.0.changed.notify_all();
        self.0.walked();
    }

    /// Puts another thread to work when every one is held up. Called now and then.
    pub fn relieve(&self) {
        let state = lock(&self.0.state);
        let hung = state
            .roots
            .values()
            .any(|r| r.busy_since.is_some_and(|t| t.elapsed() > HUNG));
        let short = hung && state.idle == 0 && state.threads < MAX_THREADS;
        drop(state);
        if short {
            let _ = spawn(&self.0);
        }
    }
}

impl Drop for Poller {
    /// Does not wait: a walk may hang.
    fn drop(&mut self) {
        lock(&self.0.state).stop = true;
        self.0.changed.notify_all();
    }
}

fn spawn(inner: &Arc<Inner>) -> std::io::Result<()> {
    lock(&inner.state).threads += 1;
    let shared = inner.clone();
    let started = std::thread::Builder::new()
        .name("mm-watch-poll".into())
        .stack_size(512 * 1024)
        .spawn(move || work(&shared));
    if started.is_err() {
        lock(&inner.state).threads -= 1;
    }
    started.map(drop)
}

/// Roots due within this time are walked in one go, so that many roots cost one wake-up.
const SLACK: Duration = Duration::from_millis(50);

fn work(inner: &Inner) {
    let mut state = lock(&inner.state);
    while !state.stop {
        let now = Instant::now();
        let free = |r: &Root| r.live && r.busy_since.is_none();
        let due = state
            .roots
            .iter()
            .filter(|(_, r)| free(r))
            .min_by_key(|(_, r)| r.next)
            .map(|(name, r)| (name.clone(), r.next));
        let Some((name, _)) = due.clone().filter(|(_, next)| *next <= now + SLACK) else {
            // One thread is enough once nothing hangs.
            if state.idle > 0 {
                break;
            }
            state.idle += 1;
            state = match due {
                Some((_, next)) => {
                    let waited = inner.changed.wait_timeout(state, next - now);
                    waited.unwrap_or_else(|e| e.into_inner()).0
                }
                None => {
                    let waited = inner.changed.wait(state);
                    waited.unwrap_or_else(|e| e.into_inner())
                }
            };
            state.idle -= 1;
            continue;
        };
        let options = state.options.clone();
        let Some(root) = state.roots.get_mut(&name) else {
            continue;
        };
        root.busy_since = Some(now);
        let turn = root.turn;
        let last = root.last.take();
        drop(state);

        let taken = Snapshot::take(Path::new(&name), &options);
        let mut changes = None;
        let (kept, live) = match (taken, last) {
            (Ok(new), Some((old, with))) => {
                changes = Some(old.changes(&new, &with));
                (Some((new, options)), true)
            }
            (Ok(new), None) => (Some((new, options)), true),
            // No file counts as deleted: the whole root went away, as a disk does.
            (Err(NoSnapshot::Gone), _) => (None, false),
            (Err(NoSnapshot::Failed), last) => (last, true),
        };

        state = lock(&inner.state);
        let current = match state.roots.get_mut(&name) {
            Some(root) if root.turn == turn => {
                root.last = kept;
                root.live = live;
                root.busy_since = None;
                root.next = now + inner.interval;
                true
            }
            _ => false,
        };
        inner.changed.notify_all();
        if current
            && !state.stop
            && let Some(changes) = changes
        {
            drop(state);
            inner.sink.changed(changes.changed, changes.removed);
            state = lock(&inner.state);
        }
    }
    state.threads -= 1;
}
