//! What the observers hand to the processor.

use crate::lock;
use std::collections::{BTreeMap, HashSet};
use std::path::PathBuf;
use std::sync::{Condvar, Mutex};
use std::time::Instant;

#[derive(Default)]
struct State {
    events: HashSet<PathBuf>,
    /// Roots to walk, and whether events under them were lost.
    rescans: BTreeMap<String, bool>,
    /// Taken by the processor and not settled.
    in_work: HashSet<PathBuf>,
    stop: bool,
}

#[derive(Default)]
pub struct Inbox {
    state: Mutex<State>,
    arrived: Condvar,
}

pub struct Arrived {
    pub events: HashSet<PathBuf>,
    pub rescans: BTreeMap<String, bool>,
    pub stop: bool,
}

impl Inbox {
    pub fn push(&self, paths: impl IntoIterator<Item = PathBuf>) {
        let mut state = lock(&self.state);
        let before = state.events.len();
        state.events.extend(paths);
        if state.events.len() > before {
            self.arrived.notify_one();
        }
    }

    pub fn rescan(&self, root: String, lost: bool) {
        *lock(&self.state).rescans.entry(root).or_default() |= lost;
        self.arrived.notify_one();
    }

    pub fn stop(&self) {
        lock(&self.state).stop = true;
        self.arrived.notify_all();
    }

    /// Waits for something new, at most until `deadline`.
    pub fn wait(&self, deadline: Option<Instant>) -> Arrived {
        let mut state = lock(&self.state);
        loop {
            if state.stop || !state.events.is_empty() || !state.rescans.is_empty() {
                break;
            }
            let left = deadline.map(|d| d.saturating_duration_since(Instant::now()));
            state = match left {
                Some(left) if left.is_zero() => break,
                Some(left) => {
                    let waited = self.arrived.wait_timeout(state, left);
                    waited.unwrap_or_else(|e| e.into_inner()).0
                }
                None => self.arrived.wait(state).unwrap_or_else(|e| e.into_inner()),
            };
        }
        let events = std::mem::take(&mut state.events);
        state.in_work.extend(events.iter().cloned());
        Arrived {
            events,
            rescans: std::mem::take(&mut state.rescans),
            stop: state.stop,
        }
    }

    pub fn settle<'p>(&self, paths: impl IntoIterator<Item = &'p PathBuf>) {
        let mut state = lock(&self.state);
        for path in paths {
            state.in_work.remove(path);
        }
    }

    /// Every edit that was accepted and is not settled.
    pub fn unsettled(&self) -> Vec<PathBuf> {
        let state = lock(&self.state);
        state.in_work.union(&state.events).cloned().collect()
    }

    pub fn rescans_left(&self) -> Vec<String> {
        lock(&self.state).rescans.keys().cloned().collect()
    }
}
