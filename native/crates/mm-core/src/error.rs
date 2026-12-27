//! What a port of a Python function reports when the original raises.

use std::fmt;
use std::io;
use std::path::Path;

use crate::py;

/// The exception classes the surfaces tell apart.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Class {
    /// `memtomem.errors.ConfigError`.
    Config,
    /// `memtomem.errors.ProjectDirUnavailable`.
    ProjectDirUnavailable,
    /// `memtomem.errors.ProjectContextUnresolved` and its subclass for unreadable worktrees.
    ProjectContextUnresolved,
    /// Any `OSError`.
    Os,
    /// `RuntimeError`.
    Runtime,
    /// `ValueError` and the subclasses no surface names (`ValidationError`, `SettingsError`).
    Value,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CoreError {
    /// The Python function raises; `message` is `str(exc)`.
    Raised { class: Class, message: String },
    /// The Python function answers and this port cannot. The caller hands the command over.
    Unsupported(String),
}

pub type Result<T, E = CoreError> = std::result::Result<T, E>;

impl CoreError {
    pub fn raised(class: Class, message: impl Into<String>) -> Self {
        CoreError::Raised {
            class,
            message: message.into(),
        }
    }

    pub fn unsupported(reason: impl Into<String>) -> Self {
        CoreError::Unsupported(reason.into())
    }

    /// The `OSError` a call on `path` raises.
    pub fn os(error: &io::Error, path: &Path) -> Self {
        CoreError::raised(Class::Os, os_error_text(error, path))
    }
}

impl fmt::Display for CoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            CoreError::Raised { message, .. } => f.write_str(message),
            CoreError::Unsupported(reason) => write!(f, "not supported here: {reason}"),
        }
    }
}

impl std::error::Error for CoreError {}

/// `exc.strerror`.
pub fn strerror(error: &io::Error) -> String {
    let text = error.to_string();
    match (error.raw_os_error(), text.rfind(" (os error ")) {
        // Windows ends its messages with a full stop, which Python takes off.
        (Some(_), Some(at)) if cfg!(windows) => text[..at].trim_end_matches('.').to_owned(),
        (Some(_), Some(at)) => text[..at].to_owned(),
        _ => text,
    }
}

/// `repr(exc)`, from the class and the `str()` of an exception. An `OSError` names its subclass
/// and its two arguments there, and not its path.
pub fn exception_repr(class: &str, message: &str) -> String {
    match errno_and_text(message) {
        Some((code, text)) if class == "OSError" || class == os_class(code) => {
            format!("{}({code}, {})", os_class(code), py::repr_str(text))
        }
        _ => format!("{class}({})", py::repr_str(message)),
    }
}

/// The subclass of `OSError` whose `str()` this is; `OSError` for any other text.
pub fn os_class_of(message: &str) -> &'static str {
    errno_and_text(message).map_or("OSError", |(code, _)| os_class(code))
}

/// The parts of `[Errno 13] Permission denied: '/a/b'`.
fn errno_and_text(message: &str) -> Option<(i32, &str)> {
    let (code, rest) = message.strip_prefix("[Errno ")?.split_once("] ")?;
    let text = rest.split_once(": ").map_or(rest, |(text, _)| text);
    Some((code.parse().ok()?, text))
}

#[cfg(unix)]
fn os_class(code: i32) -> &'static str {
    match code {
        libc::EACCES | libc::EPERM => "PermissionError",
        libc::ENOENT => "FileNotFoundError",
        libc::EEXIST => "FileExistsError",
        libc::ENOTDIR => "NotADirectoryError",
        libc::EISDIR => "IsADirectoryError",
        libc::EINTR => "InterruptedError",
        libc::ETIMEDOUT => "TimeoutError",
        libc::EAGAIN => "BlockingIOError",
        _ => "OSError",
    }
}

#[cfg(not(unix))]
fn os_class(_: i32) -> &'static str {
    "OSError"
}

/// `str(exc)` for the `OSError` a call on `path` raises.
pub fn os_error_text(error: &io::Error, path: &Path) -> String {
    let path = py::repr_str(&path.to_string_lossy());
    match error.raw_os_error() {
        Some(code) if cfg!(windows) => format!("[WinError {code}] {}: {path}", strerror(error)),
        Some(code) => format!("[Errno {code}] {}: {path}", strerror(error)),
        None => format!("{error}: {path}"),
    }
}

/// `exc.errno`.
#[cfg(unix)]
pub fn errno(error: &io::Error) -> Option<i32> {
    error.raw_os_error()
}

/// `exc.errno`: what the C runtime makes of a Windows error.
#[cfg(windows)]
pub fn errno(error: &io::Error) -> Option<i32> {
    Some(match error.raw_os_error()? {
        2 | 3 | 15 | 18 | 53 | 67 | 161 | 206 => 2,
        10 | 188..=202 => 8,
        6 | 114 | 130 => 9,
        128 | 129 => 10,
        89 | 164 | 215 => 11,
        7 | 8 | 9 | 1816 => 12,
        5 | 16 | 19..=36 | 65 | 82 | 83 | 108 | 132 | 158 | 167 | 1920 => 13,
        80 | 183 => 17,
        17 => 18,
        4 => 24,
        112 => 28,
        109 | 232 => 32,
        145 => 41,
        _ => 22,
    })
}

/// `exc.strerror` for the `OSError` that `open()`, a read or a write raises. It comes from the C
/// runtime, which has words of its own on Windows.
pub fn io_strerror(error: &io::Error) -> String {
    let Some(code) = errno(error).filter(|_| cfg!(windows)) else {
        return strerror(error);
    };
    let words = match code {
        2 => "No such file or directory",
        8 => "Exec format error",
        9 => "Bad file descriptor",
        10 => "No child processes",
        11 => "Resource temporarily unavailable",
        12 => "Not enough space",
        13 => "Permission denied",
        17 => "File exists",
        18 => "Improper link",
        24 => "Too many open files",
        28 => "No space left on device",
        32 => "Broken pipe",
        41 => "Directory not empty",
        _ => "Invalid argument",
    };
    words.to_owned()
}

/// `str(exc)` for the same.
pub fn io_error_text(error: &io::Error) -> String {
    match errno(error) {
        Some(code) => format!("[Errno {code}] {}", io_strerror(error)),
        None => error.to_string(),
    }
}

/// [`io_error_text`] of an `open(path)`.
pub fn open_error_text(error: &io::Error, path: &Path) -> String {
    let path = py::repr_str(&path.to_string_lossy());
    format!("{}: {path}", io_error_text(error))
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    #[test]
    fn an_os_error_is_represented_by_its_subclass_and_arguments() {
        let text = "[Errno 13] Permission denied: '/a: b'";
        assert_eq!(os_class_of(text), "PermissionError");
        let want = "PermissionError(13, 'Permission denied')";
        assert_eq!(exception_repr("PermissionError", text), want);
        assert_eq!(exception_repr("OSError", text), want);
        assert_eq!(exception_repr("ValueError", "x"), "ValueError('x')");
    }
}
