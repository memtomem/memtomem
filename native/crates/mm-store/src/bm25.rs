//! `SqliteBackend.bm25_search`.
//!
//! The statement Python runs ranks every match on one thread, reading the row of each to filter
//! it. The parallel form gets each phrase's rows and counts from FTS5 on its own thread, adds up
//! the ranks with FTS5's own formula, and reads rows in rank order until enough pass the same
//! predicate.

use std::collections::HashMap;

use mm_core::model::{Chunk, SearchResult};
use mm_core::py;
use rusqlite::types::Value;
use rusqlite::{Connection, OptionalExtension, ToSql};

use crate::error::StoreResult;
use crate::ffi;
use crate::fts_index::Index;
use crate::open::{Scan, Store};
use crate::read::{id_array, names_where, namespaces};
use crate::row::to_chunk;
use crate::snapshot::Snapshot;
use crate::sql::{self, Filters, Frag};

/// Past this many words the plain statement runs: FTS5 has limits on a query it is given whole.
const MAX_PHRASES: usize = 64;
const THREADS: usize = 8;
/// Fewer rows than this per thread are not worth handing to one.
const ROWS_PER_THREAD: usize = 512;

/// `_format_query_token`.
fn query_token(word: &str) -> String {
    if !word.chars().all(py::is_word) {
        format!("\"{}\"", word.replace('"', "\"\""))
    } else if matches!(word, "AND" | "OR" | "NOT") {
        format!("\"{word}\"*")
    } else {
        format!("{word}*")
    }
}

/// `_restrict_to_column`.
fn restrict(column: &str, body: &str) -> String {
    format!("{{{column}}} : ({body})")
}

/// Rows of one phrase in row order, with its instances in each.
pub(crate) type Hits = Vec<(i64, u32)>;

struct Ranked {
    rank: f64,
    rowid: i64,
}

pub(crate) fn threads(limit: usize) -> usize {
    std::thread::available_parallelism()
        .map_or(1, usize::from)
        .min(limit)
}

impl Store {
    /// `bm25_search`. `probe_namespace` returns nothing, without matching, when the namespace the
    /// filter names holds no row the caller can see.
    pub fn bm25_search(
        &self,
        query: &str,
        top_k: usize,
        filters: &Filters,
        probe_namespace: bool,
    ) -> StoreResult<Vec<SearchResult>> {
        if probe_namespace && self.named_namespace_is_empty(filters)? {
            return Ok(Vec::new());
        }
        let tokens: Vec<String> = py::split(query).map(query_token).collect();
        let columns: &[&str] = if self.bm25_path_fallback {
            &["content", "source_file"]
        } else {
            &["content"]
        };
        let plain = self.scan == Scan::Sql
            || !self.known_fts
            || tokens.is_empty()
            || tokens.len() > MAX_PHRASES
            || query.contains('\0');
        if !plain {
            if let Some(found) = self.ask_keywords(&tokens, columns, top_k, filters) {
                return Ok(results(found));
            }
            if let Some(found) = self.bm25_parallel(&tokens, columns, top_k, filters)? {
                return Ok(results(found));
            }
        }
        self.bm25_sql(&tokens, columns, top_k, filters)
    }

    /// Whether no row the caller can see is in the namespace the filter names.
    fn named_namespace_is_empty(&self, filters: &Filters) -> StoreResult<bool> {
        let named = filters.namespace.filter(|ns| {
            !ns.namespaces.is_empty() || ns.pattern.as_ref().is_some_and(|p| !p.is_empty())
        });
        let Some(named) = named else {
            return Ok(false);
        };
        let scope = sql::scope_context(filters.scope, filters.project_root, "c.");
        self.read(|db| {
            // On the names first: SQLite cannot use the index for the pattern itself.
            let names = names_where(db, namespaces(db)?, &on_value(sql::namespace(named, "")))?;
            if names.is_empty() {
                return Ok(true);
            }
            let seen: bool = db.query_row(
                &format!(
                    "SELECT EXISTS (SELECT 1 FROM chunks c WHERE c.namespace IN rarray(?) \
                     AND ({}) AND {})",
                    scope.sql,
                    sql::visible_source("c.")
                ),
                sql::args(std::rc::Rc::new(names), &scope.params),
                |r| r.get(0),
            )?;
            Ok(!seen)
        })
    }

    fn bm25_sql(
        &self,
        tokens: &[String],
        columns: &[&str],
        top_k: usize,
        filters: &Filters,
    ) -> StoreResult<Vec<SearchResult>> {
        let all = tokens.join(" ");
        let any = tokens.join(" OR ");
        let bodies = if any == all {
            vec![all]
        } else {
            vec![all, any]
        };
        let cond = sql::ranked_predicate(filters, true);
        let sql = format!(
            "SELECT c.*, mm_bm25(chunks_fts) AS mm_rank FROM chunks_fts JOIN chunks c ON c.rowid = chunks_fts.rowid \
             WHERE chunks_fts MATCH ? AND {} ORDER BY mm_rank, {}, c.id LIMIT ?",
            cond.sql,
            sql::scope_priority("c.")
        );
        self.read(|db| {
            let mut stmt = db.prepare(&sql)?;
            for column in columns {
                for body in &bodies {
                    let mut params = vec![Value::Text(restrict(column, body))];
                    params.extend(cond.params.iter().cloned());
                    params.push(Value::Integer(top_k as i64));
                    let mut rows = stmt.query(rusqlite::params_from_iter(params))?;
                    let mut found = Vec::new();
                    while let Some(row) = rows.next()? {
                        found.push((to_chunk(row, &self.columns)?, row.get(self.columns.count)?));
                    }
                    if !found.is_empty() {
                        return Ok(results(found));
                    }
                }
            }
            Ok(Vec::new())
        })
    }

    /// `None` when the index is not of the shape this reads; the plain statement decides then.
    pub(crate) fn bm25_parallel(
        &self,
        tokens: &[String],
        columns: &[&str],
        top_k: usize,
        filters: &Filters,
    ) -> StoreResult<Option<Vec<(Chunk, f64)>>> {
        let mut distinct: Vec<&str> = Vec::new();
        let phrases: Vec<usize> = tokens
            .iter()
            .map(|t| {
                distinct.iter().position(|d| d == t).unwrap_or_else(|| {
                    distinct.push(t);
                    distinct.len() - 1
                })
            })
            .collect();
        let Some(mut snap) = Snapshot::take(self, threads(THREADS))? else {
            return Ok(None);
        };
        let Some((rows, tokens_in_all)) = averages(snap.first())? else {
            return Ok(None);
        };
        let mut words = Vec::with_capacity(distinct.len());
        for expr in &distinct {
            let Some((count, first)) = ffi::tokens(snap.first(), expr) else {
                return Ok(None);
            };
            words.push(Phrase { expr, count, first });
        }
        let index = Index::open(snap.first())?;
        // A phrase of no tokens is dropped from an AND and matches nothing in an OR.
        let required: Vec<usize> = (0..words.len()).filter(|p| words[*p].count > 0).collect();
        let only: Option<Vec<i64>> = self.rows_of_named_namespace(snap.first(), filters)?;
        let cond = sql::ranked_predicate(filters, true);
        for (number, column) in (0..).zip(columns) {
            let hits: Vec<Hits> = snap.map(&words, |db, word| {
                word.hits(db, index.as_ref(), number, column)
            })?;
            let docs = merge(&hits, only.as_deref());
            let every: Vec<usize> = (0..docs.rowids.len())
                .filter(|d| !required.is_empty() && required.iter().all(|p| docs.count(*d, *p) > 0))
                .collect();
            let any: Vec<usize> = (0..docs.rowids.len()).collect();
            // The phrases an AND keeps, in the order their shares are added up.
            let kept = phrases.iter().filter(|p| required.contains(p));
            let mut ladder = vec![(every, kept.copied().collect::<Vec<_>>())];
            // With one word the two forms are one expression.
            if tokens.len() > 1 {
                ladder.push((any, phrases.clone()));
            }
            for (chosen, phrases) in ladder {
                if chosen.is_empty() {
                    continue;
                }
                let idf: Vec<f64> = phrases
                    .iter()
                    .map(|p| ffi::bm25_idf(rows, hits[*p].len() as i64))
                    .collect();
                let rowids: Vec<i64> = chosen.iter().map(|d| docs.rowids[*d]).collect();
                let Some(sizes) = doc_sizes(&mut snap, &rowids, rows)? else {
                    return Ok(None);
                };
                let avgdl = tokens_in_all as f64 / rows as f64;
                let mut freq = vec![0.0; phrases.len()];
                let mut ranked: Vec<Ranked> = Vec::with_capacity(chosen.len());
                for ((doc, rowid), size) in chosen.iter().zip(&rowids).zip(&sizes) {
                    for (slot, p) in freq.iter_mut().zip(&phrases) {
                        *slot = f64::from(docs.count(*doc, *p));
                    }
                    let rank = ffi::bm25_rank(&idf, &freq, f64::from(*size), avgdl);
                    ranked.push(Ranked {
                        rank,
                        rowid: *rowid,
                    });
                }
                let Some(found) = self.best_passing(&mut snap, ranked, top_k, &cond)? else {
                    return Ok(None);
                };
                if !found.is_empty() {
                    return Ok(Some(found));
                }
            }
        }
        Ok(Some(Vec::new()))
    }

    /// The rows of the namespaces a filter names, in order, when the filter names any. Only a
    /// shortcut past rows the predicate would reject one by one.
    fn rows_of_named_namespace(
        &self,
        db: &Connection,
        filters: &Filters,
    ) -> StoreResult<Option<Vec<i64>>> {
        let Some(named) = filters.namespace.filter(|ns| {
            !ns.namespaces.is_empty() || ns.pattern.as_ref().is_some_and(|p| !p.is_empty())
        }) else {
            return Ok(None);
        };
        let names = names_where(db, namespaces(db)?, &on_value(sql::namespace(named, "")))?;
        let mut stmt = db.prepare("SELECT rowid FROM chunks WHERE namespace IN rarray(?)")?;
        let mut rows: Vec<i64> = stmt
            .query_map(sql::args(std::rc::Rc::new(names), &[]), |r| r.get(0))?
            .collect::<Result<_, _>>()?;
        rows.sort_unstable();
        Ok(Some(rows))
    }

    /// The first `top_k` rows in rank order that pass the predicate, ties broken as the plain
    /// statement does. `None` if a row that passed is gone when it is read, which one snapshot
    /// rules out.
    fn best_passing(
        &self,
        snap: &mut Snapshot,
        mut ranked: Vec<Ranked>,
        top_k: usize,
        cond: &Frag,
    ) -> StoreResult<Option<Vec<(Chunk, f64)>>> {
        let by_rank = |a: &Ranked, b: &Ranked| a.rank.total_cmp(&b.rank);
        let mut passing: Vec<Passing<f64>> = Vec::new();
        let mut from = 0;
        let mut batch = (top_k * 2).max(128);
        while from < ranked.len() && passing.len() < top_k {
            let rest = &mut ranked[from..];
            let mut end = batch.min(rest.len());
            if end < rest.len() {
                rest.select_nth_unstable_by(end - 1, by_rank);
                // Rows of one rank stay together, so a later batch cannot hold a row that ties.
                let last = rest[end - 1].rank;
                let mut i = end;
                while i < rest.len() {
                    if rest[i].rank == last {
                        rest.swap(i, end);
                        end += 1;
                    }
                    i += 1;
                }
            }
            let ranks: Vec<(i64, f64)> = rest[..end].iter().map(|r| (r.rowid, r.rank)).collect();
            passing.extend(passing_rows(snap, &ranks, cond)?);
            from += end;
            batch *= 8;
        }
        sort_passing(&mut passing, |a, b| a.total_cmp(b));
        passing.truncate(top_k);
        self.fetch(snap.first(), &passing, cond)
    }

    /// Reads the chosen rows, asking each for the predicate again in the statement that returns
    /// it.
    pub(crate) fn fetch<K: Copy>(
        &self,
        db: &Connection,
        chosen: &[Passing<K>],
        cond: &Frag,
    ) -> StoreResult<Option<Vec<(Chunk, K)>>> {
        let mut stmt = db.prepare_cached(&format!(
            "SELECT c.* FROM chunks c WHERE c.rowid = ? AND {}",
            cond.sql
        ))?;
        let mut out = Vec::with_capacity(chosen.len());
        for row in chosen {
            let mut params: Vec<&dyn ToSql> = vec![&row.rowid];
            params.extend(cond.params.iter().map(|p| p as &dyn ToSql));
            let mut rows = stmt.query(params.as_slice())?;
            let Some(found) = rows.next()? else {
                return Ok(None);
            };
            out.push((to_chunk(found, &self.columns)?, row.key));
        }
        Ok(Some(out))
    }
}

/// A row the predicate accepts, with what its ties are broken by.
pub(crate) struct Passing<K> {
    pub rowid: i64,
    pub key: K,
    priority: i64,
    id: String,
}

/// `ORDER BY <key>, <scope priority>, c.id`.
pub(crate) fn sort_passing<K>(
    rows: &mut [Passing<K>],
    by_key: impl Fn(&K, &K) -> std::cmp::Ordering,
) {
    rows.sort_unstable_by(|a, b| {
        by_key(&a.key, &b.key)
            .then(a.priority.cmp(&b.priority))
            .then_with(|| a.id.as_bytes().cmp(b.id.as_bytes()))
    });
}

/// The rows of `keyed` that pass `cond`, split over the snapshot's threads when there are many.
pub(crate) fn passing_rows<K: Copy + Send + Sync>(
    snap: &mut Snapshot,
    keyed: &[(i64, K)],
    cond: &Frag,
) -> StoreResult<Vec<Passing<K>>> {
    let sql = format!(
        "SELECT c.rowid, {}, c.id FROM rarray(?) r CROSS JOIN chunks c ON c.rowid = r.value \
         WHERE {}",
        sql::scope_priority("c."),
        cond.sql
    );
    let parts: Vec<&[(i64, K)]> = keyed.chunks(ROWS_PER_THREAD).collect();
    let found = snap.map(&parts, |db, part| {
        let mut stmt = db.prepare_cached(&sql)?;
        let ids = id_array(part.iter().map(|(rowid, _)| *rowid));
        let keys: HashMap<i64, K> = part.iter().copied().collect();
        let mut out = Vec::new();
        let mut rows = stmt.query(sql::args(ids, &cond.params))?;
        while let Some(row) = rows.next()? {
            let rowid: i64 = row.get(0)?;
            let Some(key) = keys.get(&rowid) else {
                continue;
            };
            out.push(Passing {
                rowid,
                key: *key,
                priority: row.get(1)?,
                id: row.get(2)?,
            });
        }
        Ok(out)
    })?;
    Ok(found.into_iter().flatten().collect())
}

fn results(found: Vec<(Chunk, f64)>) -> Vec<SearchResult> {
    found
        .into_iter()
        .enumerate()
        .map(|(i, (chunk, rank))| SearchResult {
            chunk,
            score: rank.abs(),
            rank: i + 1,
            source: "bm25",
            context: None,
            via_session_summary: false,
        })
        .collect()
}

/// A namespace condition, asked of a bare value instead of the column.
fn on_value(mut frag: Frag) -> Frag {
    frag.sql = frag.sql.replace("namespace", "value");
    frag
}

/// One word of a query, as an FTS5 phrase.
struct Phrase<'a> {
    expr: &'a str,
    /// How many tokens it has, and the first.
    count: usize,
    first: Vec<u8>,
}

impl Phrase<'_> {
    fn hits(
        &self,
        db: &Connection,
        index: Option<&Index>,
        number: u32,
        column: &str,
    ) -> StoreResult<Hits> {
        if self.count == 0 {
            return Ok(Hits::new());
        }
        if let Some(index) = index.filter(|_| self.count == 1)
            && let Some(hits) = index.hits(db, &self.first, self.expr.ends_with('*'), number)?
        {
            return Ok(hits);
        }
        phrase_hits(db, &restrict(column, self.expr))
    }
}

pub(crate) fn phrase_hits(db: &Connection, expr: &str) -> StoreResult<Hits> {
    let mut stmt = db.prepare_cached(
        "SELECT rowid, mm_hits(chunks_fts) FROM chunks_fts WHERE chunks_fts MATCH ?",
    )?;
    let mut rows = stmt.query([expr])?;
    let mut out = Vec::new();
    while let Some(row) = rows.next()? {
        out.push((row.get(0)?, row.get(1)?));
    }
    // FTS5 returns rows in row order; the merge depends on it.
    if !out.is_sorted_by_key(|(rowid, _)| *rowid) {
        out.sort_unstable_by_key(|(rowid, _)| *rowid);
    }
    Ok(out)
}

/// Every matched row, with one count per phrase.
struct Docs {
    rowids: Vec<i64>,
    counts: Vec<u32>,
    width: usize,
}

impl Docs {
    fn count(&self, doc: usize, phrase: usize) -> u32 {
        self.counts[doc * self.width + phrase]
    }
}

fn merge(hits: &[Hits], only: Option<&[i64]>) -> Docs {
    let width = hits.len();
    let mut docs = Docs {
        rowids: Vec::new(),
        counts: Vec::new(),
        width,
    };
    let mut at = vec![0; width];
    while let Some(rowid) = hits
        .iter()
        .zip(&at)
        .filter_map(|(h, i)| h.get(*i).map(|(rowid, _)| *rowid))
        .min()
    {
        let wanted = only.is_none_or(|ids| ids.binary_search(&rowid).is_ok());
        if wanted {
            docs.rowids.push(rowid);
        }
        for (list, i) in hits.iter().zip(at.iter_mut()) {
            let count = match list.get(*i) {
                Some((r, n)) if *r == rowid => {
                    *i += 1;
                    *n
                }
                _ => 0,
            };
            if wanted {
                docs.counts.push(count);
            }
        }
    }
    docs
}

pub(crate) fn varint(blob: &[u8], at: &mut usize) -> Option<u64> {
    let mut value: u64 = 0;
    for i in 0..9 {
        let byte = *blob.get(*at)?;
        *at += 1;
        if i == 8 {
            return Some((value << 8) | u64::from(byte));
        }
        value = (value << 7) | u64::from(byte & 0x7f);
        if byte & 0x80 == 0 {
            return Some(value);
        }
    }
    None
}

/// The row count and total tokens FTS5 keeps for its table (`xRowCount`, `xColumnTotalSize`).
fn averages(db: &Connection) -> StoreResult<Option<(i64, i64)>> {
    let blob: Option<Vec<u8>> = db
        .query_row("SELECT block FROM chunks_fts_data WHERE id = 1", [], |r| {
            r.get(0)
        })
        .optional()?;
    let Some(blob) = blob else {
        return Ok(None);
    };
    let mut at = 0;
    let read = (
        varint(&blob, &mut at),
        varint(&blob, &mut at),
        varint(&blob, &mut at),
    );
    Ok(match read {
        (Some(rows), Some(content), Some(source)) if rows > 0 && at == blob.len() => {
            Some((rows as i64, (content + source) as i64))
        }
        _ => None,
    })
}

/// Tokens per row (`xColumnSize(-1)`), in the order of `rowids`, which is ascending.
fn doc_sizes(snap: &mut Snapshot, rowids: &[i64], rows: i64) -> StoreResult<Option<Vec<u32>>> {
    let dense = rowids.len() * 8 > rows as usize;
    let part = rowids.len().div_ceil(THREADS).max(ROWS_PER_THREAD);
    let parts: Vec<&[i64]> = rowids.chunks(part).collect();
    let sizes = snap.map(&parts, |db, part| {
        let mut out: Vec<u32> = Vec::with_capacity(part.len());
        let mut take = |blob: &[u8]| -> Option<()> {
            let mut at = 0;
            let total = varint(blob, &mut at)? + varint(blob, &mut at)?;
            out.push(u32::try_from(total).ok()?);
            Some(())
        };
        if dense {
            let mut stmt = db.prepare_cached(
                "SELECT id, sz FROM chunks_fts_docsize WHERE id BETWEEN ? AND ? ORDER BY id",
            )?;
            let bounds = (part[0], part[part.len() - 1]);
            let mut found = stmt.query(bounds)?;
            let mut wanted = part.iter().peekable();
            while let Some(row) = found.next()? {
                let id: i64 = row.get(0)?;
                if wanted.peek() == Some(&&id) {
                    wanted.next();
                    if take(row.get_ref(1)?.as_blob().unwrap_or_default()).is_none() {
                        return Ok(None);
                    }
                }
            }
        } else {
            let mut stmt = db.prepare_cached("SELECT sz FROM chunks_fts_docsize WHERE id = ?")?;
            for id in part.iter() {
                let mut found = stmt.query([id])?;
                let known = match found.next()? {
                    Some(row) => take(row.get_ref(0)?.as_blob().unwrap_or_default()),
                    None => None,
                };
                if known.is_none() {
                    return Ok(None);
                }
            }
        }
        Ok((out.len() == part.len()).then_some(out))
    })?;
    Ok(sizes
        .into_iter()
        .collect::<Option<Vec<_>>>()
        .map(|parts| parts.concat()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tokens_are_quoted_as_python_quotes_them() {
        for (word, want) in [
            ("cache", "cache*"),
            ("foo_bar", "foo_bar*"),
            ("foo-bar", "\"foo-bar\""),
            ("a\"b", "\"a\"\"b\""),
            ("NOT", "\"NOT\"*"),
            ("not", "not*"),
            ("검색", "검색*"),
            ("*", "\"*\""),
        ] {
            assert_eq!(query_token(word), want);
        }
    }

    #[test]
    fn varints_follow_sqlite() {
        assert_eq!(varint(&[0x7f], &mut 0), Some(127));
        assert_eq!(varint(&[0x81, 0x00], &mut 0), Some(128));
        assert_eq!(varint(&[0xff; 9], &mut 0), Some(u64::MAX));
        assert_eq!(varint(&[0x80], &mut 0), None);
    }
}
