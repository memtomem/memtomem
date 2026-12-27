//! The memory-file locks shared with Python processes (`context/_atomic.py`): a per-user runtime
//! lock named by the source path, then the `.name.lock` file beside the source. Both are
//! exclusive advisory locks on files that are never removed.

use crate::text::sha256_hex;
use mm_core::paths::means_absent;
use mm_core::py;
use std::fs::{File, OpenOptions, TryLockError};
use std::io;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

/// `_MEMORY_SIDECAR_LOCK_BUDGET_S`.
pub const BUDGET: Duration = Duration::from_secs(10);

/// Held until dropped.
#[derive(Debug)]
pub struct Lock {
    _file: File,
}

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
    use super::{File, OpenOptions, Path, PathBuf, io};
    use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};

    fn euid() -> u32 {
        // SAFETY: `geteuid` has no preconditions and cannot fail.
        unsafe { libc::geteuid() }
    }

    /// The same literal path in every environment: it is how the user's processes meet.
    pub fn runtime_dir() -> io::Result<PathBuf> {
        Ok(PathBuf::from(format!("/tmp/memtomem-{}", euid())))
    }

    /// `validate_runtime_dir` for a directory that exists.
    pub fn check_dir(path: &Path) -> Result<(), String> {
        let found = std::fs::symlink_metadata(path).map_err(|e| e.to_string())?;
        let shown = path.display();
        let mode = found.mode() & 0o7777;
        if !found.is_dir() {
            return Err(format!("runtime dir {shown} is not a directory of its own"));
        }
        if found.uid() != euid() {
            return Err(format!(
                "runtime dir {shown} is owned by uid {}",
                found.uid()
            ));
        }
        if mode & 0o777 != 0o700 {
            return Err(format!(
                "runtime dir {shown} has permissions 0o{mode:o}, not 0o700"
            ));
        }
        Ok(())
    }

    pub fn make_private_dir(path: &Path) -> io::Result<()> {
        std::fs::DirBuilder::new().mode(0o700).create(path)?;
        // The mode given to `mkdir` passes through the umask.
        let dir = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(path)?;
        dir.set_permissions(std::fs::Permissions::from_mode(0o700))
    }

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
    use super::{File, OpenOptions, Path, PathBuf, io};
    use std::ffi::{OsString, c_void};
    use std::os::windows::ffi::OsStringExt;

    #[repr(C)]
    struct Guid(u32, u16, u16, [u8; 8]);

    const LOCAL_APP_DATA: Guid = Guid(
        0xF1B3_2785,
        0x6FBA,
        0x4FCF,
        [0x9D, 0x55, 0x7B, 0x8E, 0x7F, 0x15, 0x70, 0x91],
    );

    #[link(name = "shell32")]
    unsafe extern "system" {
        fn SHGetKnownFolderPath(
            id: *const Guid,
            flags: u32,
            token: *mut c_void,
            path: *mut *mut u16,
        ) -> i32;
    }

    #[link(name = "ole32")]
    unsafe extern "system" {
        fn CoTaskMemFree(p: *mut c_void);
    }

    pub fn runtime_dir() -> io::Result<PathBuf> {
        let mut raw: *mut u16 = std::ptr::null_mut();
        // SAFETY: the out pointer is valid for the call, and the string it receives is
        // NUL-terminated and freed once below, as the API asks.
        let base = unsafe {
            let result = SHGetKnownFolderPath(&LOCAL_APP_DATA, 0, std::ptr::null_mut(), &mut raw);
            if result != 0 || raw.is_null() {
                CoTaskMemFree(raw.cast());
                return Err(io::Error::other(
                    "the local application data folder is unknown",
                ));
            }
            let len = (0..).take_while(|&i| *raw.add(i) != 0).count();
            let base = OsString::from_wide(std::slice::from_raw_parts(raw, len));
            CoTaskMemFree(raw.cast());
            base
        };
        Ok(PathBuf::from(base).join("Temp").join("memtomem-0"))
    }

    pub fn check_dir(path: &Path) -> Result<(), String> {
        let found = std::fs::symlink_metadata(path).map_err(|e| e.to_string())?;
        if found.is_dir() && !found.file_type().is_symlink() {
            return Ok(());
        }
        Err(format!(
            "runtime dir {} is not a directory of its own",
            path.display()
        ))
    }

    pub fn make_private_dir(path: &Path) -> io::Result<()> {
        std::fs::create_dir(path)
    }

    pub fn open(path: &Path, create: bool) -> io::Result<File> {
        // Without a no-follow open, the name is looked at first, as in Python.
        match std::fs::symlink_metadata(path) {
            Ok(found) if !found.is_file() => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "not a regular file",
                ));
            }
            _ => {}
        }
        OpenOptions::new()
            .read(true)
            .write(create)
            .create(create)
            .open(path)
    }

    pub fn is_link_error(_: &io::Error) -> bool {
        false
    }
}

/// `runtime_dir()`, with the package's test override, which counts only under pytest's marker.
pub fn runtime_dir() -> io::Result<PathBuf> {
    match std::env::var_os("_MEMTOMEM_TEST_RUNTIME_DIR") {
        Some(dir) if !dir.is_empty() && std::env::var_os("PYTEST_CURRENT_TEST").is_some() => {
            Ok(PathBuf::from(dir))
        }
        _ => platform::runtime_dir(),
    }
}

/// `ensure_runtime_dir`, then the `source-locks` directory inside it.
fn source_lock_dir() -> Result<PathBuf, LockError> {
    let runtime = runtime_dir().map_err(|e| LockError::Io(e.to_string()))?;
    for dir in [runtime.clone(), runtime.join("source-locks")] {
        match platform::make_private_dir(&dir) {
            Err(e) if e.kind() != io::ErrorKind::AlreadyExists => {
                return Err(io_error("could not create", &dir, &e));
            }
            _ => platform::check_dir(&dir).map_err(LockError::Io)?,
        }
    }
    Ok(runtime.join("source-locks"))
}

/// Polls for the lock until the deadline. A free lock is taken even past it.
fn acquire(
    file: File,
    path: &Path,
    budget: Duration,
    deadline: Instant,
) -> Result<Lock, LockError> {
    let mut delay = Duration::from_millis(50);
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(Lock { _file: file }),
            Err(TryLockError::Error(e)) => return Err(io_error("could not lock", path, &e)),
            Err(TryLockError::WouldBlock) => {}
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
        .map_err(|e| LockError::Io(mm_core::error::os_error_text(&e, path)))?;
    match file.metadata() {
        Ok(found) if found.is_file() => Ok(file),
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
        Err(e) => Err(LockError::Io(mm_core::error::os_error_text(&e, path))),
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
        Err(e) => Err(LockError::Io(mm_core::error::os_error_text(&e, path))),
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
    let file = OpenOptions::new()
        .read(true)
        .append(true)
        .create(true)
        .open(&path)?;
    file.lock()?;
    Ok(Lock { _file: file })
}
