//! The `chunk_entities` rows written with a chunk (`storage/mixins/entities.py`).

use super::{WriteResult, Writer, text_array};
use mm_core::isotime::{now_unix, utc_isoformat_seconds};
use rusqlite::params;

#[derive(Debug, Clone, PartialEq)]
pub struct EntityRow {
    pub entity_type: String,
    pub value: String,
    pub confidence: f64,
    /// Code-point offset in the chunk.
    pub position: i64,
}

impl Writer<'_> {
    /// `replace_entities_batch`: a chunk with no entities loses the ones it had.
    pub fn replace_entities(&self, chunks: &[(&str, Vec<EntityRow>)]) -> WriteResult<()> {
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
        for (id, rows) in chunks {
            for e in rows {
                insert.execute(params![
                    id,
                    e.entity_type,
                    e.value,
                    e.confidence,
                    e.position,
                    now
                ])?;
            }
        }
        Ok(())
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
