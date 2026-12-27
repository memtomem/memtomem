//! `snapshot_all_instances` and `snapshot_bridges`: what `mm doctor` says of this machine's
//! memtomem processes. It creates nothing and removes nothing.

use super::{
    DirState, Entry, LOCK_BUDGET, Probe, STALE_GRACE, dir_state, legacy_runtime_dirs, parse_entry,
    platform, probe, runtime_dir, validate_dir,
};
use std::io;
use std::path::{Path, PathBuf};
use std::time::{Instant, SystemTime};

/// A live registration.
#[derive(Debug, Clone)]
pub struct Found {
    pub entry: Entry,
    pub path: PathBuf,
}

/// One kind of entry: those of live processes, and what else lies beside them.
#[derive(Debug, Default)]
pub struct Scan {
    pub live: Vec<Found>,
    pub complete: bool,
    pub stale: usize,
    /// Unlocked, and younger than the time a process may take to lock its entry.
    pub starting: usize,
    /// Held by a process that its name does not tell.
    pub unnamed: usize,
    pub error: Option<String>,
}

#[derive(Debug, Default)]
pub struct Snapshot {
    /// The directory processes meet in now, and whether it exists.
    pub root: PathBuf,
    pub present: bool,
    pub refusal: Option<String>,
    /// A directory older versions used that is not ours alone.
    pub refused_legacy: bool,
    pub roots: usize,
    pub stores: Scan,
    pub presence: Scan,
    pub bridges: Scan,
    /// Lock files of shared daemons, which only the Python program starts.
    pub daemons: bool,
}

fn scan(root: &Path, kind: &str, deadline: Instant) -> Scan {
    let mut found = Scan {
        complete: true,
        ..Scan::default()
    };
    match validate_dir(root) {
        Ok(true) => {}
        Ok(false) => return found,
        Err(error) => {
            found.complete = false;
            found.error = Some(error.to_string());
            return found;
        }
    }
    let dir = root.join(kind);
    let entries = match dir_state(&dir) {
        DirState::Missing => return found,
        DirState::Untrusted => Err(None),
        DirState::Dir => std::fs::read_dir(&dir)
            .and_then(Iterator::collect::<io::Result<Vec<_>>>)
            .map_err(|error| Some(crate::error::os_error_text(&error, &dir))),
    };
    let entries = match entries {
        Ok(entries) => entries,
        Err(error) => {
            found.complete = false;
            found.error = error;
            return found;
        }
    };
    let mut paths: Vec<PathBuf> = entries.iter().map(std::fs::DirEntry::path).collect();
    paths.sort();
    for path in paths {
        if Instant::now() >= deadline {
            found.complete = false;
            break;
        }
        match probe(&path) {
            Probe::Live => match parse_entry(&path) {
                Some(entry) => found.live.push(Found { entry, path }),
                None => {
                    found.unnamed += 1;
                    found.complete = false;
                }
            },
            Probe::Stale => match path.metadata().and_then(|found| found.modified()) {
                Ok(written) => {
                    let age = SystemTime::now()
                        .duration_since(written)
                        .unwrap_or_default();
                    if age > STALE_GRACE {
                        found.stale += 1;
                    } else {
                        found.starting += 1;
                    }
                }
                Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                Err(_) => found.complete = false,
            },
            Probe::Gone => {}
            Probe::Unknown => found.complete = false,
        }
    }
    in_order(&mut found.live);
    found
}

fn in_order(live: &mut [Found]) {
    live.sort_by(|a, b| {
        let key = |found: &Found| (found.entry.pid, found.entry.procid.clone());
        key(a).cmp(&key(b))
    });
}

impl Scan {
    fn add(&mut self, other: Scan) {
        self.live.extend(other.live);
        in_order(&mut self.live);
        self.complete &= other.complete;
        self.stale += other.stale;
        self.starting += other.starting;
        self.unnamed += other.unnamed;
    }
}

/// Whether a daemon left its lock file in `root`. `Err` when that cannot be told.
fn has_daemons(root: &Path) -> io::Result<bool> {
    let entries = match std::fs::read_dir(root) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        entries => entries?,
    };
    for entry in entries {
        let name = entry?.file_name();
        let name = name.as_encoded_bytes();
        if name.starts_with(b"server-daemon-") && name.ends_with(b".pid") {
            return Ok(true);
        }
    }
    Ok(false)
}

pub fn snapshot() -> io::Result<Snapshot> {
    let deadline = Instant::now() + LOCK_BUDGET;
    let root = runtime_dir()?;
    let state = validate_dir(&root);
    let mut all = Snapshot {
        present: matches!(state, Ok(true)),
        refusal: state.err().map(|error| error.to_string()),
        ..Snapshot::default()
    };
    let mut roots = vec![root.clone()];
    for dir in legacy_runtime_dirs() {
        if !roots.contains(&dir) {
            match validate_dir(&dir) {
                Ok(true) => roots.push(dir),
                Ok(false) => {}
                Err(_) => all.refused_legacy = true,
            }
        }
    }
    all.roots = roots.len();
    all.stores.complete = !all.refused_legacy;
    all.presence.complete = true;
    for dir in &roots {
        let stores = scan(dir, "instances", deadline);
        let presence = scan(dir, "presence", deadline);
        if *dir == root {
            let error = stores.error.clone().or(presence.error.clone());
            all.refusal = all.refusal.or(error);
        }
        all.stores.add(stores);
        all.presence.add(presence);
        if *dir != root || all.refusal.is_none() {
            all.daemons |= has_daemons(dir)?;
        }
    }
    all.bridges = scan(&root, "bridges", Instant::now() + LOCK_BUDGET);
    all.bridges.complete &= all.bridges.error.is_none();
    all.root = root;
    Ok(all)
}

/// `probe_pid`: whether a process with this number runs, `None` when that cannot be told.
pub fn is_running(pid: u64) -> Option<bool> {
    let pid = u32::try_from(pid).ok().filter(|pid| *pid != 0)?;
    platform::is_running(pid)
}
