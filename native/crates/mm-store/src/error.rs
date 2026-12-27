use std::fmt;

use mm_core::labels::LabelError;
use rusqlite::ffi::{self, ErrorCode};
use serde_json::Value;

pub type StoreResult<T> = Result<T, StoreError>;

/// A failure Python's storage layer raises, by the type its callers can tell apart.
#[derive(Debug)]
pub enum StoreError {
    /// `ConfigError`: the message is safe to show.
    Config(String),
    /// `StorageStartupError`.
    Startup {
        reason_code: &'static str,
        stage: &'static str,
        sqlite_code: Option<i32>,
    },
    /// `SchemaDowngradeError`: written by a newer memtomem.
    SchemaDowngrade(String),
    /// `SchemaMigrationBlockedError`: a server from before the upgrade still has the store open.
    MigrationBlocked(String),
    /// The Python program has to open or read this store; the text says why.
    NeedsPython(String),
    /// `QueryEmbeddingDimensionError`.
    QueryDimension {
        query: usize,
        stored: usize,
    },
    /// `ExhaustiveDenseSearchLimitError`.
    ExhaustiveLimit {
        total: usize,
    },
    /// `StaleQueryEmbeddingError`, with its `mismatch`.
    StaleQuery(Value),
    /// A `ValueError` out of row decoding.
    Value(String),
    /// Any other exception out of a stored value, by its class and text.
    Raised(&'static str, String),
    Sqlite(rusqlite::Error),
}

impl StoreError {
    /// `_leg_error_text`: what a caller may see of a failed retrieval leg.
    pub fn leg_text(&self) -> String {
        match self {
            Self::QueryDimension { .. } | Self::ExhaustiveLimit { .. } | Self::StaleQuery(_) => {
                self.to_string()
            }
            Self::Config(m) | Self::SchemaDowngrade(m) => m.clone(),
            other => format!("{} — details are in the server log", other.python_type()),
        }
    }

    /// The exception class Python would name.
    pub fn python_type(&self) -> &'static str {
        match self {
            Self::Config(_) => "ConfigError",
            Self::Startup { .. } => "StorageStartupError",
            Self::SchemaDowngrade(_) => "SchemaDowngradeError",
            Self::MigrationBlocked(_) => "SchemaMigrationBlockedError",
            Self::NeedsPython(_) => "StorageError",
            Self::QueryDimension { .. } => "QueryEmbeddingDimensionError",
            Self::ExhaustiveLimit { .. } => "ExhaustiveDenseSearchLimitError",
            Self::StaleQuery(_) => "StaleQueryEmbeddingError",
            Self::Value(_) => "ValueError",
            Self::Raised(class, _) => class,
            Self::Sqlite(e) => sqlite3_exception(e),
        }
    }

    /// `_classify_startup_error`.
    pub(crate) fn startup(self, stage: &'static str) -> Self {
        let Self::Sqlite(e) = &self else {
            return self;
        };
        let code = extended_code(e);
        let reason_code = match code.map(|c| c & 0xff) {
            Some(ffi::SQLITE_READONLY) => "storage_permission_denied",
            Some(ffi::SQLITE_BUSY | ffi::SQLITE_LOCKED) => "storage_locked",
            Some(ffi::SQLITE_CANTOPEN | ffi::SQLITE_IOERR) => "storage_path_unavailable",
            _ => "storage_unavailable",
        };
        Self::Startup {
            reason_code,
            stage,
            sqlite_code: code,
        }
    }

    pub(crate) fn startup_io(e: &std::io::Error, stage: &'static str) -> Self {
        use std::io::ErrorKind as K;
        let reason_code = match e.kind() {
            K::PermissionDenied => "storage_permission_denied",
            K::NotFound | K::NotADirectory => "storage_path_unavailable",
            _ => "storage_unavailable",
        };
        Self::Startup {
            reason_code,
            stage,
            sqlite_code: None,
        }
    }

    /// `StorageStartupError.retryable`.
    pub fn retryable(&self) -> bool {
        matches!(
            self,
            Self::Startup {
                reason_code: "storage_locked",
                ..
            }
        )
    }
}

fn failure(e: &rusqlite::Error) -> Option<&ffi::Error> {
    match e {
        rusqlite::Error::SqliteFailure(f, _) => Some(f),
        // The form a failure to compile a statement takes, an unreadable file included.
        rusqlite::Error::SqlInputError { error, .. } => Some(error),
        _ => None,
    }
}

fn extended_code(e: &rusqlite::Error) -> Option<i32> {
    failure(e).map(|f| f.extended_code.get())
}

fn sqlite3_exception(e: &rusqlite::Error) -> &'static str {
    let Some(f) = failure(e) else {
        return "OperationalError";
    };
    match f.code {
        ErrorCode::DatabaseCorrupt | ErrorCode::NotADatabase => "DatabaseError",
        ErrorCode::TooBig => "DataError",
        ErrorCode::ConstraintViolation | ErrorCode::TypeMismatch => "IntegrityError",
        ErrorCode::ApiMisuse => "InterfaceError",
        ErrorCode::OutOfMemory => "MemoryError",
        ErrorCode::InternalMalfunction => "InternalError",
        _ => "OperationalError",
    }
}

impl fmt::Display for StoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Config(m)
            | Self::SchemaDowngrade(m)
            | Self::MigrationBlocked(m)
            | Self::NeedsPython(m)
            | Self::Value(m)
            | Self::Raised(_, m) => f.write_str(m),
            Self::Startup {
                reason_code, stage, ..
            } => write!(
                f,
                "Storage startup failed ({reason_code}, stage={stage}). Check the configured \
                 database directory and its SQLite WAL/SHM permissions."
            ),
            Self::QueryDimension { query, stored } => write!(
                f,
                "Embedding dimension mismatch: query has {query}d but DB expects {stored}d. \
                 Check MEMTOMEM_EMBEDDING__MODEL / MEMTOMEM_EMBEDDING__DIMENSION."
            ),
            Self::ExhaustiveLimit { total } => write!(
                f,
                "Exhaustive dense search needs to scan all {total} embeddings, but sqlite-vec \
                 caps a KNN query at {}. Deterministic replay/evaluation is unavailable on a \
                 store this large — run it against a smaller evaluation store, or use ordinary \
                 (non-exhaustive) search, whose adaptive over-fetch is clamped and therefore \
                 still returns results here.",
                crate::VEC_MAX_KNN_K
            ),
            Self::StaleQuery(_) => f.write_str(
                "The stored embedding identity or policy differs from the one this query was \
                 embedded with, so its vector matches were discarded.",
            ),
            Self::Sqlite(e) => write!(f, "{e}"),
        }
    }
}

impl std::error::Error for StoreError {}

impl From<LabelError> for StoreError {
    fn from(e: LabelError) -> Self {
        match e {
            LabelError::Raised(class, text) => Self::Raised(class, text),
            LabelError::NeedsPython(why) => Self::NeedsPython(why),
        }
    }
}

impl From<rusqlite::Error> for StoreError {
    fn from(e: rusqlite::Error) -> Self {
        Self::Sqlite(e)
    }
}
