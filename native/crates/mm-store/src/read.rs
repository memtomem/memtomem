//! The reads of a search other than its two ranked scans.

use std::collections::HashMap;
use std::rc::Rc;

use mm_core::embed::EmbeddingIdentity;
use mm_core::filter::{NamespaceFilter, ScopeFilter, SearchMetadataFilter, parse_tag_filter};
use mm_core::model::Chunk;
use mm_core::py;
use mm_core::sources::{escape_like, norm_path};
use rusqlite::types::Value;
use rusqlite::{Connection, OptionalExtension, params_from_iter};

use crate::error::{StoreError, StoreResult};
use crate::open::Store;
use crate::row::{Columns, to_chunk};
use crate::sql::{self, Arg, Filters, Frag};

/// Ids per `IN` list, under the variable limit of every SQLite Python supports.
const BATCH: usize = 900;

/// `ContextWindowRows`.
#[derive(Debug, Clone, Default)]
pub struct ContextWindowRows {
    pub before: Vec<Chunk>,
    pub after: Vec<Chunk>,
    pub visible_before: i64,
    pub visible_total_excluding_anchor: i64,
}

/// One dense read (`SqliteBackend.dense_search`).
#[derive(Clone, Copy)]
pub struct KnnRequest<'a> {
    pub embedding: &'a [f32],
    pub top_k: usize,
    pub filters: Filters<'a>,
    pub exhaustive: bool,
    /// Off keeps to the first KNN attempt.
    pub escalate: bool,
    /// The identity a fresh vector was made under; the read fails when the store has another.
    pub probe: Option<&'a EmbeddingIdentity>,
}

/// Row ids for `rarray(?)`.
pub(crate) fn id_array(ids: impl IntoIterator<Item = i64>) -> Rc<Vec<Value>> {
    Rc::new(ids.into_iter().map(Value::Integer).collect())
}

/// Every distinct namespace, by index seeks rather than a scan of the rows.
pub(crate) fn namespaces(db: &Connection) -> StoreResult<Vec<Value>> {
    let mut stmt = db.prepare_cached(
        "WITH RECURSIVE ns(n) AS (SELECT min(namespace) FROM chunks UNION ALL \
         SELECT (SELECT min(namespace) FROM chunks WHERE namespace > n) FROM ns \
         WHERE n IS NOT NULL) SELECT n FROM ns WHERE n IS NOT NULL",
    )?;
    let rows = stmt
        .query_map([], |r| r.get(0))?
        .collect::<Result<_, _>>()?;
    Ok(rows)
}

/// The names among `names` that a condition on `value` accepts, asked of SQLite itself.
pub(crate) fn names_where(
    db: &Connection,
    names: Vec<Value>,
    cond: &Frag,
) -> StoreResult<Vec<Value>> {
    let mut stmt = db.prepare_cached(&format!("SELECT value FROM rarray(?) WHERE {}", cond.sql))?;
    let rows = stmt
        .query_map(sql::args(Rc::new(names), &cond.params), |r| r.get(0))?
        .collect::<Result<_, _>>()?;
    Ok(rows)
}

pub(crate) fn chunks(
    db: &Connection,
    columns: &Columns,
    sql: &str,
    params: &[Value],
) -> StoreResult<Vec<Chunk>> {
    let mut stmt = db.prepare_cached(sql)?;
    let mut rows = stmt.query(params_from_iter(params))?;
    let mut out = Vec::new();
    while let Some(row) = rows.next()? {
        out.push(to_chunk(row, columns)?);
    }
    Ok(out)
}

impl Store {
    /// The chunks a statement starting `SELECT * FROM chunks` returns.
    pub fn chunks(&self, sql: &str, params: &[Value]) -> StoreResult<Vec<Chunk>> {
        self.read(|db| chunks(db, &self.columns, sql, params))
    }

    /// `source_visibility_epoch`.
    pub fn source_visibility_epoch(&self) -> StoreResult<i64> {
        self.read(|db| {
            let raw: Option<String> = db
                .query_row(
                    "SELECT value FROM _memtomem_meta WHERE key='source_visibility_epoch'",
                    [],
                    |r| r.get(0),
                )
                .optional()?;
            raw.map_or(Ok(0), |text| {
                py::int_from_str(&text)
                    .ok()
                    .and_then(|n| i64::try_from(n).ok())
                    .ok_or_else(|| {
                        StoreError::Value("invalid literal for int() with base 10".into())
                    })
            })
        })
    }

    /// `count_chunks_by_ns_prefix_detail` with a boundary: rows of the hidden namespaces that
    /// the caller could see by naming one, in all and per prefix.
    pub fn count_hidden(
        &self,
        prefixes: &[String],
        scope: Option<&ScopeFilter>,
        project_root: Option<&str>,
    ) -> StoreResult<(i64, Vec<(String, i64)>)> {
        if prefixes.is_empty() {
            return Ok((0, Vec::new()));
        }
        let like = |col: &str, joint: &str| Frag {
            sql: vec![format!("{col} LIKE ? ESCAPE '\\'"); prefixes.len()].join(joint),
            params: prefixes.iter().map(|p| sql::prefix_pattern(p)).collect(),
        };
        self.read(|db| {
            // Few names match, and an index reaches their rows; the test itself stays SQLite's.
            db.execute_batch("BEGIN")?;
            let counted = (|| {
                let names = names_where(db, namespaces(db)?, &like("value", " OR "))?;
                if names.is_empty() {
                    return Ok((0, Vec::new()));
                }
                let boundary = sql::scope_context(scope, project_root, "");
                let mut stmt = db.prepare(&format!(
                    "SELECT count(*), {} FROM chunks WHERE namespace IN rarray(?) \
                     AND ({}) AND ({}) AND {}",
                    prefixes
                        .iter()
                        .map(|_| "SUM(CASE WHEN namespace LIKE ? ESCAPE '\\' THEN 1 ELSE 0 END)")
                        .collect::<Vec<_>>()
                        .join(", "),
                    like("namespace", " OR ").sql,
                    boundary.sql,
                    sql::visible_source("chunks."),
                ))?;
                let patterns = like("", "").params;
                let params = params_from_iter(
                    patterns
                        .iter()
                        .map(Arg::One)
                        .chain([Arg::Many(Rc::new(names))])
                        .chain(patterns.iter().chain(&boundary.params).map(Arg::One)),
                );
                Ok(stmt.query_row(params, |row| {
                    let mut by_prefix: Vec<(String, i64)> = Vec::new();
                    for (i, prefix) in prefixes.iter().enumerate() {
                        let n = row.get::<_, Option<i64>>(i + 1)?.unwrap_or(0);
                        // A repeated prefix is one key, as in the dict Python builds.
                        if n > 0 && !by_prefix.iter().any(|(p, _)| p == prefix) {
                            by_prefix.push((prefix.clone(), n));
                        }
                    }
                    Ok((row.get(0)?, by_prefix))
                })?)
            })();
            db.execute_batch("ROLLBACK")?;
            counted
        })
    }

    /// `recall_chunks`, as the filter-only search and the rescue lookup call it.
    pub fn recall_chunks(
        &self,
        filters: &Filters,
        tag_filter: Option<&str>,
        ids: Option<&[String]>,
        limit: i64,
    ) -> StoreResult<Vec<Chunk>> {
        let mut terms = vec![sql::visible_source("chunks.")];
        let mut params: Vec<Value> = Vec::new();
        let mut push = |frag: Frag| {
            if !frag.sql.is_empty() {
                terms.push(frag.sql);
                params.extend(frag.params);
            }
        };
        if let Some(ids) = ids {
            push(Frag {
                sql: "id IN (SELECT value FROM json_each(?))".into(),
                params: vec![sql::json_list(ids)],
            });
        }
        if let Some(source) = filters.source_filter {
            push(Frag {
                sql: "source_file LIKE ? ESCAPE '\\'".into(),
                params: vec![Value::Text(format!("%{}%", escape_like(source)))],
            });
        }
        if let Some(ns) = filters.namespace {
            push(sql::namespace(ns, ""));
        }
        let tags = parse_tag_filter(tag_filter);
        if !tags.is_empty() {
            push(Frag {
                sql: format!("({})", sql::tags_any("chunks.")),
                params: vec![sql::json_list(&tags)],
            });
        }
        if let Some(meta) = filters.metadata {
            push(sql::metadata(meta, "", true));
        }
        push(sql::scope_context(filters.scope, filters.project_root, ""));
        params.push(Value::Integer(limit));
        let sql = format!(
            "SELECT * FROM chunks WHERE {} ORDER BY created_at DESC, {}, id DESC LIMIT ?",
            terms.join(" AND "),
            sql::scope_priority("")
        );
        self.chunks(&sql, &params)
    }

    fn by_id<T: rusqlite::types::FromSql>(
        &self,
        column: &str,
        ids: &[String],
    ) -> StoreResult<HashMap<String, T>> {
        if ids.is_empty() {
            return Ok(HashMap::new());
        }
        self.read(|db| {
            let mut out = HashMap::with_capacity(ids.len());
            for batch in ids.chunks(BATCH) {
                let mut stmt = db.prepare(&format!(
                    "SELECT id, {column} FROM chunks WHERE id IN ({})",
                    sql::marks(batch.len())
                ))?;
                let mut rows = stmt.query(params_from_iter(batch))?;
                while let Some(row) = rows.next()? {
                    out.insert(row.get(0)?, row.get(1)?);
                }
            }
            Ok(out)
        })
    }

    /// `get_access_counts`.
    pub fn access_counts(&self, ids: &[String]) -> StoreResult<HashMap<String, i64>> {
        self.by_id("access_count", ids)
    }

    /// `get_importance_scores`.
    pub fn importance_scores(&self, ids: &[String]) -> StoreResult<HashMap<String, f64>> {
        self.by_id("importance_score", ids)
    }

    /// `get_matching_entities`, as the number of distinct query entities each chunk carries.
    pub fn matching_entities(
        &self,
        ids: &[String],
        keys: &[(String, String)],
        min_confidence: f64,
    ) -> StoreResult<HashMap<String, usize>> {
        if ids.is_empty() || keys.is_empty() {
            return Ok(HashMap::new());
        }
        let clause = vec!["(entity_type = ? AND entity_value = ? COLLATE NOCASE)"; keys.len()];
        let sql = format!(
            "SELECT DISTINCT chunk_id, entity_type, lower(entity_value) FROM chunk_entities \
             WHERE chunk_id IN ({}) AND confidence >= ? AND ({})",
            sql::marks(ids.len()),
            clause.join(" OR ")
        );
        let mut params: Vec<Value> = ids.iter().cloned().map(Value::Text).collect();
        params.push(Value::Real(min_confidence));
        for (kind, value) in keys {
            params.extend([Value::Text(kind.clone()), Value::Text(value.clone())]);
        }
        self.read(|db| {
            let mut stmt = db.prepare(&sql)?;
            let mut rows = stmt.query(params_from_iter(params.iter()))?;
            let mut out: HashMap<String, usize> = HashMap::new();
            while let Some(row) = rows.next()? {
                *out.entry(row.get(0)?).or_default() += 1;
            }
            Ok(out)
        })
    }

    /// `get_embeddings_for_chunks`.
    pub fn embeddings(&self, ids: &[String]) -> StoreResult<HashMap<String, Vec<f32>>> {
        if ids.is_empty() || !self.has_vectors {
            return Ok(HashMap::new());
        }
        self.read(|db| {
            let mut out = HashMap::with_capacity(ids.len());
            for batch in ids.chunks(BATCH) {
                let mut stmt = db.prepare(&format!(
                    "SELECT c.id, v.embedding FROM chunks c JOIN chunks_vec v \
                     ON v.rowid = c.rowid WHERE c.id IN ({})",
                    sql::marks(batch.len())
                ))?;
                let mut rows = stmt.query(params_from_iter(batch))?;
                while let Some(row) = rows.next()? {
                    let blob: Vec<u8> = row.get(1)?;
                    let floats = blob.as_chunks::<4>().0;
                    out.insert(
                        row.get(0)?,
                        floats.iter().map(|b| f32::from_le_bytes(*b)).collect(),
                    );
                }
            }
            Ok(out)
        })
    }

    /// The targets of `get_chunks_shared_from_batch(ids, "summarizes")`, in its order, once each.
    pub fn summarized_targets(&self, ids: &[String]) -> StoreResult<Vec<String>> {
        if ids.is_empty() {
            return Ok(Vec::new());
        }
        self.read(|db| {
            let mut stmt = db.prepare(
                "SELECT target_id FROM chunk_links \
                 WHERE source_id IN (SELECT value FROM json_each(?)) \
                 AND link_type = 'summarizes' ORDER BY source_id, created_at, target_id",
            )?;
            let mut out: Vec<String> = Vec::new();
            let mut rows = stmt.query([sql::json_list(ids)])?;
            while let Some(row) = rows.next()? {
                let raw: String = row.get(0)?;
                let id = crate::row::uuid_str(&raw).ok_or_else(|| {
                    StoreError::Value("badly formed hexadecimal UUID string".into())
                })?;
                if !out.contains(&id) {
                    out.push(id);
                }
            }
            Ok(out)
        })
    }

    /// The tags of `get_tag_counts`, in its order.
    pub fn tags_by_count(
        &self,
        scope: Option<&ScopeFilter>,
        project_root: Option<&str>,
        ns: Option<&NamespaceFilter>,
    ) -> StoreResult<Vec<String>> {
        let counts = self.tag_counts(scope, project_root, ns)?;
        Ok(counts.into_iter().map(|(tag, _)| tag).collect())
    }

    /// `get_tag_counts`.
    pub fn tag_counts(
        &self,
        scope: Option<&ScopeFilter>,
        project_root: Option<&str>,
        ns: Option<&NamespaceFilter>,
    ) -> StoreResult<Vec<(String, i64)>> {
        let mut cond = sql::scope_context(scope, project_root, "c.");
        if let Some(frag) = ns
            .map(|ns| sql::namespace(ns, ""))
            .filter(|f| !f.sql.is_empty())
        {
            cond.sql = format!("{} AND ({})", cond.sql, frag.sql);
            cond.params.extend(frag.params);
        }
        let sql = format!(
            "SELECT value, COUNT(*) as cnt FROM chunks c, json_each(c.tags) WHERE {} AND {} \
             GROUP BY value ORDER BY cnt DESC, value ASC",
            cond.sql,
            sql::visible_source("c.")
        );
        self.read(|db| {
            let mut stmt = db.prepare(&sql)?;
            let mut out = Vec::new();
            let mut rows = stmt.query(params_from_iter(cond.params.iter()))?;
            while let Some(row) = rows.next()? {
                match row.get::<_, Value>(0)? {
                    Value::Text(tag) => out.push((tag, row.get(1)?)),
                    _ => {
                        return Err(StoreError::NeedsPython(
                            "a stored tag is not text, which only the Python program reads".into(),
                        ));
                    }
                }
            }
            Ok(out)
        })
    }

    /// `get_context_windows` with `hide_unavailable`: one entry per anchor, `None` for an id
    /// that is no row of the file.
    #[allow(clippy::too_many_arguments)]
    pub fn context_windows(
        &self,
        source_file: &str,
        anchors: &[String],
        window: usize,
        ns: Option<&NamespaceFilter>,
        system_prefixes: &[String],
        scope: Option<&ScopeFilter>,
        project_root: Option<&str>,
        as_of_unix: Option<i64>,
    ) -> StoreResult<HashMap<String, Option<ContextWindowRows>>> {
        let source = norm_path(source_file);
        let vis = sql::neighbor_visibility(ns, system_prefixes, scope, project_root, as_of_unix);
        let screen = format!(
            "{} AND {}",
            sql::not_withheld("chunks."),
            sql::visible_source("chunks.")
        );
        let sql = format!(
            "SELECT id, start_line, rid, vis, COALESCE(visible_before, 0), visible_all FROM (\
             SELECT id, start_line, rid, vis, SUM(vis) OVER (ORDER BY start_line, rid \
             ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS visible_before, \
             SUM(vis) OVER () AS visible_all FROM (\
             SELECT id, start_line, rowid AS rid, \
             CASE WHEN ({}) AND {screen} THEN 1 ELSE 0 END AS vis \
             FROM chunks WHERE source_file=?)) WHERE id IN ({})",
            vis.sql,
            sql::marks(anchors.len())
        );
        let mut params = vis.params;
        params.push(Value::Text(source.clone()));
        params.extend(anchors.iter().cloned().map(Value::Text));
        self.read(|db| {
            let mut located: HashMap<String, (i64, i64, i64, i64, i64)> = HashMap::new();
            let mut stmt = db.prepare(&sql)?;
            let mut rows = stmt.query(params_from_iter(params.iter()))?;
            while let Some(row) = rows.next()? {
                let all: Option<i64> = row.get(5)?;
                located.insert(
                    row.get(0)?,
                    (
                        row.get(1)?,
                        row.get(2)?,
                        row.get(3)?,
                        row.get(4)?,
                        all.unwrap_or(0),
                    ),
                );
            }
            let mut out = HashMap::with_capacity(anchors.len());
            for anchor in anchors {
                let found = located.get(anchor).copied();
                let rows = found
                    .map(
                        |(line, rid, vis, before, all)| -> StoreResult<ContextWindowRows> {
                            let side = |back: bool| {
                                self.neighbors(
                                    db,
                                    &source,
                                    (line, rid, anchor),
                                    window,
                                    back,
                                    &screen,
                                )
                            };
                            Ok(ContextWindowRows {
                                before: side(true)?,
                                after: side(false)?,
                                visible_before: before,
                                visible_total_excluding_anchor: all - vis,
                            })
                        },
                    )
                    .transpose()?;
                out.insert(anchor.clone(), rows);
            }
            Ok(out)
        })
    }

    /// `_neighbor_rows`: the physical window is chosen first, then the screen thins it.
    fn neighbors(
        &self,
        db: &Connection,
        source: &str,
        (line, rid, id): (i64, i64, &str),
        window: usize,
        before: bool,
        screen: &str,
    ) -> StoreResult<Vec<Chunk>> {
        let (op, dir) = if before { ("<", "DESC") } else { (">", "ASC") };
        let sql = format!(
            "SELECT * FROM chunks WHERE rowid IN (SELECT rowid FROM chunks WHERE source_file=? \
             AND (start_line, rowid) {op} (?, ?) AND id <> ? \
             ORDER BY start_line {dir}, rowid {dir} LIMIT ?) AND {screen} \
             ORDER BY start_line {dir}, rowid {dir}"
        );
        let params = [
            Value::Text(source.to_owned()),
            Value::Integer(line),
            Value::Integer(rid),
            Value::Text(id.to_owned()),
            Value::Integer(window as i64),
        ];
        let mut found = chunks(db, &self.columns, &sql, &params)?;
        if before {
            found.reverse();
        }
        Ok(found)
    }
}

/// The metadata filter without its tags, and the tags on their own.
pub(crate) fn tags_of(filter: Option<&SearchMetadataFilter>) -> &[String] {
    filter.map_or(&[], |f| f.tags_any.as_slice())
}
