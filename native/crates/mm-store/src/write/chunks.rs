//! `upsert_chunks`, its two metadata-only siblings, and the deletes.

use super::{WriteError, WriteResult, Writer, int_array, text_array};
use crate::error::StoreError;
use crate::identity::{model_mismatch_for_stamp, policies_differ, stamp_int};
use crate::row::{intact_labels, labels};
use mm_core::isotime::{now_unix, utc_isoformat_seconds};
use mm_core::labels::Labels;
use mm_core::model::Chunk;
use mm_core::pyjson::{Val, dumps};
use rusqlite::{OptionalExtension, params};
use std::collections::{HashMap, HashSet};

/// `CONSOLIDATED_SUFFIX` and `ORIGIN_CONSOLIDATION_POLICY`.
const SUMMARY_SUFFIX: &str = ".consolidated.md";
const SUMMARY_ORIGIN: &str = "consolidation_policy";

/// A row to store. `chunk.metadata.source_file` is the stored key, used as given.
#[derive(Debug, Clone, Default)]
pub struct ChunkWrite {
    pub chunk: Chunk,
    /// Empty when the chunk has no vector to store.
    pub embedding: Vec<f32>,
}

/// What the differ compares of a stored chunk.
#[derive(Debug, Clone, PartialEq)]
pub struct StoredState {
    pub id: String,
    pub content_hash: String,
    pub heading_hierarchy: Labels,
    pub tags: Labels,
    pub valid_from_unix: Option<i64>,
    pub valid_to_unix: Option<i64>,
    pub retrieval_context: String,
}

/// A source's stored chunks, in the order the table returns them.
pub type IndexState = Vec<StoredState>;

/// `json.dumps(list(labels))`.
fn json_list(labels: &Labels) -> WriteResult<String> {
    let values = labels.values().map_err(StoreError::from)?;
    Ok(dumps(&Val::List(values), None, true))
}

/// `Chunk.retrieval_content`.
fn retrieval_content(c: &Chunk) -> WriteResult<String> {
    let m = &c.metadata;
    if !m.retrieval_context.is_empty() {
        return Ok(format!("{}\n\n{}", m.retrieval_context, c.content));
    }
    if m.heading_hierarchy.is_empty() {
        return Ok(c.content.clone());
    }
    let headings = m.heading_hierarchy.join(" > ").map_err(StoreError::from)?;
    Ok(format!("{headings}\n\n{}", c.content))
}

/// `fts_source_text`: the file's name without its last suffix, on either separator.
pub fn fts_source_text(source: &str) -> &str {
    let name = source.rsplit(['/', '\\']).next().unwrap_or(source);
    match name.rfind('.') {
        Some(dot) if dot > 0 => &name[..dot],
        _ => name,
    }
}

fn blob(vector: &[f32]) -> Vec<u8> {
    vector.iter().flat_map(|x| x.to_le_bytes()).collect()
}

impl Writer<'_> {
    /// `get_chunk_index_state` for a stored key.
    pub fn index_state(&self, source_key: &str) -> WriteResult<IndexState> {
        let mut stmt = self.db.prepare_cached(
            "SELECT id, content_hash, heading_hierarchy, tags, valid_from_unix, valid_to_unix, \
             retrieval_context FROM chunks WHERE source_file=?",
        )?;
        let mut rows = stmt.query([source_key])?;
        let mut out = Vec::new();
        while let Some(r) = rows.next()? {
            out.push(StoredState {
                id: r.get(0)?,
                content_hash: r.get(1)?,
                heading_hierarchy: labels(r, 2, Labels::read)?,
                tags: labels(r, 3, Labels::read)?,
                valid_from_unix: r.get(4)?,
                valid_to_unix: r.get(5)?,
                retrieval_context: r.get(6)?,
            });
        }
        Ok(out)
    }

    fn rowids(&self, ids: &[&str]) -> WriteResult<HashMap<String, i64>> {
        let mut stmt = self
            .db
            .prepare_cached("SELECT id, rowid FROM chunks WHERE id IN rarray(?)")?;
        let rows = stmt.query_map([text_array(ids)], |r| Ok((r.get(0)?, r.get(1)?)))?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    /// `filter_persisted_chunk_ids`.
    pub fn persisted(&self, ids: &[&str]) -> WriteResult<HashSet<String>> {
        Ok(self.rowids(ids)?.into_keys().collect())
    }

    /// `upsert_chunks`: the ids that are stored afterwards. An insert that loses to another
    /// process's row for the same content stores nothing.
    pub fn upsert_chunks(&self, writes: &[ChunkWrite]) -> WriteResult<HashSet<String>> {
        self.upsert(writes).map_err(|e| match e {
            WriteError::Busy(m) => WriteError::Busy(format!(
                "upsert_chunks failed, transaction rolled back: {m}"
            )),
            WriteError::Storage(m) if m.contains("Dimension mismatch") => {
                WriteError::Storage(format!(
                    "Embedding dimension mismatch during upsert: DB expects {}d vectors. Run \
                     'mm embedding-reset' (CLI) or mem_embedding_reset (MCP) to resolve.",
                    self.store.dimension
                ))
            }
            WriteError::Storage(m) => WriteError::Storage(format!(
                "upsert_chunks failed, transaction rolled back: {m}"
            )),
            WriteError::StampChanged(m) => WriteError::StampChanged(format!(
                "upsert_chunks failed, transaction rolled back: {m}"
            )),
            other => other,
        })
    }

    fn upsert(&self, writes: &[ChunkWrite]) -> WriteResult<HashSet<String>> {
        if writes.is_empty() {
            return Ok(HashSet::new());
        }
        let ids: Vec<&str> = writes.iter().map(|w| w.chunk.id.as_str()).collect();
        let existing = self.rowids(&ids)?;
        let vectors = self.store.has_vectors;
        let (updates, inserts): (Vec<&ChunkWrite>, Vec<&ChunkWrite>) = writes
            .iter()
            .partition(|w| existing.contains_key(&w.chunk.id));

        let mut update = self.db.prepare_cached(
            "UPDATE chunks SET content=?, content_hash=?, source_file=?, heading_hierarchy=?, \
             chunk_type=?, start_line=?, end_line=?, language=?, tags=?, namespace=?, \
             updated_at=?, valid_from_unix=?, valid_to_unix=?, scope=?, project_root=?, \
             origin=?, source_span_hash=?, retrieval_context=?, redaction_count=?, \
             overlap_before=?, overlap_after=?, source_read_only=? WHERE id=?",
        )?;
        for w in &updates {
            let (c, m) = (&w.chunk, &w.chunk.metadata);
            update.execute(params![
                c.content,
                c.content_hash,
                m.source_file,
                json_list(&m.heading_hierarchy)?,
                m.chunk_type,
                m.start_line,
                m.end_line,
                m.language,
                json_list(&m.tags)?,
                m.namespace,
                c.updated_at,
                m.valid_from_unix,
                m.valid_to_unix,
                m.scope,
                m.project_root,
                m.origin,
                m.source_span_hash,
                m.retrieval_context,
                m.redaction_count,
                m.overlap_before,
                m.overlap_after,
                m.source_read_only,
                c.id,
            ])?;
        }
        let mut fts = self
            .db
            .prepare_cached("UPDATE chunks_fts SET content=?, source_file=? WHERE rowid=?")?;
        for w in &updates {
            fts.execute(params![
                retrieval_content(&w.chunk)?,
                fts_source_text(&w.chunk.metadata.source_file),
                existing[&w.chunk.id],
            ])?;
        }
        if vectors {
            self.store_vectors(updates.iter().map(|w| (existing[&w.chunk.id], *w)))?;
        }

        // The unique index on `(namespace, source_file, content_hash, start_line)` decides
        // between two processes that index one file at once.
        let mut insert = self.db.prepare_cached(
            "INSERT OR IGNORE INTO chunks (id, content, content_hash, source_file, \
             heading_hierarchy, chunk_type, start_line, end_line, language, tags, namespace, \
             created_at, updated_at, overlap_before, overlap_after, valid_from_unix, \
             valid_to_unix, scope, project_root, origin, source_span_hash, retrieval_context, \
             redaction_count, source_read_only) \
             VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        )?;
        for w in &inserts {
            let (c, m) = (&w.chunk, &w.chunk.metadata);
            insert.execute(params![
                c.id,
                c.content,
                c.content_hash,
                m.source_file,
                json_list(&m.heading_hierarchy)?,
                m.chunk_type,
                m.start_line,
                m.end_line,
                m.language,
                json_list(&m.tags)?,
                m.namespace,
                c.created_at,
                c.updated_at,
                m.overlap_before,
                m.overlap_after,
                m.valid_from_unix,
                m.valid_to_unix,
                m.scope,
                m.project_root,
                m.origin,
                m.source_span_hash,
                m.retrieval_context,
                m.redaction_count,
                m.source_read_only,
            ])?;
        }
        let new_ids: Vec<&str> = inserts.iter().map(|w| w.chunk.id.as_str()).collect();
        let stored = self.rowids(&new_ids)?;
        let rowids: Vec<i64> = stored.values().copied().collect();
        self.delete_sidecars(&rowids)?;
        let mut fts = self
            .db
            .prepare_cached("INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?,?,?)")?;
        for w in &inserts {
            let Some(rowid) = stored.get(&w.chunk.id) else {
                continue;
            };
            fts.execute(params![
                rowid,
                retrieval_content(&w.chunk)?,
                fts_source_text(&w.chunk.metadata.source_file),
            ])?;
        }
        if vectors {
            self.store_vectors(
                inserts
                    .iter()
                    .filter_map(|w| Some((*stored.get(&w.chunk.id)?, *w))),
            )?;
        }
        Ok(existing.into_keys().chain(stored.into_keys()).collect())
    }

    /// Replaces the vector rows. An UPDATE would match nothing after an embedding reset.
    fn store_vectors<'w>(
        &self,
        rows: impl Iterator<Item = (i64, &'w ChunkWrite)>,
    ) -> WriteResult<()> {
        let rows: Vec<_> = rows.filter(|(_, w)| !w.embedding.is_empty()).collect();
        if rows.is_empty() {
            return Ok(());
        }
        self.fence_vector_write()?;
        let rowids: Vec<i64> = rows.iter().map(|r| r.0).collect();
        self.db.execute(
            "DELETE FROM chunks_vec WHERE rowid IN rarray(?)",
            [int_array(&rowids)],
        )?;
        let mut insert = self
            .db
            .prepare_cached("INSERT INTO chunks_vec(rowid, embedding) VALUES (?,?)")?;
        for (rowid, w) in rows {
            insert.execute(params![rowid, blob(&w.embedding)])?;
        }
        Ok(())
    }

    /// `_fence_vector_write`: under the write lock, the stamp must still describe the vectors
    /// about to be stored.
    fn fence_vector_write(&self) -> WriteResult<()> {
        let now = crate::schema::stamp(self.db)?;
        let configured = &self.store.configured;
        let dimension = stamp_int(now.dimension.as_ref());
        let differs = dimension.is_some_and(|d| d != configured.dimension)
            || model_mismatch_for_stamp(
                now.provider.as_deref(),
                now.model.as_deref(),
                &configured.provider,
                &configured.model,
            )
            .is_some()
            || policies_differ(now.policy.as_ref(), &configured.policy);
        if !differs {
            return Ok(());
        }
        let then = &self.store.stamp;
        let moved = (&now.dimension, &now.provider, &now.model, &now.policy)
            != (&then.dimension, &then.provider, &then.model, &then.policy);
        let fix = if moved {
            "To fix it, restart this process after checking its configuration against the stored \
             embedding settings, which changed while it was running; a reset from this process \
             could delete existing vectors."
        } else {
            "Run 'mm embedding-reset' (CLI) or mem_embedding_reset (MCP) to see the stored and \
             configured settings and the recovery options."
        };
        Err(WriteError::StampChanged(format!(
            "The stored embedding identity or policy differs from the one this process embeds \
             with, so its vectors were not written. {fix}"
        )))
    }

    fn delete_sidecars(&self, rowids: &[i64]) -> WriteResult<()> {
        if rowids.is_empty() {
            return Ok(());
        }
        let mut tables = vec!["chunks_fts"];
        if self.store.has_vectors {
            tables.push("chunks_vec");
        }
        for table in tables {
            self.db.execute(
                &format!("DELETE FROM {table} WHERE rowid IN rarray(?)"),
                [int_array(rowids)],
            )?;
        }
        Ok(())
    }

    /// `update_chunk_line_ranges`: how many rows moved. Lines pass through negative numbers so
    /// that identical chunks changing places never meet in the unique index.
    pub fn update_line_ranges(&self, chunks: &[&Chunk]) -> WriteResult<usize> {
        let by_id: HashMap<&str, &Chunk> = chunks.iter().map(|c| (c.id.as_str(), *c)).collect();
        let ids: Vec<&str> = by_id.keys().copied().collect();
        let mut stmt = self.db.prepare_cached(
            "SELECT id, rowid, start_line, end_line, source_span_hash, source_read_only \
             FROM chunks WHERE id IN rarray(?)",
        )?;
        let mut changed = Vec::new();
        let mut rows = stmt.query([text_array(&ids)])?;
        while let Some(r) = rows.next()? {
            let id: String = r.get(0)?;
            let Some(c) = by_id.get(id.as_str()) else {
                continue;
            };
            let m = &c.metadata;
            let same = r.get::<_, i64>(2)? == m.start_line
                && r.get::<_, i64>(3)? == m.end_line
                && r.get::<_, Option<String>>(4)? == m.source_span_hash
                && r.get::<_, bool>(5)? == m.source_read_only;
            if !same {
                changed.push((*c, r.get::<_, i64>(1)?));
            }
        }
        for (c, rowid) in &changed {
            self.db
                .prepare_cached("UPDATE chunks SET start_line=?, end_line=? WHERE id=?")?
                .execute(params![-rowid - 1, -rowid - 1, c.id])?;
        }
        for (c, _) in &changed {
            let m = &c.metadata;
            self.db
                .prepare_cached(
                    "UPDATE chunks SET start_line=?, end_line=?, source_span_hash=?, \
                     source_read_only=? WHERE id=?",
                )?
                .execute(params![
                    m.start_line,
                    m.end_line,
                    m.source_span_hash,
                    m.source_read_only,
                    c.id
                ])?;
        }
        Ok(changed.len())
    }

    /// `update_chunk_metadata`: tags and the validity window, for rows where they moved.
    pub fn update_metadata(&self, chunks: &[&Chunk]) -> WriteResult<usize> {
        let mut moved = 0;
        for c in chunks {
            let m = &c.metadata;
            let stored = self
                .db
                .prepare_cached(
                    "SELECT tags, valid_from_unix, valid_to_unix FROM chunks WHERE id=?",
                )?
                .query_row([&c.id], |r| {
                    Ok((
                        intact_labels(r, 0, Labels::read_array),
                        r.get(1)?,
                        r.get(2)?,
                    ))
                })
                .optional()?;
            let Some((tags, from, to)) = stored else {
                continue;
            };
            // An array that Python cannot make a set of is one to write again, like no array.
            let same = tags?.is_some_and(|tags| tags.same_set(&m.tags))
                && (from, to) == (m.valid_from_unix, m.valid_to_unix);
            if same {
                continue;
            }
            self.db
                .prepare_cached(
                    "UPDATE chunks SET tags=?, valid_from_unix=?, valid_to_unix=? WHERE id=?",
                )?
                .execute(params![
                    json_list(&m.tags)?,
                    m.valid_from_unix,
                    m.valid_to_unix,
                    c.id
                ])?;
            moved += 1;
        }
        Ok(moved)
    }

    pub(super) fn delete_rows(&self, rows: &[(String, i64)]) -> WriteResult<()> {
        let ids: Vec<&str> = rows.iter().map(|r| r.0.as_str()).collect();
        let rowids: Vec<i64> = rows.iter().map(|r| r.1).collect();
        self.db.execute(
            "DELETE FROM chunks WHERE id IN rarray(?)",
            [text_array(&ids)],
        )?;
        self.delete_sidecars(&rowids)
    }

    /// `delete_chunks` inside a re-index: summaries and holds are left to what follows.
    pub fn delete_chunks(&self, ids: &[&str]) -> WriteResult<usize> {
        let rows: Vec<_> = self.rowids(ids)?.into_iter().collect();
        self.delete_rows(&rows)?;
        Ok(rows.len())
    }

    /// Whether a `chunk_links` row names one of these chunks.
    pub fn any_linked(&self, ids: &[&str]) -> WriteResult<bool> {
        let list = text_array(ids);
        Ok(self.db.query_row(
            "SELECT EXISTS (SELECT 1 FROM chunk_links WHERE source_id IN rarray(?1) \
             OR target_id IN rarray(?1))",
            [list],
            |r| r.get(0),
        )?)
    }

    /// `delete_chunks(finalize_emptied=True)`: a delete that no re-index follows.
    pub fn delete_chunks_for_good(&self, ids: &[&str]) -> WriteResult<usize> {
        let sources: Vec<String> = self
            .db
            .prepare_cached("SELECT DISTINCT source_file FROM chunks WHERE id IN rarray(?)")?
            .query_map([text_array(ids)], |r| r.get(0))?
            .collect::<Result<_, _>>()?;
        let deleted = self.delete_chunks(ids)?;
        self.finish_emptied(&sources.iter().map(String::as_str).collect())?;
        Ok(deleted)
    }

    /// Every distinct stored source key (`_stored_source_keys`).
    pub fn source_keys(&self) -> WriteResult<Vec<String>> {
        let mut stmt = self
            .db
            .prepare_cached("SELECT DISTINCT source_file FROM chunks")?;
        let rows = stmt.query_map([], |r| r.get(0))?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    pub fn has_source(&self, source_key: &str) -> WriteResult<bool> {
        self.has_chunks(source_key)
    }

    /// `list_scopes_by_source` for a stored key.
    pub fn source_scopes(&self, source_key: &str) -> WriteResult<Vec<String>> {
        self.scopes("source_file", source_key)
    }

    /// `list_scopes_by_namespace`.
    /// `list_sources_by_namespace`.
    pub fn namespace_sources(&self, namespace: &str) -> WriteResult<Vec<String>> {
        let mut found = self
            .db
            .prepare_cached("SELECT DISTINCT source_file FROM chunks WHERE namespace=?")?;
        let rows = found.query_map([namespace], |r| r.get(0))?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    pub fn namespace_scopes(&self, namespace: &str) -> WriteResult<Vec<String>> {
        self.scopes("namespace", namespace)
    }

    fn scopes(&self, column: &str, value: &str) -> WriteResult<Vec<String>> {
        let query = format!(
            "SELECT DISTINCT COALESCE(NULLIF(scope, ''), 'user') FROM chunks WHERE {column}=?"
        );
        let mut stmt = self.db.prepare_cached(&query)?;
        let rows = stmt.query_map([value], |r| r.get(0))?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    /// `delete_by_source` for a stored key: its chunks, its policy summary, its receipt, its
    /// cached summaries and its holds.
    pub fn delete_by_source(&self, source_key: &str) -> WriteResult<usize> {
        let summary = format!("{source_key}{SUMMARY_SUFFIX}");
        let rows: Vec<(String, i64)> = self
            .db
            .prepare_cached(
                "SELECT id, rowid FROM chunks WHERE source_file=?1 \
                 OR (source_file=?2 AND origin=?3)",
            )?
            .query_map([source_key, &summary, SUMMARY_ORIGIN], |r| {
                Ok((r.get(0)?, r.get(1)?))
            })?
            .collect::<Result<_, _>>()?;
        if !rows.is_empty() {
            self.delete_rows(&rows)?;
        }
        self.db.execute(
            "DELETE FROM _memtomem_meta WHERE key IN (?, ?)",
            [
                format!("ai_summary:{source_key}"),
                format!("chunk_descriptions:ai_summary:{source_key}"),
            ],
        )?;
        self.db.execute(
            "DELETE FROM source_index_receipts WHERE source_file=?",
            [source_key],
        )?;
        self.clear_visibility(source_key)?;
        if !self.has_chunks(&summary)? {
            self.clear_visibility(&summary)?;
        }
        Ok(rows.len())
    }

    /// `delete_by_namespace`: its chunks, the holds of the sources that had no others, and its
    /// description.
    pub fn delete_by_namespace(&self, namespace: &str) -> WriteResult<usize> {
        let rows: Vec<(String, i64, String)> = self
            .db
            .prepare("SELECT id, rowid, source_file FROM chunks WHERE namespace=?")?
            .query_map([namespace], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
            .collect::<Result<_, _>>()?;
        let sources: HashSet<&str> = rows.iter().map(|r| r.2.as_str()).collect();
        let chunks: Vec<(String, i64)> = rows.iter().map(|r| (r.0.clone(), r.1)).collect();
        if !chunks.is_empty() {
            self.delete_rows(&chunks)?;
        }
        self.db.execute(
            "DELETE FROM namespace_metadata WHERE namespace=?",
            [namespace],
        )?;
        for source in sources {
            if !self.has_chunks(source)? {
                self.clear_visibility(source)?;
            }
        }
        Ok(rows.len())
    }

    pub(super) fn has_chunks(&self, source_key: &str) -> WriteResult<bool> {
        Ok(self
            .db
            .prepare_cached("SELECT EXISTS (SELECT 1 FROM chunks WHERE source_file=?)")?
            .query_row([source_key], |r| r.get(0))?)
    }

    /// `namespaces_for_source` for a stored key.
    pub fn namespaces(&self, source_key: &str) -> WriteResult<Vec<String>> {
        let mut stmt = self.db.prepare_cached(
            "SELECT DISTINCT namespace FROM chunks WHERE source_file=? ORDER BY namespace",
        )?;
        let rows = stmt.query_map([source_key], |r| r.get(0))?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    /// `_stored_scope_rows`: `(key, scope, project_root, hold reason)`, distinct.
    #[allow(clippy::type_complexity)]
    pub fn scope_rows(
        &self,
        keys: &[&str],
    ) -> WriteResult<Vec<(String, String, Option<String>, Option<String>)>> {
        let mut stmt = self.db.prepare_cached(
            "SELECT DISTINCT c.source_file, c.scope, c.project_root, h.reason FROM chunks c \
             LEFT JOIN held_sources h ON h.source_file = c.source_file \
             WHERE c.source_file IN rarray(?)",
        )?;
        let rows = stmt.query_map([text_array(keys)], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
        })?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    /// Ids of a source's chunks, ordered.
    pub fn chunk_ids(&self, source_key: &str) -> WriteResult<Vec<String>> {
        let mut stmt = self
            .db
            .prepare_cached("SELECT id FROM chunks WHERE source_file=? ORDER BY id")?;
        let rows = stmt.query_map([source_key], |r| r.get(0))?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    /// `count_chunks_missing_vectors`.
    pub fn missing_vectors(&self, ids: &[&str]) -> WriteResult<usize> {
        if !self.store.has_vectors {
            return Ok(self.persisted(ids)?.len());
        }
        let n: i64 = self.db.query_row(
            "SELECT COUNT(*) FROM chunks c WHERE c.id IN rarray(?) \
             AND NOT EXISTS (SELECT 1 FROM chunks_vec v WHERE v.rowid = c.rowid)",
            [text_array(ids)],
            |r| r.get(0),
        )?;
        Ok(usize::try_from(n).unwrap_or(0))
    }

    /// `get_consolidation_sources`: the originals the chunk summarises.
    pub fn consolidation_sources(&self, chunk_id: &str) -> WriteResult<Vec<String>> {
        let mut stmt = self.db.prepare_cached(
            "SELECT DISTINCT source_id FROM chunk_relations \
             WHERE target_id=? AND relation_type='consolidated_into' ORDER BY source_id",
        )?;
        let rows = stmt.query_map([chunk_id], |r| r.get(0))?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    /// `carry_consolidation_edges`.
    pub fn carry_consolidation(&self, sources: &[String], target: &str) -> WriteResult<()> {
        let now = utc_isoformat_seconds(now_unix());
        for source in sources {
            self.db.execute(
                "INSERT OR IGNORE INTO chunk_relations \
                 (source_id, target_id, relation_type, created_at) \
                 SELECT ?1, ?2, 'consolidated_into', ?3 \
                 WHERE EXISTS (SELECT 1 FROM chunks WHERE id=?1)",
                params![source, target, now],
            )?;
        }
        Ok(())
    }
}
