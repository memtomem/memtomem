//! Files, locks, process identity and signals on Unix.

use std::ffi::CString;
use std::fs::{File, Metadata, OpenOptions};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::ptr;
use std::sync::atomic::{AtomicPtr, Ordering};

pub fn runtime_dir() -> io::Result<PathBuf> {
    Ok(PathBuf::from(format!("/tmp/memtomem-{}", euid())))
}

fn euid() -> u32 {
    // SAFETY: geteuid has no preconditions and cannot fail.
    unsafe { libc::geteuid() }
}

/// Where processes older than the fixed runtime directory registered.
pub fn legacy_runtime_dirs() -> Vec<PathBuf> {
    let uid = euid();
    let mut dirs = Vec::new();
    let temp = std::env::temp_dir().join(format!("memtomem-{uid}"));
    match std::env::var_os("XDG_RUNTIME_DIR")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
    {
        Some(xdg) if is_private_dir(&xdg) => dirs.push(xdg.join("memtomem")),
        _ => dirs.push(temp.clone()),
    }
    dirs.push(temp);
    let systemd = PathBuf::from(format!("/run/user/{uid}"));
    if is_private_dir(&systemd) {
        dirs.push(systemd.join("memtomem"));
    }
    dirs
}

fn is_private_dir(path: &Path) -> bool {
    path.symlink_metadata()
        .is_ok_and(|m| m.is_dir() && m.permissions().mode() & 0o077 == 0 && m.uid() == euid())
}

/// `validate_runtime_dir` for an existing directory: nobody else may own it or enter it.
pub fn check_private(path: &Path, found: &Metadata) -> io::Result<()> {
    let mode = found.permissions().mode() & 0o7777;
    let quoted = super::quoted(path);
    let problem = if found.uid() != euid() {
        format!(
            "is owned by uid {} (expected {}). Ask an administrator to remove it, then \
             retry:\nrm -rf -- {quoted}",
            found.uid(),
            euid()
        )
    } else if mode & 0o077 != 0 {
        format!(
            "has unsafe permissions 0o{mode:o} (expected 0o700, group/world bits: 0o{:o}). \
             Remove it and retry: rm -rf -- {quoted}",
            mode & 0o077
        )
    } else if mode & 0o700 != 0o700 {
        format!(
            "has mode 0o{mode:o}; the runtime dir requires owner read/write/execute (expected \
             0o700). Remove it and retry: rm -rf -- {quoted}"
        )
    } else {
        return Ok(());
    };
    let target = crate::py::scrub_text(&path.to_string_lossy()).into_owned();
    let text = format!("runtime dir {target} {problem}");
    Err(io::Error::new(io::ErrorKind::PermissionDenied, text))
}

pub fn create_private_dir(path: &Path) -> io::Result<()> {
    std::fs::DirBuilder::new().mode(0o700).create(path)?;
    // The mode given to mkdir passes through the umask.
    let dir = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
        .open(path)?;
    dir.set_permissions(std::fs::Permissions::from_mode(0o700))
}

/// Open for reading and writing without following a link at `path`.
pub fn open_lock_file(path: &Path, create: bool) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .write(true)
        .create(create)
        .truncate(false)
        .mode(0o666)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)
}

/// Whether an open failed because the path is a link.
pub fn is_link_refusal(error: &io::Error) -> bool {
    error.raw_os_error() == Some(libc::ELOOP)
}

/// One non-blocking `flock`; `false` when another holder has it.
pub fn try_lock(file: &File, shared: bool) -> io::Result<bool> {
    let kind = if shared { libc::LOCK_SH } else { libc::LOCK_EX };
    // SAFETY: the descriptor is open for as long as `file` is borrowed.
    if unsafe { libc::flock(file.as_raw_fd(), kind | libc::LOCK_NB) } == 0 {
        return Ok(true);
    }
    let error = io::Error::last_os_error();
    match error.raw_os_error() {
        Some(libc::EAGAIN | libc::EACCES) => Ok(false),
        _ => Err(error),
    }
}

/// `(st_dev, st_ino)` as `os.stat` reports them.
pub fn identity(path: &Path, follow: bool) -> io::Result<(u64, u128)> {
    let found = if follow {
        path.metadata()?
    } else {
        path.symlink_metadata()?
    };
    Ok(metadata_identity(&found))
}

/// `st_nlink`.
pub fn names(file: &File) -> io::Result<u64> {
    Ok(file.metadata()?.nlink())
}

pub fn is_regular(file: &File) -> io::Result<bool> {
    Ok(file.metadata()?.is_file())
}

pub fn unlock(file: &File) {
    // SAFETY: as in `try_lock`.
    unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_UN) };
}

pub fn file_identity(file: &File) -> io::Result<(u64, u128)> {
    Ok(metadata_identity(&file.metadata()?))
}

fn metadata_identity(found: &Metadata) -> (u64, u128) {
    (found.dev(), u128::from(found.ino()))
}

pub fn link_count(path: &Path) -> io::Result<u64> {
    Ok(path.metadata()?.nlink())
}

/// `None` when that cannot be told.
pub fn is_running(pid: u32) -> Option<bool> {
    let pid = libc::pid_t::try_from(pid).ok()?;
    // SAFETY: signal 0 is not delivered; the call checks the process only.
    if unsafe { libc::kill(pid, 0) } == 0 {
        return Some(true);
    }
    match io::Error::last_os_error().raw_os_error() {
        Some(libc::ESRCH) => Some(false),
        Some(libc::EPERM) => Some(true),
        _ => None,
    }
}

pub fn is_redirect(found: &Metadata, _path: &Path) -> bool {
    found.file_type().is_symlink()
}

pub fn parent_pid() -> u32 {
    std::os::unix::process::parent_id()
}

/// An unlocked file can be removed while it is open, and must be: the lock proves whose it is.
pub const UNLINK_WHILE_OPEN: bool = true;

#[cfg(target_os = "macos")]
pub fn process_birth(pid: u32) -> Option<String> {
    const PROC_PIDUNIQIDENTIFIERINFO: libc::c_int = 17;
    let mut info = [0u8; 56];
    // SAFETY: the buffer is as long as the length passed with it.
    let written = unsafe {
        libc::proc_pidinfo(
            libc::c_int::try_from(pid).ok()?,
            PROC_PIDUNIQIDENTIFIERINFO,
            0,
            info.as_mut_ptr().cast(),
            info.len() as libc::c_int,
        )
    };
    if written as usize != info.len() {
        return None;
    }
    let unique = u64::from_ne_bytes(info[16..24].try_into().ok()?);
    let mut session = [0u8; 64];
    let mut size = session.len();
    // SAFETY: `size` holds the length of `session`; the name is NUL-terminated.
    let failed = unsafe {
        libc::sysctlbyname(
            c"kern.bootsessionuuid".as_ptr(),
            session.as_mut_ptr().cast(),
            &mut size,
            ptr::null_mut(),
            0,
        )
    };
    let end = session
        .iter()
        .position(|b| *b == 0)
        .unwrap_or(session.len());
    let session = std::str::from_utf8(&session[..end]).ok()?;
    (failed == 0 && !session.is_empty()).then(|| format!("darwin:{session}:{unique}"))
}

/// `linux2:` tokens. `None` wherever the start time cannot be put on the host's clock, which is
/// what the Python reader answers there too.
#[cfg(target_os = "linux")]
pub fn process_birth(pid: u32) -> Option<String> {
    use std::fs;
    let status = fs::read_to_string("/proc/self/status").ok()?;
    let own = status.lines().find_map(|l| l.strip_prefix("NSpid:"))?;
    if own.split_whitespace().collect::<Vec<_>>() != [std::process::id().to_string()] {
        return None;
    }
    let ticks = || -> Option<u64> {
        let stat = fs::read(format!("/proc/{pid}/stat")).ok()?;
        let close = stat.iter().rposition(|b| *b == b')')?;
        let rest = std::str::from_utf8(stat.get(close + 2..)?).ok()?;
        let fields: Vec<&str> = rest.split_whitespace().collect();
        if matches!(fields.first()?, &"Z" | &"X") {
            return None;
        }
        fields.get(19)?.parse().ok()
    };
    let link = |path: String| {
        fs::read_link(path)
            .ok()?
            .into_os_string()
            .into_string()
            .ok()
    };
    let (active, offset) = time_namespace(&link)?;
    let started = ticks()?;
    let reading = link("/proc/self/ns/pid".into())?;
    let namespace = link(format!("/proc/{pid}/ns/pid"))?;
    let boot = fs::read_to_string("/proc/sys/kernel/random/boot_id").ok()?;
    if ticks()? != started {
        return None;
    }
    if !active.is_empty() && !time_links_are(&link, &active) {
        return None;
    }
    let host = host_ticks(started, offset)?;
    Some(format!(
        "linux2:{reading}:{namespace}:{}:{host}",
        boot.trim()
    ))
}

#[cfg(target_os = "linux")]
fn time_links_are(link: &dyn Fn(String) -> Option<String>, active: &str) -> bool {
    ["time", "time_for_children"]
        .iter()
        .all(|n| link(format!("/proc/self/ns/{n}")).as_deref() == Some(active))
}

/// The reader's time namespace and its boot-time offset; an empty name when starts are unshifted.
#[cfg(target_os = "linux")]
fn time_namespace(link: &dyn Fn(String) -> Option<String>) -> Option<(String, i64)> {
    let release = std::fs::read_to_string("/proc/sys/kernel/osrelease").ok()?;
    let mut parts = release.split(|c: char| !c.is_ascii_digit());
    let version: (u32, u32) = (parts.next()?.parse().ok()?, parts.next()?.parse().ok()?);
    if version < (4, 1) {
        return None;
    }
    if version < (5, 11) {
        return Some((String::new(), 0));
    }
    let present: Vec<bool> = ["timens_offsets", "ns/time", "ns/time_for_children"]
        .iter()
        .map(
            |e| match Path::new("/proc/self").join(e).symlink_metadata() {
                Ok(_) => Some(true),
                Err(e) if e.kind() == io::ErrorKind::NotFound => Some(false),
                Err(_) => None,
            },
        )
        .collect::<Option<_>>()?;
    if !present.contains(&true) {
        return Some((String::new(), 0));
    }
    if present.contains(&false) {
        return None;
    }
    let active = link("/proc/self/ns/time".into())?;
    if !time_links_are(link, &active) {
        return None;
    }
    let offsets = std::fs::read_to_string("/proc/self/timens_offsets").ok()?;
    let line = offsets
        .lines()
        .find(|l| l.split_whitespace().next() == Some("boottime"))?;
    let fields: Vec<i64> = line
        .split_whitespace()
        .skip(1)
        .map(|f| f.parse().ok())
        .collect::<Option<_>>()?;
    match fields[..] {
        [s, ns] if (0..1_000_000_000).contains(&ns) => Some((active, s * 1_000_000_000 + ns)),
        _ => None,
    }
}

#[cfg(target_os = "linux")]
fn host_ticks(ticks: u64, offset: i64) -> Option<i64> {
    let ticks = i64::try_from(ticks).ok()?;
    if offset == 0 {
        return Some(ticks);
    }
    // SAFETY: sysconf has no preconditions.
    let rate = unsafe { libc::sysconf(libc::_SC_CLK_TCK) };
    if rate <= 0 || 1_000_000_000 % rate != 0 {
        return None;
    }
    let tick = 1_000_000_000 / rate;
    if offset % tick != 0 {
        return None;
    }
    ticks.checked_mul(tick)?;
    let host = ticks - offset / tick;
    (host >= 0).then_some(host)
}

#[cfg(not(any(target_os = "macos", target_os = "linux")))]
pub fn process_birth(_pid: u32) -> Option<String> {
    None
}

/// The client's end of standard output, moved so that anything else that prints reaches standard
/// error instead of the protocol.
pub fn claim_stdout() -> io::Result<File> {
    use std::os::fd::FromRawFd;
    // SAFETY: descriptors 1 and 2 are only duplicated, and the copy is owned by the new file.
    unsafe {
        let copy = libc::fcntl(1, libc::F_DUPFD_CLOEXEC, 3);
        if copy < 0 {
            return Err(io::Error::last_os_error());
        }
        libc::dup2(2, 1);
        Ok(File::from_raw_fd(copy))
    }
}

const SLOTS: usize = 8;
static DOOMED: [AtomicPtr<libc::c_char>; SLOTS] =
    [const { AtomicPtr::new(ptr::null_mut()) }; SLOTS];

/// Remove `path` when a signal ends the process. Only a path this process created may be given.
pub fn unlink_on_signal(path: &Path) {
    let Ok(name) = CString::new(path.as_os_str().as_bytes()) else {
        return;
    };
    let raw = name.into_raw();
    for slot in &DOOMED {
        let empty = ptr::null_mut();
        if slot
            .compare_exchange(empty, raw, Ordering::SeqCst, Ordering::SeqCst)
            .is_ok()
        {
            return;
        }
    }
}

/// Stop removing `path`: its owner has removed it, and another process may take the name.
pub fn keep_on_signal(path: &Path) {
    for slot in &DOOMED {
        let raw = slot.load(Ordering::SeqCst);
        // SAFETY: a non-null slot holds a pointer from `CString::into_raw` that is never freed.
        if !raw.is_null()
            && unsafe { std::ffi::CStr::from_ptr(raw) }.to_bytes() == path.as_os_str().as_bytes()
        {
            slot.store(ptr::null_mut(), Ordering::SeqCst);
        }
    }
}

extern "C" fn end(signal: libc::c_int) {
    for slot in &DOOMED {
        let raw = slot.load(Ordering::SeqCst);
        if !raw.is_null() {
            // SAFETY: unlink is async-signal-safe and the string is never freed.
            unsafe { libc::unlink(raw) };
        }
    }
    let code = if signal == libc::SIGTERM {
        0
    } else {
        128 + signal
    };
    // SAFETY: _exit is async-signal-safe.
    unsafe { libc::_exit(code) }
}

pub fn install_signal_handlers() {
    let handler = end as extern "C" fn(libc::c_int) as libc::sighandler_t;
    // SAFETY: the handler calls only async-signal-safe functions. SIGPIPE stays ignored, as Rust
    // sets it, so that a client that has gone is a write error.
    unsafe {
        libc::signal(libc::SIGTERM, handler);
        libc::signal(libc::SIGINT, handler);
    }
}

/// Holds SIGTERM and SIGINT back while a runtime file is created and put on the list.
pub struct SignalsHeld(libc::sigset_t);

pub fn hold_signals() -> SignalsHeld {
    // SAFETY: both sets are initialised by the calls that receive them.
    unsafe {
        let mut set = std::mem::zeroed();
        let mut before = std::mem::zeroed();
        libc::sigemptyset(&mut set);
        libc::sigaddset(&mut set, libc::SIGTERM);
        libc::sigaddset(&mut set, libc::SIGINT);
        libc::pthread_sigmask(libc::SIG_BLOCK, &set, &mut before);
        SignalsHeld(before)
    }
}

impl Drop for SignalsHeld {
    fn drop(&mut self) {
        // SAFETY: the mask was filled in by `hold_signals` on this thread.
        unsafe { libc::pthread_sigmask(libc::SIG_SETMASK, &self.0, ptr::null_mut()) };
    }
}
