//! The same on Windows, where a directory cannot be walked by descriptor: a file is opened by its
//! path, and the open file is then asked for the path it is at.
//!
//! A directory of a new file that becomes a junction between the read and the create is not seen,
//! as in Python.

use super::{
    AppendError, Judged, LockFailure, Locked, MAX_BYTES, MOVED, ReadError, Restored, RewriteError,
    Rewritten, UNOPENED, hard_linked, on_disk, result_too_large, size_refusal,
    too_large_to_rewrite, turn, wait_for,
};
use crate::add::write::fault;
use crate::engine::locks;
use mm_core::files::{Identity, final_path, identity, identity_at, is_regular, names};
use mm_core::paths::resolve;
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Seek, Write};
use std::path::{Component, Path};
use std::sync::PoisonError;
use std::time::Instant;

/// `ERROR_CANT_RESOLVE_FILENAME`: too many links, or links that lead nowhere.
const LOOP: i32 = 1921;

/// `_path_form`.
fn plain(path: &str) -> String {
    match path.strip_prefix(r"\\?\UNC\") {
        Some(share) => format!(r"\\{share}"),
        None => path.strip_prefix(r"\\?\").unwrap_or(path).to_owned(),
    }
}

fn is_link(path: &Path) -> bool {
    std::fs::symlink_metadata(path).is_ok_and(|found| found.is_symlink())
}

/// `_refuse_changed_path`.
fn is_changed_path(path: &Path, e: &io::Error) -> bool {
    e.raw_os_error() == Some(LOOP) && path.ancestors().any(is_link)
}

fn is_missing(e: &io::Error) -> bool {
    e.kind() == io::ErrorKind::NotFound || e.kind() == io::ErrorKind::NotADirectory
}

/// A directory answers an open as a file without permission does.
fn is_directory(path: &Path, e: &io::Error) -> bool {
    e.kind() == io::ErrorKind::PermissionDenied && path.is_dir()
}

fn is_absolute(path: &Path) -> bool {
    path.is_absolute() && !path.components().any(|part| part == Component::ParentDir)
}

/// `_read_append_by_handle` and, for a file that is to be rewritten, `_read_by_handle`.
fn read_by_handle(path: &Path, rewrite: bool) -> Result<Judged, ReadError> {
    if !is_absolute(path) {
        return Err(ReadError::Changed);
    }
    let mut source_path = path.to_owned();
    let mut file = match File::open(path) {
        Ok(file) => file,
        Err(e) if is_changed_path(path, &e) || !rewrite && is_directory(path, &e) => {
            return Err(ReadError::Changed);
        }
        Err(e) if is_missing(&e) => {
            return Ok(Judged {
                data: Vec::new(),
                identity: None,
                existed: false,
                source_path,
            });
        }
        Err(e) => return Err(ReadError::Other(e)),
    };
    let held = final_path(&file).ok();
    let bound = held.map(|held| plain(&held.to_string_lossy()) == plain(&path.to_string_lossy()));
    if bound == Some(false) || bound.is_none() && rewrite {
        return Err(ReadError::Changed);
    }
    if !is_regular(&file).map_err(ReadError::Other)? {
        return Err(ReadError::NotRegular);
    }
    let size = names(&file)
        .and_then(|_| file.metadata())
        .map_err(ReadError::Other)?
        .len();
    let mut data = Vec::new();
    // A file too long to be rewritten is refused by its size alone.
    if !rewrite || size <= MAX_BYTES {
        file.read_to_end(&mut data).map_err(ReadError::Other)?;
    }
    let identity = identity(&file).map_err(ReadError::Other)?;
    if bound.is_none() {
        // What cannot name its files gets a judgement under the place the path leads to now.
        source_path = resolve(path).unwrap_or(source_path);
    }
    Ok(Judged {
        data,
        identity,
        existed: true,
        source_path,
    })
}

/// `read_for_append` where the file is asked for its path.
pub fn read(path: &Path) -> Result<Judged, ReadError> {
    read_by_handle(path, false)
}

/// `read_bound_pre_image`: nothing binds a file that cannot name itself, so it is refused.
pub fn read_to_rewrite(path: &Path) -> Result<Judged, ReadError> {
    read_by_handle(path, true)
}

/// `same_resolution`: letter case counts.
fn resolves_to(path: &Path, expected: &Path) -> bool {
    resolve(path).is_ok_and(|found| found.as_os_str() == expected.as_os_str())
}

/// `_open_judged_existing`.
fn open_existing(path: &Path, judged: &Judged) -> Result<File, AppendError> {
    let same_path = || judged.identity.is_some() || resolves_to(path, &judged.source_path);
    if !same_path() {
        return Err(AppendError::Changed);
    }
    let file = OpenOptions::new().append(true).open(path).map_err(|e| {
        let looped = e.raw_os_error() == Some(LOOP) && is_link(path);
        if is_missing(&e) || is_directory(path, &e) || looped {
            AppendError::Changed
        } else {
            AppendError::Open(e)
        }
    })?;
    let regular = is_regular(&file).map_err(AppendError::Open)?;
    let known = judged.identity.is_none()
        || regular && identity(&file).map_err(AppendError::Open)? == judged.identity;
    if !regular || !known || !same_path() {
        return Err(AppendError::Changed);
    }
    Ok(file)
}

/// `_create_judged_by_path`. `CREATE_NEW` follows a link that leads to nothing, so what was made
/// is compared with what stands at the name.
fn create(path: &Path) -> Result<File, AppendError> {
    if !is_absolute(path) {
        return Err(AppendError::Changed);
    }
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(AppendError::Open)?;
    }
    let file = OpenOptions::new()
        .append(true)
        .create_new(true)
        .open(path)
        .map_err(|e| match std::fs::symlink_metadata(path) {
            Ok(_) => AppendError::Changed,
            Err(_) => AppendError::Open(e),
        })?;
    let made = identity(&file).map_err(AppendError::Open)?;
    let claimed = std::fs::symlink_metadata(path)
        .and_then(|found| Ok((found.is_file(), identity_at(path, false)?)));
    match claimed {
        Ok((true, claimed)) if claimed.zip(made).is_none_or(|(a, b)| a == b) => Ok(file),
        _ => Err(AppendError::Changed),
    }
}

/// `append_blocks`. Answers the identity of the file that was written.
pub fn append(path: &Path, text: &str, judged: &Judged) -> Result<Option<Identity>, AppendError> {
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
    let linked = names(&file).map_err(AppendError::Open)?;
    if linked > 1 {
        return Err(AppendError::Refused(hard_linked(linked)));
    }
    let found = file.metadata().map_err(AppendError::Open)?;
    if let Some(refusal) = size_refusal(found.len(), size) {
        return Err(AppendError::Refused(refusal));
    }
    let identity = identity(&file).map_err(AppendError::Open)?;
    file.write_all(&bytes).map_err(AppendError::Write)?;
    Ok(identity)
}

/// `open_append_sidecar`.
fn open_beside(path: &Path) -> Option<File> {
    if !resolves_to(path, path) {
        return None;
    }
    std::fs::create_dir_all(path.parent()?).ok()?;
    let mut options = OpenOptions::new();
    let file = options.read(true).write(true).create(true).truncate(false);
    let file = file.open(path).ok()?;
    is_regular(&file).ok()?.then_some(file)
}

/// `async_writable_memory_file_lock(path, resolved_append=True)` around `f`.
pub fn lock<T>(path: &Path, f: impl FnOnce(&Locked) -> T) -> Result<T, LockFailure> {
    let turn = turn(path);
    let _turn = turn.lock().unwrap_or_else(PoisonError::into_inner);
    let deadline = Instant::now() + super::BUDGET;
    let _runtime = locks::detached(path, deadline).map_err(|e| match e {
        locks::LockError::Timeout(_) => LockFailure::Timeout,
        locks::LockError::Io(why) => LockFailure::Other(why),
    })?;
    let beside = locks::sidecar_path(path);
    let file = open_beside(&beside).ok_or(LockFailure::Refused(UNOPENED))?;
    let held = wait_for(file, deadline)?;
    // The directory may have been replaced while this waited: another writer would then lock
    // another file.
    let same = std::fs::symlink_metadata(&beside).is_ok_and(|named| named.is_file())
        && match (identity_at(&beside, false), identity(held.file())) {
            (Ok(named), Ok(held)) => named.zip(held).is_none_or(|(named, held)| named == held),
            _ => false,
        };
    if !same {
        return Err(LockFailure::Refused(MOVED));
    }
    Ok(f(&Locked(())))
}

/// `_rewrite_in_place`: `edit` gets the text and gives the new one. The file is opened, not made,
/// and must be the one that was judged.
pub fn rewrite<E>(
    path: &Path,
    expected: Option<Identity>,
    edit: impl FnOnce(&str) -> Result<String, E>,
) -> Result<Rewritten, RewriteError<E>> {
    let shown = path.display();
    let mut file = match OpenOptions::new().read(true).write(true).open(path) {
        Ok(file) => file,
        Err(e) if is_missing(&e) => {
            return Err(RewriteError::Removed(format!(
                "{shown} was removed before the edit was written; nothing was recreated"
            )));
        }
        Err(e) if is_directory(path, &e) => {
            return Err(RewriteError::Replaced(format!(
                "{shown} is a directory, not the file that was read; nothing was written"
            )));
        }
        Err(e) if e.raw_os_error() == Some(LOOP) && is_link(path) => {
            return Err(RewriteError::Replaced(format!(
                "{shown} is no longer a regular file; nothing was written"
            )));
        }
        Err(e) => return Err(RewriteError::Open(e)),
    };
    let known = is_regular(&file).map_err(RewriteError::Open)?
        && (expected.is_none() || identity(&file).map_err(RewriteError::Open)? == expected);
    if !known {
        return Err(RewriteError::Replaced(format!(
            "{shown} is no longer the file that was read; nothing was written"
        )));
    }
    let linked = names(&file).map_err(RewriteError::Open)?;
    if linked > 1 {
        return Err(RewriteError::Refused(hard_linked(linked)));
    }
    let size = file.metadata().map_err(RewriteError::Open)?.len();
    let mut data = Vec::new();
    if size <= MAX_BYTES {
        let mut limited = (&file).take(MAX_BYTES + 1);
        limited.read_to_end(&mut data).map_err(RewriteError::Open)?;
    }
    if size.max(data.len() as u64) > MAX_BYTES {
        return Err(RewriteError::Refused(too_large_to_rewrite()));
    }
    if std::str::from_utf8(&data).is_err() {
        return Err(RewriteError::NotUtf8);
    }
    let base = crate::text::indexer_text(&data);
    let result = edit(&base).map_err(RewriteError::Edit)?;
    let bytes = on_disk(&result);
    if bytes.len() as u64 > MAX_BYTES {
        return Err(RewriteError::Refused(result_too_large()));
    }
    let written = file.rewind().and_then(|()| file.set_len(0)).and_then(|()| {
        fault("truncated");
        file.write_all(&bytes)
    });
    written.map_err(RewriteError::Write)?;
    Ok(Rewritten { base, result })
}

/// `restore_pre_image_quietly`. It makes nothing and never fails.
pub fn restore(path: &Path, before: &Judged) -> Restored {
    let mut file = match OpenOptions::new().read(true).write(true).open(path) {
        Ok(file) => file,
        Err(e) if is_missing(&e) => return Restored::Removed,
        Err(e) if is_directory(path, &e) => return Restored::Replaced,
        Err(_) => return Restored::Failed,
    };
    let (Ok(regular), Ok(now)) = (is_regular(&file), identity(&file)) else {
        return Restored::Failed;
    };
    if !regular || before.identity.is_some() && now != before.identity {
        return Restored::Replaced;
    }
    if names(&file).is_ok_and(|linked| linked > 1) {
        return Restored::Failed;
    }
    match file.set_len(0).and_then(|()| file.write_all(&before.data)) {
        Err(_) => Restored::Failed,
        Ok(()) if before.identity.is_none() => Restored::Unverified,
        Ok(()) => Restored::Yes,
    }
}
