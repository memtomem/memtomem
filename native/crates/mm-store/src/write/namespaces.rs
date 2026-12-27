//! Moving stored chunks to another namespace (`storage/sqlite_namespace.py`). The rows to move
//! are read before the locks of their files are taken and compared again in the transaction.

use super::{WriteError, WriteResult, Writer, now_stamp};
use crate::sql::json_list;
use mm_core::py::repr_str;
use mm_core::sources::escape_like;
use rusqlite::params;
use rusqlite::types::Value;

/// `NamespaceChunkCandidate`: id, source and namespace of a row that is to move.
pub type Candidate = (String, String, String);

/// Which rows move, and what the target is.
#[derive(Debug, Clone, Copy)]
pub enum Move<'a> {
    Rename {
        old: &'a str,
        new: &'a str,
    },
    Assign {
        to: &'a str,
        source_filter: Option<&'a str>,
        from: Option<&'a str>,
    },
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Moved {
    pub chunks: usize,
    pub duplicates: usize,
    pub metadata_renamed: bool,
    pub merged: bool,
}

#[derive(Debug)]
pub enum MoveError {
    /// The rows are not the ones that were read before; nothing was changed.
    Stale,
    /// `NamespaceConflictError` that `merge` resolves.
    Overlap(String),
    Write(WriteError),
}

impl From<WriteError> for MoveError {
    fn from(e: WriteError) -> Self {
        Self::Write(e)
    }
}

impl From<rusqlite::Error> for MoveError {
    fn from(e: rusqlite::Error) -> Self {
        Self::Write(e.into())
    }
}

type Doing<T> = Result<T, MoveError>;

fn quoted(name: &str) -> String {
    format!("\"{}\"", name.replace('"', "\"\""))
}

impl Writer<'_> {
    /// `list_namespace_chunk_candidates` for one move.
    pub fn move_candidates(&self, what: &Move) -> WriteResult<Vec<Candidate>> {
        let mut wanted = Vec::new();
        let mut values = Vec::new();
        let mut add = |condition: &'static str, value: String| {
            wanted.push(condition);
            values.push(value);
        };
        match *what {
            Move::Rename { old, .. } => add("namespace = ?", old.to_owned()),
            Move::Assign {
                to,
                source_filter,
                from,
            } => {
                if let Some(filter) = source_filter {
                    let pattern = format!("%{}%", escape_like(filter));
                    add("source_file LIKE ? ESCAPE '\\'", pattern);
                }
                if let Some(from) = from {
                    add("namespace = ?", from.to_owned());
                }
                add("namespace <> ?", to.to_owned());
            }
        }
        let query = format!(
            "SELECT id, source_file, namespace FROM chunks WHERE {} ORDER BY source_file, id",
            wanted.join(" AND ")
        );
        let mut stmt = self.db.prepare(&query)?;
        let rows = stmt.query_map(rusqlite::params_from_iter(values), |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?))
        })?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    /// `rename_namespace` or `assign_namespace`, inside a transaction.
    pub fn move_namespace(&self, what: &Move, merge: bool, frozen: &[Candidate]) -> Doing<Moved> {
        if self.move_candidates(what)? != frozen {
            return Err(MoveError::Stale);
        }
        match *what {
            Move::Rename { old, new } => self.rename(old, new, merge),
            Move::Assign { to, .. } => self.assign(to, merge, frozen),
        }
    }

    fn has_description(&self, namespace: &str) -> WriteResult<bool> {
        Ok(self.db.query_row(
            "SELECT EXISTS (SELECT 1 FROM namespace_metadata WHERE namespace=?)",
            [namespace],
            |r| r.get(0),
        )?)
    }

    fn rename(&self, old: &str, new: &str, merge: bool) -> Doing<Moved> {
        let count = |namespace: &str| -> WriteResult<i64> {
            Ok(self.db.query_row(
                "SELECT COUNT(*) FROM chunks WHERE namespace=?",
                [namespace],
                |r| r.get(0),
            )?)
        };
        if count(old)? == 0 && !self.has_description(old)? {
            return Ok(Moved::default());
        }
        let (target, described) = (count(new)?, self.has_description(new)?);
        let merged = target > 0 || described;
        if merged && !merge {
            return Err(MoveError::Overlap(format!(
                "Cannot rename namespace {} to {}: target already exists ({target} chunk(s), \
                 metadata row: {})",
                repr_str(old),
                repr_str(new),
                if described { "yes" } else { "no" }
            )));
        }
        let duplicates = if merged {
            let mut stmt = self.db.prepare(
                "SELECT MIN(t.id), c.id, c.rowid FROM chunks c JOIN chunks t \
                 ON t.namespace = ?1 AND t.source_file = c.source_file \
                 AND t.content_hash = c.content_hash AND t.start_line IS c.start_line \
                 WHERE c.namespace = ?2 GROUP BY c.id, c.rowid",
            )?;
            let rows = stmt.query_map([new, old], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?;
            self.drop_duplicates(&rows.collect::<Result<Vec<_>, _>>()?)?
        } else {
            0
        };
        let chunks = self.db.execute(
            "UPDATE chunks SET namespace=? WHERE namespace=?",
            [new, old],
        )?;
        self.db.execute(
            "UPDATE sessions SET namespace=? WHERE namespace=?",
            [new, old],
        )?;
        let now = now_stamp();
        let metadata_renamed = if described {
            self.db.execute(
                "UPDATE namespace_metadata SET updated_at=? WHERE namespace=?",
                [&now, new],
            )?;
            self.db
                .execute("DELETE FROM namespace_metadata WHERE namespace=?", [old])?;
            false
        } else {
            self.db.execute(
                "UPDATE namespace_metadata SET namespace=?, updated_at=? WHERE namespace=?",
                [new, &now, old],
            )? > 0
        };
        Ok(Moved {
            chunks,
            duplicates,
            metadata_renamed,
            merged,
        })
    }

    fn assign(&self, to: &str, merge: bool, frozen: &[Candidate]) -> Doing<Moved> {
        let ids: Vec<String> = frozen.iter().map(|(id, ..)| id.clone()).collect();
        let pairs: Vec<(String, String, i64)> = {
            // A row of the target survives; otherwise the most used one, then the oldest.
            let mut stmt = self.db.prepare(
                "WITH selected AS (SELECT * FROM chunks WHERE id IN \
                 (SELECT value FROM json_each(?1))), \
                 keys AS (SELECT DISTINCT source_file, content_hash, start_line FROM selected), \
                 pool AS (\
                   SELECT t.id, t.rowid AS row, t.source_file, t.content_hash, t.start_line, \
                          t.access_count, t.use_count, t.created_at, 1 AS is_target \
                   FROM keys AS k CROSS JOIN chunks AS t WHERE t.namespace = ?2 \
                     AND t.source_file = k.source_file AND t.content_hash = k.content_hash \
                     AND t.start_line IS k.start_line \
                   UNION ALL \
                   SELECT c.id, (SELECT rowid FROM chunks WHERE id = c.id), c.source_file, \
                          c.content_hash, c.start_line, c.access_count, c.use_count, c.created_at, 0 \
                   FROM selected c), \
                 ranked AS (SELECT *, \
                   FIRST_VALUE(id) OVER w AS survivor, ROW_NUMBER() OVER w AS place FROM pool \
                   WINDOW w AS (PARTITION BY source_file, content_hash, start_line \
                     ORDER BY is_target DESC, (access_count + use_count) DESC, \
                              created_at ASC, id ASC)) \
                 SELECT survivor, id, row FROM ranked WHERE is_target = 0 AND place > 1 \
                 ORDER BY source_file, content_hash, start_line, place",
            )?;
            let rows = stmt.query_map(params![json_list(&ids), to], |r| {
                Ok((r.get(0)?, r.get(1)?, r.get(2)?))
            })?;
            rows.collect::<Result<_, _>>()?
        };
        if !pairs.is_empty() && !merge {
            return Err(MoveError::Overlap(format!(
                "Cannot assign selected chunks to namespace {}: {} chunk(s) overlap",
                repr_str(to),
                pairs.len()
            )));
        }
        let duplicates = self.drop_duplicates(&pairs)?;
        let chunks = self.db.execute(
            "UPDATE chunks SET namespace=? WHERE id IN (SELECT value FROM json_each(?))",
            params![to, json_list(&ids)],
        )?;
        Ok(Moved {
            chunks,
            duplicates,
            ..Moved::default()
        })
    }

    /// `_drop_duplicate_plans` for `(survivor, dropped id, dropped rowid)`: what pointed at a
    /// dropped chunk points at its twin.
    fn drop_duplicates(&self, pairs: &[(String, String, i64)]) -> WriteResult<usize> {
        if pairs.is_empty() {
            return Ok(0);
        }
        let columns = self.chunk_references()?;
        self.drop_inner_edges(&columns, pairs)?;
        for (survivor, dropped, _) in pairs {
            for (table, column) in &columns {
                let (table, column) = (quoted(table), quoted(column));
                self.db
                    .prepare_cached(&format!(
                        "UPDATE OR IGNORE {table} SET {column}=? WHERE {column}=?"
                    ))?
                    .execute([survivor, dropped])?;
            }
        }
        let rows: Vec<(String, i64)> = pairs
            .iter()
            .map(|(_, id, row)| (id.clone(), *row))
            .collect();
        self.delete_rows(&rows)?;
        Ok(pairs.len())
    }

    /// `_chunk_reference_columns`: every column that points at `chunks(id)`.
    fn chunk_references(&self) -> WriteResult<Vec<(String, String)>> {
        let mut stmt = self.db.prepare(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'",
        )?;
        let tables: Vec<String> = stmt
            .query_map([], |r| r.get(0))?
            .collect::<Result<_, _>>()?;
        let mut out = Vec::new();
        for table in tables.into_iter().filter(|table| table != "chunks") {
            let query = format!("PRAGMA foreign_key_list({})", quoted(&table));
            let Ok(mut keys) = self.db.prepare(&query) else {
                continue;
            };
            let found = keys.query_map([], |r| {
                let to: Option<String> = r.get(4)?;
                Ok((r.get::<_, String>(2)?, r.get::<_, String>(3)?, to))
            })?;
            for (parent, column, to) in found.collect::<Result<Vec<_>, _>>()? {
                if parent == "chunks" && to.is_none_or(|to| to == "id") {
                    out.push((table.clone(), column));
                }
            }
        }
        Ok(out)
    }

    /// `_drop_edges_between_duplicates`: an edge between two chunks that become one says nothing.
    fn drop_inner_edges(
        &self,
        columns: &[(String, String)],
        pairs: &[(String, String, i64)],
    ) -> WriteResult<()> {
        self.db.execute_batch(
            "DROP TABLE IF EXISTS temp._ns_duplicate_map; \
             CREATE TEMP TABLE _ns_duplicate_map (chunk_id TEXT PRIMARY KEY, \
             survivor_id TEXT NOT NULL) WITHOUT ROWID",
        )?;
        let mut kept = self.db.prepare(
            "INSERT OR IGNORE INTO _ns_duplicate_map (chunk_id, survivor_id) VALUES (?1, ?1)",
        )?;
        let mut dropped = self
            .db
            .prepare("INSERT INTO _ns_duplicate_map (chunk_id, survivor_id) VALUES (?, ?)")?;
        for (survivor, ..) in pairs {
            kept.execute([survivor])?;
        }
        for (survivor, id, _) in pairs {
            dropped.execute([id, survivor])?;
        }
        for (i, (table, left)) in columns.iter().enumerate() {
            for (_, right) in columns[i + 1..].iter().filter(|(other, _)| other == table) {
                let (table, left, right) = (quoted(table), quoted(left), quoted(right));
                let map = "temp._ns_duplicate_map";
                self.db.execute(
                    &format!(
                        "DELETE FROM {table} WHERE {left} IN (SELECT chunk_id FROM {map}) \
                         AND {right} IN (SELECT chunk_id FROM {map}) AND {left} <> {right} \
                         AND (SELECT survivor_id FROM {map} WHERE chunk_id={table}.{left}) = \
                             (SELECT survivor_id FROM {map} WHERE chunk_id={table}.{right})"
                    ),
                    [],
                )?;
            }
        }
        drop((kept, dropped));
        self.db.execute_batch("DROP TABLE temp._ns_duplicate_map")?;
        Ok(())
    }

    /// `_is_stored_namespace`.
    pub fn is_stored_namespace(&self, name: &str) -> WriteResult<bool> {
        let held: bool = self.db.query_row(
            "SELECT EXISTS (SELECT 1 FROM chunks WHERE namespace=?)",
            [Value::Text(name.to_owned())],
            |r| r.get(0),
        )?;
        Ok(held || self.has_description(name)?)
    }
}
