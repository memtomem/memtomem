//! The file an entry is appended to: its lock, the read that is judged and the append itself.
//!
//! Every open is bound to the path the gates judged. Directories are walked from the root by
//! descriptor and no link is followed, so a path replaced meanwhile is refused, not written
//! through. The append is one `write` of the whole entry.

// Where the write is left to Python, most of what can go wrong with it has no source.
#![cfg_attr(not(unix), allow(dead_code))]

use std::path::PathBuf;

/// The device and inode of a file.
pub type Identity = (u64, u64);

/// `JudgedSource`: what was read before the append, and what the append may write to.
#[derive(Debug, Clone)]
pub struct Judged {
    pub data: Vec<u8>,
    /// `None` when there was no file, or the filesystem gives no identity.
    pub identity: Option<Identity>,
    pub existed: bool,
    pub source_path: PathBuf,
}

/// Why the file was not read.
#[derive(Debug)]
pub enum ReadError {
    /// `SourcePathChangedError`.
    Changed,
    /// `UnsupportedSourceError`.
    NotRegular,
    Other(std::io::Error),
}

/// Why nothing, or not everything, was appended.
#[derive(Debug)]
pub enum AppendError {
    /// `SourceChangedError`: the path no longer holds the judged file. Nothing was written.
    Changed,
    /// `AppendRefusedError`: the judged file may not take this entry. Nothing was written.
    Refused(String),
    /// The open failed. Nothing was written.
    Open(std::io::Error),
    /// The write itself failed, so part of the entry may be in the file.
    Write(std::io::Error),
}

/// Why the file's locks were not taken.
#[derive(Debug)]
pub enum LockFailure {
    /// `AppendLockError`.
    Refused(&'static str),
    /// Held by another process.
    Timeout,
    Other(String),
}

/// `_MAX_INDEX_FILE_BYTES`.
pub const MAX_BYTES: u64 = 10 * 1024 * 1024;

/// `append_size_refusal`.
pub fn size_refusal(existing: u64, size: u64) -> Option<String> {
    let limit = MAX_BYTES / 1024 / 1024;
    if existing > MAX_BYTES {
        return Some(format!(
            "source_too_large: the source file is larger than the indexer reads (max {limit} \
             MB), so an entry appended to it would not be searchable; nothing was written. Split \
             the file and reindex the parts, then add the entry again."
        ));
    }
    (existing + size > MAX_BYTES).then(|| {
        format!(
            "source_too_large: this entry would make the source file larger than the indexer \
             reads (max {limit} MB), so it would not be searchable; nothing was written. Split \
             the file and reindex the parts first, or add a shorter entry."
        )
    })
}

/// The bytes a text-mode write puts on disk.
pub fn on_disk(text: &str) -> Vec<u8> {
    if cfg!(windows) {
        text.replace('\n', "\r\n").into_bytes()
    } else {
        text.as_bytes().to_vec()
    }
}

#[cfg(unix)]
pub use unix::{Locked, append, lock, read};

#[cfg(not(unix))]
pub use elsewhere::{Locked, append, lock, read};

#[cfg(unix)]
mod unix {
    use super::{AppendError, Identity, Judged, LockFailure, ReadError, on_disk, size_refusal};
    use crate::engine::locks;
    use mm_core::paths::{fold_path_form, resolve};
    use std::collections::HashMap;
    use std::ffi::{CString, OsStr};
    use std::fs::{File, Metadata, OpenOptions, TryLockError};
    use std::io::{self, Read, Write};
    use std::os::fd::{AsRawFd, FromRawFd};
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
    use std::path::{Component, Path, PathBuf};
    use std::sync::{Arc, Mutex, PoisonError};
    use std::time::{Duration, Instant};

    /// Opened to be walked through, a directory needs search permission only.
    #[cfg(any(target_os = "macos", target_os = "ios"))]
    const WALK: i32 = 0x4000_0000 | libc::O_DIRECTORY;
    #[cfg(any(target_os = "linux", target_os = "android"))]
    const WALK: i32 = libc::O_PATH;
    #[cfg(not(any(
        target_os = "macos",
        target_os = "ios",
        target_os = "linux",
        target_os = "android"
    )))]
    const WALK: i32 = libc::O_RDONLY;

    /// `_CRUD_SIDECAR_LOCK_BUDGET_S`.
    const BUDGET: Duration = Duration::from_secs(5);

    const UNOPENED: &str = "Could not open the memory file lock safely; nothing was written.";
    const MOVED: &str = "The memory file lock could not be confirmed to be the one in the file's \
        directory (the directory may have been replaced while waiting for it); nothing was \
        written. Retry.";

    fn text(name: &OsStr) -> io::Result<CString> {
        CString::new(name.as_bytes()).map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e))
    }

    fn open_at(dir: &File, name: &OsStr, flags: i32, mode: u32) -> io::Result<File> {
        let name = text(name)?;
        // SAFETY: `dir` is an open descriptor, `name` a NUL-terminated string that outlives the
        // call, and the descriptor returned is owned by nothing else.
        unsafe {
            match libc::openat(
                dir.as_raw_fd(),
                name.as_ptr(),
                flags | libc::O_CLOEXEC,
                mode,
            ) {
                -1 => Err(io::Error::last_os_error()),
                fd => Ok(File::from_raw_fd(fd)),
            }
        }
    }

    fn make_dir_at(dir: &File, name: &OsStr) -> io::Result<()> {
        let name = text(name)?;
        // SAFETY: as in `open_at`.
        match unsafe { libc::mkdirat(dir.as_raw_fd(), name.as_ptr(), 0o777) } {
            0 => Ok(()),
            _ => Err(io::Error::last_os_error()),
        }
    }

    fn occupied(dir: &File, name: &OsStr) -> bool {
        let Ok(name) = text(name) else { return false };
        let mut found = std::mem::MaybeUninit::<libc::stat>::uninit();
        // SAFETY: as in `open_at`; `found` is only written to, and never read.
        unsafe {
            libc::fstatat(
                dir.as_raw_fd(),
                name.as_ptr(),
                found.as_mut_ptr(),
                libc::AT_SYMLINK_NOFOLLOW,
            ) == 0
        }
    }

    fn names(path: &Path) -> Option<Vec<&OsStr>> {
        let mut out = Vec::new();
        for part in path.components() {
            match part {
                Component::RootDir => {}
                Component::Normal(name) => out.push(name),
                _ => return None,
            }
        }
        path.is_absolute().then_some(out)
    }

    fn root() -> io::Result<File> {
        OpenOptions::new()
            .read(true)
            .custom_flags(WALK | libc::O_DIRECTORY)
            .open("/")
    }

    fn step(dir: &File, name: &OsStr) -> io::Result<File> {
        let flags = WALK | libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_NONBLOCK;
        open_at(dir, name, flags, 0)
    }

    fn has_errno(e: &io::Error, among: &[i32]) -> bool {
        e.raw_os_error().is_some_and(|n| among.contains(&n))
    }

    /// Why the directory of a new file was not reached.
    enum Walk {
        Changed,
        Failed(io::Error),
    }

    /// `_creation_parent`: the parent of `path`, with every missing directory made.
    fn creation_parent(path: &Path) -> Result<File, Walk> {
        let names = names(path).ok_or(Walk::Changed)?;
        let mut dir = root().map_err(Walk::Failed)?;
        for name in &names[..names.len().saturating_sub(1)] {
            let child = step(&dir, name).or_else(|e| {
                if e.kind() != io::ErrorKind::NotFound {
                    return Err(e);
                }
                match make_dir_at(&dir, name) {
                    Err(e) if e.kind() != io::ErrorKind::AlreadyExists => Err(e),
                    _ => step(&dir, name),
                }
            });
            let child = match child {
                Ok(child) => child,
                Err(_) if occupied(&dir, name) => return Err(Walk::Changed),
                Err(e) => return Err(Walk::Failed(e)),
            };
            if !child.metadata().map_err(Walk::Failed)?.is_dir() {
                return Err(Walk::Changed);
            }
            dir = child;
        }
        Ok(dir)
    }

    fn identity(found: &Metadata) -> Option<Identity> {
        (found.ino() != 0).then(|| (found.dev(), found.ino()))
    }

    /// `read_for_append` where directories can be walked.
    pub fn read(path: &Path) -> Result<Judged, ReadError> {
        let new = || Judged {
            data: Vec::new(),
            identity: None,
            existed: false,
            source_path: path.to_owned(),
        };
        let names = names(path).ok_or(ReadError::Changed)?;
        let classify = |e: io::Error| {
            if e.kind() == io::ErrorKind::NotFound {
                None
            } else if has_errno(&e, &[libc::ELOOP, libc::ENOTDIR, libc::EISDIR]) {
                Some(ReadError::Changed)
            } else {
                Some(ReadError::Other(e))
            }
        };
        let Some((leaf, above)) = names.split_last() else {
            return Err(ReadError::Changed);
        };
        let mut dir = root().map_err(ReadError::Other)?;
        for name in above {
            dir = match step(&dir, name) {
                Ok(child) => child,
                Err(e) => return classify(e).map_or_else(|| Ok(new()), Err),
            };
            if !dir.metadata().map_err(ReadError::Other)?.is_dir() {
                return Err(ReadError::Changed);
            }
        }
        let flags = libc::O_RDONLY | libc::O_NONBLOCK | libc::O_NOFOLLOW;
        let mut file = match open_at(&dir, leaf, flags, 0) {
            Ok(file) => file,
            Err(e) => return classify(e).map_or_else(|| Ok(new()), Err),
        };
        let found = file.metadata().map_err(ReadError::Other)?;
        if found.is_dir() {
            return Err(ReadError::Changed);
        }
        if !found.is_file() {
            return Err(ReadError::NotRegular);
        }
        let mut data = Vec::with_capacity(usize::try_from(found.len()).unwrap_or(0));
        file.read_to_end(&mut data).map_err(ReadError::Other)?;
        Ok(Judged {
            data,
            identity: identity(&found),
            existed: true,
            source_path: path.to_owned(),
        })
    }

    fn resolves_to(path: &Path, expected: &Path) -> bool {
        let fold = |p: &Path| fold_path_form(&p.to_string_lossy()).into_owned();
        resolve(path).is_ok_and(|resolved| fold(&resolved) == fold(expected))
    }

    /// `_open_judged_existing`.
    fn open_existing(path: &Path, judged: &Judged) -> Result<File, AppendError> {
        let same_path = || judged.identity.is_some() || resolves_to(path, &judged.source_path);
        if !same_path() {
            return Err(AppendError::Changed);
        }
        let file = match OpenOptions::new()
            .append(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(path)
        {
            Ok(file) => file,
            Err(e)
                if has_errno(
                    &e,
                    &[
                        libc::ENOENT,
                        libc::ENOTDIR,
                        libc::EISDIR,
                        libc::ENXIO,
                        libc::ELOOP,
                    ],
                ) || path.is_dir() =>
            {
                return Err(AppendError::Changed);
            }
            Err(e) => return Err(AppendError::Open(e)),
        };
        let found = file.metadata().map_err(AppendError::Open)?;
        let known = judged.identity.is_none() || identity(&found) == judged.identity;
        if !found.is_file() || !known || !same_path() {
            return Err(AppendError::Changed);
        }
        Ok(file)
    }

    /// `_create_judged`.
    fn create(path: &Path) -> Result<File, AppendError> {
        let dir = creation_parent(path).map_err(|e| match e {
            Walk::Changed => AppendError::Changed,
            Walk::Failed(e) => AppendError::Open(e),
        })?;
        let name = path.file_name().ok_or(AppendError::Changed)?;
        let flags =
            libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL | libc::O_APPEND | libc::O_NOFOLLOW;
        open_at(&dir, name, flags, 0o666).map_err(|e| {
            if occupied(&dir, name) {
                AppendError::Changed
            } else {
                AppendError::Open(e)
            }
        })
    }

    /// `append_blocks`. Answers the identity of the file that was written.
    pub fn append(
        path: &Path,
        text: &str,
        judged: &Judged,
    ) -> Result<Option<Identity>, AppendError> {
        let bytes = on_disk(text);
        let size = bytes.len() as u64;
        let mut file = if judged.existed {
            open_existing(path, judged)?
        } else {
            if let Some(refusal) = size_refusal(0, size) {
                return Err(AppendError::Refused(refusal));
            }
            create(&judged.source_path)?
        };
        let found = file.metadata().map_err(AppendError::Open)?;
        if found.nlink() > 1 {
            return Err(AppendError::Refused(format!(
                "source_hard_linked: the source file has {} hard-linked names, and memtomem does \
                 not keep writes through different names from overwriting each other, so nothing \
                 was written. Keep one name and remove the others, then retry through the name \
                 you kept; if the entries to change were indexed under a removed name, reindex \
                 the kept name first.",
                found.nlink()
            )));
        }
        if let Some(refusal) = size_refusal(found.len(), size) {
            return Err(AppendError::Refused(refusal));
        }
        file.write_all(&bytes).map_err(AppendError::Write)?;
        Ok(identity(&found))
    }

    /// Callers in this process take turns without a limit, as Python's do; the time limit below
    /// is for other processes.
    fn turn(path: &Path) -> Arc<Mutex<()>> {
        static TURNS: Mutex<Option<HashMap<PathBuf, Arc<Mutex<()>>>>> = Mutex::new(None);
        let mut turns = TURNS.lock().unwrap_or_else(PoisonError::into_inner);
        let turns = turns.get_or_insert_default();
        turns.retain(|_, held| Arc::strong_count(held) > 1);
        Arc::clone(turns.entry(path.to_owned()).or_default())
    }

    /// Proof that both of the file's locks are held.
    pub struct Locked(());

    /// `async_writable_memory_file_lock(path, resolved_append=True)` around `f`.
    pub fn lock<T>(path: &Path, f: impl FnOnce(&Locked) -> T) -> Result<T, LockFailure> {
        let turn = turn(path);
        let _turn = turn.lock().unwrap_or_else(PoisonError::into_inner);
        let deadline = Instant::now() + BUDGET;
        let _runtime = locks::detached(path, deadline).map_err(|e| match e {
            locks::LockError::Timeout(_) => LockFailure::Timeout,
            locks::LockError::Io(why) => LockFailure::Other(why),
        })?;
        let beside = locks::sidecar_path(path);
        let refused = |_| LockFailure::Refused(UNOPENED);
        let dir = creation_parent(&beside).map_err(|_| LockFailure::Refused(UNOPENED))?;
        let flags = libc::O_RDWR | libc::O_CREAT | libc::O_NOFOLLOW | libc::O_NONBLOCK;
        let name = beside.file_name().unwrap_or_default();
        let file = open_at(&dir, name, flags, 0o600).map_err(refused)?;
        let held = file.metadata().map_err(refused)?;
        if !held.is_file() {
            return Err(LockFailure::Refused(UNOPENED));
        }
        let mut delay = Duration::from_millis(50);
        loop {
            match file.try_lock() {
                Ok(()) => break,
                Err(TryLockError::Error(e)) => return Err(LockFailure::Other(e.to_string())),
                Err(TryLockError::WouldBlock) => {}
            }
            let left = deadline.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Err(LockFailure::Timeout);
            }
            std::thread::sleep(delay.min(left));
            delay = (delay * 2).min(Duration::from_millis(500));
        }
        // The directory may have been replaced while this waited: another writer would then lock
        // another file.
        let named = std::fs::symlink_metadata(&beside).ok();
        let same = named.is_some_and(|named| {
            let both = identity(&named).zip(identity(&held));
            named.is_file() && both.is_none_or(|(named, held)| named == held)
        });
        if !same {
            return Err(LockFailure::Refused(MOVED));
        }
        Ok(f(&Locked(())))
    }
}

/// Without directory descriptors the guarantees above need another implementation. There is none
/// yet, so the lock is refused and the caller hands the write to Python.
#[cfg(not(unix))]
mod elsewhere {
    use super::{AppendError, Identity, Judged, LockFailure, ReadError};
    use std::path::Path;

    const WHY: &str = "adding an entry on this platform is not in the native program yet";

    pub struct Locked(());

    pub fn lock<T>(_: &Path, _: impl FnOnce(&Locked) -> T) -> Result<T, LockFailure> {
        Err(LockFailure::Other(WHY.into()))
    }

    pub fn read(_: &Path) -> Result<Judged, ReadError> {
        Err(ReadError::Other(std::io::Error::other(WHY)))
    }

    pub fn append(_: &Path, _: &str, _: &Judged) -> Result<Option<Identity>, AppendError> {
        Err(AppendError::Open(std::io::Error::other(WHY)))
    }
}
