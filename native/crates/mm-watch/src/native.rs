//! The operating system's own file events: FSEvents, inotify, ReadDirectoryChangesW.
//!
//! An event only says where to look. What the path is now decides what happens, because the three
//! systems merge and order events differently.

use crate::Shared;
use crate::events::Sink;
use crate::lock;
use crate::probe::Prober;
use crate::snapshot::{files_below, wanted};
use mm_core::paths::fold_path_form;
use notify::event::{EventKind, ModifyKind};
use notify::{Config, Event, RecommendedWatcher, RecursiveMode, Watcher};
use std::collections::{HashMap, HashSet};
use std::path::{MAIN_SEPARATOR, Path, PathBuf};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// A batch ends when nothing new came for this long: a move is reported as two events.
const QUIET: Duration = Duration::from_millis(50);
const BURST: Duration = Duration::from_secs(1);
const LOOK_WAIT: Duration = Duration::from_secs(2);

pub struct Native {
    watcher: Mutex<RecommendedWatcher>,
    live: Mutex<HashSet<String>>,
    /// Roots an event says have gone.
    shared: Arc<Shared>,
}

impl Native {
    pub fn start(
        shared: &Arc<Shared>,
        roots: &[String],
        sink: Arc<dyn Sink>,
    ) -> notify::Result<Self> {
        let (sender, events) = channel();
        let config = Config::default().with_follow_symlinks(false);
        let watcher = RecommendedWatcher::new(Forward(Mutex::new(sender)), config)?;
        let native = Self {
            watcher: Mutex::new(watcher),
            live: Mutex::new(HashSet::new()),
            shared: shared.clone(),
        };
        {
            let ops = roots.iter().map(notify::PathOp::watch_recursive).collect();
            lock(&native.watcher)
                .update_paths(ops)
                .map_err(notify::Error::from)?;
            lock(&native.live).extend(roots.iter().cloned());
        }
        let reader = shared.clone();
        std::thread::Builder::new()
            .name("mm-watch-events".into())
            .stack_size(512 * 1024)
            .spawn(move || read(&reader, &events, &*sink))
            .map_err(notify::Error::io)?;
        Ok(native)
    }

    pub fn watch(&self, root: &str) -> Result<(), String> {
        let mut watcher = lock(&self.watcher);
        let _ = watcher.unwatch(Path::new(root));
        watcher
            .watch(Path::new(root), RecursiveMode::Recursive)
            .map_err(|e| e.to_string())?;
        lock(&self.live).insert(root.to_owned());
        Ok(())
    }

    pub fn is_live(&self, root: &str) -> bool {
        lock(&self.live).contains(root)
    }

    /// The root is not there: its watch ended with it.
    pub fn lost(&self, root: &str) {
        if lock(&self.live).remove(root) {
            self.shared.log(&format!(
                "{root} is gone; its notes stay as they are stored"
            ));
        }
    }
}

struct Forward(Mutex<Sender<notify::Result<Event>>>);

impl notify::EventHandler for Forward {
    fn handle_event(&mut self, event: notify::Result<Event>) {
        let _ = lock(&self.0).send(event);
    }
}

/// What a path is now.
#[derive(Clone, Copy, PartialEq)]
enum Now {
    File,
    Dir,
    Missing,
    /// No answer, or none in time.
    Unknown,
}

fn look(path: &Path) -> Now {
    use std::io::ErrorKind::{NotADirectory, NotFound};
    match std::fs::metadata(path) {
        Ok(meta) if meta.is_dir() => Now::Dir,
        Ok(_) => Now::File,
        Err(e) if matches!(e.kind(), NotFound | NotADirectory) => Now::Missing,
        Err(_) => Now::Unknown,
    }
}

/// `true` when the event may have brought or taken the path itself.
fn moved(kind: &EventKind) -> bool {
    matches!(
        kind,
        EventKind::Create(_)
            | EventKind::Remove(_)
            | EventKind::Modify(ModifyKind::Name(_) | ModifyKind::Any)
            | EventKind::Any
    )
}

fn read(shared: &Shared, events: &Receiver<notify::Result<Event>>, sink: &dyn Sink) {
    let prober = Prober::new(2);
    while let Ok(first) = events.recv() {
        // Everything that is there goes in one batch: a burst names the same paths many times.
        let mut paths: HashMap<PathBuf, (bool, bool)> = HashMap::new();
        let mut burst = vec![first];
        let until = Instant::now() + BURST;
        while Instant::now() < until
            && let Ok(event) = events.recv_timeout(QUIET)
        {
            burst.push(event);
        }
        for event in burst {
            match event {
                Ok(event) if event.need_rescan() => shared.rescan_lost(&event.paths),
                Ok(event) if matches!(event.kind, EventKind::Access(_)) => {}
                Ok(event) => {
                    let moved = moved(&event.kind);
                    let renamed = matches!(event.kind, EventKind::Modify(ModifyKind::Name(_)));
                    for path in event.paths {
                        let known = paths.entry(path).or_default();
                        known.0 |= moved;
                        known.1 |= renamed;
                    }
                }
                Err(e) => shared.watch_error(&e),
            }
        }
        let options = shared.live().options.chunks.clone();
        let roots = shared.live().resolved.clone();
        let (mut changed, mut removed) = (Vec::new(), Vec::new());
        let (mut came, mut went) = (Vec::new(), Vec::new());
        for (path, (moved, renamed)) in paths {
            let named = wanted(&path, &options);
            if !named && !moved {
                continue;
            }
            let probed = path.clone();
            let now = prober
                .run("look", LOOK_WAIT, move || look(&probed))
                .unwrap_or(Now::Unknown);
            match now {
                Now::File | Now::Unknown if named => {
                    // A link that took the file's place, or a file saved by renaming, is told
                    // apart from an edit by the check that a removal gets.
                    if moved { &mut removed } else { &mut changed }.push(path);
                }
                Now::Dir if moved => {
                    changed.extend(files_below(&path, &options));
                    if renamed {
                        // Another directory may have taken the name of one that moved away.
                        went.push(path.clone());
                    }
                    came.push(path);
                }
                Now::Missing => {
                    if named {
                        removed.push(path.clone());
                    }
                    if moved {
                        went.push(path);
                    }
                }
                _ => {}
            }
        }
        if !came.is_empty() {
            for dir in &went {
                removed.extend(moved_files(shared, dir, &came, &roots));
            }
        }
        if !changed.is_empty() || !removed.is_empty() {
            sink.changed(changed, removed);
        }
    }
}

/// The stored files of `dir`, which went away, that lie under a directory which appeared in the same
/// root. Of a directory that left its root Python's observers name no file, and the notes in it
/// stay as they are stored.
fn moved_files(shared: &Shared, dir: &Path, came: &[PathBuf], roots: &[String]) -> Vec<PathBuf> {
    let together = |new: &Path| {
        new != dir
            && roots
                .iter()
                .any(|r| dir.starts_with(r) && new.starts_with(r) && dir != Path::new(r))
    };
    let came: Vec<&PathBuf> = came.iter().filter(|new| together(new)).collect();
    let Some(text) = dir.to_str().filter(|_| !came.is_empty()) else {
        return Vec::new();
    };
    let prefix = format!("{}{MAIN_SEPARATOR}", fold_path_form(text));
    match shared.parts.store.sources_below(&prefix) {
        Ok(sources) => {
            let there = |source: &String| {
                let inside = &source[prefix.len()..];
                came.iter().any(|new| new.join(inside).exists())
            };
            let moved = sources.into_iter().filter(there);
            moved.map(PathBuf::from).collect()
        }
        Err(e) => {
            shared.log(&format!("could not look up the notes below {text}: {e}"));
            Vec::new()
        }
    }
}
