//! Namespace changes of stored rows under the locks of their files
//! (`services/namespace_management.py`).

use super::Engine;
use super::locks::{self, LockError, Sidecar};
use super::roots::resolve_path;
use mm_core::paths::expanduser_in;
use mm_core::py::{self, repr_str};
use mm_store::write::WriteError;
use mm_store::write::namespaces::{Candidate, Move, MoveError, Moved};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

const BUDGET: Duration = Duration::from_secs(30);
const ATTEMPTS: usize = 3;
const BUSY: &str = "Namespace mutation could not freeze a stable source snapshot within 30s and 3 \
    attempt(s); nothing was changed in this operation. Retry.";

/// Why nothing was moved.
#[derive(Debug)]
pub enum Refused {
    /// `NamespaceConflictError`; whether `merge` would resolve it.
    Conflict {
        text: String,
        mergeable: bool,
    },
    /// `NamespaceMutationBusyError`.
    Busy(String),
    /// `StorageError`.
    Storage(String),
    NeedsPython(String),
}

impl Engine<'_> {
    /// `rename_namespace` and `assign_namespace`.
    pub fn move_namespace(&self, what: &Move, merge: bool) -> Result<Moved, Refused> {
        let operation = match *what {
            Move::Rename { .. } => "rename_namespace",
            Move::Assign { .. } => "assign_namespace",
        };
        let busy = || Refused::Busy(BUSY.into());
        let load = || {
            let found = self.store.with_writer(|w| w.move_candidates(what));
            found.map_err(|e| match e {
                WriteError::Busy(_) => busy(),
                e => Refused::NeedsPython(e.to_string()),
            })
        };
        let deadline = Instant::now() + BUDGET;
        let mut candidates = load()?;
        for attempt in 0..ATTEMPTS {
            if attempt > 0 && Instant::now() >= deadline {
                break;
            }
            let planned = self.lockable(&candidates)?;
            let held = match self.hold_all(&planned, deadline) {
                Ok(held) => held,
                Err(LockError::Timeout(_)) => return Err(busy()),
                Err(LockError::Io(why)) => return Err(Refused::NeedsPython(why)),
            };
            candidates = load()?;
            // A lock is missing when a directory went away, or for a source seen only now.
            let Some(_held) = held else { continue };
            if !self.lockable(&candidates)?.is_subset(&planned) {
                continue;
            }
            let target = match *what {
                Move::Rename { new, .. } => new,
                Move::Assign { to, .. } => to,
            };
            // The names that callers give have passed a check of their own, which lets some by.
            let fits = |c: char| py::is_word(c) || "-.:@ ".contains(c);
            if !target.chars().all(fits) || !(1..=255).contains(&target.chars().count()) {
                return Err(Refused::Storage(format!(
                    "Invalid namespace: {} (allowed characters: word, -, ., :, @, space; max 255)",
                    repr_str(target)
                )));
            }
            if let Move::Rename { old, new } = what
                && old == new
            {
                return Err(Refused::Conflict {
                    text: format!(
                        "Cannot rename namespace {} onto itself (source and target are equal)",
                        repr_str(old)
                    ),
                    mergeable: false,
                });
            }
            let moved = self
                .store
                .transaction(|w| w.move_namespace(what, merge, &candidates));
            match moved {
                Ok(moved) => return Ok(moved),
                Err(MoveError::Stale) => {}
                Err(MoveError::Overlap(text)) => {
                    return Err(Refused::Conflict {
                        text,
                        mergeable: true,
                    });
                }
                Err(MoveError::Write(WriteError::Busy(why))) => {
                    let why = why.trim_start_matches("transaction() ");
                    return Err(Refused::Storage(format!("{operation} {why}")));
                }
                Err(MoveError::Write(e)) => {
                    return Err(Refused::Storage(format!(
                        "{operation} failed, transaction rolled back: {e}"
                    )));
                }
            }
        }
        Err(busy())
    }

    /// `_lockable_sources`: the files whose directory is there.
    fn lockable(&self, candidates: &[Candidate]) -> Result<BTreeSet<PathBuf>, Refused> {
        let python = |e: &dyn std::fmt::Display| Refused::NeedsPython(e.to_string());
        let named: BTreeSet<&str> = candidates.iter().map(|(_, s, _)| s.as_str()).collect();
        let mut out = BTreeSet::new();
        for source in named {
            let source = expanduser_in(self.env, Path::new(source)).map_err(|e| python(&e))?;
            let source = resolve_path(&source).map_err(|e| python(&e))?;
            match std::fs::metadata(source.parent().unwrap_or(&source)) {
                Ok(found) if found.is_dir() => {
                    out.insert(source);
                }
                Ok(_) => {}
                Err(e)
                    if matches!(
                        e.kind(),
                        std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                    ) => {}
                Err(e) => return Err(python(&e)),
            }
        }
        Ok(out)
    }

    /// Every runtime lock in the order of its key, then every sidecar in the order of its path.
    /// `None` when the directory of one is gone now.
    fn hold_all(
        &self,
        sources: &BTreeSet<PathBuf>,
        deadline: Instant,
    ) -> Result<Option<Vec<locks::Lock>>, LockError> {
        let mut held = Vec::new();
        let by_key: BTreeMap<String, &PathBuf> = sources
            .iter()
            .map(|source| (locks::detached_name(&source.to_string_lossy()), source))
            .collect();
        for source in by_key.values() {
            held.push(locks::detached(source, deadline)?);
        }
        let mut writable: HashMap<&Path, bool> = HashMap::new();
        for source in sources {
            let dir = source.parent().unwrap_or(source);
            if !writable.contains_key(dir) {
                let may = self.may_create_sidecar(dir);
                let may = may.map_err(|_| LockError::Io("a directory's policy".into()))?;
                writable.insert(dir, may);
            }
        }
        let beside: BTreeMap<PathBuf, bool> = sources
            .iter()
            .map(|source| {
                let dir = source.parent().unwrap_or(source);
                (locks::sidecar_path(source), writable[dir])
            })
            .collect();
        for (path, may_create) in &beside {
            let lock = if *may_create {
                locks::sidecar(path, deadline)?
            } else {
                locks::existing_sidecar(path, deadline)?
            };
            match lock {
                Sidecar::Held(lock) => held.push(lock),
                Sidecar::Absent => {}
                Sidecar::NoDirectory => return Ok(None),
            }
        }
        Ok(Some(held))
    }
}
