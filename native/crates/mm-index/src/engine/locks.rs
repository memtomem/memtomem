//! The memory-file locks shared with Python processes (`context/_atomic.py`): a per-user runtime
//! lock named by the source path, then the `.name.lock` file beside the source. Both are
//! exclusive advisory locks on files that are never removed.

use crate::text::sha256_hex;
use mm_core::files;
pub use mm_core::files::Lock;
use mm_core::instance::{ensure_dir, ensure_runtime_dir};
use mm_core::paths::means_absent;
use mm_core::py;
use std::fs::{File, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

/// `_MEMORY_SIDECAR_LOCK_BUDGET_S`.
pub const BUDGET: Duration = Duration::from_secs(10);

#[derive(Debug)]
pub enum LockError {
    /// Another process holds it. Worth retrying.
    Timeout(String),
    Io(String),
}

fn io_error(what: &str, path: &Path, e: &io::Error) -> LockError {
    LockError::Io(format!(
        "{what} {}: {}",
        path.display(),
        mm_core::error::strerror(e)
    ))
}

#[cfg(unix)]
mod platform {
    use super::{File, OpenOptions, Path, io};
    use std::os::unix::fs::OpenOptionsExt;

    /// Follows no link.
    pub fn open(path: &Path, create: bool) -> io::Result<File> {
        OpenOptions::new()
            .read(true)
            .write(create)
            .create(create)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(path)
    }

    /// What `O_NOFOLLOW` answers for a link.
    pub fn is_link_error(e: &io::Error) -> bool {
        matches!(e.raw_os_error(), Some(libc::ELOOP | libc::EMLINK))
    }
}

#[cfg(windows)]
mod platform {
    use super::{File, OpenOptions, Path, files, io};

    /// `ERROR_CANT_RESOLVE_FILENAME`.
    const LINK: i32 = 1921;

    /// A name is looked at before the open, and an existing file again after it: only then is a
    /// link seen that was put there between the two.
    pub fn open(path: &Path, create: bool) -> io::Result<File> {
        match std::fs::symlink_metadata(path) {
            // True of a junction as well.
            Ok(found) if found.is_symlink() => return Err(io::Error::from_raw_os_error(LINK)),
            Ok(found) if !found.is_file() => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "lock file is not a regular file",
                ));
            }
            _ => {}
        }
        let file = OpenOptions::new()
            .read(true)
            .write(create)
            .create(create)
            .truncate(false)
            .open(path)?;
        if files::identity(&file)? != files::identity_at(path, false)? {
            return Err(io::Error::from_raw_os_error(LINK));
        }
        Ok(file)
    }

    pub fn is_link_error(e: &io::Error) -> bool {
        e.raw_os_error() == Some(LINK)
    }
}

/// `ensure_runtime_dir`, then the `source-locks` directory inside it.
fn source_lock_dir() -> Result<PathBuf, LockError> {
    let failed = |e: io::Error| LockError::Io(e.to_string());
    let dir = ensure_runtime_dir().map_err(failed)?.join("source-locks");
    ensure_dir(&dir).map_err(failed)?;
    Ok(dir)
}

/// Polls for the lock until the deadline. A free lock is taken even past it.
fn acquire(
    mut file: File,
    path: &Path,
    budget: Duration,
    deadline: Instant,
) -> Result<Lock, LockError> {
    let mut delay = Duration::from_millis(50);
    loop {
        match Lock::try_new(file) {
            Ok(Ok(held)) => return Ok(held),
            Ok(Err(free)) => file = free,
            Err(e) => return Err(io_error("could not lock", path, &e)),
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err(LockError::Timeout(format!(
                "could not acquire {} within {}s (held by another process)",
                path.display(),
                py::general(budget.as_secs_f64())
            )));
        }
        std::thread::sleep(delay.min(left));
        delay = (delay * 2).min(Duration::from_millis(500));
    }
}

/// `detached_source_lock_key`: two spellings of one file must meet, so the text is folded.
pub fn detached_name(source: &str) -> String {
    format!(
        "{}.lock",
        sha256_hex(py::casefold(&py::nfc(source)).as_bytes())
    )
}

/// `async_detached_source_lock` for a resolved source.
pub fn detached(source: &Path, deadline: Instant) -> Result<Lock, LockError> {
    let path = source_lock_dir()?.join(detached_name(&source.to_string_lossy()));
    let file = open_regular(&path)?;
    acquire(file, &path, BUDGET, deadline)
}

fn open_regular(path: &Path) -> Result<File, LockError> {
    let file = platform::open(path, true)
        .map_err(|e| LockError::Io(mm_core::error::open_error_text(&e, path)))?;
    match files::is_regular(&file) {
        Ok(true) => Ok(file),
        _ => Err(LockError::Io(format!(
            "lock file is not a regular file: {}",
            path.display()
        ))),
    }
}

/// `memory_lock_path` for a resolved source.
pub fn sidecar_path(source: &Path) -> PathBuf {
    let name = source
        .file_name()
        .map(|n| n.to_string_lossy())
        .unwrap_or_default();
    source.with_file_name(format!(".{name}.lock"))
}

/// What became of the lock beside the source.
pub enum Sidecar {
    Held(Lock),
    /// There is none, and none may be made here.
    Absent,
    /// The directory it belongs in is gone.
    NoDirectory,
}

/// `async_noncreating_file_lock`: may create the lock file, never its directory.
pub fn sidecar(path: &Path, deadline: Instant) -> Result<Sidecar, LockError> {
    let budget = deadline.saturating_duration_since(Instant::now());
    match platform::open(path, true) {
        Ok(_) => acquire(open_regular(path)?, path, budget, deadline).map(Sidecar::Held),
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
            ) && !path.parent().is_some_and(Path::is_dir) =>
        {
            Ok(Sidecar::NoDirectory)
        }
        Err(e) if platform::is_link_error(&e) => Err(LockError::Io(format!(
            "lock file is a symbolic link: {}",
            path.display()
        ))),
        Err(e) => Err(LockError::Io(mm_core::error::open_error_text(&e, path))),
    }
}

/// `async_existing_memory_file_lock`: takes the lock file if there is one.
pub fn existing_sidecar(path: &Path, deadline: Instant) -> Result<Sidecar, LockError> {
    let budget = deadline.saturating_duration_since(Instant::now());
    match std::fs::symlink_metadata(path) {
        Ok(found) if found.is_file() => {}
        Err(e) if !means_absent(&e) => {
            return Err(LockError::Io(mm_core::error::os_error_text(&e, path)));
        }
        _ => return Ok(Sidecar::Absent),
    }
    match platform::open(path, false) {
        Ok(file) => acquire(file, path, budget, deadline).map(Sidecar::Held),
        Err(e) if means_absent(&e) || platform::is_link_error(&e) => Ok(Sidecar::Absent),
        Err(e) => Err(LockError::Io(mm_core::error::open_error_text(&e, path))),
    }
}

/// `debounce._Lock`: waits as long as it takes.
pub fn queue_lock(queue: &Path) -> io::Result<Lock> {
    let name = queue
        .file_name()
        .map(|n| n.to_string_lossy())
        .unwrap_or_default();
    let path = queue.with_file_name(format!(".{name}.lock"));
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let mut file = OpenOptions::new()
        .read(true)
        .append(true)
        .create(true)
        .open(&path)?;
    loop {
        match Lock::try_new(file)? {
            Ok(held) => return Ok(held),
            Err(free) => file = free,
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}
