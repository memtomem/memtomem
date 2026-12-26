//! What a file watcher keeps in the store: the checks it owes for deleted files
//! (`pending_source_checks`) and the edits it could not index yet (`deferred_reindexes`).

use super::holds::rank;
use super::{HoldReason, WriteResult, Writer, now_stamp};
use crate::error::StoreResult;
use crate::open::{Store, connect};
use rusqlite::{OpenFlags, params};
use std::collections::HashSet;
use std::time::Duration;

const CONSOLIDATED_SUFFIX: &str = ".consolidated.md";
const POLICY_ORIGIN: &str = "consolidation_policy";

/// How long journaling a delete waits for the write lock: the caller is delivering file events.
const JOURNAL_WAIT: Duration = Duration::from_millis(50);

impl Store {
    /// `queue_source_check_sync` for several stored keys: hides each that has chunks until its
    /// file has been looked at, on a connection of its own. Returns the keys that were recorded.
    pub fn journal_removed(&self, keys: &[String]) -> WriteResult<Vec<String>> {
        // Without CREATE: a store removed meanwhile is an error, not a new empty one.
        let db = connect(self.path(), OpenFlags::SQLITE_OPEN_READ_WRITE)?;
        db.busy_timeout(JOURNAL_WAIT)?;
        db.execute_batch("PRAGMA synchronous=NORMAL")?;
        let w = Writer {
            db: &db,
            store: self,
        };
        w.require_current_schema()?;
        let mut known = Vec::new();
        for key in keys {
            if w.has_chunks(key)? {
                known.push(key.clone());
            }
        }
        if known.is_empty() {
            return Ok(known);
        }
        let journal = || -> WriteResult<()> {
            db.execute_batch("BEGIN IMMEDIATE")?;
            for key in &known {
                db.execute(
                    "INSERT INTO pending_source_checks(source_file, queued_at) VALUES (?, ?) \
                     ON CONFLICT(source_file) DO UPDATE SET queued_at=excluded.queued_at",
                    params![key, now_stamp()],
                )?;
                w.bump_visibility(key)?;
            }
            Ok(db.execute_batch("COMMIT")?)
        };
        // Closing the connection rolls a failed transaction back.
        journal().map(|()| known)
    }

    fn texts(&self, sql: &str, args: impl rusqlite::Params) -> StoreResult<Vec<String>> {
        self.read(|db| {
            let mut stmt = db.prepare(sql)?;
            let rows = stmt.query_map(args, |r| r.get(0))?;
            Ok(rows.collect::<Result<_, _>>()?)
        })
    }

    /// `get_pending_source_checks`, oldest first.
    pub fn pending_sources(&self) -> StoreResult<Vec<String>> {
        self.texts(
            "SELECT p.source_file FROM pending_source_checks p \
             WHERE EXISTS (SELECT 1 FROM chunks c WHERE c.source_file=p.source_file) \
             ORDER BY p.queued_at, p.source_file",
            [],
        )
    }

    /// `get_held_sources`, oldest first.
    pub fn held_sources(&self) -> StoreResult<Vec<String>> {
        self.texts(
            "SELECT h.source_file FROM held_sources h \
             WHERE EXISTS (SELECT 1 FROM chunks c WHERE c.source_file=h.source_file) \
             ORDER BY h.first_seen_at, h.source_file",
            [],
        )
    }

    /// `get_orphan_candidate_source_files`: every source that stands for a file, and the policy
    /// summaries whose own source is gone.
    pub fn orphan_candidates(&self) -> StoreResult<Vec<String>> {
        self.texts(
            "SELECT DISTINCT c.source_file FROM chunks c \
             WHERE c.origin IS NULL OR c.origin <> ?1 OR NOT EXISTS (\
             SELECT 1 FROM chunks parent WHERE parent.source_file=\
             substr(c.source_file, 1, length(c.source_file) - length(?2)) \
             AND (parent.origin IS NULL OR parent.origin <> ?1)) ORDER BY 1",
            params![POLICY_ORIGIN, CONSOLIDATED_SUFFIX],
        )
    }

    /// The stored sources whose key starts with `prefix`, a directory with its separator.
    pub fn sources_below(&self, prefix: &str) -> StoreResult<Vec<String>> {
        // The first key after every one below the directory, so that the index bounds the scan.
        let mut end = prefix.to_owned();
        if let Some(last) = end.pop() {
            end.push(char::from_u32(last as u32 + 1).unwrap_or(char::MAX));
        }
        self.texts(
            "SELECT DISTINCT source_file FROM chunks \
             WHERE source_file > ?1 AND source_file < ?2 ORDER BY source_file",
            [prefix, &end],
        )
    }

    /// `get_deferred_reindexes`: path and token, oldest first.
    pub fn deferred_edits(&self) -> StoreResult<Vec<(String, String)>> {
        self.read(|db| {
            let mut stmt = db
                .prepare("SELECT path, token FROM deferred_reindexes ORDER BY deferred_at, path")?;
            let rows = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
            Ok(rows.collect::<Result<_, _>>()?)
        })
    }
}

impl Writer<'_> {
    /// `defer_reindexes`: `token` marks the rows of this call.
    pub fn defer_edits(&self, paths: &[&str], token: &str) -> WriteResult<()> {
        let mut stmt = self.db.prepare_cached(
            "INSERT INTO deferred_reindexes (path, token, deferred_at) VALUES (?, ?, ?) \
             ON CONFLICT(path) DO UPDATE SET \
             token=excluded.token, deferred_at=excluded.deferred_at",
        )?;
        let now = now_stamp();
        for path in paths {
            stmt.execute(params![path, token, now])?;
        }
        Ok(())
    }

    /// `clear_deferred_reindexes`: a row recorded again since has another token and stays.
    pub fn clear_deferred(&self, settled: &[(&str, &str)]) -> WriteResult<()> {
        let mut stmt = self
            .db
            .prepare_cached("DELETE FROM deferred_reindexes WHERE path=? AND token=?")?;
        for (path, token) in settled {
            stmt.execute(params![path, token])?;
        }
        Ok(())
    }

    /// `is_source_pending`.
    pub fn has_pending_check(&self, source: &str) -> WriteResult<bool> {
        self.is_pending(source)
    }

    /// `hold_pending_source`: holds a source whose journaled delete is still open. Called inside
    /// the transaction, so a release committed before it is seen.
    pub fn hold_if_pending(&self, source: &str, reason: &HoldReason) -> WriteResult<bool> {
        Ok(self.is_pending(source)? && self.hold(source, reason)?)
    }

    /// `release_source_hold(validated=False)`: the file is there, and nothing is known of its
    /// content. A hold for the content or for what the path names stays.
    pub fn release_present(&self, source: &str) -> WriteResult<bool> {
        if self.held_reason(source)?.is_some_and(|r| rank(&r) > 0) {
            return Ok(false);
        }
        self.clear_visibility(source)
    }

    /// Id, source and `updated_at` of every chunk whose source is not hidden.
    pub fn visible_ages(&self) -> WriteResult<Vec<(String, String, String)>> {
        let sql = format!(
            "SELECT id, source_file, updated_at FROM chunks WHERE {}",
            crate::sql::visible_source("chunks.")
        );
        let mut stmt = self.db.prepare(&sql)?;
        // An unreadable time never counts as old.
        let rows = stmt.query_map([], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2).unwrap_or_default()))
        })?;
        Ok(rows.collect::<Result<_, _>>()?)
    }

    /// The end of `delete_chunks(finalize_emptied=True)`: what goes with the last chunk of a
    /// source. A summary that is hidden for itself stays for recovery.
    pub fn finish_emptied(&self, sources: &HashSet<&str>) -> WriteResult<()> {
        for source in sources {
            if self.has_chunks(source)? {
                continue;
            }
            let summary = format!("{source}{CONSOLIDATED_SUFFIX}");
            if self.hold_snapshot(&summary)?.is_none() {
                let ids: Vec<String> = self
                    .db
                    .prepare_cached("SELECT id FROM chunks WHERE source_file=? AND origin=?")?
                    .query_map(params![summary, POLICY_ORIGIN], |r| r.get(0))?
                    .collect::<Result<_, _>>()?;
                let ids: Vec<&str> = ids.iter().map(String::as_str).collect();
                self.delete_chunks(&ids)?;
            }
            self.db.execute(
                "DELETE FROM _memtomem_meta WHERE key IN (?, ?)",
                [
                    format!("ai_summary:{source}"),
                    format!("chunk_descriptions:ai_summary:{source}"),
                ],
            )?;
            self.clear_visibility(source)?;
        }
        Ok(())
    }
}
