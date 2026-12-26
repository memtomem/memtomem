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
        (Some(_), Some(at)) => text[..at].to_owned(),
        _ => text,
    }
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
