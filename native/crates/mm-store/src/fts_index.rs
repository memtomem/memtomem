//! Reads how often a one-token phrase occurs in each row straight from the index FTS5 keeps
//! (`chunks_fts_data`, `chunks_fts_idx`).
//!
//! FTS5 answers a prefix by merging the row lists of every term under it before it returns the
//! first row. For ranking only the sums matter, and they need no merge: a token is one term, so
//! the instances of a prefix in a row are the instances of its terms in that row.
//!
//! The format is the one described at the top of FTS5's `fts5_index.c`, file version 4. Anything
//! else gives `None`, and the caller asks FTS5.

use std::collections::HashMap;

use rusqlite::{Connection, OptionalExtension};

use crate::bm25::{Hits, varint};
use crate::error::StoreResult;

/// Row ids up to this are counted in an array of their size.
const MAX_ROWID: i64 = 1 << 23;

/// `FTS5_SEGMENT_ROWID(segid, 0)`: 31 bits of page number, 5 of height and 1 flag below.
fn segment_row(id: i64) -> i64 {
    id << 37
}

struct Segment {
    id: i64,
    first: i64,
    last: i64,
}

/// The index as one statement sees it.
pub(crate) struct Index {
    /// Newest first: a row in one hides the same term's row in every later one.
    segments: Vec<Segment>,
    max_rowid: usize,
}

impl Index {
    pub fn open(db: &Connection) -> StoreResult<Option<Self>> {
        // Version 5 and the secure-delete option allow pages this does not read.
        let plain: bool = db.query_row(
            "SELECT count(*) = 1 FROM chunks_fts_config \
             WHERE k = 'secure-delete' OR (k = 'version' AND v IS 4)",
            [],
            |r| r.get(0),
        )?;
        let max: Option<i64> =
            db.query_row("SELECT max(id) FROM chunks_fts_docsize", [], |r| r.get(0))?;
        let structure: Option<Vec<u8>> = db
            .query_row("SELECT block FROM chunks_fts_data WHERE id = 10", [], |r| {
                r.get(0)
            })
            .optional()?;
        let (Some(structure), Some(max)) = (structure, max) else {
            return Ok(None);
        };
        if !plain || !(0..=MAX_ROWID).contains(&max) {
            return Ok(None);
        }
        Ok(segments(&structure).map(|segments| Self {
            segments,
            max_rowid: max as usize,
        }))
    }

    /// The rows holding `token`, or a token starting with it, in one column, with the count in
    /// each.
    pub fn hits(
        &self,
        db: &Connection,
        token: &[u8],
        prefix: bool,
        column: u32,
    ) -> StoreResult<Option<Hits>> {
        // Terms of the main index carry this byte; the prefix indexes have others.
        let key = [b"0", token].concat();
        let mut counts = vec![0_u32; self.max_rowid + 1];
        let mut newer: HashMap<Vec<u8>, Vec<Vec<i64>>> = HashMap::new();
        for (i, segment) in self.segments.iter().enumerate() {
            let last = i + 1 == self.segments.len();
            let mut pages = Pages::open(db, segment, &key)?;
            let mut found: Vec<(i64, u32)> = Vec::new();
            loop {
                let Some(more) = pages.next_term(&key, prefix)? else {
                    return Ok(None);
                };
                if !more {
                    break;
                }
                found.clear();
                if pages.doclist(column, &mut found)?.is_none() {
                    return Ok(None);
                }
                let hidden = newer.get(&pages.term);
                for (rowid, count) in &found {
                    let known = |rows: &Vec<i64>| rows.binary_search(rowid).is_ok();
                    if hidden.is_some_and(|lists| lists.iter().any(known)) {
                        continue;
                    }
                    let Some(slot) = usize::try_from(*rowid).ok().and_then(|r| counts.get_mut(r))
                    else {
                        // A deleted row can lie past the last one that is left.
                        if *count == 0 {
                            continue;
                        }
                        return Ok(None);
                    };
                    *slot += count;
                }
                if !last {
                    let rows = found.iter().map(|(rowid, _)| *rowid).collect();
                    newer.entry(pages.term.clone()).or_default().push(rows);
                }
            }
        }
        let rows = (0_i64..).zip(counts).filter(|(_, n)| *n > 0);
        Ok(Some(rows.collect()))
    }
}

/// The segments of a structure record, newest first.
fn segments(record: &[u8]) -> Option<Vec<Segment>> {
    // Four bytes of cookie; a contentless-delete table then has a marker that is no level count.
    if record.get(4) == Some(&0xff) {
        return None;
    }
    let mut at = 4;
    let mut next = || varint(record, &mut at).and_then(|v| i64::try_from(v).ok());
    let levels = next()?;
    let total = next()?;
    next()?;
    let mut out = Vec::new();
    for _ in 0..levels {
        next()?;
        let mut level = Vec::new();
        for _ in 0..next()? {
            level.push(Segment {
                id: next()?,
                first: next()?,
                last: next()?,
            });
        }
        out.extend(level.into_iter().rev());
    }
    (out.len() as i64 == total).then_some(out)
}

/// A walk over the leaves of one segment.
struct Pages<'c> {
    stmt: rusqlite::CachedStatement<'c>,
    next_id: i64,
    last_id: i64,
    page: Vec<u8>,
    /// Where the page's terms start, and how many of them were read.
    terms: Vec<usize>,
    read: usize,
    term: Vec<u8>,
    at: usize,
}

fn u16_at(page: &[u8], at: usize) -> Option<usize> {
    Some(usize::from(u16::from_be_bytes([
        *page.get(at)?,
        *page.get(at + 1)?,
    ])))
}

impl<'c> Pages<'c> {
    /// Starts at the leaf that may hold `key`.
    fn open(db: &'c Connection, segment: &Segment, key: &[u8]) -> StoreResult<Self> {
        let page: Option<i64> = db
            .prepare_cached(
                "SELECT pgno FROM chunks_fts_idx WHERE segid=? AND term<=? \
                 ORDER BY term DESC LIMIT 1",
            )?
            .query_row(rusqlite::params![segment.id, key], |r| r.get(0))
            .optional()?;
        let first = page.map_or(segment.first, |p| (p >> 1).max(segment.first));
        Ok(Self {
            stmt: db.prepare_cached("SELECT block FROM chunks_fts_data WHERE id = ?")?,
            next_id: segment_row(segment.id) + first,
            last_id: segment_row(segment.id) + segment.last,
            page: Vec::new(),
            terms: Vec::new(),
            read: 0,
            term: Vec::new(),
            at: 0,
        })
    }

    /// Loads the next leaf; false after the last. `None` for a page this cannot read.
    fn turn(&mut self) -> StoreResult<Option<bool>> {
        if self.next_id > self.last_id {
            return Ok(Some(false));
        }
        self.page.clear();
        self.terms.clear();
        self.read = 0;
        self.at = 4;
        let mut rows = self.stmt.query([self.next_id])?;
        let Some(row) = rows.next()? else {
            return Ok(None);
        };
        self.page
            .extend_from_slice(row.get_ref(0)?.as_blob().unwrap_or_default());
        self.next_id += 1;
        let Some(mut at) = u16_at(&self.page, 2).filter(|end| *end >= 4) else {
            return Ok(None);
        };
        let mut start = 0;
        while at < self.page.len() {
            let Some(step) = varint(&self.page, &mut at) else {
                return Ok(None);
            };
            start += step as usize;
            self.terms.push(start);
        }
        Ok(Some(true))
    }

    /// Where the row lists stop and the page's own index begins.
    fn text_end(&self) -> usize {
        u16_at(&self.page, 2).unwrap_or(0).min(self.page.len())
    }

    /// Moves to the next term that is `key` or, for a prefix, starts with it; false when there
    /// are no more. `None` for a page this cannot read.
    fn next_term(&mut self, key: &[u8], prefix: bool) -> StoreResult<Option<bool>> {
        loop {
            let Some(&start) = self.terms.get(self.read) else {
                match self.turn()? {
                    Some(true) => continue,
                    other => return Ok(other),
                }
            };
            let mut at = start;
            // The first term of a page is stored whole.
            let keep = if self.read == 0 {
                Some(0)
            } else {
                varint(&self.page, &mut at)
            };
            let (Some(keep), Some(len)) = (keep, varint(&self.page, &mut at)) else {
                return Ok(None);
            };
            let end = at + len as usize;
            let Some(rest) = self
                .page
                .get(at..end)
                .filter(|_| keep as usize <= self.term.len())
            else {
                return Ok(None);
            };
            self.term.truncate(keep as usize);
            self.term.extend_from_slice(rest);
            self.read += 1;
            self.at = end;
            if self.term == key || (prefix && self.term.starts_with(key)) {
                return Ok(Some(true));
            }
            if self.term.as_slice() > key {
                return Ok(Some(false));
            }
        }
    }

    /// Appends the current term's rows with their count in `column`. A row marked deleted has no
    /// instance and is kept, as it hides that row in older segments.
    fn doclist(&mut self, column: u32, out: &mut Vec<(i64, u32)>) -> StoreResult<Option<()>> {
        let mut rowid = 0_i64;
        let mut absolute = true;
        loop {
            // The list stops at the next term, on this page or a later one.
            let end = self
                .terms
                .get(self.read)
                .copied()
                .unwrap_or_else(|| self.text_end());
            if self.at >= end {
                if self.read < self.terms.len() {
                    return Ok(Some(()));
                }
                match self.turn()? {
                    Some(true) => {
                        absolute = true;
                        continue;
                    }
                    Some(false) => return Ok(Some(())),
                    None => return Ok(None),
                }
            }
            let Some(step) = varint(&self.page, &mut self.at) else {
                return Ok(None);
            };
            rowid = if absolute {
                step as i64
            } else {
                rowid.wrapping_add(step as i64)
            };
            absolute = false;
            let Some(size) = varint(&self.page, &mut self.at) else {
                return Ok(None);
            };
            let mut left = (size >> 1) as usize;
            let mut tally = Tally {
                column: 0,
                next_is_column: false,
                wanted: column,
                count: 0,
            };
            while left > 0 {
                let stop = self.text_end().min(self.at + left);
                let Some(part) = self.page.get(self.at..stop) else {
                    return Ok(None);
                };
                if tally.add(part).is_none() {
                    return Ok(None);
                }
                left -= part.len();
                self.at = stop;
                if left > 0 {
                    // A long list of positions goes on at the top of the next page, and the first
                    // row that starts there is written out in full.
                    if self.turn()? != Some(true) {
                        return Ok(None);
                    }
                    absolute = true;
                }
            }
            out.push((rowid, tally.count));
        }
    }
}

/// Counts the positions of one row that are in the wanted column.
struct Tally {
    column: u32,
    next_is_column: bool,
    wanted: u32,
    count: u32,
}

impl Tally {
    /// `part` ends between two numbers: FTS5 does not split one over pages.
    fn add(&mut self, part: &[u8]) -> Option<()> {
        let mut at = 0;
        while at < part.len() {
            let value = varint(part, &mut at)?;
            if self.next_is_column {
                self.column = u32::try_from(value).ok()?;
                self.next_is_column = false;
            } else if value == 1 {
                self.next_is_column = true;
            } else if self.column == self.wanted {
                self.count += 1;
            }
        }
        Some(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::bm25::phrase_hits;

    struct Random(u64);

    impl Random {
        fn below(&mut self, n: u64) -> u64 {
            self.0 = self
                .0
                .wrapping_mul(6_364_136_223_846_793_005)
                .wrapping_add(0x9e37_79b9);
            (self.0 >> 33) % n
        }

        fn text(&mut self, longest: u64) -> String {
            let words = [
                "a", "ab", "abc", "b", "ba", "cache", "caches", "검색", "검", "é",
            ];
            let n = self.below(longest);
            let word = |r: &mut Self| match r.below(8) {
                // Rare terms fill pages, so the common ones start and end anywhere on them.
                0 => format!("c{}", r.below(4000)),
                _ => words[r.below(10) as usize].to_owned(),
            };
            (0..n).map(|_| word(self)).collect::<Vec<_>>().join(" ")
        }
    }

    /// Every token and prefix, in both columns, over an index of several segments with rows
    /// deleted and written again, long position lists and pages that end anywhere.
    #[test]
    fn hits_are_those_of_fts5() {
        let mut random = Random(7);
        let mut compared = 0;
        for round in 0..6 {
            let db = Connection::open_in_memory().unwrap();
            crate::ffi::register_fts(&db).unwrap();
            db.execute_batch(
                "CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file, \
                 tokenize='unicode61'); \
                 INSERT INTO chunks_fts(chunks_fts, rank) VALUES ('pgsz', 200), ('automerge', 0)",
            )
            .unwrap();
            if round % 2 == 1 {
                db.execute_batch(
                    "INSERT INTO chunks_fts(chunks_fts, rank) VALUES ('crisismerge', 4)",
                )
                .unwrap();
            }
            let mut segments = 0;
            for _ in 0..12 {
                db.execute_batch("BEGIN").unwrap();
                for _ in 0..random.below(60) {
                    let rowid = random.below(300) as i64;
                    let longest = if random.below(20) == 0 { 900 } else { 12 };
                    let (content, source) = (random.text(longest), random.text(4));
                    db.execute("DELETE FROM chunks_fts WHERE rowid=?", [rowid])
                        .unwrap();
                    if random.below(4) > 0 {
                        db.execute(
                            "INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?, ?, ?)",
                            rusqlite::params![rowid, content, source],
                        )
                        .unwrap();
                    }
                }
                db.execute_batch("COMMIT").unwrap();
                // An index without rows is left to FTS5.
                let Some(index) = Index::open(&db).unwrap() else {
                    continue;
                };
                segments = segments.max(index.segments.len());
                for token in ["a", "ab", "b", "c", "c1", "cache", "검", "검색", "e", "zz"] {
                    for (column, name) in [(0, "content"), (1, "source_file")] {
                        for (prefix, star) in [(true, "*"), (false, "")] {
                            let own = index.hits(&db, token.as_bytes(), prefix, column);
                            let expr = format!("{{{name}}} : ({token}{star})");
                            let want = phrase_hits(&db, &expr).unwrap();
                            assert_eq!(own.unwrap(), Some(want), "{expr}");
                            compared += 1;
                        }
                    }
                }
            }
            assert!(segments > 2);
        }
        assert!(compared > 6 * 10 * 40);
    }

    #[test]
    fn an_index_of_another_version_is_left_to_fts5() {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(
            "CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file); \
             INSERT INTO chunks_fts(chunks_fts, rank) VALUES ('secure-delete', 1); \
             INSERT INTO chunks_fts VALUES ('a', 'b')",
        )
        .unwrap();
        assert!(Index::open(&db).unwrap().is_none());
    }
}
