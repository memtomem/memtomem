//! The health watchdog and the scheduled jobs that ride on it (`server/health_watchdog.py`,
//! `server/health_checks.py`, `scheduler/jobs.py`).

use crate::cron::Cron;
use crate::probe::Prober;
use crate::{Live, Shared, lock};
use mm_core::isotime::{now_us, parse_iso, utc_isoformat_seconds};
use mm_core::project_context::{Lookup, resolve_project_context_from_dirs};
use mm_core::py;
use mm_core::pyjson::{self, Val};
use mm_index::engine::roots::retains;
use mm_store::rusqlite::{OptionalExtension, Row, params, params_from_iter};
use mm_store::write::{HoldReason, WriteError, utc_stamp};
use mm_store::{StoreError, StoreResult, sql};
use std::collections::{BTreeMap, HashSet};
use std::time::{Duration, Instant};

const CHECK_TIMEOUT: Duration = Duration::from_secs(30);
const RECHECK_DELAY: Duration = Duration::from_millis(500);
const TICK: Duration = Duration::from_secs(10);
const WAL_CRITICAL: i64 = 50 * 1024 * 1024;
const WAL_WARNING: i64 = 20 * 1024 * 1024;
const SESSION_AGE_DAYS: i64 = 90;
const TRIMMED_CACHE: usize = 30;
const DAY_US: i64 = 86_400_000_000;

struct Snapshot {
    tier: &'static str,
    name: &'static str,
    value: Vec<(String, Val)>,
    status: &'static str,
}

fn dict<const N: usize>(items: [(&str, Val); N]) -> Vec<(String, Val)> {
    items.into_iter().map(|(k, v)| (k.to_owned(), v)).collect()
}

fn int(n: i64) -> Val {
    Val::Int(n.into())
}

fn count(n: usize) -> Val {
    Val::Int(n as i128)
}

/// `round(part / whole * 100, 1)`.
fn percent(part: i64, whole: i64) -> f64 {
    py::round(part as f64 / whole as f64 * 100.0, 1)
}

fn level(value: f64, critical: f64, warning: f64) -> &'static str {
    if value > critical {
        "critical"
    } else if value > warning {
        "warning"
    } else {
        "ok"
    }
}

/// What a scan of the stored sources found.
struct Orphans {
    total: usize,
    missing: Vec<String>,
    unavailable: Vec<String>,
}

#[derive(Clone, Copy, PartialEq)]
enum State {
    Present,
    Missing,
    Unavailable,
}

fn state(path: &str) -> State {
    use std::io::ErrorKind::{NotADirectory, NotFound};
    match std::fs::metadata(path) {
        Ok(_) => State::Present,
        Err(e) if matches!(e.kind(), NotFound | NotADirectory) => State::Missing,
        Err(_) => State::Unavailable,
    }
}

struct Schedule {
    id: String,
    cron: String,
    kind: String,
    params: String,
    created_at: String,
    last_run_at: Option<String>,
}

/// How a job ended, as `schedule_mark_run` records it.
enum Ran {
    Result(Vec<(String, Val)>),
    Timeout,
    Failed(String),
}

pub(crate) struct Upkeep<'s> {
    shared: &'s Shared,
    prober: Prober,
}

/// Runs until the watcher stops. Returns at once when the watchdog is off.
pub(crate) fn run(shared: &Shared) {
    let live = shared.live();
    let health = &live.config.health_watchdog;
    if !health.enabled {
        return;
    }
    let up = Upkeep {
        shared,
        prober: Prober::new(2),
    };
    if let Err(e) = up.create_table() {
        return shared.log(&format!("health watchdog could not start: {e}"));
    }
    let seconds = |s: f64| Duration::try_from_secs_f64(s).unwrap_or(Duration::ZERO);
    let every = [
        seconds(health.heartbeat_interval_seconds),
        seconds(health.diagnostic_interval_seconds),
        seconds(health.deep_interval_seconds),
    ];
    let mut last: [Option<Instant>; 3] = [None; 3];
    loop {
        for tier in 0..3 {
            let now = Instant::now();
            if last[tier].is_none_or(|t| now - t >= every[tier]) {
                up.tier(tier);
                last[tier] = Some(now);
            }
        }
        up.dispatch();
        if shared.wake.stopped_within(every[0].min(TICK)) {
            return;
        }
    }
}

impl Upkeep<'_> {
    fn tier(&self, tier: usize) {
        let live = self.shared.live();
        match tier {
            0 => {
                self.check(Ok(self.connectivity()));
                self.check(Ok(self.cache()));
            }
            1 => {
                self.check(self.orphan_count(&live));
                self.check(self.dead_memories());
                self.check(self.wal());
            }
            _ => {
                self.check(self.report(&live));
                self.check(self.fragmentation());
                self.check(self.trend());
                if let Err(e) = self.clean_sessions() {
                    self.shared.log(&format!("session cleanup failed: {e}"));
                }
            }
        }
    }

    fn create_table(&self) -> StoreResult<()> {
        self.shared.parts.store.write(|db| {
            Ok(db.execute_batch(
                "CREATE TABLE IF NOT EXISTS health_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tier TEXT NOT NULL,
                check_name TEXT NOT NULL,
                value_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ok',
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_health_snap_name \
                 ON health_snapshots(check_name, created_at)",
            )?)
        })
    }

    /// Records a check and acts on it (`_run_check`).
    fn check(&self, done: Result<Snapshot, String>) {
        let snapshot = match done {
            Ok(snapshot) => snapshot,
            Err(e) => return self.shared.log(&format!("health check failed: {e}")),
        };
        let live = self.shared.live();
        let health = &live.config.health_watchdog;
        let value = pyjson::dumps(&Val::Dict(snapshot.value.clone()), None, true);
        let recorded = self.shared.parts.store.write(|db| {
            db.execute(
                "INSERT INTO health_snapshots (tier, check_name, value_json, status, created_at) \
                 VALUES (?, ?, ?, ?, ?)",
                params![
                    snapshot.tier,
                    snapshot.name,
                    value,
                    snapshot.status,
                    now_us() as f64 / 1e6
                ],
            )?;
            let kept: i64 =
                db.query_row("SELECT COUNT(*) FROM health_snapshots", [], |r| r.get(0))?;
            if kept > health.max_snapshots {
                db.execute(
                    "DELETE FROM health_snapshots WHERE id IN \
                     (SELECT id FROM health_snapshots ORDER BY created_at ASC LIMIT ?)",
                    [kept - health.max_snapshots],
                )?;
            }
            Ok(())
        });
        if let Err(e) = recorded {
            return self.shared.log(&format!("health check not recorded: {e}"));
        }
        if snapshot.status == "critical" {
            self.shared
                .log(&format!("health check critical: {} {value}", snapshot.name));
        }
        if !health.auto_maintenance {
            return;
        }
        match (snapshot.name, snapshot.status) {
            ("orphan_count", "critical") => {
                let orphaned = pyjson::get(&snapshot.value, "orphaned").and_then(Val::as_number);
                if orphaned.unwrap_or(0.0) >= health.orphan_cleanup_threshold as f64
                    && let Err(e) = self.hold_orphans(CHECK_TIMEOUT)
                {
                    self.shared
                        .log(&format!("could not hide the missing sources: {e}"));
                }
            }
            // The check itself has just made the checkpoint that Python repeats here.
            ("wal_status", "critical") => {}
            ("search_cache_size", "warning") => self.shared.parts.cache.trim(TRIMMED_CACHE),
            _ => {}
        }
    }

    fn connectivity(&self) -> Snapshot {
        let found = self.shared.parts.store.read(|db| {
            // The check compares the keyword index with the structure this connection last read,
            // which another connection may have changed. A query reads it again, and the
            // transaction keeps both on one state of the store.
            let txn = db.unchecked_transaction()?;
            txn.prepare("SELECT 1 FROM chunks_fts WHERE chunks_fts MATCH 'a' LIMIT 1")?
                .exists([])?;
            Ok(txn.query_row("PRAGMA quick_check(1)", [], |r| r.get::<_, String>(0))?)
        });
        let (value, status) = match found {
            Ok(text) => {
                let status = if text == "ok" { "ok" } else { "critical" };
                (dict([("result", Val::Str(text))]), status)
            }
            Err(e) => (dict([("error", Val::Str(e.to_string()))]), "critical"),
        };
        Snapshot {
            tier: "heartbeat",
            name: "sqlite_connectivity",
            value,
            status,
        }
    }

    fn cache(&self) -> Snapshot {
        let size = self.shared.parts.cache.len();
        Snapshot {
            tier: "heartbeat",
            name: "search_cache_size",
            value: dict([("size", count(size))]),
            status: if size > 40 { "warning" } else { "ok" },
        }
    }

    /// The states of these paths, unless a mount hangs.
    fn probe(&self, paths: Vec<String>, wait: Duration) -> Option<Vec<(String, State)>> {
        self.prober.run("", wait, move || {
            let look = |p: String| {
                let found = state(&p);
                (p, found)
            };
            paths.into_iter().map(look).collect()
        })
    }

    fn retained(&self, live: &Live, key: &str) -> bool {
        let retain = &live.config.indexing.retain_missing_dirs;
        !retain.is_empty()
            && retains(&self.shared.parts.env, key, retain, &live.roots).unwrap_or(false)
    }

    fn orphan_count(&self, live: &Live) -> Result<Snapshot, String> {
        let text = |e: StoreError| e.to_string();
        let store = &self.shared.parts.store;
        let sources = store.orphan_candidates().map_err(text)?;
        let mut hidden: HashSet<String> = store.held_sources().map_err(text)?.into_iter().collect();
        hidden.extend(store.pending_sources().map_err(text)?);
        let total = sources.len();
        let shown: Vec<String> = sources
            .into_iter()
            .filter(|s| !hidden.contains(s))
            .collect();
        let held = total - shown.len();
        let states = self
            .probe(shown, CHECK_TIMEOUT)
            .ok_or("check_orphan_count timed out")?;
        let orphaned = states
            .iter()
            .filter(|(key, state)| match state {
                State::Present => false,
                State::Missing => !self.retained(live, key),
                State::Unavailable => true,
            })
            .count();
        Ok(Snapshot {
            tier: "diagnostic",
            name: "orphan_count",
            value: dict([
                ("orphaned", count(orphaned)),
                ("held", count(held)),
                ("total_sources", count(total)),
            ]),
            status: match orphaned {
                0 => "ok",
                1..10 => "warning",
                _ => "critical",
            },
        })
    }

    fn numbers(&self, sql: &str) -> Result<(i64, i64), String> {
        let pair = |r: &Row| {
            Ok((
                r.get::<_, Option<i64>>(0)?.unwrap_or(0),
                r.get::<_, Option<i64>>(1)?.unwrap_or(0),
            ))
        };
        let read = self
            .shared
            .parts
            .store
            .read(|db| Ok(db.query_row(sql, [], pair)?));
        read.map_err(|e| e.to_string())
    }

    fn dead_memories(&self) -> Result<Snapshot, String> {
        let (total, dead) = self.numbers(
            "SELECT COUNT(*), SUM(CASE WHEN access_count = 0 THEN 1 ELSE 0 END) FROM chunks",
        )?;
        let pct = if total > 0 { percent(dead, total) } else { 0.0 };
        Ok(Snapshot {
            tier: "diagnostic",
            name: "dead_memory_pct",
            value: dict([
                ("dead", int(dead)),
                ("total", int(total)),
                ("pct", Val::Float(pct)),
            ]),
            status: level(pct, 80.0, 50.0),
        })
    }

    fn wal(&self) -> Result<Snapshot, String> {
        let read = self.shared.parts.store.write(|db| {
            let (log, done): (i64, i64) =
                db.query_row("PRAGMA wal_checkpoint(PASSIVE)", [], |r| {
                    Ok((r.get(1)?, r.get(2)?))
                })?;
            let page: i64 = db.query_row("PRAGMA page_size", [], |r| r.get(0))?;
            Ok((log, done, log * page))
        });
        let (log, done, bytes) = read.map_err(|e| e.to_string())?;
        Ok(Snapshot {
            tier: "diagnostic",
            name: "wal_status",
            value: dict([
                ("log_pages", int(log)),
                ("checkpointed", int(done)),
                (
                    "wal_mb",
                    Val::Float(py::round(bytes as f64 / 1024.0 / 1024.0, 2)),
                ),
            ]),
            status: if bytes > WAL_CRITICAL {
                "critical"
            } else if bytes > WAL_WARNING {
                "warning"
            } else {
                "ok"
            },
        })
    }

    /// The parts of `get_health_report` that the snapshot keeps.
    fn report(&self, live: &Live) -> Result<Snapshot, String> {
        let dirs = &live.config.indexing.project_memory_dirs;
        let root =
            resolve_project_context_from_dirs(&self.shared.parts.env, dirs, Lookup::default())
                .map_err(|e| e.to_string())?
                .map(|p| p.to_string_lossy().into_owned());
        let scope = sql::scope_context(None, root.as_deref(), "");
        let visible = format!("{} AND {}", sql::visible_source("chunks."), scope.sql);
        let counts = format!(
            "SELECT COUNT(*), SUM(CASE WHEN access_count > 0 THEN 1 ELSE 0 END), \
             SUM(CASE WHEN tags != '[]' AND tags != '' THEN 1 ELSE 0 END) \
             FROM chunks WHERE {visible}"
        );
        let relations = format!(
            "WITH visible AS MATERIALIZED (SELECT id FROM chunks WHERE {visible}) \
             SELECT COUNT(*) FROM chunk_relations r JOIN visible s ON s.id = r.source_id \
             JOIN visible t ON t.id = r.target_id"
        );
        let read = self.shared.parts.store.read(|db| {
            let (total, accessed, tagged) =
                db.query_row(&counts, params_from_iter(&scope.params), |r| {
                    let n = |i| r.get::<_, Option<i64>>(i).map(Option::unwrap_or_default);
                    Ok((n(0)?, n(1)?, n(2)?))
                })?;
            let related: i64 =
                db.query_row(&relations, params_from_iter(&scope.params), |r| r.get(0))?;
            Ok((total, accessed, tagged, related))
        });
        let (total, accessed, tagged, related) = read.map_err(|e| e.to_string())?;
        // An empty store reports the integer 0.
        let pct = |part: i64| match total {
            0 => int(0),
            _ => Val::Float(percent(part, total)),
        };
        let dead = pct(total - accessed);
        let status = level(dead.as_number().unwrap_or(0.0), 80.0, 50.0);
        Ok(Snapshot {
            tier: "deep",
            name: "full_health_report",
            value: dict([
                ("total_chunks", int(total)),
                ("dead_memories_pct", dead),
                ("access_coverage_pct", pct(accessed)),
                ("tag_coverage_pct", pct(tagged)),
                ("active_sessions", Val::None),
                ("cross_references", int(related)),
            ]),
            status,
        })
    }

    fn fragmentation(&self) -> Result<Snapshot, String> {
        let read = self.shared.parts.store.read(|db| {
            let n = |name: &str| db.query_row(&format!("PRAGMA {name}"), [], |r| r.get(0));
            Ok((n("page_count")?, n("freelist_count")?, n("page_size")?))
        });
        let (pages, free, size): (i64, i64, i64) = read.map_err(|e| e.to_string())?;
        let pct = if pages > 0 { percent(free, pages) } else { 0.0 };
        let mb = py::round((pages * size) as f64 / 1024.0 / 1024.0, 2);
        Ok(Snapshot {
            tier: "deep",
            name: "db_fragmentation",
            value: dict([
                ("page_count", int(pages)),
                ("freelist", int(free)),
                ("frag_pct", Val::Float(pct)),
                ("db_mb", Val::Float(mb)),
            ]),
            status: if pct > 20.0 { "warning" } else { "ok" },
        })
    }

    /// The share of never used chunks against that of a day ago.
    fn trend(&self) -> Result<Snapshot, String> {
        let snapshot = |value, status| Snapshot {
            tier: "deep",
            name: "trend_comparison",
            value,
            status,
        };
        let one = |sql: &str, since: f64| {
            let store = &self.shared.parts.store;
            let read = store.read(|db| {
                Ok(db
                    .query_row(sql, [since], |r| r.get::<_, String>(0))
                    .optional()?)
            });
            read.map_err(|e| e.to_string())
        };
        let pct = |text: &str| {
            pyjson::loads(text)
                .ok()
                .and_then(|v| pyjson::get(v.as_dict()?, "pct").cloned())
                .unwrap_or(int(0))
        };
        let from = "SELECT value_json FROM health_snapshots WHERE check_name = 'dead_memory_pct' \
                    AND created_at >= ? ORDER BY created_at";
        let day_ago = now_us() as f64 / 1e6 - 86_400.0;
        let Some(baseline) = one(&format!("{from} ASC LIMIT 1"), day_ago)? else {
            let note = Val::Str("no_baseline_yet".into());
            return Ok(snapshot(dict([("note", note)]), "ok"));
        };
        let baseline = pct(&baseline);
        let current = one(&format!("{from} DESC LIMIT 1"), 0.0)?.map_or(int(0), |t| pct(&t));
        let number = |v: &Val| v.as_number().unwrap_or(0.0);
        let delta = py::round(number(&current) - number(&baseline), 1);
        let status = if delta > 10.0 { "warning" } else { "ok" };
        Ok(snapshot(
            dict([
                ("baseline_pct", baseline),
                ("current_pct", current),
                ("delta", Val::Float(delta)),
            ]),
            status,
        ))
    }

    fn clean_sessions(&self) -> StoreResult<()> {
        let cutoff = (now_us() - SESSION_AGE_DAYS * DAY_US).div_euclid(1_000_000);
        self.shared.parts.store.write(|db| {
            db.execute(
                "DELETE FROM sessions WHERE ended_at IS NOT NULL AND ended_at < ?",
                [utc_isoformat_seconds(cutoff)],
            )?;
            Ok(())
        })
    }

    /// `scan_orphans`: a file counts as missing when two looks do not find it. `None` when the
    /// looks take longer than `wait`.
    fn scan_orphans(&self, wait: Duration) -> Result<Option<Orphans>, String> {
        let until = Instant::now() + wait;
        let sources = self
            .shared
            .parts
            .store
            .orphan_candidates()
            .map_err(|e| e.to_string())?;
        let mut found = Orphans {
            total: sources.len(),
            missing: Vec::new(),
            unavailable: Vec::new(),
        };
        let Some(first) = self.probe(sources, wait) else {
            return Ok(None);
        };
        let suspects: Vec<String> = first
            .into_iter()
            .filter(|(_, s)| *s != State::Present)
            .map(|(p, _)| p)
            .collect();
        if suspects.is_empty() {
            return Ok(Some(found));
        }
        if self.shared.wake.stopped_within(RECHECK_DELAY) {
            return Err("the server is stopping".into());
        }
        let left = until.saturating_duration_since(Instant::now());
        let Some(second) = self.probe(suspects, left) else {
            return Ok(None);
        };
        for (path, state) in second {
            match state {
                State::Present => {}
                State::Missing => found.missing.push(path),
                State::Unavailable => found.unavailable.push(path),
            }
        }
        Ok(Some(found))
    }

    /// `scan_orphans` and `hold_orphans`: hides what is gone, shows what a retain directory
    /// keeps, and deletes nothing.
    fn hold_orphans(&self, wait: Duration) -> Result<Option<Vec<(String, Val)>>, String> {
        let Some(found) = self.scan_orphans(wait)? else {
            return Ok(None);
        };
        let live = self.shared.live();
        let linked = |key: &str| {
            std::fs::symlink_metadata(key).is_ok_and(|m| m.is_symlink())
                && mm_core::paths::fold_path_form(key) == key
        };
        let (kept, missing): (Vec<&String>, Vec<&String>) = found
            .missing
            .iter()
            .partition(|key| self.retained(&live, key) && !linked(key));
        let mut changed = false;
        if !kept.is_empty() || !missing.is_empty() || !found.unavailable.is_empty() {
            self.shared
                .parts
                .store
                .transaction(|w| {
                    for key in &kept {
                        changed |= w.release_absence_hold(key)?;
                    }
                    for key in &missing {
                        changed |= w.hold(key, &HoldReason::ScanMissing)?;
                    }
                    for key in &found.unavailable {
                        changed |= w.hold(key, &HoldReason::ScanUnavailable)?;
                    }
                    Ok(())
                })
                .map_err(|e: WriteError| e.to_string())?;
        }
        if changed {
            self.shared.parts.cache.clear();
        }
        Ok(Some(dict([
            ("sources_checked", count(found.total)),
            ("orphan_files", count(missing.len())),
            (
                "held_sources",
                count(missing.len() + found.unavailable.len()),
            ),
            ("archived_sources", count(kept.len())),
            ("chunks_deleted", int(0)),
        ])))
    }

    /// `_dispatch_schedules`. A schedule this server cannot run is never claimed, so that a
    /// Python server on the same store still can.
    fn dispatch(&self) {
        let live = self.shared.live();
        if !live.config.scheduler.enabled {
            return;
        }
        let rows = self.shared.parts.store.read(|db| {
            let mut stmt = db.prepare(
                "SELECT id, cron_expr, job_kind, params_json, created_at, last_run_at \
                 FROM schedules WHERE enabled=1",
            )?;
            let rows = stmt.query_map([], |r| {
                let label = r.get::<_, String>(0).unwrap_or_else(|_| "?".into());
                let read = || {
                    Ok::<_, mm_store::rusqlite::Error>(Schedule {
                        id: r.get(0)?,
                        cron: r.get(1)?,
                        kind: r.get(2)?,
                        params: r.get(3)?,
                        created_at: r.get(4)?,
                        last_run_at: r.get(5)?,
                    })
                };
                Ok((label, read().ok()))
            })?;
            Ok(rows.collect::<Result<Vec<_>, _>>()?)
        });
        let rows = match rows {
            Ok(rows) => rows,
            Err(e) => {
                return self
                    .shared
                    .log(&format!("could not read the schedules: {e}"));
            }
        };
        let mut refused = BTreeMap::new();
        for (label, row) in rows {
            let done = row
                .ok_or_else(|| "a value that cannot be read".to_owned())
                .and_then(|s| self.run_if_due(&live, &s));
            if let Err(why) = done {
                refused.insert(label, why);
            }
            if self.shared.stopping() {
                break;
            }
        }
        lock(&self.shared.report).refused_schedules = refused;
    }

    /// `Err` is why only the Python server can run the schedule.
    fn run_if_due(&self, live: &Live, s: &Schedule) -> Result<(), String> {
        let job = Job::of(s)?;
        let cron = Cron::parse(&s.cron)
            .ok_or_else(|| format!("the cron expression {}", py::repr_str(&s.cron)))?;
        let base = s.last_run_at.as_ref().unwrap_or(&s.created_at);
        // Python skips a row whose time it cannot read, and so does this.
        let Some(base) = parse_iso(base) else {
            return Ok(());
        };
        if cron.next(base.utc_us).is_none_or(|slot| slot > now_us()) {
            return Ok(());
        }
        // Claimed before any work: another server that read the same row loses, and a run cut
        // short is not repeated.
        let claimed = self.shared.parts.store.write(|db| {
            Ok(db.execute(
                "UPDATE schedules SET last_run_at=?, last_run_status='running', \
                 last_run_error=NULL, last_run_result=NULL WHERE id=? AND last_run_at IS ?",
                params![utc_stamp(now_us()), s.id, s.last_run_at],
            )? == 1)
        });
        match claimed {
            Ok(true) => {}
            Ok(false) => return Ok(()),
            Err(e) => {
                self.shared
                    .log(&format!("could not claim schedule {}: {e}", s.id));
                return Ok(());
            }
        }
        let timeout = live.config.scheduler.runner_timeout_seconds;
        let wait = Duration::try_from_secs_f64(timeout).unwrap_or(Duration::ZERO);
        let stamp = utc_stamp(now_us());
        let (status, error, result) = match self.run_job(job, wait) {
            Ran::Result(result) => {
                let run = dict([
                    ("run_at", Val::Str(stamp.clone())),
                    ("result", Val::Dict(result)),
                ]);
                ("ok", None, Some(pyjson::dumps(&Val::Dict(run), None, true)))
            }
            Ran::Timeout => {
                let limit = py::repr_float(timeout);
                ("timeout", Some(format!("exceeded {limit}s")), None)
            }
            Ran::Failed(e) => ("error", Some(e), None),
        };
        let marked = self.shared.parts.store.write(|db| {
            Ok(db.execute(
                "UPDATE schedules SET last_run_at=?, last_run_status=?, last_run_error=?, \
                 last_run_result=? WHERE id=?",
                params![stamp, status, error, result, s.id],
            )?)
        });
        if let Err(e) = marked {
            self.shared
                .log(&format!("could not record schedule {}: {e}", s.id));
        }
        Ok(())
    }

    fn run_job(&self, job: Job, wait: Duration) -> Ran {
        let done = match job {
            Job::Compaction => match self.hold_orphans(wait) {
                Ok(None) => return Ran::Timeout,
                Ok(Some(result)) => Ok(result),
                Err(e) => Err(e),
            },
            Job::DeadLinks => self
                .shared
                .parts
                .store
                .write(|db| Ok(db.execute("DELETE FROM chunk_links WHERE source_id IS NULL", [])?))
                .map(|n| dict([("dead_links_deleted", count(n))]))
                .map_err(|e| e.to_string()),
            Job::Decay { days, filter } => self.expire(days, filter.as_deref()),
            Job::Unknown(kind) => Err(format!("unknown job_kind: {kind}")),
        };
        done.map_or_else(Ran::Failed, Ran::Result)
    }

    /// `expire_chunks`: deletes the visible chunks not updated for this long.
    fn expire(&self, days: f64, filter: Option<&str>) -> Result<Vec<(String, Val)>, String> {
        let now = now_us();
        let cutoff = days * 86_400.0;
        let slashed = |s: &str| s.replace('\\', "/");
        let filter = filter.filter(|f| !f.is_empty()).map(slashed);
        let done = self.shared.parts.store.transaction(|w| {
            let rows = w.visible_ages()?;
            let named = |source: &str| filter.as_ref().is_none_or(|f| slashed(source).contains(f));
            let rows: Vec<_> = rows.into_iter().filter(|(_, s, _)| named(s)).collect();
            let old = |updated: &str| {
                parse_iso(updated).is_some_and(|t| (now - t.utc_us) as f64 / 1e6 >= cutoff)
            };
            let (mut ids, mut sources) = (Vec::new(), HashSet::new());
            for (id, source, updated) in &rows {
                if old(updated) {
                    ids.push(id.as_str());
                    sources.insert(source.as_str());
                }
            }
            let deleted = w.delete_chunks(&ids)?;
            w.finish_emptied(&sources)?;
            Ok::<_, WriteError>((rows.len(), ids.len(), deleted))
        });
        let (total, expired, deleted) = done.map_err(|e| e.to_string())?;
        if deleted > 0 {
            self.shared.parts.cache.clear();
        }
        Ok(dict([
            ("total_chunks", count(total)),
            ("expired_chunks", count(expired)),
            ("deleted_chunks", count(deleted)),
        ]))
    }
}

enum Job {
    Compaction,
    DeadLinks,
    Decay { days: f64, filter: Option<String> },
    Unknown(String),
}

impl Job {
    /// `Err` for a job, or for parameters, that only Python judges.
    fn of(s: &Schedule) -> Result<Self, String> {
        let params = || {
            let read = pyjson::loads(&s.params).ok();
            read.and_then(|v| v.as_dict().map(<[_]>::to_vec))
                .ok_or_else(|| "its parameters".to_owned())
        };
        match s.kind.as_str() {
            "compaction" => params().map(|_| Self::Compaction),
            "dead_chunk_link_cleanup" => params().map(|_| Self::DeadLinks),
            "importance_decay" => {
                let params = params()?;
                let days = match pyjson::get(&params, "max_age_days") {
                    None => 90.0,
                    Some(v @ (Val::Int(_) | Val::Float(_))) => {
                        let days = v.as_number().filter(|d| *d > 0.0 && d.is_finite());
                        days.ok_or("its parameters")?
                    }
                    Some(_) => return Err("its parameters".into()),
                };
                let filter = match pyjson::get(&params, "source_filter") {
                    None | Some(Val::None) => None,
                    Some(Val::Str(text)) => Some(text.clone()),
                    Some(_) => return Err("its parameters".into()),
                };
                Ok(Self::Decay { days, filter })
            }
            "dedup_scan" => Err("the job dedup_scan".into()),
            other => Ok(Self::Unknown(other.to_owned())),
        }
    }
}
