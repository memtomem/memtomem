//! `storage/sqlite_source_holds_ops.py`: hiding a source's chunks without deleting them.
//!
//! Every method takes the stored key as given. Resolving it again could name a link's target.

use super::{WriteResult, Writer, now_stamp};
use rusqlite::{Connection, OptionalExtension, params};

/// Why a source is held (`storage/source_holds.py`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HoldReason {
    RedactionBlocked,
    Relinked,
    ScopeLost,
    Missing,
    /// A watched file whose delete or edit no index pass has settled.
    WatchUnresolved,
    /// Deleted under a root that is no longer configured.
    WatchRootRemoved,
    /// Found missing, or out of reach, by a scan of the stored sources.
    ScanMissing,
    ScanUnavailable,
    /// `stat_error:<errno>` or `read_error:<errno>`.
    Unreadable(String),
}

impl HoldReason {
    pub fn as_str(&self) -> &str {
        match self {
            Self::RedactionBlocked => "redaction_blocked",
            Self::Relinked => "source_relinked",
            Self::ScopeLost => "scope_lost",
            Self::Missing => "source_missing",
            Self::ScanMissing => "scan_missing",
            Self::ScanUnavailable => "scan_unavailable",
            Self::WatchUnresolved => "watch_reindex_unresolved",
            Self::WatchRootRemoved => "watch_root_removed",
            Self::Unreadable(reason) => reason,
        }
    }
}

/// `_hold_rank`: a hold keeps its reason against a lower one.
pub(super) fn rank(reason: &str) -> u8 {
    match reason {
        "redaction_blocked" => 2,
        "source_relinked" | "scope_lost" => 1,
        _ => 0,
    }
}

/// `_bump_source_visibility`.
pub(crate) fn bump_visibility(db: &Connection, source: &str) -> rusqlite::Result<()> {
    db.execute(
        "INSERT INTO _memtomem_meta(key, value) VALUES ('source_visibility_epoch', '1') \
         ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1",
        [],
    )?;
    db.execute(
        "INSERT INTO source_visibility_generations(source_file, generation) VALUES (?, 1) \
         ON CONFLICT(source_file) DO UPDATE SET generation=generation+1",
        [source],
    )?;
    Ok(())
}

impl Writer<'_> {
    pub(super) fn bump_visibility(&self, source: &str) -> WriteResult<()> {
        Ok(bump_visibility(self.db, source)?)
    }

    pub(super) fn clear_visibility(&self, source: &str) -> WriteResult<bool> {
        let held = self
            .db
            .execute("DELETE FROM held_sources WHERE source_file=?", [source])?;
        let pending = self.db.execute(
            "DELETE FROM pending_source_checks WHERE source_file=?",
            [source],
        )?;
        let changed = held + pending > 0;
        if changed {
            self.bump_visibility(source)?;
        }
        Ok(changed)
    }

    pub(super) fn held_reason(&self, source: &str) -> WriteResult<Option<String>> {
        Ok(self
            .db
            .prepare_cached("SELECT reason FROM held_sources WHERE source_file=?")?
            .query_row([source], |r| r.get(0))
            .optional()?)
    }

    pub(super) fn is_pending(&self, source: &str) -> WriteResult<bool> {
        Ok(self
            .db
            .prepare_cached(
                "SELECT EXISTS (SELECT 1 FROM pending_source_checks WHERE source_file=?)",
            )?
            .query_row([source], |r| r.get(0))?)
    }

    /// `hold_source`: whether anything changed. A source without chunks gets no hold.
    pub fn hold(&self, source: &str, reason: &HoldReason) -> WriteResult<bool> {
        let reason = reason.as_str();
        let now = now_stamp();
        if let Some(current) = self.held_reason(source)?
            && (current == reason || rank(&current) > rank(reason))
            && !self.is_pending(source)?
        {
            return Ok(false);
        }
        if !self.has_chunks(source)? {
            return self.clear_visibility(source);
        }
        let inserted = self.db.execute(
            "INSERT OR IGNORE INTO held_sources \
             (source_file, first_seen_at, last_checked_at, reason) VALUES (?, ?, ?, ?)",
            params![source, now, now, reason],
        )? > 0;
        let mut raised = false;
        if !inserted
            && let Some(current) = self.held_reason(source)?
            && current != reason
            && rank(&current) <= rank(reason)
        {
            self.db.execute(
                "UPDATE held_sources SET last_checked_at=?, reason=? WHERE source_file=?",
                params![now, reason, source],
            )?;
            raised = rank(reason) > 0;
        }
        let pending = self.db.execute(
            "DELETE FROM pending_source_checks WHERE source_file=?",
            [source],
        )? > 0;
        let changed = inserted || pending || raised;
        if changed {
            self.bump_visibility(source)?;
        }
        Ok(changed)
    }

    /// `source_hold_snapshot`: the visibility generation of a source that is hidden now.
    pub fn hold_snapshot(&self, source: &str) -> WriteResult<Option<i64>> {
        Ok(self
            .db
            .prepare_cached(
                "SELECT COALESCE((SELECT generation FROM source_visibility_generations \
                 WHERE source_file=?1), 0) \
                 WHERE EXISTS (SELECT 1 FROM held_sources WHERE source_file=?1) \
                 OR EXISTS (SELECT 1 FROM pending_source_checks WHERE source_file=?1)",
            )?
            .query_row([source], |r| r.get(0))
            .optional()?)
    }

    /// `release_source_hold` after a clean index pass, unless a newer hold arrived meanwhile.
    pub fn release_hold(&self, source: &str, expected_generation: i64) -> WriteResult<bool> {
        let generation: Option<i64> = self
            .db
            .query_row(
                "SELECT generation FROM source_visibility_generations WHERE source_file=?",
                [source],
                |r| r.get(0),
            )
            .optional()?;
        if generation.unwrap_or(0) != expected_generation {
            return Ok(false);
        }
        self.clear_visibility(source)
    }

    /// `release_absence_hold`: shows a retained source hidden only for being gone.
    pub fn release_absence_hold(&self, source: &str) -> WriteResult<bool> {
        let held = self.db.execute(
            "DELETE FROM held_sources WHERE source_file=? \
             AND reason IN ('scan_missing', 'source_missing')",
            [source],
        )?;
        let mut pending = 0;
        if self.held_reason(source)?.is_none() {
            pending = self.db.execute(
                "DELETE FROM pending_source_checks WHERE source_file=?",
                [source],
            )?;
        }
        let changed = held + pending > 0;
        if changed {
            self.bump_visibility(source)?;
        }
        Ok(changed)
    }
}
