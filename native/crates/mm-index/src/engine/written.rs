//! The re-index that follows a memory tool's own write (`tools/memory_writer.py::open_written`,
//! `indexing/append_attribution.py`).

use super::pass::MAX_FILE_BYTES;
use mm_core::py;
use std::fs::{File, OpenOptions};
use std::io::{self, Read};
use std::path::{Path, PathBuf};

/// `(st_dev, st_ino)`; on Windows the volume's serial number and the file's index.
pub type FileIdentity = (u64, u64);

/// `WrittenSource`, `append_region=` and `valve_text=`: the file a caller wrote while it holds
/// that file's locks.
#[derive(Debug, Clone, Default)]
pub struct Written {
    /// The resolution the write was judged under. It is opened as given and never resolved again.
    pub source_path: PathBuf,
    /// Of the descriptor the write went through ([`file_identity`]).
    pub identity: Option<FileIdentity>,
    /// The whole text the file should read as after an append, and the character at which the
    /// appended part begins.
    pub append_region: Option<(String, usize)>,
    /// The text `RunOptions::force_unsafe` was granted for. The flag counts for no other text,
    /// and not at all without this.
    pub valve_text: Option<String>,
}

/// How cleanly the chunks of an append hold only its text.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum Attribution {
    Exact,
    Merged,
    #[default]
    Unverified,
}

impl Attribution {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Exact => "exact",
            Self::Merged => "merged",
            Self::Unverified => "unverified",
        }
    }
}

/// The identity of an open file, `None` where the filesystem has none.
#[cfg(unix)]
pub fn file_identity(file: &File) -> io::Result<Option<FileIdentity>> {
    use std::os::unix::fs::MetadataExt;
    let found = file.metadata()?;
    Ok((found.ino() != 0).then(|| (found.dev(), found.ino())))
}

#[cfg(windows)]
pub fn file_identity(file: &File) -> io::Result<Option<FileIdentity>> {
    use std::os::windows::io::AsRawHandle;

    /// `BY_HANDLE_FILE_INFORMATION`, whose times are not read here.
    #[repr(C)]
    #[derive(Default)]
    struct Information {
        attributes: u32,
        times: [u32; 6],
        volume: u32,
        size: [u32; 2],
        links: u32,
        index_high: u32,
        index_low: u32,
    }

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetFileInformationByHandle(file: *mut std::ffi::c_void, out: *mut Information) -> i32;
    }

    let mut found = Information::default();
    // SAFETY: the handle is open for the call, and the struct has the layout the API fills.
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut found) } == 0 {
        return Err(io::Error::last_os_error());
    }
    let index = u64::from(found.index_high) << 32 | u64::from(found.index_low);
    Ok((index != 0).then_some((u64::from(found.volume), index)))
}

/// Why the written file was not opened.
#[derive(Debug)]
pub(super) enum NotOpened {
    /// Something else answers to the path.
    Replaced,
    Removed,
    Io(io::Error),
}

fn classify(e: io::Error, path: &Path) -> NotOpened {
    #[cfg(unix)]
    if matches!(
        e.raw_os_error(),
        Some(libc::ENXIO | libc::ELOOP | libc::EISDIR)
    ) {
        return NotOpened::Replaced;
    }
    match e.kind() {
        io::ErrorKind::NotFound | io::ErrorKind::NotADirectory => NotOpened::Removed,
        // Windows refuses to open a directory this way.
        io::ErrorKind::PermissionDenied if path.is_dir() => NotOpened::Replaced,
        _ => NotOpened::Io(e),
    }
}

/// `open_written`: the written file or nothing.
pub(super) fn open(w: &Written) -> Result<File, NotOpened> {
    let path = &w.source_path;
    let file = match w.identity {
        Some(_) => plain_open(path).map_err(|e| classify(e, path))?,
        None => open_unlinked(path)?,
    };
    let regular = file.metadata().map_err(NotOpened::Io)?.is_file();
    if !regular {
        return Err(NotOpened::Replaced);
    }
    if w.identity.is_some() && file_identity(&file).map_err(NotOpened::Io)? != w.identity {
        return Err(NotOpened::Replaced);
    }
    Ok(file)
}

fn plain_open(path: &Path) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::custom_flags(&mut options, libc::O_NONBLOCK);
    options.open(path)
}

/// Opens a path with no identity to compare by a walk that follows no link, at the leaf or
/// above it.
#[cfg(unix)]
fn open_unlinked(path: &Path) -> Result<File, NotOpened> {
    use std::ffi::CString;
    use std::os::fd::{AsRawFd, FromRawFd};
    use std::os::unix::ffi::OsStrExt;
    use std::path::Component;

    #[cfg(any(target_os = "linux", target_os = "android"))]
    const SEARCH: libc::c_int = libc::O_PATH;
    // `O_SEARCH`, which asks for no read permission on the directory.
    #[cfg(target_vendor = "apple")]
    const SEARCH: libc::c_int = 0x4000_0000 | libc::O_DIRECTORY;
    #[cfg(not(any(target_os = "linux", target_os = "android", target_vendor = "apple")))]
    const SEARCH: libc::c_int = libc::O_RDONLY;

    let mut at = File::open("/").map_err(NotOpened::Io)?;
    let names: Vec<_> = path
        .components()
        .filter_map(|c| match c {
            Component::Normal(name) => Some(name),
            _ => None,
        })
        .collect();
    if !path.is_absolute() || path.components().any(|c| c == Component::ParentDir) {
        return Err(NotOpened::Replaced);
    }
    for (i, name) in names.iter().enumerate() {
        let flags = if i + 1 == names.len() {
            libc::O_RDONLY | libc::O_NONBLOCK
        } else {
            SEARCH | libc::O_DIRECTORY
        };
        let Ok(c_name) = CString::new(name.as_bytes()) else {
            return Err(NotOpened::Removed);
        };
        // SAFETY: the directory is open and the name NUL-terminated for the call. A descriptor
        // it returns is owned by nothing else.
        let next = unsafe {
            let flags = flags | libc::O_NOFOLLOW | libc::O_CLOEXEC;
            let fd = libc::openat(at.as_raw_fd(), c_name.as_ptr(), flags);
            if fd < 0 {
                let e = io::Error::last_os_error();
                let so_far: PathBuf = Path::new("/").join(names[..=i].iter().collect::<PathBuf>());
                let link = std::fs::symlink_metadata(so_far).is_ok_and(|m| m.is_symlink());
                return Err(if link {
                    NotOpened::Replaced
                } else {
                    classify(e, path)
                });
            }
            File::from_raw_fd(fd)
        };
        at = next;
    }
    Ok(at)
}

/// Without such a walk the path must lead to itself before the open and after it.
#[cfg(windows)]
fn open_unlinked(path: &Path) -> Result<File, NotOpened> {
    let itself = || {
        super::roots::resolve_path(path)
            .is_ok_and(|p| super::roots::key_of(&p) == super::roots::key_of(path))
    };
    if !itself() {
        return Err(NotOpened::Replaced);
    }
    let file = plain_open(path).map_err(|e| classify(e, path))?;
    if itself() {
        Ok(file)
    } else {
        Err(NotOpened::Replaced)
    }
}

/// The bytes behind the descriptor, at most one past the limit.
pub(super) fn read(file: &File) -> io::Result<Vec<u8>> {
    let mut data = Vec::new();
    file.take(MAX_FILE_BYTES + 1).read_to_end(&mut data)?;
    Ok(data)
}

/// One chunk as [`attribute`] sees it.
pub(super) struct Placed<'c> {
    pub id: &'c str,
    pub start_line: i64,
    pub end_line: i64,
    pub overlaps: bool,
    pub committed: bool,
}

/// `attribute_append`: the chunks whose lines the append touches, and how cleanly.
pub(super) fn attribute(
    content: &str,
    region: &(String, usize),
    chunks: &[Placed],
) -> (Vec<String>, Attribution) {
    find(content, region, chunks).unwrap_or_default()
}

fn find(
    content: &str,
    (expected, start): &(String, usize),
    chunks: &[Placed],
) -> Option<(Vec<String>, Attribution)> {
    if content != expected {
        return None;
    }
    let ends = content.char_indices().map(|(at, _)| at);
    let start = ends.chain([content.len()]).nth(*start)?;
    let tail = &content[start..];
    let text = py::lstrip(tail);
    if text.is_empty() {
        return None;
    }
    let first = content[..content.len() - text.len()]
        .rfind('\n')
        .map_or(0, |at| at + 1);
    // An append that continues a line shares it with the text before it.
    if first < start {
        return None;
    }
    let placed = |c: &Placed| c.start_line >= 1 && c.end_line >= c.start_line && !c.overlaps;
    if !chunks.iter().all(placed) {
        return None;
    }
    let line_at = |at: usize| content[..at].matches('\n').count() as i64 + 1;
    let first_line = line_at(first);
    let last_line = line_at(py::rstrip(content).len());
    let touching: Vec<&Placed> = chunks
        .iter()
        .filter(|c| c.start_line <= last_line && c.end_line >= first_line)
        .collect();
    if touching.is_empty() || touching.iter().any(|c| !c.committed) {
        return None;
    }
    let mid_line = start > 0 && !content[..start].ends_with('\n');
    let owned_line = line_at(start) + i64::from(mid_line);
    let exact = touching.iter().all(|c| c.start_line >= owned_line);
    let ids = touching.iter().map(|c| c.id.to_owned()).collect();
    let how = if exact {
        Attribution::Exact
    } else {
        Attribution::Merged
    };
    Some((ids, how))
}
