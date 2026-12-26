//! Turns settled bursts of changed files into index runs: `_process_events` and what it calls.

use crate::{Live, Shared, key, lock, millis, root_spellings};
use mm_core::py;
use mm_index::engine::roots::{protected_by, resolve_path};
use mm_index::engine::{Engine, EngineError, RunOptions, RunStats};
use mm_store::write::{HoldReason, WriteError};
use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};
use unicode_normalization::UnicodeNormalization;

/// Passes per file or root that may fail in a way worth retrying. Each can call an embedding
/// provider, so an outage is not retried forever.
const MAX_ATTEMPTS: u32 = 3;
const BACKFILL_RETRY: Duration = Duration::from_secs(5);

/// An engine for the configuration in force, made again when that changes.
pub(crate) struct Indexer<'s> {
    shared: &'s Shared,
    live: Arc<Live>,
    engine: Option<Engine<'s>>,
}

impl<'s> Indexer<'s> {
    pub fn new(shared: &'s Shared) -> Self {
        Self {
            shared,
            live: shared.live(),
            engine: None,
        }
    }

    pub fn live(&mut self) -> Arc<Live> {
        let now = self.shared.live();
        if !Arc::ptr_eq(&now, &self.live) {
            self.live = now;
            self.engine = None;
        }
        self.live.clone()
    }

    pub fn engine(&mut self) -> Result<&Engine<'s>, EngineError> {
        let live = self.live();
        if self.engine.is_none() {
            self.engine = Some(self.shared.engine(&live)?);
        }
        self.engine
            .as_ref()
            .ok_or_else(|| EngineError::Failed("no engine".into()))
    }

    pub fn options(&self) -> RunOptions {
        RunOptions {
            cancel: Some(self.shared.cancel),
            ..RunOptions::default()
        }
    }

    pub fn index_file(&mut self, path: &Path) -> Result<RunStats, EngineError> {
        let run = self.options();
        let stats = self.engine()?.index_file(path, &run)?;
        self.after(&stats);
        Ok(stats)
    }

    fn index_root(&mut self, root: &str) -> Result<RunStats, EngineError> {
        let run = self.options();
        let stats = self
            .engine()?
            .index_path(Path::new(root), &run, &mut |_| {})?;
        self.after(&stats);
        let refused: Vec<PathBuf> = stats
            .unsupported
            .iter()
            .map(|(p, _)| PathBuf::from(p))
            .collect();
        record(self.shared, &refused);
        Ok(stats)
    }

    fn after(&self, stats: &RunStats) {
        if stats.mutated {
            self.shared.parts.cache.clear();
        }
        for line in &stats.warnings {
            self.shared.log(line);
        }
        for (path, why) in &stats.unsupported {
            let known = lock(&self.shared.report)
                .refused
                .insert(path.clone(), why.clone());
            if known.as_ref() != Some(why) {
                self.shared.log(&format!(
                    "{path} was not indexed: only the Python program covers {why}"
                ));
            }
        }
    }
}

/// How one file's pass ended.
#[derive(Clone, Copy, PartialEq)]
enum Pass {
    /// The index is current for the file.
    Current,
    /// Nothing more to do, though the index may not describe the file.
    Done,
    Retry,
    /// Only the Python program can index it: recorded for the next server.
    Leave,
}

pub(crate) fn new_token() -> String {
    let mut bytes = [0u8; 16];
    // A token only has to differ from the one of another watcher on this store.
    if getrandom::fill(&mut bytes).is_err() {
        let now = mm_core::isotime::now_us() as u128;
        bytes = (now << 32 | u128::from(std::process::id())).to_be_bytes();
    }
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Writes `deferred_reindexes` rows for edits that are not settled.
pub(crate) fn record(shared: &Shared, paths: &[PathBuf]) -> Option<String> {
    write_deferred(shared, paths, &[])
}

/// Best effort. The rows of `settled` go only while they carry the token read before the pass.
fn write_deferred(
    shared: &Shared,
    paths: &[PathBuf],
    settled: &[(PathBuf, String)],
) -> Option<String> {
    if paths.is_empty() && settled.is_empty() {
        return None;
    }
    let token = new_token();
    let new: Vec<&str> = paths.iter().filter_map(|p| p.to_str()).collect();
    let old: Vec<(&str, &str)> = settled
        .iter()
        .filter_map(|(p, t)| Some((p.to_str()?, t.as_str())))
        .collect();
    let done = shared.parts.store.transaction(|w| {
        w.defer_edits(&new, &token)?;
        w.clear_deferred(&old)
    });
    match done {
        Ok(()) => Some(token),
        Err(e) => {
            if !paths.is_empty() {
                let e: WriteError = e;
                shared.log(&format!(
                    "could not record {} deferred edit(s): {e}; they are lost if the server \
                     stops before they are indexed",
                    paths.len()
                ));
            }
            None
        }
    }
}

struct Retry {
    after: Instant,
    attempts: u32,
}

struct Processor<'s> {
    shared: &'s Shared,
    indexer: Indexer<'s>,
    pending: HashSet<PathBuf>,
    retries: HashMap<PathBuf, Retry>,
    /// Passes per file that ended with retryable errors in their statistics.
    failures: HashMap<PathBuf, u32>,
    /// The `deferred_reindexes` row this watcher last wrote or read per path.
    tokens: HashMap<PathBuf, String>,
    rescans: HashMap<String, bool>,
    rescan_attempts: HashMap<String, u32>,
}

pub(crate) fn run(shared: &Shared) {
    let mut p = Processor {
        shared,
        indexer: Indexer::new(shared),
        pending: HashSet::new(),
        retries: HashMap::new(),
        failures: HashMap::new(),
        tokens: HashMap::new(),
        rescans: HashMap::new(),
        rescan_attempts: HashMap::new(),
    };
    p.replay();
    p.run();
}

impl Processor<'_> {
    /// `_replay_pending_checks` and `_replay_deferred_edits`.
    fn replay(&mut self) {
        let store = &self.shared.parts.store;
        match store.pending_sources() {
            Ok(paths) => self.shared.inbox.push(paths.into_iter().map(PathBuf::from)),
            Err(e) => self
                .shared
                .log(&format!("could not replay pending source checks: {e}")),
        }
        let rows = match store.deferred_edits() {
            Ok(rows) => rows,
            Err(e) => {
                return self
                    .shared
                    .log(&format!("could not replay deferred edits: {e}"));
            }
        };
        if rows.is_empty() {
            return;
        }
        let roots: Vec<RootShape> = root_spellings(self.shared)
            .iter()
            .map(|r| RootShape::of(r))
            .collect();
        let live = self.indexer.live();
        for (path, token) in rows {
            let path = PathBuf::from(path);
            if crate::snapshot::wanted(&path, &live.options.chunks)
                && roots.iter().any(|r| r.may_hold(&path))
            {
                self.tokens.insert(path.clone(), token);
                self.shared.inbox.push([path]);
            }
        }
    }

    fn run(&mut self) {
        let mut first: Option<Instant> = None;
        let mut last = Instant::now();
        loop {
            let live = self.indexer.live();
            let debounce = millis(live.config.indexing.watcher_debounce_ms);
            let max_wait = millis(live.config.indexing.watcher_max_wait_ms);
            // With nothing to do there is no deadline, and an idle watcher does not wake.
            let deadline = first.map(|first| {
                let flush = (last + debounce).min(first + max_wait);
                if !self.rescans.is_empty() {
                    return flush;
                }
                let waits = self.pending.iter().map(|p| self.retries.get(p));
                let soonest = waits.map(|r| r.map_or(flush, |r| r.after)).min();
                flush.max(soonest.unwrap_or(flush))
            });
            let due = deadline.is_some_and(|d| d <= Instant::now());
            let arrived = match due {
                // A stream of events must not starve the longest wait.
                true => self.shared.inbox.wait(Some(Instant::now())),
                false => self.shared.inbox.wait(deadline),
            };
            let news = !arrived.events.is_empty() || !arrived.rescans.is_empty();
            for path in arrived.events {
                // A new edit does not inherit the backoff of an old one.
                self.retries.remove(&path);
                self.failures.remove(&path);
                self.pending.insert(path);
            }
            for (root, lost) in arrived.rescans {
                *self.rescans.entry(root).or_default() |= lost;
            }
            if arrived.stop {
                self.rescan();
                if !self.pending.is_empty() {
                    let all = self.pending.clone();
                    self.flush(all);
                }
                return;
            }
            if news {
                last = Instant::now();
                first.get_or_insert(last);
            }
            if !due && (news || deadline.is_none_or(|d| d > Instant::now())) {
                continue;
            }
            let now = Instant::now();
            let ready: HashSet<PathBuf> = self
                .pending
                .iter()
                .filter(|p| self.retries.get(*p).is_none_or(|r| r.after <= now))
                .cloned()
                .collect();
            if !ready.is_empty() {
                self.flush(ready);
            }
            self.rescan();
            last = Instant::now();
            first = (!self.pending.is_empty() || !self.rescans.is_empty()).then_some(last);
            lock(&self.shared.report).retrying = self.retries.len();
        }
    }

    /// `_flush_batch`, one file after another.
    fn flush(&mut self, ready: HashSet<PathBuf>) {
        let mut batch: Vec<PathBuf> = ready.into_iter().collect();
        batch.sort();
        let tokens: HashMap<PathBuf, String> = batch
            .iter()
            .filter_map(|p| Some((p.clone(), self.tokens.get(p)?.clone())))
            .collect();
        let (mut retry, mut left, mut settled) = (Vec::new(), Vec::new(), Vec::new());
        for path in &batch {
            let pass = match self.shared.cancel.load(std::sync::atomic::Ordering::SeqCst) {
                true => Pass::Retry,
                false => self.reindex(path),
            };
            match pass {
                Pass::Current => {
                    settled.extend(tokens.get(path).map(|t| (path.clone(), t.clone())))
                }
                Pass::Done => {}
                Pass::Retry => retry.push(path.clone()),
                Pass::Leave => left.push(path.clone()),
            }
        }
        let recorded: Vec<PathBuf> = retry.iter().chain(&left).cloned().collect();
        if let Some(token) = write_deferred(self.shared, &recorded, &settled) {
            for (path, old) in &settled {
                if self.tokens.get(path) == Some(old) {
                    self.tokens.remove(path);
                }
            }
            for path in recorded {
                self.tokens.insert(path, token.clone());
            }
        }
        for path in &batch {
            if !retry.contains(path) {
                self.pending.remove(path);
                self.retries.remove(path);
                self.failures.remove(path);
            }
        }
        for path in &retry {
            let attempts = self
                .retries
                .get(path)
                .map_or(1, |r| (r.attempts + 1).min(5));
            let base = f64::from(2u32.pow(attempts).min(30));
            let after = Instant::now() + Duration::from_secs_f64(base * jitter());
            self.retries.insert(path.clone(), Retry { after, attempts });
        }
        self.shared
            .inbox
            .settle(batch.iter().filter(|p| !retry.contains(p)));
    }

    /// `_hold_relinked_leaf`: `false` when the rows stored for the path before it became a link
    /// could not be hidden.
    fn hold_relinked(&self, path: &Path) -> bool {
        if !std::fs::symlink_metadata(path).is_ok_and(|m| m.is_symlink()) {
            return true;
        }
        let (Some(parent), Some(name)) = (path.parent(), path.file_name()) else {
            return true;
        };
        let Ok(parent) = resolve_path(parent) else {
            return true;
        };
        let leaf = mm_index::engine::roots::key_of(&parent.join(name));
        let held = self
            .shared
            .parts
            .store
            .transaction(|w| w.hold(&leaf, &HoldReason::Relinked));
        match held {
            Ok(held) => {
                if held {
                    self.shared.parts.cache.clear();
                }
                true
            }
            Err(e) => {
                let e: WriteError = e;
                self.shared
                    .log(&format!("could not hide the replaced source {leaf}: {e}"));
                false
            }
        }
    }

    /// `_reindex`.
    fn reindex(&mut self, path: &Path) -> Pass {
        let shared = self.shared;
        let store = &shared.parts.store;
        let live = self.indexer.live();
        match protected_by(&shared.parts.env, path, &live.roots) {
            Ok(true) => {}
            Ok(false) => {
                // The root was removed after the event. A check journaled for the path would
                // otherwise come back on every start.
                let key = key(path);
                let done = store.with_writer(|w| w.hold_snapshot(&key)).and_then(|h| {
                    h.map_or(Ok(false), |_| {
                        store.transaction(|w| w.hold(&key, &HoldReason::WatchRootRemoved))
                    })
                });
                if let Err(e) = done {
                    shared.log(&format!("could not settle the check of {key}: {e}"));
                }
                return Pass::Done;
            }
            Err(e) => {
                shared.log(&format!("could not place {}: {e}", path.display()));
                return Pass::Done;
            }
        }
        let relink_settled = self.hold_relinked(path);
        let pass = self.index(path, relink_settled);
        // An excluded, unreadable or failed file can come back without lifting a journaled
        // delete: it stays hidden, and the keeper looks at it again.
        let key = key(path);
        let settled =
            store
                .with_writer(|w| w.has_pending_check(&key))
                .and_then(|open| match open {
                    true => {
                        store.transaction(|w| w.hold_if_pending(&key, &HoldReason::WatchUnresolved))
                    }
                    false => Ok(false),
                });
        match settled {
            Ok(true) => shared.wake.held(),
            Ok(false) => {}
            Err(e) => shared.log(&format!("could not settle the check of {key}: {e}")),
        }
        match pass {
            Pass::Current | Pass::Done if !relink_settled => Pass::Retry,
            pass => pass,
        }
    }

    fn index(&mut self, path: &Path, relink_settled: bool) -> Pass {
        let shared = self.shared;
        let shown = path.display();
        if self.failures.get(path).copied().unwrap_or(0) >= MAX_ATTEMPTS {
            // Only the hold is still owed. Another pass could call the provider again.
            return Pass::Done;
        }
        let stats = match self.indexer.index_file(path) {
            Ok(stats) => stats,
            Err(EngineError::NeedsPython(why)) => {
                let text = path.to_string_lossy().into_owned();
                lock(&shared.report).refused.insert(text, why);
                return Pass::Leave;
            }
            Err(EngineError::Cancelled) => return Pass::Retry,
            Err(e @ (EngineError::Retryable(_) | EngineError::ProjectDir(_))) => {
                shared.log(&format!("reindex of {shown} deferred: {e}; will retry"));
                return Pass::Retry;
            }
            Err(e @ EngineError::Failed(_)) => {
                shared.log(&format!("reindex of {shown} failed: {e}"));
                return Pass::Done;
            }
        };
        if !stats.unsupported.is_empty() {
            return Pass::Leave;
        }
        lock(&shared.report)
            .refused
            .remove(&*path.to_string_lossy());
        if let Some(raised) = &stats.raised {
            let class = raised.message.split('(').next().unwrap_or_default();
            let again = match class {
                // Retried only while its older chunks are still served.
                "PrivacyRejection" => raised.retryable,
                "TimeoutError"
                | "NamespaceResolutionError"
                | "SourceRelinkedError"
                | "ProjectDirUnavailable" => true,
                _ => false,
            };
            let outcome = if again {
                "deferred; will retry"
            } else {
                "refused"
            };
            shared.log(&format!(
                "reindex of {shown} {outcome}: {}",
                stats.errors.join("; ")
            ));
            return if again { Pass::Retry } else { Pass::Done };
        }
        if !stats.retryable_errors.is_empty() {
            let errors = stats.retryable_errors.join("; ");
            let attempt = self.failures.get(path).copied().unwrap_or(0) + 1;
            if attempt < MAX_ATTEMPTS {
                self.failures.insert(path.to_owned(), attempt);
                shared.log(&format!(
                    "reindex of {shown} deferred: {errors}; will retry (attempt \
                     {attempt}/{MAX_ATTEMPTS})"
                ));
                return Pass::Retry;
            }
            shared.log(&format!(
                "reindex of {shown} still failing after {attempt} attempts: {errors}; it is \
                 retried at the next start"
            ));
            if !relink_settled {
                self.failures.insert(path.to_owned(), attempt);
            }
            return Pass::Done;
        }
        self.failures.remove(path);
        if stats.current_files > 0 {
            Pass::Current
        } else {
            Pass::Done
        }
    }

    /// `_rescan_overflowed_roots`.
    fn rescan(&mut self) {
        for (root, lost) in std::mem::take(&mut self.rescans) {
            let live = self.indexer.live();
            if !live.resolved.contains(&root) {
                self.rescan_attempts.remove(&root);
                continue;
            }
            if lost {
                self.replay_deleted(&root);
            }
            let attempt = self.rescan_attempts.get(&root).copied().unwrap_or(0) + 1;
            self.shared.log(&format!("rescanning {root}"));
            let failure = match self.indexer.index_root(&root) {
                Ok(stats) => {
                    self.shared.log(&summary("rescan", &root, &stats));
                    (!stats.retryable_errors.is_empty()).then(|| stats.retryable_errors.join("; "))
                }
                Err(e @ (EngineError::Retryable(_) | EngineError::ProjectDir(_))) => {
                    Some(e.to_string())
                }
                Err(e) => {
                    self.shared.log(&format!(
                        "rescan failed for {root}: {e}; run `mm index {root}` to pick up changes \
                         the watcher missed"
                    ));
                    None
                }
            };
            match failure {
                None => {
                    self.rescan_attempts.remove(&root);
                }
                Some(_) if attempt < MAX_ATTEMPTS => {
                    self.rescan_attempts.insert(root.clone(), attempt);
                    self.rescans.insert(root, lost);
                }
                Some(e) => {
                    self.rescan_attempts.remove(&root);
                    self.shared.log(&format!(
                        "rescan of {root} still failing after {attempt} attempts: {e}; run `mm \
                         index {root}` to pick up changes the watcher missed"
                    ));
                }
            }
        }
    }

    /// A walk only meets files that exist, so the deletes among lost events are looked for in the
    /// store.
    fn replay_deleted(&mut self, root: &str) {
        let prefix = format!(
            "{}{}",
            mm_core::paths::fold_path_form(root),
            std::path::MAIN_SEPARATOR
        );
        let gone = |p: &PathBuf| {
            std::fs::symlink_metadata(p).is_err_and(|e| mm_core::paths::means_absent(&e))
        };
        if gone(&PathBuf::from(root)) {
            return;
        }
        if let Ok(stored) = self.shared.parts.store.sources_below(&prefix) {
            let gone: Vec<PathBuf> = stored.into_iter().map(PathBuf::from).filter(gone).collect();
            self.pending.extend(gone);
        }
    }
}

fn jitter() -> f64 {
    let mut byte = [128u8; 1];
    let _ = getrandom::fill(&mut byte);
    0.8 + 0.4 * f64::from(byte[0]) / 255.0
}

fn summary(what: &str, root: &str, stats: &RunStats) -> String {
    let mut line = format!(
        "{what} {root}: indexed={} skipped={} deleted={}",
        stats.indexed_chunks, stats.skipped_chunks, stats.deleted_chunks
    );
    if !stats.errors.is_empty() {
        line += &format!("; {} skipped or failed: ", stats.errors.len());
        line += &stats.errors.join("; ");
    }
    line
}

/// `_backfill_existing`.
pub(crate) fn backfill(shared: &Shared, roots: &[String]) {
    let mut indexer = Indexer::new(shared);
    for root in roots {
        for attempt in 1..=MAX_ATTEMPTS {
            let failure = match indexer.index_root(root) {
                Ok(stats) => {
                    if stats.indexed_chunks + stats.deleted_chunks + stats.errors.len() > 0 {
                        shared.log(&summary("startup backfill", root, &stats));
                    }
                    if stats.retryable_errors.is_empty() {
                        break;
                    }
                    stats.retryable_errors.join("; ")
                }
                Err(e @ (EngineError::Retryable(_) | EngineError::ProjectDir(_))) => e.to_string(),
                Err(EngineError::Cancelled) => return,
                Err(e) => {
                    shared.log(&format!("startup backfill failed for {root}: {e}"));
                    break;
                }
            };
            shared.log(&format!(
                "startup backfill {root}: {failure} (attempt {attempt}/{MAX_ATTEMPTS})"
            ));
            let pause = BACKFILL_RETRY * 2u32.pow(attempt - 1);
            if attempt < MAX_ATTEMPTS && shared.wake.stopped_within(pause) {
                return;
            }
        }
        if shared.stopping() {
            return;
        }
    }
}

/// A directory name in the two forms `is_root_candidate` compares.
fn forms(name: &str) -> (String, String) {
    let decomposed: String = name.nfd().collect();
    let caseless = py::casefold(&decomposed).nfd().collect();
    (caseless, decomposed.to_uppercase())
}

/// A root for `is_root_candidate`: no file is touched, as a row may name a detached mount.
struct RootShape(Vec<(String, String)>);

impl RootShape {
    fn parts(path: &Path) -> Vec<(String, String)> {
        path.components()
            .map(|c| forms(&c.as_os_str().to_string_lossy()))
            .collect()
    }

    fn of(root: &str) -> Self {
        Self(Self::parts(Path::new(root)))
    }

    fn may_hold(&self, path: &Path) -> bool {
        let path = Self::parts(path);
        !self.0.is_empty()
            && path.len() > self.0.len()
            && self
                .0
                .iter()
                .zip(&path)
                .all(|(r, p)| r.0 == p.0 || r.1 == p.1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_root_is_matched_by_whole_names_in_any_case() {
        let root = RootShape::of("/notes/Café");
        assert!(root.may_hold(Path::new("/Notes/cafe\u{301}/a.md")));
        assert!(!root.may_hold(Path::new("/notes/Café2/a.md")));
        assert!(!root.may_hold(Path::new("/notes/Café")));
        assert!(RootShape::of("/ı").may_hold(Path::new("/I/a.md")));
    }

    #[test]
    fn tokens_are_as_python_writes_them() {
        let token = new_token();
        assert_eq!(token.len(), 32);
        assert!(token.bytes().all(|b| b.is_ascii_hexdigit()));
        assert_ne!(token, new_token());
    }
}
