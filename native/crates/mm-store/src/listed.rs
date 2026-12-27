//! Counts for surfaces that show what the store holds.

use mm_core::filter::has_namespace_prefix;
use mm_core::model::Chunk;
use rusqlite::types::Value;
use rusqlite::{Connection, params_from_iter};

use crate::StoreResult;
use crate::open::Store;
use crate::row::Columns;
use crate::sql;
use crate::write::{WriteResult, Writer};

/// `source_namespaces_admit`: whether a listing keeps a file, given its namespaces joined with
/// commas. Without a namespace asked for, a file is left out when all of its own are hidden ones.
pub(crate) fn namespaces_admit(
    namespaces: Option<&str>,
    namespace: Option<&str>,
    hidden: &[String],
) -> bool {
    let mut names = namespaces
        .filter(|names| !names.is_empty())
        .map(|names| names.split(','));
    match (namespace.filter(|name| !name.is_empty()), &mut names) {
        (Some(name), names) => names.as_mut().is_some_and(|names| names.any(|n| n == name)),
        (None, None) => true,
        (None, Some(_)) if hidden.is_empty() => true,
        (None, Some(names)) => names.any(|n| !has_namespace_prefix(n, hidden)),
    }
}

/// One row of `get_source_files_page`, without the per-chunk minimum and maximum.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct SourceFileRow {
    pub path: String,
    pub chunks: i64,
    pub updated: Option<String>,
    pub namespaces: Option<String>,
    pub avg_tokens: i64,
}

/// What a status report reads of a store.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct StoreReport {
    pub chunks: i64,
    pub sources: i64,
    /// Chunks that have a vector.
    pub with_dense: i64,
    /// `get_orphan_candidate_source_files`, without the held and pending ones.
    pub expected_files: Vec<String>,
    pub held: i64,
    pub pending: i64,
    pub has_entities: bool,
    /// `stored_embedding_info`: provider, model and dimension.
    pub embedding: (String, String, i64),
    /// `get_vector_count`, orphans included.
    pub vectors: i64,
    /// `keyword_index_is_legacy`: the keyword table was made before its prefix index.
    pub legacy_keyword_index: bool,
}

impl Store {
    /// The reads of `collect_status_report`.
    pub fn report(&self) -> StoreResult<StoreReport> {
        let (chunks, sources) = self.totals()?;
        let embedding = self.stored_embedding();
        let listed = |table: &str| {
            format!(
                "SELECT x.source_file FROM {table} x \
                 WHERE EXISTS (SELECT 1 FROM chunks c WHERE c.source_file=x.source_file)"
            )
        };
        let (held, pending) = (listed("held_sources"), listed("pending_source_checks"));
        let expected = format!(
            "SELECT DISTINCT c.source_file FROM chunks c \
             WHERE (c.origin IS NULL OR c.origin <> 'consolidation_policy' OR NOT EXISTS (\
             SELECT 1 FROM chunks parent WHERE parent.source_file={} \
             AND (parent.origin IS NULL OR parent.origin <> 'consolidation_policy'))) \
             AND c.source_file NOT IN ({held}) AND c.source_file NOT IN ({pending})",
            sql::policy_parent("c.source_file")
        );
        self.read(|db| {
            let count = |query: &str| db.query_row(query, [], |row| row.get::<_, i64>(0));
            let (mut with_dense, mut vectors) = (0, 0);
            if self.has_vectors {
                with_dense = count(
                    "SELECT COUNT(*) FROM chunks c JOIN chunks_vec_rowids v ON v.rowid = c.rowid",
                )?;
                vectors = count("SELECT COUNT(*) FROM chunks_vec_rowids")?;
            }
            let mut stmt = db.prepare(&expected)?;
            let files = stmt.query_map([], |row| row.get(0))?;
            Ok(StoreReport {
                chunks,
                sources,
                with_dense,
                expected_files: files.collect::<Result<_, _>>()?,
                held: count(&format!("SELECT COUNT(*) FROM ({held})"))?,
                pending: count(&format!("SELECT COUNT(*) FROM ({pending})"))?,
                has_entities: count("SELECT EXISTS (SELECT 1 FROM chunk_entities)")? != 0,
                embedding,
                vectors,
                legacy_keyword_index: crate::open::keyword_index_is_legacy(db)?,
            })
        })
    }

    /// `get_source_files_page`: the files after `after` that the Sources tree lists, and the key
    /// to ask the next page with.
    pub fn source_files_page(
        &self,
        after: Option<&str>,
        limit: usize,
        source_filter: Option<&str>,
        namespace: Option<&str>,
        hidden_prefixes: &[String],
    ) -> StoreResult<(Vec<SourceFileRow>, Option<String>)> {
        let namespace = namespace.filter(|name| *name != mm_core::filter::NON_SYSTEM_NAMESPACES);
        let text = |value: &str| Value::Text(value.to_owned());
        let mut wanted = vec!["chunks.source_file > ?"];
        let mut params = vec![text(after.unwrap_or(""))];
        if let Some(name) = namespace.filter(|name| !name.is_empty()) {
            wanted.push("instr(chunks.namespace, ?) > 0");
            params.push(text(name));
        }
        let mut having = String::new();
        if let Some(filter) = source_filter.filter(|filter| !filter.is_empty()) {
            having.push_str("memtomem_source_match(?, chunks.source_file) AND ");
            params.push(text(filter));
        }
        params.push(namespace.map_or(Value::Null, text));
        params.push(crate::sql::json_list(hidden_prefixes));
        params.push(Value::Integer(
            i64::try_from(limit).unwrap_or(i64::MAX).saturating_add(1),
        ));
        let query = format!(
            "SELECT c.source_file, COUNT(*), MAX(c.updated_at), GROUP_CONCAT(DISTINCT c.namespace), \
             CAST(AVG(LENGTH(c.content)/3) AS INTEGER) \
             FROM (SELECT chunks.source_file FROM chunks WHERE {} \
             GROUP BY chunks.source_file HAVING {having}\
             memtomem_list_admit(GROUP_CONCAT(DISTINCT chunks.namespace), ?, ?) AND {} \
             ORDER BY chunks.source_file LIMIT ?) AS page \
             JOIN chunks c ON c.source_file = page.source_file \
             GROUP BY c.source_file ORDER BY c.source_file",
            wanted.join(" AND "),
            sql::visible_path("chunks.source_file"),
        );
        self.read(|db| {
            let mut stmt = db.prepare(&query)?;
            let rows = stmt.query_map(params_from_iter(&params), |row| {
                Ok(SourceFileRow {
                    path: row.get(0)?,
                    chunks: row.get(1)?,
                    updated: row.get(2)?,
                    namespaces: row.get(3)?,
                    avg_tokens: row.get::<_, Option<i64>>(4)?.unwrap_or(0),
                })
            })?;
            let mut rows: Vec<SourceFileRow> = rows.collect::<Result<_, _>>()?;
            let more = rows.len() > limit;
            rows.truncate(limit);
            let next = rows.last().filter(|_| more).map(|row| row.path.clone());
            Ok((rows, next))
        })
    }

    /// `resolve_visible_chunk`: the row with this id, unless it is another project's or a
    /// redaction hold covers its source. Both conditions are part of the read, so no change can
    /// come between them and the row.
    pub fn visible_chunk(
        &self,
        id: &str,
        project_root: Option<&str>,
    ) -> StoreResult<Option<Chunk>> {
        self.read(|db| visible_chunk(db, &self.columns, id, project_root))
    }

    /// `get_stats`: all chunks, and the files they come from.
    pub fn totals(&self) -> StoreResult<(i64, i64)> {
        self.read(|db| {
            let count = |query: &str| db.query_row(query, [], |row| row.get(0));
            Ok((
                count("SELECT COUNT(*) FROM chunks")?,
                count("SELECT COUNT(DISTINCT source_file) FROM chunks")?,
            ))
        })
    }

    /// `list_listed_namespaces`: each namespace with chunks the Sources tree lists, and how many,
    /// by name. A chunk of a held or pending source, or of a policy summary of one, is not listed.
    pub fn list_listed_namespaces(&self) -> StoreResult<Vec<(String, i64)>> {
        let query = format!(
            "WITH g AS MATERIALIZED (SELECT source_file, namespace, COUNT(*) AS n FROM chunks \
             GROUP BY source_file, namespace), \
             d AS MATERIALIZED (SELECT DISTINCT source_file FROM g), \
             s AS MATERIALIZED (SELECT d.source_file FROM d WHERE {}), \
             lc AS (SELECT g.namespace, SUM(g.n) AS n FROM g \
             JOIN s ON s.source_file = g.source_file GROUP BY g.namespace) \
             SELECT namespace, n FROM lc ORDER BY namespace",
            sql::visible_path("d.source_file")
        );
        self.read(|db| {
            let mut stmt = db.prepare(&query)?;
            let rows = stmt.query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?;
            Ok(rows.collect::<Result<_, _>>()?)
        })
    }
}

fn visible_chunk(
    db: &Connection,
    columns: &Columns,
    id: &str,
    project_root: Option<&str>,
) -> StoreResult<Option<Chunk>> {
    let scope = sql::scope_context(None, project_root, "");
    let query = format!(
        "SELECT * FROM chunks WHERE id=? AND {} AND ({})",
        sql::not_withheld("chunks."),
        scope.sql
    );
    let mut params = vec![Value::Text(id.to_owned())];
    params.extend(scope.params);
    Ok(crate::read::chunks(db, columns, &query, &params)?.pop())
}

impl Writer<'_> {
    /// [`Store::visible_chunk`] inside a transaction, so what it answers is what a delete in
    /// the same transaction removes.
    pub fn visible_chunk(
        &self,
        id: &str,
        project_root: Option<&str>,
    ) -> WriteResult<Option<Chunk>> {
        let (db, columns) = self.reading();
        Ok(visible_chunk(db, columns, id, project_root)?)
    }
}
