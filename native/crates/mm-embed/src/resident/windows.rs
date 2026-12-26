use std::fs::{self, OpenOptions};
use std::io::{self, Read, Write};
use std::os::windows::ffi::OsStrExt;
use std::os::windows::fs::MetadataExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::ptr::{null, null_mut};
use std::time::Duration;
use windows_sys::Win32::Foundation::{
    ERROR_BROKEN_PIPE, ERROR_IO_PENDING, ERROR_PIPE_BUSY, ERROR_PIPE_CONNECTED, GENERIC_READ,
    GENERIC_WRITE, HANDLE, HANDLE_FLAG_INHERIT, INVALID_HANDLE_VALUE, LocalFree,
    SetHandleInformation, WAIT_OBJECT_0, WAIT_TIMEOUT,
};
use windows_sys::Win32::Security::Authorization::{
    ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
};
use windows_sys::Win32::Security::{
    GetTokenInformation, PSECURITY_DESCRIPTOR, SECURITY_ATTRIBUTES, TOKEN_QUERY, TOKEN_USER,
    TokenUser,
};
use windows_sys::Win32::Storage::FileSystem::{
    CreateFileW, FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_FIRST_PIPE_INSTANCE, FILE_FLAG_OVERLAPPED,
    OPEN_EXISTING, PIPE_ACCESS_DUPLEX, ReadFile, SECURITY_IDENTIFICATION, SECURITY_SQOS_PRESENT,
    WriteFile,
};
use windows_sys::Win32::System::Com::CoTaskMemFree;
use windows_sys::Win32::System::Console::{
    GetStdHandle, STD_ERROR_HANDLE, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE,
};
use windows_sys::Win32::System::IO::{CancelIoEx, GetOverlappedResult, OVERLAPPED};
use windows_sys::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, GetNamedPipeClientProcessId, GetNamedPipeServerProcessId,
    PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE, PIPE_UNLIMITED_INSTANCES,
    PIPE_WAIT, WaitNamedPipeW,
};
use windows_sys::Win32::System::ProcessStatus::{K32GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS};
use windows_sys::Win32::System::Threading::{
    CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, CreateEventW, GetCurrentProcess, INFINITE,
    OpenProcess, OpenProcessToken, PROCESS_QUERY_LIMITED_INFORMATION, WaitForSingleObject,
};
use windows_sys::Win32::UI::Shell::{FOLDERID_LocalAppData, SHGetKnownFolderPath};

const BUFFER: u32 = 64 * 1024;

fn wide(text: impl AsRef<std::ffi::OsStr>) -> Vec<u16> {
    text.as_ref().encode_wide().chain(Some(0)).collect()
}

fn refused(text: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::PermissionDenied, text.into())
}

/// # Safety
/// `text` points at a NUL-terminated UTF-16 string.
unsafe fn read_wide(text: *const u16) -> std::ffi::OsString {
    use std::os::windows::ffi::OsStringExt;
    // SAFETY: the caller promises the terminator.
    unsafe {
        let length = (0..).take_while(|i| *text.add(*i) != 0).count();
        std::ffi::OsString::from_wide(std::slice::from_raw_parts(text, length))
    }
}

/// The shell's answer, which `TEMP` and `USERPROFILE` do not change, so all callers agree.
pub fn runtime_dir() -> io::Result<PathBuf> {
    let mut path = null_mut();
    // SAFETY: the folder id is a constant and `path` receives an allocation freed below.
    unsafe {
        let code = SHGetKnownFolderPath(&FOLDERID_LocalAppData, 0, null_mut(), &mut path);
        if code != 0 {
            return Err(io::Error::other(format!(
                "SHGetKnownFolderPath failed: {code:#010x}"
            )));
        }
        let folder = PathBuf::from(read_wide(path));
        CoTaskMemFree(path.cast());
        Ok(folder.join("Temp").join("memtomem-native"))
    }
}

/// The parent is the user's own folder, so only a redirect has to be refused.
pub fn secure_dir(dir: &Path) -> io::Result<()> {
    fs::create_dir_all(dir)?;
    let meta = fs::symlink_metadata(dir)?;
    if !meta.is_dir() || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(refused(format!(
            "{} is a link; remove it and try again",
            dir.display()
        )));
    }
    Ok(())
}

pub fn private_file() -> OpenOptions {
    OpenOptions::new()
}

fn owned(handle: HANDLE) -> io::Result<OwnedHandle> {
    if handle.is_null() || handle == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: a valid handle that nothing else owns.
    Ok(unsafe { OwnedHandle::from_raw_handle(handle.cast()) })
}

/// The SID, as text, of the user a process runs as.
fn user_of(process: HANDLE) -> io::Result<String> {
    // SAFETY: every out-pointer is valid for its call, and the buffer is as long as the system
    // asked for and aligned for TOKEN_USER.
    unsafe {
        let mut token = null_mut();
        if OpenProcessToken(process, TOKEN_QUERY, &mut token) == 0 {
            return Err(io::Error::last_os_error());
        }
        let token = owned(token)?;
        let mut length = 0;
        GetTokenInformation(
            token.as_raw_handle().cast(),
            TokenUser,
            null_mut(),
            0,
            &mut length,
        );
        let mut buffer = vec![0u64; (length as usize).div_ceil(8).max(1)];
        let ok = GetTokenInformation(
            token.as_raw_handle().cast(),
            TokenUser,
            buffer.as_mut_ptr().cast(),
            length,
            &mut length,
        );
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        let mut text = null_mut();
        if ConvertSidToStringSidW((*buffer.as_ptr().cast::<TOKEN_USER>()).User.Sid, &mut text) == 0
        {
            return Err(io::Error::last_os_error());
        }
        let sid = read_wide(text).to_string_lossy().into_owned();
        LocalFree(text.cast());
        Ok(sid)
    }
}

fn own_user() -> io::Result<String> {
    // SAFETY: a pseudo handle that needs no closing.
    user_of(unsafe { GetCurrentProcess() })
}

fn check_peer(pid: u32) -> io::Result<()> {
    // SAFETY: a plain call; the handle is checked and owned.
    let process = owned(unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid) })?;
    if user_of(process.as_raw_handle().cast())? != own_user()? {
        return Err(refused(
            "the other end of the embedding pipe belongs to another user",
        ));
    }
    Ok(())
}

fn event() -> io::Result<OwnedHandle> {
    // SAFETY: no attributes and no name.
    owned(unsafe { CreateEventW(null(), 1, 0, null()) })
}

/// Waits for an overlapped operation and returns its byte count.
///
/// # Safety
/// `overlapped` belongs to an operation just started on `pipe`.
unsafe fn finish(
    pipe: HANDLE,
    overlapped: &mut OVERLAPPED,
    started: bool,
    timeout: u32,
) -> io::Result<Option<u32>> {
    let mut count = 0;
    // SAFETY: the operation is complete or cancelled before `overlapped` goes out of use.
    unsafe {
        if !started {
            let error = io::Error::last_os_error();
            if error.raw_os_error() != Some(ERROR_IO_PENDING as i32) {
                return Err(error);
            }
            let waited = WaitForSingleObject(overlapped.hEvent, timeout);
            if waited != WAIT_OBJECT_0 {
                CancelIoEx(pipe, overlapped);
                // It may have completed just before the cancellation.
                if GetOverlappedResult(pipe, overlapped, &mut count, 1) == 0 {
                    return if waited == WAIT_TIMEOUT {
                        Ok(None)
                    } else {
                        Err(io::Error::last_os_error())
                    };
                }
                return Ok(Some(count));
            }
        }
        if GetOverlappedResult(pipe, overlapped, &mut count, 1) == 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(Some(count))
}

fn milliseconds(timeout: Duration) -> u32 {
    u32::try_from(timeout.as_millis()).unwrap_or(INFINITE - 1)
}

pub struct Stream {
    pipe: OwnedHandle,
    event: OwnedHandle,
    timeout: u32,
}

impl Stream {
    fn new(pipe: OwnedHandle) -> io::Result<Self> {
        Ok(Self {
            pipe,
            event: event()?,
            timeout: INFINITE,
        })
    }

    pub fn set_read_timeout(&mut self, timeout: Duration) -> io::Result<()> {
        self.timeout = milliseconds(timeout);
        Ok(())
    }

    fn overlapped(&self) -> OVERLAPPED {
        OVERLAPPED {
            hEvent: self.event.as_raw_handle().cast(),
            ..Default::default()
        }
    }
}

impl Read for Stream {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let pipe = self.pipe.as_raw_handle().cast();
        let length = u32::try_from(buffer.len()).unwrap_or(u32::MAX);
        let mut overlapped = self.overlapped();
        // SAFETY: `buffer` and `overlapped` outlive the operation, which `finish` ends.
        let done = unsafe {
            let started = ReadFile(
                pipe,
                buffer.as_mut_ptr().cast(),
                length,
                null_mut(),
                &mut overlapped,
            );
            finish(pipe, &mut overlapped, started != 0, self.timeout)
        };
        match done {
            Ok(Some(count)) => Ok(count as usize),
            Ok(None) => Err(io::ErrorKind::TimedOut.into()),
            Err(e) if e.raw_os_error() == Some(ERROR_BROKEN_PIPE as i32) => Ok(0),
            Err(e) => Err(e),
        }
    }
}

impl Write for Stream {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        let pipe = self.pipe.as_raw_handle().cast();
        let length = u32::try_from(buffer.len()).unwrap_or(u32::MAX);
        let mut overlapped = self.overlapped();
        // SAFETY: as for `read`.
        let done = unsafe {
            let started = WriteFile(
                pipe,
                buffer.as_ptr().cast(),
                length,
                null_mut(),
                &mut overlapped,
            );
            finish(pipe, &mut overlapped, started != 0, INFINITE)
        };
        done.map(|count| count.unwrap_or(0) as usize)
    }

    /// `FlushFileBuffers` would wait for the reader; closing a pipe keeps what was written.
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn pipe_name(key: &str) -> Vec<u16> {
    wide(format!(r"\\.\pipe\memtomem-native-{key}"))
}

fn instance(name: &[u16], first: bool) -> io::Result<OwnedHandle> {
    // Full access for this user and nobody else, with inheritance off.
    let sddl = wide(format!("D:P(A;;GA;;;{})", own_user()?));
    let mut descriptor: PSECURITY_DESCRIPTOR = null_mut();
    // SAFETY: the descriptor is freed after the pipe has copied it.
    unsafe {
        let ok = ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl.as_ptr(),
            SDDL_REVISION_1,
            &mut descriptor,
            null_mut(),
        );
        if ok == 0 {
            return Err(io::Error::last_os_error());
        }
        let attributes = SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: descriptor,
            bInheritHandle: 0,
        };
        // FIRST_PIPE_INSTANCE fails when another program made the name before us.
        let first = if first {
            FILE_FLAG_FIRST_PIPE_INSTANCE
        } else {
            0
        };
        let handle = CreateNamedPipeW(
            name.as_ptr(),
            PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | first,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
            PIPE_UNLIMITED_INSTANCES,
            BUFFER,
            BUFFER,
            0,
            &attributes,
        );
        let result = owned(handle);
        LocalFree(descriptor);
        result
    }
}

pub struct Listener {
    name: Vec<u16>,
    waiting: Option<OwnedHandle>,
}

impl Listener {
    pub fn bind(_dir: &Path, key: &str) -> io::Result<Self> {
        let name = pipe_name(key);
        let waiting = Some(instance(&name, true)?);
        Ok(Self { name, waiting })
    }

    pub fn accept(&mut self, timeout: Duration) -> io::Result<Option<Stream>> {
        let pipe = match self.waiting.take() {
            Some(pipe) => pipe,
            None => instance(&self.name, false)?,
        };
        let raw: HANDLE = pipe.as_raw_handle().cast();
        let event = event()?;
        let mut overlapped = OVERLAPPED {
            hEvent: event.as_raw_handle().cast(),
            ..Default::default()
        };
        // SAFETY: `overlapped` and its event outlive the operation, which `finish` ends.
        let connected = unsafe {
            let started = ConnectNamedPipe(raw, &mut overlapped);
            let already = started == 0
                && io::Error::last_os_error().raw_os_error() == Some(ERROR_PIPE_CONNECTED as i32);
            if already {
                Ok(Some(0))
            } else {
                finish(raw, &mut overlapped, started != 0, milliseconds(timeout))
            }
        };
        match connected {
            Ok(None) => {
                self.waiting = Some(pipe);
                Ok(None)
            }
            // The caller left between connecting and now.
            Err(_) => Ok(None),
            Ok(Some(_)) => {
                // The next instance exists before this one is served, so the name never vanishes.
                self.waiting = instance(&self.name, false).ok();
                let mut pid = 0;
                // SAFETY: a connected pipe and a valid out-pointer.
                let known = unsafe { GetNamedPipeClientProcessId(raw, &mut pid) } != 0;
                if !known || check_peer(pid).is_err() {
                    return Ok(None);
                }
                Stream::new(pipe).map(Some)
            }
        }
    }

    pub fn is_reachable(&self) -> bool {
        true
    }

    /// The name goes when the process ends: a pipe has no name to remove before that.
    pub fn retire(&self) {}
}

pub fn connect(_dir: &Path, key: &str) -> io::Result<Stream> {
    let name = pipe_name(key);
    for _ in 0..20 {
        // SAFETY: a NUL-terminated name. The server may identify us and not act as us.
        let handle = unsafe {
            CreateFileW(
                name.as_ptr(),
                GENERIC_READ | GENERIC_WRITE,
                0,
                null(),
                OPEN_EXISTING,
                FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION,
                null_mut(),
            )
        };
        match owned(handle) {
            Ok(pipe) => {
                let mut pid = 0;
                // SAFETY: a connected pipe and a valid out-pointer.
                if unsafe { GetNamedPipeServerProcessId(pipe.as_raw_handle().cast(), &mut pid) }
                    == 0
                {
                    return Err(io::Error::last_os_error());
                }
                check_peer(pid)?;
                return Stream::new(pipe);
            }
            Err(e) if e.raw_os_error() == Some(ERROR_PIPE_BUSY as i32) => {
                // SAFETY: a NUL-terminated name.
                unsafe { WaitNamedPipeW(name.as_ptr(), 100) };
            }
            Err(e) => return Err(e),
        }
    }
    Err(io::ErrorKind::TimedOut.into())
}

/// Starts `command` with no console and outside the caller's Ctrl-C group.
pub fn detach(command: &mut Command) {
    command.creation_flags(CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP);
    // A new process inherits every inheritable handle. The caller's own streams are often pipes
    // that a hook's parent reads to the end, which would then come only when that process ends.
    for stream in [STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE] {
        // SAFETY: a missing or closed handle makes the call fail and changes nothing.
        unsafe { SetHandleInformation(GetStdHandle(stream), HANDLE_FLAG_INHERIT, 0) };
    }
    if let Some(root) = std::env::var_os("SystemRoot") {
        command.current_dir(root);
    }
}

pub fn resident_bytes() -> Option<u64> {
    let size = size_of::<PROCESS_MEMORY_COUNTERS>() as u32;
    let mut counters = PROCESS_MEMORY_COUNTERS {
        cb: size,
        ..Default::default()
    };
    // SAFETY: the structure and its size match.
    let ok = unsafe { K32GetProcessMemoryInfo(GetCurrentProcess(), &mut counters, size) };
    (ok != 0).then_some(counters.WorkingSetSize as u64)
}
