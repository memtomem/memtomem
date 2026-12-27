//! `storage/mixins/sessions.py` and `scratch.py`: sessions, what happened in them, and the
//! working memory bound to them. Every write is committed on its own.

use crate::Store;
use crate::write::{WriteError, WriteResult};
use mm_core::isotime::{now_unix, utc_isoformat_seconds};
use mm_core::pyjson::{self, JsonError, Val};
use rusqlite::{Connection, OptionalExtension, Row, params, types::Value};

/// The marker of a session that records what its writes created.
pub const PROVENANCE_KIND: &str = "write-v1";

/// A JSON object in the order it was written.
pub type Document = Vec<(String, Val)>;

#[derive(Debug, Clone)]
pub struct SessionRow {
    pub id: String,
    pub agent_id: String,
    pub started_at: String,
    pub ended_at: Option<String>,
    pub summary: Option<String>,
    pub metadata: Document,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ScratchRow {
    pub key: String,
    pub value: String,
    pub session_id: Option<String>,
    pub expires_at: Option<String>,
    pub promoted: bool,
}

fn now() -> String {
    utc_isoformat_seconds(now_unix())
}

/// `json.dumps(document)`.
fn dumps(document: Document) -> String {
    pyjson::dumps(&Val::Dict(document), None, true)
}

/// `decode_session_metadata`: anything that is not an object reads as an empty one.
fn decode(raw: Option<&str>) -> WriteResult<Document> {
    match pyjson::loads(raw.filter(|raw| !raw.is_empty()).unwrap_or("{}")) {
        Ok(Val::Dict(found)) => Ok(found),
        Ok(_) | Err(JsonError::Decode(_)) => Ok(Vec::new()),
        Err(JsonError::Unsupported(why)) => Err(WriteError::Storage(format!(
            "session metadata cannot be read here: {why}"
        ))),
    }
}

fn merge(into: &mut Document, patch: Document) {
    for (key, value) in patch {
        pyjson::set(into, &key, value);
    }
}

fn metadata(db: &Connection, session: &str) -> WriteResult<Option<Document>> {
    let raw: Option<Option<String>> = db
        .query_row(
            "SELECT metadata FROM sessions WHERE id = ?",
            [session],
            |r| r.get(0),
        )
        .optional()?;
    raw.map(|raw| decode(raw.as_deref())).transpose()
}

fn scratch_row(row: &Row) -> rusqlite::Result<ScratchRow> {
    Ok(ScratchRow {
        key: row.get(0)?,
        value: row.get(1)?,
        session_id: row.get(2)?,
        expires_at: row.get(3)?,
        promoted: row.get::<_, Option<i64>>(4)?.unwrap_or(0) != 0,
    })
}

const SCRATCH: &str = "SELECT key, value, session_id, expires_at, promoted FROM working_memory";

impl Store {
    pub fn create_session(
        &self,
        id: &str,
        agent: &str,
        namespace: &str,
        metadata: Document,
    ) -> WriteResult<()> {
        self.committed(|db| {
            db.execute(
                "INSERT INTO sessions (id, agent_id, started_at, namespace, metadata) \
                 VALUES (?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                params![id, agent, now(), namespace, dumps(metadata)],
            )?;
            Ok(())
        })
    }

    /// `end_session`: closes the row and lays `patch` over its metadata.
    pub fn end_session(&self, id: &str, summary: Option<&str>, patch: Document) -> WriteResult<()> {
        self.committed(|db| {
            let mut document = metadata(db, id)?.unwrap_or_default();
            // The summary is replaced as a whole, and this described the one before.
            document.retain(|(key, _)| key != "summary_provenance");
            merge(&mut document, patch);
            db.execute(
                "UPDATE sessions SET ended_at = ?, summary = ?, metadata = ? WHERE id = ?",
                params![now(), summary, dumps(document), id],
            )?;
            Ok(())
        })
    }

    /// `update_session_metadata`. A session that is gone is not an error.
    pub fn patch_session(&self, id: &str, patch: Document) -> WriteResult<()> {
        self.committed(|db| {
            let Some(mut document) = metadata(db, id)? else {
                return Ok(());
            };
            merge(&mut document, patch);
            db.execute(
                "UPDATE sessions SET metadata = ? WHERE id = ?",
                params![dumps(document), id],
            )?;
            Ok(())
        })
    }

    pub fn add_session_event(
        &self,
        session: &str,
        kind: &str,
        content: &str,
        chunk_ids: &[String],
        metadata: Document,
    ) -> WriteResult<()> {
        let ids = Val::List(chunk_ids.iter().cloned().map(Val::Str).collect());
        self.committed(|db| {
            db.execute(
                "INSERT INTO session_events \
                 (session_id, event_type, content, chunk_ids, created_at, metadata) \
                 VALUES (?, ?, ?, ?, ?, ?)",
                params![
                    session,
                    kind,
                    content,
                    pyjson::dumps(&ids, None, true),
                    now(),
                    dumps(metadata)
                ],
            )?;
            Ok(())
        })
    }

    /// The kinds of a session's events, oldest first.
    pub fn session_event_kinds(&self, session: &str) -> WriteResult<Vec<String>> {
        self.on_writer(|db| {
            let sql = "SELECT event_type FROM session_events WHERE session_id = ? ORDER BY id";
            let mut read = db.prepare_cached(sql)?;
            let rows = read.query_map([session], |r| r.get(0))?;
            Ok(rows.collect::<rusqlite::Result<_>>()?)
        })
    }

    pub fn list_sessions(
        &self,
        agent: Option<&str>,
        since: Option<&str>,
        limit: i64,
    ) -> WriteResult<Vec<SessionRow>> {
        let mut sql =
            "SELECT id, agent_id, started_at, ended_at, summary, metadata FROM sessions".to_owned();
        let mut given: Vec<Value> = Vec::new();
        for (column, value) in [("agent_id =", agent), ("started_at >=", since)] {
            if let Some(value) = value.filter(|value| !value.is_empty()) {
                sql += if given.is_empty() { " WHERE " } else { " AND " };
                sql += &format!("{column} ?");
                given.push(value.to_owned().into());
            }
        }
        sql += " ORDER BY started_at DESC LIMIT ?";
        given.push(limit.into());
        self.on_writer(|db| {
            let mut read = db.prepare(&sql)?;
            let mut rows = read.query(rusqlite::params_from_iter(given))?;
            let mut out = Vec::new();
            while let Some(r) = rows.next()? {
                out.push(SessionRow {
                    id: r.get(0)?,
                    agent_id: r.get(1)?,
                    started_at: r.get(2)?,
                    ended_at: r.get(3)?,
                    summary: r.get(4)?,
                    metadata: decode(r.get::<_, Option<String>>(5)?.as_deref())?,
                });
            }
            Ok(out)
        })
    }

    pub fn scratch_set(
        &self,
        key: &str,
        value: &str,
        session: Option<&str>,
        expires_at: Option<&str>,
    ) -> WriteResult<()> {
        self.committed(|db| {
            db.execute(
                "INSERT OR REPLACE INTO working_memory \
                 (key, value, session_id, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                params![key, value, session, now(), expires_at],
            )?;
            Ok(())
        })
    }

    pub fn scratch_get(&self, key: &str) -> WriteResult<Option<ScratchRow>> {
        self.on_writer(|db| {
            let sql = format!("{SCRATCH} WHERE key = ?");
            Ok(db.query_row(&sql, [key], scratch_row).optional()?)
        })
    }

    /// The entries of a session, or every one, in Python's order.
    pub fn scratch_list(&self, session: Option<&str>) -> WriteResult<Vec<ScratchRow>> {
        self.on_writer(|db| {
            let narrow = if session.is_some() {
                "WHERE session_id = ?"
            } else {
                "WHERE ? IS NULL"
            };
            let sql = format!("{SCRATCH} {narrow} ORDER BY created_at");
            let mut read = db.prepare(&sql)?;
            let rows = read.query_map([session], scratch_row)?;
            Ok(rows.collect::<rusqlite::Result<_>>()?)
        })
    }

    /// Drops what expired and what the session leaves behind, except promoted entries.
    pub fn scratch_cleanup(&self, session: &str) -> WriteResult<usize> {
        self.committed(|db| {
            let expired = db.execute(
                "DELETE FROM working_memory \
                 WHERE expires_at IS NOT NULL AND expires_at < ? AND promoted = 0",
                [now()],
            )?;
            let bound = db.execute(
                "DELETE FROM working_memory WHERE session_id = ? AND promoted = 0",
                [session],
            )?;
            Ok(expired + bound)
        })
    }
}
