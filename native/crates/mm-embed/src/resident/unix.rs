use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

fn euid() -> u32 {
    // SAFETY: geteuid cannot fail.
    unsafe { libc::geteuid() }
}

fn refused(text: String) -> io::Error {
    io::Error::new(io::ErrorKind::PermissionDenied, text)
}

/// A fixed place, so that callers with different `TMPDIR` or `XDG_RUNTIME_DIR` meet. The name is
/// also short enough for a socket path.
pub fn runtime_dir() -> io::Result<PathBuf> {
    Ok(PathBuf::from(format!("/tmp/memtomem-native-{}", euid())))
}

/// Creates `dir` for its owner alone, or checks that it already is so. Another user can make the
/// name first in `/tmp`; that must stop us, never lead us somewhere else.
pub fn secure_dir(dir: &Path) -> io::Result<()> {
    match fs::DirBuilder::new().mode(0o700).create(dir) {
        Err(e) if e.kind() != io::ErrorKind::AlreadyExists => return Err(e),
        _ => {}
    }
    let meta = fs::symlink_metadata(dir)?;
    let shown = dir.display();
    if !meta.file_type().is_dir() {
        return Err(refused(format!(
            "{shown} is not a directory; remove it and try again"
        )));
    }
    if meta.uid() != euid() {
        return Err(refused(format!("{shown} belongs to another user")));
    }
    if meta.mode() & 0o077 != 0 {
        return Err(refused(format!(
            "{shown} is open to other users; remove it and try again"
        )));
    }
    Ok(())
}

pub fn private_file() -> OpenOptions {
    let mut options = OpenOptions::new();
    options.mode(0o600).custom_flags(libc::O_NOFOLLOW);
    options
}

fn peer_uid(stream: &UnixStream) -> io::Result<u32> {
    #[cfg(target_os = "linux")]
    {
        let mut credentials = libc::ucred {
            pid: 0,
            uid: u32::MAX,
            gid: u32::MAX,
        };
        let mut length = size_of::<libc::ucred>() as libc::socklen_t;
        // SAFETY: the buffer and its length describe `credentials`.
        let rc = unsafe {
            libc::getsockopt(
                stream.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_PEERCRED,
                (&raw mut credentials).cast(),
                &mut length,
            )
        };
        if rc == 0 {
            Ok(credentials.uid)
        } else {
            Err(io::Error::last_os_error())
        }
    }
    #[cfg(not(target_os = "linux"))]
    {
        let (mut uid, mut gid) = (u32::MAX, u32::MAX);
        // SAFETY: both out-pointers are valid for the call.
        let rc = unsafe { libc::getpeereid(stream.as_raw_fd(), &mut uid, &mut gid) };
        if rc == 0 {
            Ok(uid)
        } else {
            Err(io::Error::last_os_error())
        }
    }
}

pub struct Stream(UnixStream);

impl Stream {
    fn checked(stream: UnixStream) -> io::Result<Self> {
        if peer_uid(&stream)? != euid() {
            return Err(refused(
                "the other end of the embedding socket belongs to another user".into(),
            ));
        }
        stream.set_nonblocking(false)?;
        Ok(Self(stream))
    }

    pub fn set_read_timeout(&mut self, timeout: Duration) -> io::Result<()> {
        self.0.set_read_timeout(Some(timeout))
    }
}

impl Read for Stream {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        self.0.read(buffer)
    }
}

impl Write for Stream {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        self.0.write(buffer)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.0.flush()
    }
}

pub struct Listener {
    inner: UnixListener,
    path: PathBuf,
    id: (u64, u64),
}

fn id(path: &Path) -> io::Result<(u64, u64)> {
    fs::symlink_metadata(path).map(|m| (m.dev(), m.ino()))
}

impl Listener {
    /// The caller holds the lifetime lock, so a socket that is already there has no owner.
    pub fn bind(dir: &Path, key: &str) -> io::Result<Self> {
        let path = dir.join(format!("{key}.sock"));
        match fs::remove_file(&path) {
            Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
            _ => {}
        }
        let inner = UnixListener::bind(&path)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
        inner.set_nonblocking(true)?;
        let id = id(&path)?;
        Ok(Self { inner, path, id })
    }

    /// The next connection of the same user, or `None` after `timeout`.
    pub fn accept(&mut self, timeout: Duration) -> io::Result<Option<Stream>> {
        let mut poll = libc::pollfd {
            fd: self.inner.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        let milliseconds = libc::c_int::try_from(timeout.as_millis()).unwrap_or(libc::c_int::MAX);
        // SAFETY: one valid pollfd.
        unsafe { libc::poll(&mut poll, 1, milliseconds) };
        match self.inner.accept() {
            Ok((stream, _)) => Ok(Stream::checked(stream).ok()),
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                ) =>
            {
                Ok(None)
            }
            Err(e) if e.kind() == io::ErrorKind::ConnectionAborted => Ok(None),
            Err(e) => Err(e),
        }
    }

    /// False when a cleaner removed the socket from `/tmp`: no caller can reach us any more.
    pub fn is_reachable(&self) -> bool {
        id(&self.path).is_ok_and(|now| now == self.id)
    }

    /// Takes the name away. Connections already queued can still be accepted.
    pub fn retire(&self) {
        if self.is_reachable() {
            let _ = fs::remove_file(&self.path);
        }
    }
}

pub fn connect(dir: &Path, key: &str) -> io::Result<Stream> {
    let path = dir.join(format!("{key}.sock"));
    let meta = fs::symlink_metadata(&path)?;
    if !meta.file_type().is_socket() || meta.uid() != euid() {
        return Err(refused(format!("{} is not our socket", path.display())));
    }
    Stream::checked(UnixStream::connect(&path)?)
}

/// Starts `command` in its own session, holding none of the caller's files: a pipe that a hook's
/// parent reads to its end would otherwise stay open as long as the process lives.
pub fn detach(command: &mut Command) {
    command.current_dir("/");
    // macOS keeps large freed blocks for reuse, here a second copy of the weights for good.
    #[cfg(target_os = "macos")]
    command.env("MallocLargeCache", "0");
    // SAFETY: only async-signal-safe calls between fork and exec.
    unsafe {
        command.pre_exec(|| {
            if libc::setsid() == -1 {
                return Err(io::Error::last_os_error());
            }
            let limit = libc::sysconf(libc::_SC_OPEN_MAX).clamp(256, 65_536) as libc::c_int;
            for fd in 3..limit {
                let flags = libc::fcntl(fd, libc::F_GETFD);
                if flags != -1 {
                    libc::fcntl(fd, libc::F_SETFD, flags | libc::FD_CLOEXEC);
                }
            }
            Ok(())
        });
    }
}

#[cfg(target_os = "linux")]
pub fn resident_bytes() -> Option<u64> {
    let text = fs::read_to_string("/proc/self/statm").ok()?;
    let pages: u64 = text.split(' ').nth(1)?.parse().ok()?;
    // SAFETY: sysconf has no preconditions.
    let page = u64::try_from(unsafe { libc::sysconf(libc::_SC_PAGESIZE) }).ok()?;
    Some(pages * page)
}

#[cfg(target_os = "macos")]
pub fn resident_bytes() -> Option<u64> {
    // SAFETY: an all-zero proc_taskinfo is valid, and the size passed is its own.
    unsafe {
        let mut info: libc::proc_taskinfo = std::mem::zeroed();
        let size = size_of::<libc::proc_taskinfo>() as libc::c_int;
        let pid = libc::getpid();
        let got = libc::proc_pidinfo(pid, libc::PROC_PIDTASKINFO, 0, (&raw mut info).cast(), size);
        (got == size).then_some(info.pti_resident_size)
    }
}

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
pub fn resident_bytes() -> Option<u64> {
    None
}
