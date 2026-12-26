//! From what an observer saw to what the processor works on.

use crate::Shared;
use crate::lock;
use crate::probe::Prober;
use mm_core::paths::{fold_path_form, realpath};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

/// Takes the files an observer found changed, and those it found deleted or replaced.
pub trait Sink: Send + Sync {
    fn changed(&self, changed: Vec<PathBuf>, removed: Vec<PathBuf>);
}

/// How long the check of a deleted path may take. After that it counts as deleted.
const PRESENT_WAIT: Duration = Duration::from_millis(500);

/// `_path_still_presents_its_file`: a regular file reached through no link. A save that renames
/// a temporary file over its target is reported as a delete of a path that is still there.
fn still_presents_its_file(path: &Path) -> bool {
    std::fs::symlink_metadata(path).is_ok_and(|m| m.is_file())
        && realpath(path, true).is_ok_and(|real| real == path)
}

pub struct Events {
    shared: Arc<Shared>,
    prober: Prober,
    journal_failed: AtomicBool,
}

impl Events {
    pub fn new(shared: Arc<Shared>) -> Self {
        Self {
            shared,
            prober: Prober::new(1),
            journal_failed: AtomicBool::new(false),
        }
    }

    /// Hides the rows of the deleted files at once, and durably: the queue is lost with the
    /// process.
    fn journal(&self, removed: &[PathBuf]) {
        let mut keys = Vec::new();
        for path in removed {
            let probed = path.clone();
            let present = self
                .prober
                .run("present", PRESENT_WAIT, move || {
                    still_presents_its_file(&probed)
                })
                .unwrap_or(false);
            // The path is not resolved: that can block on the mount that just went away.
            if !present && let Some(text) = path.to_str() {
                keys.push(fold_path_form(text).into_owned());
            }
        }
        if keys.is_empty() {
            return;
        }
        match self.shared.parts.store.journal_removed(&keys) {
            Ok(hidden) => {
                self.journal_failed.store(false, Ordering::Relaxed);
                if !hidden.is_empty() {
                    self.shared.parts.cache.clear();
                }
            }
            Err(e) => {
                if !self.journal_failed.swap(true, Ordering::Relaxed) {
                    self.shared.log(&format!(
                        "could not journal {} deleted path(s): {e}; the live queue still has them",
                        keys.len()
                    ));
                }
            }
        }
    }
}

impl Sink for Events {
    fn changed(&self, changed: Vec<PathBuf>, removed: Vec<PathBuf>) {
        if self.shared.stopping() {
            return;
        }
        self.journal(&removed);
        lock(&self.shared.report).events += (changed.len() + removed.len()) as u64;
        self.shared.inbox.push(removed.into_iter().chain(changed));
    }
}
