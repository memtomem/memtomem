//! The `chunk_entities` rows written with a chunk (`storage/mixins/entities.py`).

use super::{WriteResult, Writer, text_array};
use crate::error::{StoreError, StoreResult};
use crate::open::Store;
use crate::row::uuid_str;
use crate::schema::{meta, put};
use mm_core::isotime::{now_unix, utc_isoformat_seconds};
use rusqlite::{Row, params};
use std::collections::HashSet;

#[derive(Debug, Clone, PartialEq)]
pub struct EntityRow {
    pub entity_type: String,
    pub value: String,
    pub confidence: f64,
    /// Code-point offset in the chunk.
    pub position: i64,
}

impl Writer<'_> {
    /// `replace_entities_batch`: a chunk with no entities loses the ones it had. Returns
    /// how many rows were stored.
    pub fn replace_entities(&self, chunks: &[(&str, Vec<EntityRow>)]) -> WriteResult<usize> {
        let now = utc_isoformat_seconds(now_unix());
        let ids: Vec<&str> = chunks.iter().map(|c| c.0).collect();
        self.db.execute(
            "DELETE FROM chunk_entities WHERE chunk_id IN rarray(?)",
            [text_array(&ids)],
        )?;
        // Only the case-folded duplicate is let go; any other violation is an error.
        let mut insert = self.db.prepare_cached(
            "INSERT INTO chunk_entities (chunk_id, entity_type, entity_value, confidence, \
             position, created_at) VALUES (?, ?, ?, ?, ?, ?) \
             ON CONFLICT(chunk_id, entity_type, entity_value COLLATE NOCASE) DO NOTHING",
        )?;
        let mut stored = 0;
        for (id, rows) in chunks {
            for e in rows {
                stored += insert.execute(params![
                    id,
                    e.entity_type,
                    e.value,
                    e.confidence,
                    e.position,
                    now
                ])?;
            }
        }
        Ok(stored)
    }

    /// Records that content was stored without extraction, once a backfill had finished.
    pub fn mark_entities_stale(&self) -> WriteResult<()> {
        self.db.execute(
            "UPDATE _memtomem_meta SET value='stale' \
             WHERE key='entity_backfill_v1' AND value='done'",
            [],
        )?;
        Ok(())
    }
}

const BACKFILL: &str = "entity_backfill_v1";
const RUN_MAX_AGE_DAYS: i64 = 90;

/// A chunk without entity rows, for [`Store::chunks_missing_entities`].
#[derive(Debug)]
pub struct Bare {
    pub rowid: i64,
    pub id: String,
    pub content: String,
}

/// The row starts with the row id, and then holds `chunks.*`. Only the id can make
/// `_row_to_chunk` fail: every other damaged field, the timestamps included, has a stand-in there.
fn bare(row: &Row) -> StoreResult<Bare> {
    let id: String = row.get(1)?;
    let id = uuid_str(&id)
        .ok_or_else(|| StoreError::Value("badly formed hexadecimal UUID string".into()))?;
    Ok(Bare {
        rowid: row.get(0)?,
        id,
        content: row.get(2)?,
    })
}

impl Store {
    /// `entity_backfill_get_state`: a row id to go on from, `done`, `stale`, or nothing yet.
    pub fn entity_backfill(&self) -> StoreResult<Option<String>> {
        self.read(|db| Ok(meta(db, BACKFILL)?))
    }

    /// `list_chunks_missing_entities`.
    pub fn chunks_missing_entities(&self, after: i64, limit: usize) -> StoreResult<Vec<Bare>> {
        self.read(|db| {
            let mut statement = db.prepare_cached(
                "SELECT chunks.rowid, chunks.* FROM chunks WHERE chunks.rowid > ? \
                 AND NOT EXISTS (SELECT 1 FROM chunk_entities e WHERE e.chunk_id = chunks.id) \
                 ORDER BY chunks.rowid LIMIT ?",
            )?;
            let mut rows = statement.query(params![after, limit as i64])?;
            let mut out = Vec::new();
            while let Some(row) = rows.next()? {
                out.push(bare(row)?);
            }
            Ok(out)
        })
    }
}

impl Writer<'_> {
    /// Those of `ids` that are stored and have no entity rows.
    pub fn without_entities(&self, ids: &[&str]) -> WriteResult<HashSet<String>> {
        let mut statement = self.db.prepare_cached(
            "SELECT id FROM chunks WHERE id IN rarray(?) \
             AND NOT EXISTS (SELECT 1 FROM chunk_entities e WHERE e.chunk_id = chunks.id)",
        )?;
        let found = statement.query_map([text_array(ids)], |r| r.get(0))?;
        Ok(found.collect::<Result<_, _>>()?)
    }

    /// `entity_backfill_set_state`.
    pub fn set_entity_backfill(&self, state: &str) -> WriteResult<()> {
        Ok(put(self.db, BACKFILL, state)?)
    }

    /// `maintenance_run_start` for a run no policy owns.
    pub fn start_maintenance(&self, kind: &str, source: &str) -> WriteResult<i64> {
        let now = now_unix();
        self.db.execute(
            "DELETE FROM maintenance_runs WHERE started_at < ?",
            [utc_isoformat_seconds(now - RUN_MAX_AGE_DAYS * 86_400)],
        )?;
        self.db.execute(
            "INSERT INTO maintenance_runs (kind, policy_name, source, status, started_at) \
             VALUES (?, NULL, ?, 'running', ?)",
            params![kind, source, utc_isoformat_seconds(now)],
        )?;
        Ok(self.db.last_insert_rowid())
    }

    /// `maintenance_run_finish` for a run that names no namespace. `summary` is its JSON.
    pub fn finish_maintenance(
        &self,
        run: i64,
        affected: usize,
        summary: &str,
        error: Option<&str>,
    ) -> WriteResult<()> {
        self.db.execute(
            "UPDATE maintenance_runs SET status = ?, completed_at = ?, affected_count = ?, \
             namespaces_json = '[]', summary_json = ?, error = ? WHERE id = ?",
            params![
                if error.is_some() { "error" } else { "ok" },
                utc_isoformat_seconds(now_unix()),
                affected as i64,
                summary,
                error,
                run
            ],
        )?;
        Ok(())
    }
}
