//! What indexing writes: chunk rows with their keyword and vector rows, holds, receipts and
//! entities. Every write runs in a transaction taken with `BEGIN IMMEDIATE`, as in Python, so
//! both programs can write one store at the same time.

mod chunks;
mod entities;
mod holds;
pub mod namespaces;
mod rebuild;
mod receipts;
pub mod tags;
mod watch;

pub(crate) use chunks::fts_source_text;
pub use chunks::{ChunkWrite, IndexState, StoredState};
pub use entities::{Bare, EntityRow};
pub use holds::HoldReason;
pub(crate) use holds::bump_visibility;

use crate::error::{StoreError, StoreResult};
use crate::open::Store;
use mm_core::isotime::{now_us, utc_isoformat_seconds};
use rusqlite::Connection;
use rusqlite::types::Value;
use std::rc::Rc;

/// A failure inside a write, worded as Python's `StorageError` is.
#[derive(Debug)]
pub enum WriteError {
    /// Another connection kept the write lock past the wait.
    Busy(String),
    Storage(String),
    /// The store's embedding stamp is not the one these vectors were made under.
    StampChanged(String),
    /// Another exception, out of a damaged row, by its class and text.
    Raised(&'static str, String),
    /// Only the Python program can tell what a stored value makes of this write.
    NeedsPython(String),
}

pub type WriteResult<T> = Result<T, WriteError>;

impl std::fmt::Display for WriteError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Busy(m)
            | Self::Storage(m)
            | Self::StampChanged(m)
            | Self::Raised(_, m)
            | Self::NeedsPython(m) => f.write_str(m),
        }
    }
}

impl std::error::Error for WriteError {}

/// `str(sqlite3.Error)`: SQLite's own message, without the result code.
fn sqlite_text(e: &rusqlite::Error) -> String {
    match e {
        rusqlite::Error::SqliteFailure(_, Some(message)) => message.clone(),
        other => other.to_string(),
    }
}

impl From<rusqlite::Error> for WriteError {
    fn from(e: rusqlite::Error) -> Self {
        use rusqlite::ErrorCode::{DatabaseBusy, DatabaseLocked};
        match e.sqlite_error_code() {
            Some(DatabaseBusy | DatabaseLocked) => Self::Busy(sqlite_text(&e)),
            _ => Self::Storage(sqlite_text(&e)),
        }
    }
}

impl From<StoreError> for WriteError {
    fn from(e: StoreError) -> Self {
        match e {
            StoreError::Sqlite(e) => e.into(),
            StoreError::Raised(class, text) => Self::Raised(class, text),
            StoreError::NeedsPython(why) => Self::NeedsPython(why),
            other => Self::Storage(other.to_string()),
        }
    }
}

/// `utc_stamp`: microseconds since the epoch in the stored form, always with six digits.
pub fn utc_stamp(us: i64) -> String {
    let seconds = utc_isoformat_seconds(us.div_euclid(1_000_000));
    let head = seconds.trim_end_matches("+00:00");
    format!("{head}.{:06}+00:00", us.rem_euclid(1_000_000))
}

fn now_stamp() -> String {
    utc_stamp(now_us())
}

/// The argument of `rarray(?)`.
fn text_array<S: AsRef<str>>(items: &[S]) -> Rc<Vec<Value>> {
    Rc::new(
        items
            .iter()
            .map(|s| Value::from(s.as_ref().to_owned()))
            .collect(),
    )
}

fn int_array(items: &[i64]) -> Rc<Vec<Value>> {
    Rc::new(items.iter().map(|n| Value::from(*n)).collect())
}

/// The writing connection. Methods that write are called inside [`Store::transaction`].
pub struct Writer<'s> {
    db: &'s Connection,
    store: &'s Store,
}

impl Store {
    /// `f` on the writing connection, outside a transaction: for reads that must see it.
    pub fn with_writer<T, E: From<WriteError>>(
        &self,
        f: impl FnOnce(&Writer) -> Result<T, E>,
    ) -> Result<T, E> {
        let mut out = None;
        let ran: StoreResult<()> = self.write(|db| {
            out = Some(f(&Writer { db, store: self }));
            Ok(())
        });
        match (ran, out) {
            (Ok(()), Some(out)) => out,
            (Err(e), _) => Err(E::from(WriteError::from(e))),
            (Ok(()), None) => Err(E::from(WriteError::Storage("the store is closed".into()))),
        }
    }

    /// Waits for the write lock and gives it back. Python takes it while it opens a store, so
    /// it reports a store that another process keeps locked before anything else.
    pub fn check_write_lock(&self) -> StoreResult<()> {
        self.write(|db| Ok(db.execute_batch("BEGIN IMMEDIATE; ROLLBACK")?))
            .map_err(|e| e.startup("schema"))
    }

    /// `SqliteBackend.transaction()`: commits if `f` succeeds, rolls everything back if not.
    pub fn transaction<T, E: From<WriteError>>(
        &self,
        f: impl FnOnce(&Writer) -> Result<T, E>,
    ) -> Result<T, E> {
        self.with_writer(|w| {
            w.db.execute_batch("BEGIN IMMEDIATE").map_err(|e| {
                let text = format!(
                    "transaction() could not take the write lock: {}",
                    sqlite_text(&e)
                );
                E::from(match WriteError::from(e) {
                    WriteError::Busy(_) => WriteError::Busy(text),
                    _ => WriteError::Storage(text),
                })
            })?;
            let out = match w.require_current_schema() {
                Ok(()) => f(w),
                Err(e) => Err(E::from(e)),
            };
            match out {
                Ok(value) => match w.db.execute_batch("COMMIT") {
                    Ok(()) => Ok(value),
                    Err(e) => {
                        let _ = w.db.execute_batch("ROLLBACK");
                        Err(E::from(WriteError::from(e)))
                    }
                },
                Err(e) => {
                    // The failure of `f` is the one to report.
                    let _ = w.db.execute_batch("ROLLBACK");
                    Err(e)
                }
            }
        })
    }
}

impl Writer<'_> {
    pub(crate) fn reading(&self) -> (&Connection, &crate::row::Columns) {
        (self.db, &self.store.columns)
    }

    /// Refuses to write once another process has moved the store to a newer schema.
    fn require_current_schema(&self) -> WriteResult<()> {
        match crate::schema::version(self.db)? {
            Some((Some(v), _)) if v > crate::schema::SCHEMA_VERSION => {
                Err(WriteError::Storage(format!(
                    "another process migrated this database to schema version {v} while it was \
                     open; restart this process with a memtomem that supports it"
                )))
            }
            _ => Ok(()),
        }
    }
}
