//! The writes a search causes, made after its results are known. `wait` bounds how long each
//! waits for another process's write lock.

use std::time::Duration;

use mm_core::isotime::{now_unix, parse_iso, utc_isoformat_seconds};
use mm_core::py::{push_json_float, push_json_str};
use rusqlite::{Transaction, TransactionBehavior, params};

use crate::error::{StoreError, StoreResult};
use crate::open::Store;
use crate::row::project_boundary_key;

/// `HistoryMixin._HISTORY_MAX_AGE_DAYS`.
const HISTORY_MAX_AGE_DAYS: i64 = 90;

/// One ranked search as `save_search_observation` stores it.
#[derive(Debug, Clone, Default)]
pub struct Observation {
    pub run_id: String,
    pub query_text: String,
    /// Empty when the search used no vector.
    pub query_embedding: Vec<f32>,
    pub result_ids: Vec<String>,
    pub result_scores: Vec<f64>,
    /// JSON text with sorted keys.
    pub observation_json: String,
    /// `None` for a snapshot with half a surrogate pair, which Python fails to write.
    pub result_snapshot_json: Option<String>,
    pub project_root: Option<String>,
    /// The caller's scope argument, `None` when there was none.
    pub scope: Option<Vec<String>>,
    /// When the search ran: `datetime.isoformat(timespec="seconds")` in UTC.
    pub created_at: String,
}

fn json_array(items: impl IntoIterator<Item = String>) -> String {
    format!("[{}]", items.into_iter().collect::<Vec<_>>().join(", "))
}

fn json_str(s: &str, ensure_ascii: bool) -> String {
    let mut out = String::new();
    push_json_str(&mut out, s, ensure_ascii);
    out
}

fn json_float(x: f64) -> String {
    let mut out = String::new();
    push_json_float(&mut out, x);
    out
}

/// `_effective_scope_json`.
fn effective_scope(scope: Option<&[String]>, project_root: Option<&str>) -> String {
    let own: Vec<String> = match (scope, project_root) {
        (Some(scope), _) => scope.to_vec(),
        (None, None) => vec!["user".into()],
        (None, Some(_)) => ["user", "project_shared", "project_local"]
            .map(String::from)
            .to_vec(),
    };
    json_array(own.iter().map(|s| json_str(s, false)))
}

impl Store {
    /// `increment_access`.
    pub fn increment_access(&self, ids: &[String], wait: Duration) -> StoreResult<()> {
        if ids.is_empty() {
            return Ok(());
        }
        let now = utc_isoformat_seconds(now_unix());
        self.write_within(wait, |db| {
            let tx = Transaction::new_unchecked(db, TransactionBehavior::Deferred)?;
            {
                let mut stmt = tx.prepare(
                    "UPDATE chunks SET access_count = access_count + 1, last_accessed_at = ? \
                     WHERE id = ?",
                )?;
                for id in ids {
                    stmt.execute([now.as_str(), id.as_str()])?;
                }
            }
            Ok(tx.commit()?)
        })
    }

    /// `save_search_observation`, which also deletes history past its retention.
    pub fn save_search_observation(&self, o: &Observation, wait: Duration) -> StoreResult<()> {
        let at = parse_iso(&o.created_at).ok_or_else(|| {
            StoreError::Value(format!(
                "created_at must be an ISO-8601 timestamp, got {:?}",
                o.created_at
            ))
        })?;
        let snapshot = o.result_snapshot_json.as_ref().ok_or_else(|| {
            let text = "surrogates not allowed";
            StoreError::Raised("UnicodeEncodeError", text.into())
        })?;
        let created_at = utc_isoformat_seconds(at.utc_us.div_euclid(1_000_000));
        let cutoff = utc_isoformat_seconds(now_unix() - HISTORY_MAX_AGE_DAYS * 86_400);
        let vector: Vec<u8> = o
            .query_embedding
            .iter()
            .flat_map(|x| x.to_le_bytes())
            .collect();
        self.write_within(wait, |db| {
            let tx = Transaction::new_unchecked(db, TransactionBehavior::Deferred)?;
            tx.execute("DELETE FROM query_history WHERE created_at < ?", [cutoff])?;
            tx.execute(
                "INSERT INTO query_history (query_text, query_embedding, result_chunk_ids, \
                 result_scores, run_id, observation_json, result_snapshot_json, project_key, \
                 effective_scope_json, legacy_unscoped, created_at) \
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                params![
                    o.query_text,
                    vector,
                    json_array(o.result_ids.iter().map(|id| json_str(id, true))),
                    json_array(o.result_scores.iter().map(|s| json_float(*s))),
                    o.run_id,
                    o.observation_json,
                    snapshot,
                    project_boundary_key(o.project_root.as_deref()),
                    effective_scope(o.scope.as_deref(), o.project_root.as_deref()),
                    created_at,
                ],
            )?;
            Ok(tx.commit()?)
        })
    }

    /// `SqliteBackend.close`: folds the write-ahead log back into the database. A failure only
    /// leaves the log for the next open.
    pub fn close(self) {
        while let Some(reader) = self.idle() {
            drop(reader);
        }
        let _ = self.write(|db| Ok(db.execute_batch("PRAGMA wal_checkpoint(TRUNCATE)")?));
    }
}
