//! Files, locks and process identity on Windows, where a terminating process gets no signal.

use std::fs::{File, Metadata, OpenOptions};
use std::io;
use std::os::windows::ffi::OsStringExt;
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::os::windows::io::AsRawHandle;
use std::path::{Path, PathBuf};
use std::ptr;

use windows_sys::Win32::Foundation::{
    CloseHandle, ERROR_IO_PENDING, ERROR_LOCK_VIOLATION, FILETIME, HANDLE, WAIT_TIMEOUT,
};
use windows_sys::Win32::Storage::FileSystem::{
    FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_ID_INFO, FileIdInfo,
    GetFileInformationByHandleEx, LOCKFILE_EXCLUSIVE_LOCK, LOCKFILE_FAIL_IMMEDIATELY, LockFileEx,
};
use windows_sys::Win32::System::Com::CoTaskMemFree;
use windows_sys::Win32::System::IO::OVERLAPPED;
use windows_sys::Win32::System::Threading::{
    GetExitCodeProcess, GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    PROCESS_SYNCHRONIZE, WaitForSingleObject,
};
use windows_sys::Win32::UI::Shell::{FOLDERID_LocalAppData, SHGetKnownFolderPath};

const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
const FILE_ATTRIBUTE_DIRECTORY: u32 = 0x10;

pub fn runtime_dir() -> io::Result<PathBuf> {
    let mut raw = ptr::null_mut();
    // SAFETY: `raw` receives a string that CoTaskMemFree releases, also on failure.
    let path = unsafe {
        let code = SHGetKnownFolderPath(&FOLDERID_LocalAppData, 0, ptr::null_mut(), &mut raw);
        let found = (code == 0 && !raw.is_null()).then(|| {
            let len = (0..).take_while(|&i| *raw.add(i) != 0).count();
            PathBuf::from(std::ffi::OsString::from_wide(std::slice::from_raw_parts(
                raw, len,
            )))
        });
        CoTaskMemFree(raw.cast());
        found
    };
    path.map(|p| p.join("Temp").join("memtomem-0"))
        .ok_or_else(|| io::Error::other("the LocalAppData folder could not be found"))
}

pub fn legacy_runtime_dirs() -> Vec<PathBuf> {
    vec![std::env::temp_dir().join("memtomem-0")]
}

pub fn check_private(_path: &Path, _found: &Metadata) -> io::Result<()> {
    Ok(())
}

pub fn create_private_dir(path: &Path) -> io::Result<()> {
    std::fs::create_dir(path)
}

pub fn open_lock_file(path: &Path, create: bool) -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .write(true)
        .create(create)
        .truncate(false)
        .open(path)
}

pub fn is_link_refusal(_error: &io::Error) -> bool {
    false
}

/// One non-blocking lock over the ranges portalocker uses from offset 0, so that a Python holder
/// and this process exclude each other.
pub fn try_lock(file: &File, shared: bool) -> io::Result<bool> {
    let (flags, low) = if shared {
        (LOCKFILE_FAIL_IMMEDIATELY, 0xffff_0000)
    } else {
        (
            LOCKFILE_FAIL_IMMEDIATELY | LOCKFILE_EXCLUSIVE_LOCK,
            0x1_0000,
        )
    };
    let mut overlapped = OVERLAPPED::default();
    // SAFETY: the handle is open for as long as `file` is borrowed.
    if unsafe { LockFileEx(file.as_raw_handle(), flags, 0, low, 0, &mut overlapped) } != 0 {
        return Ok(true);
    }
    let error = io::Error::last_os_error();
    match error.raw_os_error().map(|c| c as u32) {
        Some(ERROR_LOCK_VIOLATION | ERROR_IO_PENDING) => Ok(false),
        _ => Err(error),
    }
}

/// `(st_dev, st_ino)` as `os.stat` reports them.
pub fn identity(path: &Path, follow: bool) -> io::Result<(u64, u128)> {
    let link = if follow {
        0
    } else {
        FILE_FLAG_OPEN_REPARSE_POINT
    };
    let file = OpenOptions::new()
        .access_mode(0)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | link)
        .open(path)?;
    file_identity(&file)
}

pub fn file_identity(file: &File) -> io::Result<(u64, u128)> {
    let mut info = FILE_ID_INFO::default();
    // SAFETY: the buffer is the structure the information class names.
    let ok = unsafe {
        GetFileInformationByHandleEx(
            file.as_raw_handle(),
            FileIdInfo,
            (&raw mut info).cast(),
            size_of::<FILE_ID_INFO>() as u32,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok((
        info.VolumeSerialNumber,
        u128::from_le_bytes(info.FileId.Identifier),
    ))
}

pub fn is_redirect(found: &Metadata, _path: &Path) -> bool {
    let attributes = found.file_attributes();
    attributes & FILE_ATTRIBUTE_REPARSE_POINT != 0 && attributes & FILE_ATTRIBUTE_DIRECTORY != 0
        || found.file_type().is_symlink()
}

pub fn parent_pid() -> u32 {
    use windows_sys::Win32::Foundation::INVALID_HANDLE_VALUE;
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW,
        TH32CS_SNAPPROCESS,
    };
    // SAFETY: the snapshot is closed below and the entry carries its own size.
    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snapshot == INVALID_HANDLE_VALUE {
            return 0;
        }
        let mut entry = PROCESSENTRY32W {
            dwSize: size_of::<PROCESSENTRY32W>() as u32,
            ..Default::default()
        };
        let mut more = Process32FirstW(snapshot, &mut entry) != 0;
        let mut parent = 0;
        while more {
            if entry.th32ProcessID == std::process::id() {
                parent = entry.th32ParentProcessID;
                break;
            }
            more = Process32NextW(snapshot, &mut entry) != 0;
        }
        CloseHandle(snapshot);
        parent
    }
}

/// NTFS refuses to delete an open file.
pub const UNLINK_WHILE_OPEN: bool = false;

/// `None` when that cannot be told.
pub fn is_running(pid: u32) -> Option<bool> {
    const INVALID_PARAMETER: i32 = 87;
    const ACCESS_DENIED: i32 = 5;
    const STILL_ACTIVE: u32 = 259;
    // SAFETY: the handle is closed before its result is looked at.
    let read = unsafe {
        let handle: HANDLE = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return match io::Error::last_os_error().raw_os_error() {
                Some(INVALID_PARAMETER) => Some(false),
                Some(ACCESS_DENIED) => Some(true),
                _ => None,
            };
        }
        let mut code = 0;
        let read = GetExitCodeProcess(handle, &mut code) != 0;
        CloseHandle(handle);
        read.then_some(code)
    };
    read.map(|code| code == STILL_ACTIVE)
}

pub fn link_count(path: &Path) -> io::Result<u64> {
    use windows_sys::Win32::Storage::FileSystem::{
        BY_HANDLE_FILE_INFORMATION, GetFileInformationByHandle,
    };
    let file = File::open(path)?;
    // SAFETY: the structure is plain data that the call fills.
    unsafe {
        let mut found: BY_HANDLE_FILE_INFORMATION = std::mem::zeroed();
        if GetFileInformationByHandle(file.as_raw_handle(), &mut found) == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(found.nNumberOfLinks.into())
    }
}

pub fn process_birth(pid: u32) -> Option<String> {
    // SAFETY: the handle is closed on every path out of `token`.
    unsafe {
        let handle: HANDLE = OpenProcess(
            PROCESS_SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION,
            0,
            pid,
        );
        if handle.is_null() {
            return None;
        }
        let zero = FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        };
        let [mut created, mut exited, mut kernel, mut user] = [zero; 4];
        let running = WaitForSingleObject(handle, 0) == WAIT_TIMEOUT;
        let read = GetProcessTimes(handle, &mut created, &mut exited, &mut kernel, &mut user) != 0;
        CloseHandle(handle);
        let ticks = u64::from(created.dwHighDateTime) << 32 | u64::from(created.dwLowDateTime);
        (running && read).then(|| format!("nt:{ticks}"))
    }
}

/// The client's end of standard output. Nothing else in this program prints to it.
pub fn claim_stdout() -> io::Result<File> {
    use std::os::windows::io::AsHandle;
    io::stdout()
        .as_handle()
        .try_clone_to_owned()
        .map(File::from)
}

pub fn unlink_on_signal(_path: &Path) {}
pub fn keep_on_signal(_path: &Path) {}
pub fn install_signal_handlers() {}

pub struct SignalsHeld;

pub fn hold_signals() -> SignalsHeld {
    SignalsHeld
}
