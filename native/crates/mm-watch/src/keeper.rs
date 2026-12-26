//! Looks after what no event tells: hidden sources that came back, roots that appeared, and
//! notes replaced by links while no server ran.

use crate::probe::Prober;
use crate::process::Indexer;
use crate::{Identity, Observer, Shared, lock};
use mm_core::paths::{fold_path_form, norm_dir_prefix, norm_path};
use mm_index::engine::roots::{protected_by, retains};
use mm_store::write::{HoldReason, WriteError};
use std::collections::HashSet;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::sync::{Condvar, Mutex};
use std::time::{Duration, Instant};

const ROOT_INTERVAL: Duration = Duration::from_secs(5);
const ROOT_WAIT: Duration = Duration::from_secs(2);
const ROOT_THREADS: usize = 8;
const HELD_INTERVAL: Duration = Duration::from_secs(300);
const HELD_BATCH: usize = 100;
const HELD_WAIT: Duration = Duration::from_secs(2);
const HELD_THREADS: usize = 2;
const JOURNAL_RETRIES: [Duration; 4] = [
    Duration::ZERO,
    Duration::from_millis(100),
    Duration::from_millis(500),
    Duration::from_secs(2),
];

#[derive(Default)]
struct Flags {
    held: bool,
    stop: bool,
}

/// Wakes the keeper before its time.
#[derive(Default)]
pub(crate) struct Wake {
    flags: Mutex<Flags>,
    rung: Condvar,
}

impl Wake {
    /// A hidden source may be shown again: look now.
    pub fn held(&self) {
        lock(&self.flags).held = true;
        self.rung.notify_all();
    }

    pub fn stop(&self) {
        lock(&self.flags).stop = true;
        self.rung.notify_all();
    }

    /// Waits this long; `true` as soon as the watcher stops.
    pub fn stopped_within(&self, wait: Duration) -> bool {
        self.until(Instant::now() + wait, |f| f.stop).stop
    }

    fn until(&self, deadline: Instant, enough: impl Fn(&Flags) -> bool) -> Flags {
        let mut flags = lock(&self.flags);
        while !enough(&flags) {
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                break;
            }
            let waited = self.rung.wait_timeout(flags, left);
            flags = waited.unwrap_or_else(|e| e.into_inner()).0;
        }
        Flags {
            held: std::mem::take(&mut flags.held),
            stop: flags.stop,
        }
    }
}

/// `_watch_root_identity`: which directory the path names now.
pub(crate) fn identity(path: &Path) -> Option<Identity> {
    look(path).ok()
}

/// `Err(true)` when the path is certainly not there.
fn look(path: &Path) -> Result<Identity, bool> {
    let meta = std::fs::metadata(path)
        .map_err(|e| matches!(e.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory))?;
    if !meta.is_dir() {
        return Err(true);
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        Ok((meta.dev(), meta.ino()))
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        Ok((meta.creation_time(), 0))
    }
}

pub(crate) fn run(shared: &Shared) {
    let mut held = Held::new(shared);
    let roots = Prober::new(ROOT_THREADS);
    let mut next_held = Instant::now();
    let mut next_roots = Instant::now() + ROOT_INTERVAL;
    loop {
        let has_observer = lock(&shared.watching).observer.is_some();
        let next = if has_observer {
            next_held.min(next_roots)
        } else {
            next_held
        };
        let flags = shared.wake.until(next, |f| f.held || f.stop);
        if flags.stop {
            return;
        }
        if has_observer && Instant::now() >= next_roots {
            check_roots(shared, &roots);
            next_roots = Instant::now() + ROOT_INTERVAL;
        }
        if flags.held || Instant::now() >= next_held {
            next_held = Instant::now()
                + match held.check() {
                    true => HELD_INTERVAL,
                    false => Duration::ZERO,
                };
        }
    }
}

/// `_recheck_watch_roots`: watches a directory that came back or was replaced, and has it walked.
fn check_roots(shared: &Shared, prober: &Prober) {
    let names: Vec<String> = {
        let watching = lock(&shared.watching);
        if let Some(Observer::Poll(poller)) = &watching.observer {
            poller.relieve();
        }
        watching.roots.keys().cloned().collect()
    };
    // One call for all of them while every mount answers.
    let all = names.clone();
    let mut looks = prober.run("", ROOT_WAIT, move || {
        all.iter().map(|r| look(Path::new(r))).collect::<Vec<_>>()
    });
    for (i, name) in names.iter().enumerate() {
        let look = match &mut looks {
            Some(looks) => looks[i],
            None => {
                let path = PathBuf::from(name);
                prober
                    .run(name, ROOT_WAIT, move || look(&path))
                    .unwrap_or(Err(false))
            }
        };
        let mut watching = lock(&shared.watching);
        let Some(known) = watching.roots.get(name).copied() else {
            continue;
        };
        let Some(observer) = &watching.observer else {
            return;
        };
        let id = match look {
            Ok(id) => id,
            Err(gone) => {
                if let (true, Observer::Native(native)) = (gone, observer) {
                    native.lost(name);
                }
                continue;
            }
        };
        if observer.is_live(name) && known == Some(id) {
            continue;
        }
        if observer.watch(name).is_ok() {
            watching.roots.insert(name.clone(), Some(id));
            drop(watching);
            shared.log(&format!("watching {name} again; rescanning it"));
            shared.inbox.rescan(name.clone(), false);
        }
    }
}

/// `source_state`, and whether the path itself is a link.
fn state(path: &Path) -> (State, bool) {
    let link = std::fs::symlink_metadata(path).is_ok_and(|m| m.is_symlink());
    let state = match std::fs::metadata(path) {
        Ok(_) => State::Present,
        Err(e) if matches!(e.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => {
            State::Missing
        }
        Err(_) => State::Unavailable,
    };
    (state, link)
}

#[derive(Clone, Copy, PartialEq)]
enum State {
    Present,
    Missing,
    Unavailable,
}

struct Held<'s> {
    shared: &'s Shared,
    indexer: Indexer<'s>,
    prober: Prober,
    cursor: usize,
    /// Sources of the first list still to be looked at without a pause.
    startup: Option<usize>,
}

impl<'s> Held<'s> {
    fn new(shared: &'s Shared) -> Self {
        Self {
            shared,
            indexer: Indexer::new(shared),
            prober: Prober::new(HELD_THREADS),
            cursor: 0,
            startup: None,
        }
    }

    /// One batch of `_recheck_held_loop`. `false` when the next one follows at once.
    fn check(&mut self) -> bool {
        let store = &self.shared.parts.store;
        let lists = store
            .held_sources()
            .and_then(|held| Ok((held, store.pending_sources()?)));
        let (mut held, pending) = match lists {
            Ok(lists) => lists,
            Err(e) => {
                self.shared
                    .log(&format!("could not read the hidden sources: {e}"));
                return true;
            }
        };
        let known: HashSet<String> = held.iter().cloned().collect();
        held.extend(pending.iter().filter(|p| !known.contains(*p)).cloned());
        let pending: HashSet<String> = pending.into_iter().collect();
        let left = self.startup.unwrap_or(held.len()).min(held.len());
        if held.is_empty() {
            self.startup = Some(0);
            return true;
        }
        let mut done = 0;
        for i in 0..held.len().min(HELD_BATCH) {
            if self.shared.stopping() {
                return true;
            }
            if self.prober.stuck() >= HELD_THREADS {
                self.shared
                    .log("checks of hidden sources hang; waiting before the next one");
                self.cursor = (self.cursor + done) % held.len();
                self.startup = Some(left.saturating_sub(done));
                return true;
            }
            done += 1;
            let source = &held[(self.cursor + i) % held.len()];
            let path = PathBuf::from(source);
            if let Some((state, link)) = self.prober.run(source, HELD_WAIT, move || state(&path)) {
                self.settle(source, state, link, pending.contains(source));
            }
        }
        self.cursor = (self.cursor + done) % held.len();
        let left = left.saturating_sub(done);
        self.startup = Some(left);
        left == 0
    }

    fn settle(&mut self, source: &str, state: State, link: bool, pending: bool) {
        let live = self.indexer.live();
        let env = &self.shared.parts.env;
        let path = Path::new(source);
        let store = &self.shared.parts.store;
        let unresolved = || match pending {
            true => store.transaction(|w| w.hold(source, &HoldReason::WatchUnresolved)),
            false => Ok(false),
        };
        let done: Result<bool, String> = match state {
            State::Present => match protected_by(env, path, &live.roots) {
                Ok(true) => self.restore(source),
                Ok(false) => store
                    .transaction(|w| w.release_present(source))
                    .inspect(|shown| {
                        if *shown {
                            self.shared.parts.cache.clear();
                            self.shared.wake.held();
                        }
                    })
                    .map_err(|e: WriteError| e.to_string()),
                Err(e) => Err(e.to_string()),
            },
            State::Missing if !link && self.retained(source) => store
                .transaction(|w| w.release_absence_hold(source))
                .and_then(|shown| {
                    if shown {
                        self.shared.parts.cache.clear();
                        self.shared.wake.held();
                        return Ok(true);
                    }
                    unresolved()
                })
                .map_err(|e| e.to_string()),
            _ => unresolved().map_err(|e| e.to_string()),
        };
        if let Err(e) = done {
            self.shared
                .log(&format!("could not settle the hidden source {source}: {e}"));
        }
    }

    /// Indexes a source that is there again.
    fn restore(&mut self, source: &str) -> Result<bool, String> {
        let store = &self.shared.parts.store;
        let path = Path::new(source);
        // The index run follows a link, so the key it was stored under is held first.
        if norm_path(path).map_err(|e| e.to_string())? != fold_path_form(source)
            && store
                .transaction(|w| w.hold(source, &HoldReason::Relinked))
                .map_err(|e: WriteError| e.to_string())?
        {
            self.shared.parts.cache.clear();
        }
        let stats = self.indexer.index_file(path).map_err(|e| e.to_string())?;
        if !stats.unsupported.is_empty() {
            crate::process::record(self.shared, &[path.to_owned()]);
        }
        let hidden = store
            .with_writer(|w| w.hold_snapshot(source))
            .map_err(|e: WriteError| e.to_string())?;
        if hidden.is_none() {
            self.shared.wake.held();
        }
        Ok(true)
    }

    /// `RetainRule.retains_key`. A directory that cannot be resolved retains nothing.
    fn retained(&mut self, source: &str) -> bool {
        let live = self.indexer.live();
        let env = &self.shared.parts.env;
        let usable = |dirs: &[String]| -> Vec<String> {
            let ok = |d: &&String| norm_dir_prefix(env, d).is_ok();
            dirs.iter().filter(ok).cloned().collect()
        };
        let retain = &live.config.indexing.retain_missing_dirs;
        !retain.is_empty()
            && retains(
                env,
                &fold_path_form(source),
                &usable(retain),
                &usable(&live.roots),
            )
            .unwrap_or(false)
    }
}

/// `_journal_relinked_keys`: hides each note that was replaced by a link while no watcher ran.
/// Its own thread, because a mount that hangs holds up only this.
pub(crate) fn journal_relinked(shared: &Shared) {
    let store = &shared.parts.store;
    let candidates = match store.orphan_candidates() {
        Ok(candidates) => candidates,
        Err(e) => {
            return shared.log(&format!("could not look for notes replaced by links: {e}"));
        }
    };
    for key in candidates {
        if shared.stopping() {
            return;
        }
        let link = std::fs::symlink_metadata(&key).is_ok_and(|m| m.is_symlink());
        // Indexing lifts a hold only under the folded key.
        if !link || fold_path_form(&key) != key.as_str() {
            continue;
        }
        let mut failure = None;
        for pause in JOURNAL_RETRIES {
            std::thread::sleep(pause);
            match store.journal_removed(std::slice::from_ref(&key)) {
                Ok(hidden) => {
                    failure = None;
                    if !hidden.is_empty() {
                        shared.parts.cache.clear();
                        shared.wake.held();
                    }
                    break;
                }
                Err(e) => failure = Some(e),
            }
        }
        if let Some(e) = failure {
            shared.log(&format!("could not hide {key}, now a link: {e}"));
        }
    }
}
