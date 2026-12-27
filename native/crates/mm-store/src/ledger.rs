//! `storage/mixins/idempotency.py`: the ledger that makes a keyed write happen once. Every row is
//! committed on its own, before and after the file write it describes.

use crate::write::{WriteError, WriteResult};
use crate::{Store, StoreError};
use mm_core::isotime::{now_unix, utc_isoformat_seconds};
use rusqlite::{Connection, OptionalExtension, params};

const TTL_S: i64 = 24 * 60 * 60;

/// What the ledger holds for a key.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Claim {
    /// The row is this caller's: it must write, then complete or release it.
    Won,
    Completed(String),
    /// Another call with this key is between its claim and its result.
    Pending,
}

fn now() -> String {
    utc_isoformat_seconds(now_unix())
}

fn expiry() -> String {
    utc_isoformat_seconds(now_unix() + TTL_S)
}

impl Store {
    pub(crate) fn on_writer<T>(
        &self,
        f: impl FnOnce(&Connection) -> WriteResult<T>,
    ) -> WriteResult<T> {
        let mut out = None;
        self.write(|db| {
            out = Some(f(db));
            Ok(())
        })
        .map_err(WriteError::from)?;
        out.unwrap_or_else(|| Err(WriteError::Storage("the store is closed".into())))
    }

    pub(crate) fn committed<T>(
        &self,
        f: impl FnOnce(&Connection) -> WriteResult<T>,
    ) -> WriteResult<T> {
        self.on_writer(|db| {
            db.execute_batch("BEGIN IMMEDIATE")?;
            let current = match crate::schema::version(db).map_err(WriteError::from) {
                Ok(Some((Some(v), _))) if v > crate::schema::SCHEMA_VERSION => {
                    Err(WriteError::from(StoreError::NeedsPython(
                        "another process migrated the store".into(),
                    )))
                }
                Ok(_) => Ok(()),
                Err(e) => Err(e),
            };
            let out = current.and_then(|()| f(db)).and_then(|value| {
                db.execute_batch("COMMIT")?;
                Ok(value)
            });
            if out.is_err() && !db.is_autocommit() {
                // The first failure is the one to report.
                let _ = db.execute_batch("ROLLBACK");
            }
            out
        })
    }

    /// `idempotency_get`: the result of a completed, unexpired key.
    pub fn ledger_result(&self, tool: &str, key: &str) -> WriteResult<Option<String>> {
        self.on_writer(|db| {
            Ok(db
                .query_row(
                    "SELECT result FROM idempotency_ledger \
                     WHERE tool = ? AND key = ? AND result IS NOT NULL AND expires_at > ?",
                    params![tool, key, now()],
                    |r| r.get(0),
                )
                .optional()?)
        })
    }

    /// `idempotency_peek`: what a claim would meet now, `None` for a free key. Takes nothing.
    pub fn ledger_peek(&self, tool: &str, key: &str) -> WriteResult<Option<Claim>> {
        self.on_writer(|db| {
            let row: Option<Option<String>> = db
                .query_row(
                    "SELECT result FROM idempotency_ledger \
                     WHERE tool = ? AND key = ? AND expires_at >= ?",
                    params![tool, key, now()],
                    |r| r.get(0),
                )
                .optional()?;
            Ok(row.map(|result| result.map_or(Claim::Pending, Claim::Completed)))
        })
    }

    /// `idempotency_claim`: the insert is the atomic test-and-set between processes.
    pub fn ledger_claim(&self, tool: &str, key: &str) -> WriteResult<Claim> {
        self.committed(|db| {
            db.execute(
                "DELETE FROM idempotency_ledger WHERE expires_at < ?",
                [now()],
            )?;
            let won = db.execute(
                "INSERT OR IGNORE INTO idempotency_ledger \
                 (tool, key, result, created_at, expires_at) VALUES (?, ?, NULL, ?, ?)",
                params![tool, key, now(), expiry()],
            )?;
            if won == 1 {
                return Ok(Claim::Won);
            }
            let result: Option<Option<String>> = db
                .query_row(
                    "SELECT result FROM idempotency_ledger WHERE tool = ? AND key = ?",
                    params![tool, key],
                    |r| r.get(0),
                )
                .optional()?;
            Ok(result.flatten().map_or(Claim::Pending, Claim::Completed))
        })
    }

    /// `idempotency_complete`.
    pub fn ledger_complete(&self, tool: &str, key: &str, result: &str) -> WriteResult<()> {
        self.committed(|db| {
            db.execute(
                "UPDATE idempotency_ledger SET result = ?, expires_at = ? \
                 WHERE tool = ? AND key = ?",
                params![result, expiry(), tool, key],
            )?;
            Ok(())
        })
    }

    /// `idempotency_release`: drops a claim whose write never happened.
    pub fn ledger_release(&self, tool: &str, key: &str) -> WriteResult<()> {
        self.committed(|db| {
            db.execute(
                "DELETE FROM idempotency_ledger WHERE tool = ? AND key = ? AND result IS NULL",
                params![tool, key],
            )?;
            Ok(())
        })
    }

    /// The agent of a session that has not ended.
    pub fn open_session_agent(&self, session: &str) -> WriteResult<Option<String>> {
        self.on_writer(|db| {
            Ok(db
                .query_row(
                    "SELECT agent_id FROM sessions WHERE id = ? AND ended_at IS NULL",
                    [session],
                    |r| r.get(0),
                )
                .optional()?)
        })
    }
}
