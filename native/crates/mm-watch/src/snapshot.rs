//! What the polling backend remembers of a tree, and what changed in it since.

use mm_index::chunking::{ChunkOptions, is_active};
use mm_index::text::FileName;
use std::collections::HashMap;
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::{self, ErrorKind};
use std::path::{Path, PathBuf};

/// Whether an event for a file of this name is one the indexer takes.
pub fn wanted(path: &Path, options: &ChunkOptions) -> bool {
    path.file_name()
        .is_some_and(|n| is_active(&FileName::of(&n.to_string_lossy()).suffix, options))
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Seen {
    /// Which file the path names.
    file: u64,
    /// Its size, times, owner and mode.
    state: u64,
}

fn hash(parts: impl Hash) -> u64 {
    let mut hasher = DefaultHasher::new();
    parts.hash(&mut hasher);
    hasher.finish()
}

#[cfg(unix)]
fn seen(meta: &std::fs::Metadata) -> Seen {
    use std::os::unix::fs::MetadataExt;
    #[cfg(target_os = "macos")]
    let flags = std::os::macos::fs::MetadataExt::st_flags(meta);
    #[cfg(not(target_os = "macos"))]
    let flags = 0u32;
    Seen {
        file: hash((meta.dev(), meta.ino(), meta.created().ok())),
        state: hash((
            meta.size(),
            meta.mtime(),
            meta.mtime_nsec(),
            meta.mode(),
            meta.uid(),
            meta.gid(),
            flags,
        )),
    }
}

/// Without the file index, which needs an open handle: a replaced file has another creation time
/// or shows as modified.
#[cfg(windows)]
fn seen(meta: &std::fs::Metadata) -> Seen {
    use std::os::windows::fs::MetadataExt;
    Seen {
        file: hash(meta.creation_time()),
        state: hash((
            meta.file_size(),
            meta.last_write_time(),
            meta.file_attributes(),
        )),
    }
}

/// The files of one tree that the indexer takes.
pub struct Snapshot {
    files: HashMap<Box<Path>, Seen>,
}

/// Why a tree has no snapshot.
#[derive(Debug)]
pub enum NoSnapshot {
    /// The root is not there, or is no directory.
    Gone,
    /// The filesystem did not answer. The last snapshot stays, so nothing counts as deleted.
    Failed,
}

impl Snapshot {
    /// A directory reached through a link is not entered: its files lie outside the roots, or in
    /// a tree that is walked itself. A linked file is followed, as its target is what is indexed.
    pub fn take(root: &Path, options: &ChunkOptions) -> Result<Self, NoSnapshot> {
        match std::fs::metadata(root) {
            Ok(meta) if meta.is_dir() => {}
            Ok(_) => return Err(NoSnapshot::Gone),
            Err(e) if matches!(e.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => {
                return Err(NoSnapshot::Gone);
            }
            Err(_) => return Err(NoSnapshot::Failed),
        }
        let mut files = HashMap::new();
        let mut dirs = vec![root.to_owned()];
        while let Some(dir) = dirs.pop() {
            match list(&dir, options, &mut files, &mut dirs) {
                Ok(()) => {}
                Err(e)
                    if matches!(
                        e.kind(),
                        ErrorKind::NotFound | ErrorKind::NotADirectory | ErrorKind::InvalidInput
                    ) => {}
                Err(e) if e.kind() == ErrorKind::PermissionDenied && dir != root => {}
                Err(_) => return Err(NoSnapshot::Failed),
            }
        }
        files.shrink_to_fit();
        Ok(Self { files })
    }

    /// Whether this snapshot would have listed the path, had it been there.
    fn covers(path: &Path, taken_with: &ChunkOptions) -> bool {
        wanted(path, taken_with)
    }

    /// What `now` has that this snapshot has not, and the reverse. `taken_with` are the options
    /// of this snapshot: a file of an extension that was added since is no new file.
    pub fn changes(&self, now: &Snapshot, taken_with: &ChunkOptions) -> Changes {
        let mut out = Changes::default();
        for (path, seen) in &now.files {
            match self.files.get(path) {
                None if !Self::covers(path, taken_with) => {}
                Some(before) if before == seen => {}
                Some(before) if before.file == seen.file => out.changed.push(path.to_path_buf()),
                // Another file under the same name: the old one was deleted.
                Some(_) => out.removed.push(path.to_path_buf()),
                None => out.changed.push(path.to_path_buf()),
            }
        }
        for path in self.files.keys() {
            if !now.files.contains_key(path) {
                out.removed.push(path.to_path_buf());
            }
        }
        out
    }
}

fn list(
    dir: &Path,
    options: &ChunkOptions,
    files: &mut HashMap<Box<Path>, Seen>,
    dirs: &mut Vec<PathBuf>,
) -> io::Result<()> {
    for entry in std::fs::read_dir(dir)? {
        let entry = entry?;
        let Ok(kind) = entry.file_type() else {
            continue;
        };
        let path = entry.path();
        if kind.is_dir() {
            dirs.push(path);
        } else if wanted(&path, options)
            // The entry's own metadata saves the lookup of the whole path.
            && let Ok(meta) = if kind.is_symlink() {
                std::fs::metadata(&path)
            } else {
                entry.metadata()
            }
            && !meta.is_dir()
        {
            files.insert(path.into_boxed_path(), seen(&meta));
        }
    }
    Ok(())
}

#[derive(Default)]
pub struct Changes {
    pub changed: Vec<PathBuf>,
    pub removed: Vec<PathBuf>,
}

/// Every file below `dir` that the indexer takes. An unreadable directory is left out.
pub fn files_below(dir: &Path, options: &ChunkOptions) -> Vec<PathBuf> {
    Snapshot::take(dir, options)
        .map(|s| s.files.into_keys().map(PathBuf::from).collect())
        .unwrap_or_default()
}
