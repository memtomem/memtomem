//! `SqliteBackend.dense_search`.
//!
//! vec0 answers a KNN query by scanning every vector on one thread, once per attempt. The
//! parallel form reads the same shadow tables, computes the distances with sqlite-vec's own
//! function, and keeps them for the larger attempts. Its order is vec0's: distance, then chunk,
//! then the higher offset first, which is how `min_idx` and `merge_sorted_lists` resolve ties.

use std::cmp::Ordering;
use std::sync::{Mutex, PoisonError};

use mm_core::model::{Chunk, SearchResult};
use mm_core::sources::match_source_filter_value;
use rusqlite::types::Value;
use rusqlite::{Connection, OptionalExtension};

use crate::bm25::{passing_rows, sort_passing, threads};
use crate::error::{StoreError, StoreResult};
use crate::identity::stale_probe;
use crate::open::{Scan, Store};
use crate::read::{KnnRequest, tags_of};
use crate::row::to_chunk;
use crate::snapshot::Snapshot;
use crate::sql;
use crate::{VEC_MAX_KNN_K, ffi, schema};

const THREADS: usize = 12;

/// One stored vector's place in vec0's order.
#[derive(Clone, Copy)]
struct Near {
    distance: f32,
    chunk: u32,
    offset: u32,
    rowid: i64,
}

fn vec0_order(a: &Near, b: &Near) -> Ordering {
    a.distance
        .total_cmp(&b.distance)
        .then(a.chunk.cmp(&b.chunk))
        .then(b.offset.cmp(&a.offset))
}

impl Store {
    /// `dense_search`.
    pub fn dense_search(&self, req: &KnnRequest) -> StoreResult<Vec<SearchResult>> {
        if !self.has_vectors {
            return Ok(Vec::new());
        }
        let found = self.nearest(req);
        // The stamp is read after the vectors: another model's vectors exist only once the
        // reset that restamped the store committed.
        if let Some(probe) = req.probe {
            let stale = self.read(|db| {
                Ok(stale_probe(
                    &schema::stamp(db)?,
                    &self.stamp,
                    &self.mismatch,
                    probe,
                ))
            });
            match (stale, &found) {
                (Ok(Some(mismatch)), _) => return Err(StoreError::StaleQuery(mismatch)),
                (Err(e), Ok(_)) => return Err(e),
                _ => {}
            }
        }
        let mut found = found?;
        let tags = tags_of(req.filters.metadata);
        if !tags.is_empty() {
            for (chunk, _) in &found {
                chunk.metadata.tags.check_set()?;
            }
            found.retain(|(c, _)| tags.iter().any(|tag| c.metadata.tags.contains(tag)));
        }
        if let Some(filter) = req.filters.source_filter.filter(|s| !s.is_empty()) {
            found.retain(|(c, _)| match_source_filter_value(filter, &c.metadata.source_file));
        }
        found.truncate(req.top_k);
        Ok(found
            .into_iter()
            .enumerate()
            .map(|(i, (chunk, distance))| SearchResult {
                chunk,
                score: 1.0 / (1.0 + distance),
                rank: i + 1,
                source: "dense",
                context: None,
                via_session_summary: false,
            })
            .collect())
    }

    fn nearest(&self, req: &KnnRequest) -> StoreResult<Vec<(Chunk, f64)>> {
        if req.embedding.len() != self.dimension {
            return Err(StoreError::QueryDimension {
                query: req.embedding.len(),
                stored: self.dimension,
            });
        }
        if self.scan == Scan::Parallel {
            if let Some(found) = self.ask_nearest(req) {
                return Ok(found);
            }
            if let Some(found) = self.nearest_parallel(req)? {
                return Ok(found);
            }
        }
        self.nearest_sql(req)
    }

    /// The K of each attempt: grown until the filters leave `top_k` rows or no larger K is
    /// accepted.
    fn attempts(&self, req: &KnnRequest, total: usize) -> StoreResult<Vec<usize>> {
        let ceiling = total.min(VEC_MAX_KNN_K);
        let schedule: Vec<usize> = if req.exhaustive {
            if total > VEC_MAX_KNN_K {
                return Err(StoreError::ExhaustiveLimit {
                    total: self.read(vector_count)?,
                });
            }
            vec![total]
        } else if req.escalate {
            vec![(req.top_k * 5).max(100), (req.top_k * 50).max(1000), total]
        } else {
            vec![(req.top_k * 5).max(100)]
        };
        let mut attempts = Vec::new();
        for k in schedule {
            let k = k.min(ceiling).max(1);
            if !attempts.contains(&k) {
                attempts.push(k);
            }
        }
        Ok(attempts)
    }

    /// Whether tags or a source filter are matched on the rows an attempt returns. The attempt
    /// then returns all of them, and is still judged on the unfiltered count.
    fn matches_after(req: &KnnRequest) -> bool {
        !tags_of(req.filters.metadata).is_empty()
            || req.filters.source_filter.is_some_and(|s| !s.is_empty())
    }

    fn nearest_sql(&self, req: &KnnRequest) -> StoreResult<Vec<(Chunk, f64)>> {
        let cond = sql::ranked_predicate(&req.filters, false);
        let sql = format!(
            "SELECT c.*, sub.distance FROM (SELECT rowid, distance FROM chunks_vec \
             WHERE embedding MATCH ? ORDER BY distance LIMIT ?) sub \
             JOIN chunks c ON c.rowid = sub.rowid WHERE {} \
             ORDER BY sub.distance, {}, c.id LIMIT ?",
            cond.sql,
            sql::scope_priority("c.")
        );
        let blob: Vec<u8> = req.embedding.iter().flat_map(|x| x.to_le_bytes()).collect();
        let total = self.read(vector_count)?;
        if total == 0 {
            return Ok(Vec::new());
        }
        let attempts = self.attempts(req, total)?;
        self.read(|db| {
            let mut found = Vec::new();
            let mut stmt = db.prepare(&sql)?;
            for k in attempts {
                let limit = if Self::matches_after(req) {
                    k
                } else {
                    req.top_k
                };
                let mut params = vec![Value::Blob(blob.clone()), Value::Integer(k as i64)];
                params.extend(cond.params.iter().cloned());
                params.push(Value::Integer(limit as i64));
                found.clear();
                let mut rows = stmt.query(rusqlite::params_from_iter(params))?;
                while let Some(row) = rows.next()? {
                    found.push((to_chunk(row, &self.columns)?, row.get(self.columns.count)?));
                }
                if found.len() >= req.top_k || k >= total.min(VEC_MAX_KNN_K) {
                    break;
                }
            }
            Ok(found)
        })
    }

    /// `None` when the vector table is not of the shape this reads.
    pub(crate) fn nearest_parallel(
        &self,
        req: &KnnRequest,
    ) -> StoreResult<Option<Vec<(Chunk, f64)>>> {
        let Some(mut snap) = Snapshot::take(self, threads(THREADS))? else {
            return Ok(None);
        };
        let Some(vectors) = VectorChunks::list(snap.first(), self.dimension)? else {
            return Ok(None);
        };
        // At most one more than the largest K: the exact count only words a refusal.
        let total: usize = snap.first().query_row(
            "SELECT count(*) FROM (SELECT 1 FROM chunks_vec_rowids LIMIT ?)",
            [VEC_MAX_KNN_K as i64 + 1],
            count,
        )?;
        if total == 0 {
            return Ok(Some(Vec::new()));
        }
        let attempts = self.attempts(req, total)?;
        let ceiling = total.min(VEC_MAX_KNN_K);
        snap.map_file()?;
        let Some(mut near) = vectors.distances(&mut snap, req.embedding)? else {
            return Ok(None);
        };
        let cond = sql::ranked_predicate(&req.filters, false);
        let last = attempts.len() - 1;
        let mut sorted = 0;
        for (i, k) in attempts.into_iter().enumerate() {
            let reach = k.min(near.len());
            if reach > sorted {
                if reach < near.len() {
                    near[sorted..].select_nth_unstable_by(reach - sorted - 1, vec0_order);
                }
                sorted = reach;
            }
            let keyed: Vec<(i64, f64)> = near[..sorted]
                .iter()
                .map(|n| (n.rowid, f64::from(n.distance)))
                .collect();
            let mut passing = passing_rows(&mut snap, &keyed, &cond)?;
            if passing.len() < req.top_k && k < ceiling && i < last {
                continue;
            }
            sort_passing(&mut passing, |a, b| a.total_cmp(b));
            if !Self::matches_after(req) {
                passing.truncate(req.top_k);
            }
            return self.fetch(snap.first(), &passing, &cond);
        }
        Ok(None)
    }
}

/// `count(*) FROM chunks_vec`, which vec0 answers from this table.
fn vector_count(db: &Connection) -> StoreResult<usize> {
    Ok(db.query_row("SELECT count(*) FROM chunks_vec_rowids", [], count)?)
}

fn count(row: &rusqlite::Row) -> rusqlite::Result<usize> {
    row.get::<_, i64>(0)
        .map(|n| usize::try_from(n).unwrap_or(0))
}

/// Room for the vectors of one chunk, over a megabyte, which the threads of later scans reuse.
struct Buffer(Vec<f32>);

static BUFFERS: Mutex<Vec<Vec<f32>>> = Mutex::new(Vec::new());

impl Buffer {
    fn take() -> Self {
        let idle = BUFFERS.lock().unwrap_or_else(PoisonError::into_inner).pop();
        Self(idle.unwrap_or_default())
    }
}

impl Drop for Buffer {
    fn drop(&mut self) {
        let buffer = std::mem::take(&mut self.0);
        BUFFERS
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .push(buffer);
    }
}

/// The chunks of a `vec0(embedding float[N])` table, in the order vec0 scans them.
struct VectorChunks {
    ids: Vec<i64>,
    size: usize,
}

impl VectorChunks {
    fn list(db: &Connection, dimension: usize) -> StoreResult<Option<Self>> {
        let sql: Option<String> = db
            .query_row(
                "SELECT sql FROM sqlite_master WHERE name = 'chunks_vec'",
                [],
                |r| r.get(0),
            )
            .optional()?;
        let sql = sql
            .unwrap_or_default()
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        if sql
            != format!("CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[{dimension}])")
        {
            return Ok(None);
        }
        let size: Option<i64> = db
            .query_row(
                "SELECT max(size) FROM chunks_vec_chunks HAVING min(size) = max(size)",
                [],
                |r| r.get(0),
            )
            .optional()?;
        let ids = db
            .prepare("SELECT chunk_id FROM chunks_vec_chunks ORDER BY chunk_id")?
            .query_map([], |r| r.get(0))?
            .collect::<Result<Vec<i64>, _>>()?;
        Ok(match size {
            Some(size) if size > 0 && size % 8 == 0 => Some(Self {
                ids,
                size: size as usize,
            }),
            _ => ids.is_empty().then_some(Self { ids, size: 0 }),
        })
    }

    /// Every stored vector with its distance; `None` for a value the scan does not order as
    /// vec0 does, or a chunk whose sizes are not vec0's.
    fn distances(&self, snap: &mut Snapshot, query: &[f32]) -> StoreResult<Option<Vec<Near>>> {
        let numbered: Vec<(u32, i64)> = (0..).zip(self.ids.iter().copied()).collect();
        let bytes = self.size * query.len() * 4;
        let parts = snap.map(&numbered, |db, (seq, id)| {
            let mut stmt = db.prepare_cached(
                "SELECT validity, rowids FROM chunks_vec_chunks WHERE chunk_id=?",
            )?;
            let mut rows = stmt.query([id])?;
            let Some(row) = rows.next()? else {
                return Ok(None);
            };
            let valid = row.get_ref(0)?.as_blob().unwrap_or_default();
            let rowids = row.get_ref(1)?.as_blob().unwrap_or_default();
            if valid.len() * 8 != self.size || rowids.len() != self.size * 8 {
                return Ok(None);
            }
            let used = valid
                .iter()
                .rposition(|b| *b != 0)
                .map_or(0, |i| (i + 1) * 8);
            let blob = db.blob_open(
                rusqlite::MAIN_DB,
                "chunks_vec_vector_chunks00",
                "vectors",
                *id,
                true,
            )?;
            if blob.len() != bytes {
                return Ok(None);
            }
            let mut buffer = Buffer::take();
            {
                let buffer = &mut buffer.0;
                buffer.resize(used * query.len(), 0.0);
                // SAFETY: f32 has no invalid bit patterns, and the slice covers the buffer.
                let raw = unsafe {
                    std::slice::from_raw_parts_mut(
                        buffer.as_mut_ptr().cast::<u8>(),
                        buffer.len() * 4,
                    )
                };
                blob.read_at_exact(raw, 0)?;
                let mut out = vec![0.0; used];
                ffi::l2_chunk(buffer, query, &mut out);
                let mut near = Vec::with_capacity(used);
                for (offset, distance) in out.into_iter().enumerate() {
                    if valid[offset / 8] >> (offset % 8) & 1 == 0 {
                        continue;
                    }
                    if distance.is_nan() {
                        return Ok(None);
                    }
                    let at = offset * 8;
                    let mut rowid = [0; 8];
                    rowid.copy_from_slice(&rowids[at..at + 8]);
                    near.push(Near {
                        distance,
                        chunk: *seq,
                        offset: offset as u32,
                        rowid: i64::from_le_bytes(rowid),
                    });
                }
                Ok(Some(near))
            }
        })?;
        Ok(parts
            .into_iter()
            .collect::<Option<Vec<_>>>()
            .map(|p| p.concat()))
    }
}
