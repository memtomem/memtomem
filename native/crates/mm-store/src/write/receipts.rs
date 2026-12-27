//! `indexing/source_receipt.py`: a receipt certifies that a source's stored chunks are complete
//! for one content under one policy.

use super::{WriteResult, Writer};
use mm_core::py::{push_json_float, push_json_str, repr_bytes};
use rusqlite::types::ValueRef;
use rusqlite::{OptionalExtension, params};
use sha2::{Digest, Sha256};

fn hex(bytes: impl AsRef<[u8]>) -> String {
    bytes.as_ref().iter().map(|b| format!("{b:02x}")).collect()
}

impl Writer<'_> {
    /// `state_as_stored`: digest and count of a source's rows, as Python computes it, or `None`
    /// when there are none or one lacks its keyword or vector row.
    fn receipt_state(&self, source: &str) -> WriteResult<Option<(String, usize)>> {
        let vector_term = if self.store.dimension > 0 {
            " OR NOT EXISTS (SELECT 1 FROM chunks_vec v WHERE v.rowid=c.rowid)"
        } else {
            ""
        };
        let mut stmt = self.db.prepare_cached(&format!(
            "SELECT c.rowid, c.id, c.content_hash, c.heading_hierarchy, c.retrieval_context, \
             c.namespace, c.tags, c.valid_from_unix, c.valid_to_unix, c.scope, c.project_root, \
             c.start_line, c.end_line, c.source_read_only, c.source_span_hash, \
             c.redaction_count, \
             (NOT EXISTS (SELECT 1 FROM chunks_fts f WHERE f.rowid=c.rowid){vector_term}) \
             FROM chunks c WHERE c.source_file=? ORDER BY c.id"
        ))?;
        let mut rows = stmt.query([source])?;
        let mut json = String::from("[");
        let mut count = 0;
        while let Some(row) = rows.next()? {
            if row.get::<_, bool>(16)? {
                return Ok(None);
            }
            json.push_str(if count > 0 { ", [" } else { "[" });
            for i in 0..16 {
                if i > 0 {
                    json.push_str(", ");
                }
                match row.get_ref(i)? {
                    ValueRef::Null => json.push_str("null"),
                    ValueRef::Integer(n) => json.push_str(&n.to_string()),
                    ValueRef::Real(x) => push_json_float(&mut json, x),
                    ValueRef::Text(_) => {
                        push_json_str(&mut json, &crate::row::get::<String>(row, i)?, true)
                    }
                    ValueRef::Blob(bytes) => push_json_str(&mut json, &repr_bytes(bytes), true),
                }
            }
            json.push(']');
            count += 1;
        }
        json.push(']');
        Ok((count > 0).then(|| (hex(Sha256::digest(json.as_bytes())), count)))
    }

    /// `reusable`: how many chunks an unchanged source has, if its receipt still holds.
    pub fn reusable(
        &self,
        source: &str,
        source_hash: &str,
        policy: &str,
    ) -> WriteResult<Option<usize>> {
        let state: Option<String> = self
            .db
            .prepare_cached(
                "SELECT state_hash FROM source_index_receipts WHERE source_file=? \
                 AND source_hash=? AND policy=? AND keyed_by_pass=1",
            )?
            .query_row([source, source_hash, policy], |r| r.get(0))
            .optional()?;
        let Some(state) = state else { return Ok(None) };
        Ok(self
            .receipt_state(source)?
            .filter(|now| now.0 == state)
            .map(|now| now.1))
    }

    /// The content hash and the policy of the source's receipt, valid or not.
    pub fn receipt(&self, source: &str) -> WriteResult<Option<(String, String)>> {
        let sql = "SELECT source_hash, policy FROM source_index_receipts WHERE source_file = ?";
        let found = self
            .db
            .query_row(sql, [source], |r| Ok((r.get(0)?, r.get(1)?)));
        match found {
            Err(rusqlite::Error::QueryReturnedNoRows) => Ok(None),
            found => Ok(Some(found?)),
        }
    }

    /// `record`: certifies the rows as they are now.
    pub fn record_receipt(&self, source: &str, source_hash: &str, policy: &str) -> WriteResult<()> {
        if let Some((state, _)) = self.receipt_state(source)? {
            self.db.execute(
                "INSERT OR REPLACE INTO source_index_receipts \
                 (source_file, source_hash, policy, state_hash, keyed_by_pass) \
                 VALUES (?, ?, ?, ?, 1)",
                params![source, source_hash, policy, state],
            )?;
        }
        Ok(())
    }
}
