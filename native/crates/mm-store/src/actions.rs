//! The small tables behind the `mem_do` actions: search history and its judgments
//! (`mixins/history.py`), relations (`mixins/relations.py`) and what a namespace is called
//! (`sqlite_namespace.py`).

use crate::row::project_boundary_key;
use crate::sql;
use crate::write::{WriteError, WriteResult, utc_stamp};
use crate::{Store, StoreResult};
use mm_core::isotime::{now_unix, now_us, parse_iso, utc_isoformat_seconds};
use mm_core::pyjson::{self, JsonError, Val};
use mm_core::sources::escape_like;
use rusqlite::types::Value;
use rusqlite::{Connection, OptionalExtension, params};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PastSearch {
    pub query: String,
    pub created_at: String,
    pub run_id: Option<String>,
    pub results: usize,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Judgment {
    pub chunk_id: String,
    pub judgment: String,
    pub created_at: String,
    pub updated_at: String,
}

/// What became of a judgment.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Judged {
    Created(Judgment),
    Unchanged(Judgment),
    Replaced(Judgment),
    /// No run of this id is the caller's.
    NoRun,
    /// The run did not return the chunk.
    NotInRun,
    /// The chunk was judged otherwise, and the caller did not ask to replace that.
    Conflict(String),
}

/// `json.loads(raw) if raw else []`. A damaged value ends the call, as in Python.
fn loaded(raw: Option<String>) -> WriteResult<Val> {
    let Some(raw) = raw.filter(|raw| !raw.is_empty()) else {
        return Ok(Val::List(Vec::new()));
    };
    pyjson::loads_replacing(&raw).map_or_else(
        |e| match e {
            JsonError::Decode(text) => Err(WriteError::Raised("ValueError", text)),
            JsonError::Unsupported(why) => Err(WriteError::NeedsPython(why.into())),
        },
        |(value, _)| Ok(value),
    )
}

/// `len(value)`.
fn len(value: &Val) -> WriteResult<usize> {
    match value {
        Val::List(items) => Ok(items.len()),
        Val::Dict(items) => Ok(items.len()),
        Val::Str(text) => Ok(text.chars().count()),
        other => {
            let text = format!("object of type '{}' has no len()", other.type_name());
            Err(WriteError::Raised("TypeError", text))
        }
    }
}

/// Whether a result snapshot lists the chunk.
fn lists(snapshot: &Val, chunk: &str) -> WriteResult<bool> {
    let not_an_entry = |kind: &str| {
        let text = format!("'{kind}' object has no attribute 'get'");
        Err(WriteError::Raised("AttributeError", text))
    };
    let entries = match snapshot {
        Val::List(entries) => entries,
        Val::Str(text) if text.is_empty() => return Ok(false),
        Val::Dict(items) if items.is_empty() => return Ok(false),
        Val::Str(_) | Val::Dict(_) => return not_an_entry("str"),
        other => {
            let text = format!("'{}' object is not iterable", other.type_name());
            return Err(WriteError::Raised("TypeError", text));
        }
    };
    let mut found = false;
    for entry in entries {
        let Some(entry) = entry.as_dict() else {
            return not_an_entry(entry.type_name());
        };
        found |= pyjson::get(entry, "chunk_id").and_then(Val::as_str) == Some(chunk);
    }
    Ok(found)
}

/// `_next_audit_timestamp`: later than `before`, whatever the clock says.
fn audit_stamp(before: Option<&str>) -> String {
    let now = now_us();
    let floor = before
        .and_then(parse_iso)
        .map_or(now, |before| before.utc_us + 1);
    utc_stamp(now.max(floor))
}

fn judge(
    db: &Connection,
    run: &str,
    chunk: &str,
    judgment: &str,
    replace: bool,
    project: Option<&str>,
) -> WriteResult<Judged> {
    let snapshot: Option<Option<String>> = db
        .query_row(
            "SELECT result_snapshot_json FROM query_history \
             WHERE run_id = ? AND project_key = ? AND legacy_unscoped = 0",
            [run, &project_boundary_key(project)],
            |r| r.get(0),
        )
        .optional()?;
    let Some(snapshot) = snapshot else {
        return Ok(Judged::NoRun);
    };
    if !lists(&loaded(snapshot)?, chunk)? {
        return Ok(Judged::NotInRun);
    }
    let row = |judgment: &str, created_at: String, updated_at: String| Judgment {
        chunk_id: chunk.to_owned(),
        judgment: judgment.to_owned(),
        created_at,
        updated_at,
    };
    let known: Option<(String, String, String)> = db
        .query_row(
            "SELECT judgment, created_at, updated_at FROM search_feedback \
             WHERE run_id = ? AND chunk_id = ?",
            [run, chunk],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    let Some((old, created_at, updated_at)) = known else {
        let now = audit_stamp(None);
        db.execute(
            "INSERT INTO search_feedback (run_id, chunk_id, judgment, created_at, updated_at) \
             VALUES (?, ?, ?, ?, ?)",
            params![run, chunk, judgment, now, now],
        )?;
        return Ok(Judged::Created(row(judgment, now.clone(), now)));
    };
    if old == judgment {
        return Ok(Judged::Unchanged(row(judgment, created_at, updated_at)));
    }
    if !replace {
        return Ok(Judged::Conflict(old));
    }
    let now = audit_stamp(Some(&updated_at));
    db.execute(
        "UPDATE search_feedback SET judgment = ?, updated_at = ? \
         WHERE run_id = ? AND chunk_id = ?",
        params![judgment, now, run, chunk],
    )?;
    Ok(Judged::Replaced(row(judgment, created_at, now)))
}

/// Reviews older than 90 days no longer count.
fn coverage_cutoff() -> String {
    utc_isoformat_seconds(now_unix() - 90 * 86_400)
}

/// The memories created and changed on a day, and the accesses.
pub type DayCounts = [i64; 3];

impl Store {
    /// `get_activity_summary`: the days from `since` to `until`, both counted, on which anything
    /// happened.
    pub fn activity(
        &self,
        since: &str,
        until: &str,
        namespace: Option<&str>,
    ) -> StoreResult<Vec<(String, DayCounts)>> {
        let within = |column: &str| format!("DATE({column}) >= ?1 AND DATE({column}) <= ?2");
        let (created, updated) = (within("created_at"), within("updated_at"));
        let mine = "(?3 IS NULL OR namespace = ?3)";
        let counted = [
            format!("SELECT DATE(created_at), 0 FROM chunks WHERE {created} AND {mine}"),
            format!(
                "SELECT DATE(updated_at), 1 FROM chunks \
                 WHERE updated_at != created_at AND {updated} AND {mine}"
            ),
            format!("SELECT DATE(created_at), 2 FROM access_log WHERE {created}"),
        ];
        let sql = format!(
            "SELECT day, kind, COUNT(*) FROM (SELECT '' AS day, 0 AS kind WHERE 0 UNION ALL {}) \
             GROUP BY day, kind ORDER BY day",
            counted.join(" UNION ALL ")
        );
        self.read(|db| {
            let mut days: Vec<(String, DayCounts)> = Vec::new();
            let mut statement = db.prepare(&sql)?;
            let mut rows = statement.query(rusqlite::params![since, until, namespace])?;
            while let Some(row) = rows.next()? {
                let (day, kind, count): (String, u16, i64) =
                    (row.get(0)?, row.get(1)?, row.get(2)?);
                if days.last().is_none_or(|(last, _)| *last != day) {
                    days.push((day, [0; 3]));
                }
                if let Some((_, counts)) = days.last_mut() {
                    counts[usize::from(kind)] = count;
                }
            }
            Ok(days)
        })
    }
}

impl Store {
    /// `get_query_history`. `since` is in the form of `created_at`.
    pub fn past_searches(
        &self,
        limit: i64,
        since: Option<&str>,
        project: Option<&str>,
    ) -> WriteResult<Vec<PastSearch>> {
        self.on_writer(|db| {
            let mut read = db.prepare(
                "SELECT query_text, created_at, run_id, result_chunk_ids, result_scores, \
                 observation_json, result_snapshot_json FROM query_history \
                 WHERE project_key = ? AND legacy_unscoped = 0 AND created_at >= ? \
                 ORDER BY created_at DESC, id DESC LIMIT ?",
            )?;
            let project = project_boundary_key(project);
            let mut rows = read.query(params![project, since.unwrap_or(""), limit])?;
            let mut out = Vec::new();
            while let Some(r) = rows.next()? {
                let ids = loaded(r.get(3)?)?;
                for at in 4..7 {
                    loaded(r.get(at)?)?;
                }
                out.push((r.get(0)?, r.get(1)?, r.get(2)?, ids));
            }
            // Python counts once every row is read.
            out.into_iter()
                .map(|(query, created_at, run_id, ids)| {
                    Ok(PastSearch {
                        query,
                        created_at,
                        run_id,
                        results: len(&ids)?,
                    })
                })
                .collect()
        })
    }

    /// `suggest_queries`.
    pub fn suggest_queries(
        &self,
        prefix: &str,
        limit: i64,
        project: Option<&str>,
    ) -> WriteResult<Vec<String>> {
        self.on_writer(|db| {
            let mut read = db.prepare(
                "SELECT query_text, MAX(created_at) as latest FROM query_history \
                 WHERE project_key = ? AND legacy_unscoped = 0 AND query_text LIKE ? \
                 GROUP BY query_text ORDER BY latest DESC LIMIT ?",
            )?;
            let project = project_boundary_key(project);
            let rows =
                read.query_map(params![project, format!("{prefix}%"), limit], |r| r.get(0))?;
            Ok(rows.collect::<rusqlite::Result<_>>()?)
        })
    }

    /// `save_search_feedback`, past the check of the judgment itself.
    pub fn judge_result(
        &self,
        run: &str,
        chunk: &str,
        judgment: &str,
        replace: bool,
        project: Option<&str>,
    ) -> WriteResult<Judged> {
        self.committed(|db| judge(db, run, chunk, judgment, replace, project))
    }

    /// `get_search_feedback`; `None` when no run of this id is the caller's.
    pub fn judgments(
        &self,
        run: &str,
        project: Option<&str>,
    ) -> WriteResult<Option<Vec<Judgment>>> {
        self.on_writer(|db| {
            let known: Option<i64> = db
                .query_row(
                    "SELECT 1 FROM query_history \
                     WHERE run_id = ? AND project_key = ? AND legacy_unscoped = 0",
                    [run, &project_boundary_key(project)],
                    |r| r.get(0),
                )
                .optional()?;
            if known.is_none() {
                return Ok(None);
            }
            let mut read = db.prepare(
                "SELECT chunk_id, judgment, created_at, updated_at FROM search_feedback \
                 WHERE run_id = ? ORDER BY chunk_id",
            )?;
            let rows = read.query_map([run], |r| {
                Ok(Judgment {
                    chunk_id: r.get(0)?,
                    judgment: r.get(1)?,
                    created_at: r.get(2)?,
                    updated_at: r.get(3)?,
                })
            })?;
            Ok(Some(rows.collect::<rusqlite::Result<_>>()?))
        })
    }

    /// `update_coverage_unreviewed`: those without a review of the last 90 days, in their order.
    pub fn unreviewed(&self, project: &str, shas: &[String]) -> WriteResult<Vec<String>> {
        self.on_writer(|db| {
            let mut read = db.prepare(
                "SELECT 1 FROM update_review_coverage \
                 WHERE project_root = ? AND reviewed_at >= ? AND sha = ?",
            )?;
            let since = coverage_cutoff();
            let mut left = Vec::new();
            for sha in shas {
                if !read.exists([project, &since, sha])? {
                    left.push(sha.clone());
                }
            }
            Ok(left)
        })
    }

    /// `update_coverage_record`: how many had no review yet.
    pub fn record_reviewed(&self, project: &str, shas: &[String], run: &str) -> WriteResult<usize> {
        self.committed(|db| {
            // Before the insert, or a commit reviewed again would keep its old row and lose it.
            db.execute(
                "DELETE FROM update_review_coverage WHERE reviewed_at < ?",
                [coverage_cutoff()],
            )?;
            let now = utc_isoformat_seconds(now_unix());
            let mut recorded = 0;
            for sha in shas {
                recorded += db.execute(
                    "INSERT OR IGNORE INTO update_review_coverage \
                     (project_root, sha, run_id, reviewed_at) VALUES (?, ?, ?, ?)",
                    [project, sha, run, &now],
                )?;
            }
            Ok(recorded)
        })
    }

    pub fn add_relation(&self, source: &str, target: &str, kind: &str) -> WriteResult<()> {
        self.committed(|db| {
            db.execute(
                "INSERT OR REPLACE INTO chunk_relations \
                 (source_id, target_id, relation_type, created_at) VALUES (?, ?, ?, ?)",
                params![source, target, kind, utc_isoformat_seconds(now_unix())],
            )?;
            Ok(())
        })
    }

    /// Whether there was one, in either direction.
    pub fn delete_relation(&self, a: &str, b: &str) -> WriteResult<bool> {
        self.committed(|db| {
            let gone = db.execute(
                "DELETE FROM chunk_relations WHERE (source_id = ?1 AND target_id = ?2) \
                 OR (source_id = ?2 AND target_id = ?1)",
                [a, b],
            )?;
            Ok(gone > 0)
        })
    }

    /// `get_related`: the chunk at the other end of each relation, whether a row of that id is
    /// left, and the kind.
    pub fn relations(&self, chunk: &str) -> WriteResult<Vec<(String, bool, String)>> {
        self.on_writer(|db| {
            let mut read = db.prepare(
                "SELECT other, EXISTS (SELECT 1 FROM chunks WHERE id = other), kind FROM (\
                 SELECT target_id AS other, relation_type AS kind FROM chunk_relations \
                 WHERE source_id = ?1 UNION SELECT source_id, relation_type FROM chunk_relations \
                 WHERE target_id = ?1)",
            )?;
            let mut rows = read.query([chunk])?;
            let mut out = Vec::new();
            while let Some(r) = rows.next()? {
                let other = crate::row::uuid_str(&r.get::<_, String>(0)?).ok_or_else(|| {
                    let text = "badly formed hexadecimal UUID string";
                    WriteError::Raised("ValueError", text.into())
                })?;
                out.push((other, r.get(1)?, r.get(2)?));
            }
            Ok(out)
        })
    }

    /// `set_namespace_meta`, past its checks. `None` leaves a field as it is.
    pub fn describe_namespace(
        &self,
        namespace: &str,
        description: Option<&str>,
        color: Option<&str>,
    ) -> WriteResult<()> {
        self.committed(|db| {
            let now = utc_stamp(now_us());
            db.execute(
                "INSERT OR IGNORE INTO namespace_metadata \
                 (namespace, description, color, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                params![
                    namespace,
                    description.unwrap_or(""),
                    color.unwrap_or(""),
                    now,
                    now
                ],
            )?;
            if description.is_some() || color.is_some() {
                db.execute(
                    "UPDATE namespace_metadata SET description = COALESCE(?, description), \
                     color = COALESCE(?, color), updated_at = ? WHERE namespace = ?",
                    params![description, color, now, namespace],
                )?;
            }
            Ok(())
        })
    }

    pub fn is_described(&self, namespace: &str) -> WriteResult<bool> {
        self.on_writer(|db| {
            let sql = "SELECT EXISTS (SELECT 1 FROM namespace_metadata WHERE namespace = ?)";
            Ok(db.query_row(sql, [namespace], |r| r.get(0))?)
        })
    }
}

/// One row of `search_entities`.
#[derive(Debug, Clone, PartialEq)]
pub struct FoundEntity {
    pub kind: String,
    pub value: String,
    pub confidence: f64,
    pub content: String,
    pub source_file: String,
    pub namespace: String,
}

/// One row of `policy_list`.
#[derive(Debug, Clone, PartialEq)]
pub struct Policy {
    pub name: String,
    pub kind: String,
    /// JSON, as it is stored.
    pub config: Option<String>,
    pub enabled: bool,
    pub namespace_filter: Option<String>,
    pub last_run_at: Option<String>,
}

impl Store {
    /// `search_entities`. The scope context is part of the statement, whatever was asked for.
    pub fn search_entities(
        &self,
        kind: Option<&str>,
        value: Option<&str>,
        filters: &crate::Filters,
        limit: i64,
    ) -> StoreResult<Vec<FoundEntity>> {
        let mut query = format!(
            "SELECT e.entity_type, e.entity_value, e.confidence, c.content, c.source_file, \
             c.namespace FROM chunk_entities e JOIN chunks c ON e.chunk_id = c.id WHERE {} ",
            sql::visible_source("c.")
        );
        let mut params: Vec<Value> = Vec::new();
        if let Some(kind) = kind.filter(|kind| !kind.is_empty()) {
            query += "AND e.entity_type = ? ";
            params.push(Value::Text(kind.into()));
        }
        if let Some(value) = value.filter(|value| !value.is_empty()) {
            query += "AND e.entity_value LIKE ? ESCAPE '\\' ";
            params.push(Value::Text(format!("%{}%", escape_like(value))));
        }
        if let Some(names) = filters.namespace.map(|names| sql::namespace(names, "c."))
            && !names.sql.is_empty()
        {
            query += &format!("AND ({}) ", names.sql);
            params.extend(names.params);
        }
        let scope = sql::scope_context(filters.scope, filters.project_root, "c.");
        query += &format!(
            "AND ({}) ORDER BY e.confidence DESC, {}, e.id LIMIT ?",
            scope.sql,
            sql::scope_priority("c.")
        );
        params.extend(scope.params);
        params.push(Value::Integer(limit));
        self.read(|db| {
            let mut stmt = db.prepare(&query)?;
            let rows = stmt.query_map(rusqlite::params_from_iter(&params), |r| {
                Ok(FoundEntity {
                    kind: r.get(0)?,
                    value: r.get(1)?,
                    confidence: r.get(2)?,
                    content: r.get::<_, Option<String>>(3)?.unwrap_or_default(),
                    source_file: r.get(4)?,
                    namespace: r.get(5)?,
                })
            })?;
            Ok(rows.collect::<rusqlite::Result<_>>()?)
        })
    }

    /// `policy_list`.
    pub fn policies(&self) -> StoreResult<Vec<Policy>> {
        self.read(|db| {
            let mut stmt = db.prepare(
                "SELECT name, policy_type, config, enabled, namespace_filter, last_run_at \
                 FROM memory_policies ORDER BY created_at",
            )?;
            let rows = stmt.query_map([], |r| {
                Ok(Policy {
                    name: r.get(0)?,
                    kind: r.get(1)?,
                    config: r.get(2)?,
                    enabled: r.get(3)?,
                    namespace_filter: r.get(4)?,
                    last_run_at: r.get(5)?,
                })
            })?;
            Ok(rows.collect::<rusqlite::Result<_>>()?)
        })
    }

    /// `policy_delete`: whether there was one.
    pub fn delete_policy(&self, name: &str) -> WriteResult<bool> {
        self.committed(|db| {
            Ok(db.execute("DELETE FROM memory_policies WHERE name = ?", [name])? > 0)
        })
    }

    pub fn has_schedules(&self) -> WriteResult<bool> {
        self.on_writer(|db| {
            Ok(db.query_row("SELECT EXISTS (SELECT 1 FROM schedules)", [], |r| r.get(0))?)
        })
    }

    /// `schedule_delete`: whether there was one.
    pub fn delete_schedule(&self, id: &str) -> WriteResult<bool> {
        self.committed(|db| Ok(db.execute("DELETE FROM schedules WHERE id=?", [id])? > 0))
    }
}

/// `len(json.loads(raw))`, `None` where Python raises or reads what this does not.
fn json_len(raw: Option<&str>) -> Option<usize> {
    match serde_json::from_str(raw.filter(|raw| !raw.is_empty()).unwrap_or("[]")).ok()? {
        serde_json::Value::Array(items) => Some(items.len()),
        serde_json::Value::Object(fields) => Some(fields.len()),
        serde_json::Value::String(text) => Some(text.chars().count()),
        _ => None,
    }
}

/// `compute_importance`.
fn importance(accesses: i64, tags: usize, relations: i64, age_days: f64, weights: [f64; 4]) -> f64 {
    let log = |n: i64, full: f64| (n as f64).ln_1p() / full.ln_1p();
    let parts = [
        log(accesses, 100.0),
        (tags as f64 / 5.0).min(1.0),
        log(relations, 20.0),
        (-0.01 * age_days.max(0.0)).exp(),
    ];
    let raw = weights[0] * parts[0]
        + weights[1] * parts[1]
        + weights[2] * parts[2]
        + weights[3] * parts[3];
    raw.clamp(0.0, 1.0)
}

impl Store {
    /// `mem_importance_scan`: scores the visible chunks of a namespace, or of all, and answers
    /// how many. A list of tags that only Python can count fails before anything is written.
    pub fn score_importance(
        &self,
        namespace: Option<&str>,
        project_root: Option<&str>,
        weights: [f64; 4],
    ) -> WriteResult<usize> {
        let mut visible = sql::scope_context(None, project_root, "c.");
        visible.sql += &format!(" AND {}", sql::visible_source("c."));
        if let Some(namespace) = namespace {
            visible.sql += " AND c.namespace = ?";
            visible.params.push(Value::Text(namespace.into()));
        }
        let query = format!(
            "WITH visible AS MATERIALIZED (SELECT c.id, c.access_count, c.updated_at, c.tags \
             FROM chunks c WHERE {}), \
             rel_edges AS (SELECT cr.source_id AS chunk_id, cr.rowid AS rid \
               FROM chunk_relations cr JOIN visible s ON s.id = cr.source_id \
               JOIN visible t ON t.id = cr.target_id \
               UNION SELECT cr.target_id, cr.rowid FROM chunk_relations cr \
               JOIN visible s ON s.id = cr.source_id JOIN visible t ON t.id = cr.target_id), \
             rel_counts AS (SELECT chunk_id, COUNT(*) AS cnt FROM rel_edges GROUP BY chunk_id) \
             SELECT c.id, c.access_count, c.updated_at, c.tags, COALESCE(rc.cnt, 0) \
             FROM visible c LEFT JOIN rel_counts rc ON rc.chunk_id = c.id",
            visible.sql
        );
        self.committed(|db| {
            let now = now_us();
            let mut stmt = db.prepare(&query)?;
            let mut rows = stmt.query(rusqlite::params_from_iter(&visible.params))?;
            let mut scores: Vec<(f64, String)> = Vec::new();
            while let Some(row) = rows.next()? {
                let tags =
                    json_len(row.get::<_, Option<String>>(3)?.as_deref()).ok_or_else(|| {
                        WriteError::Storage("a stored tag list only Python reads".into())
                    })?;
                let changed = row.get::<_, Option<String>>(2)?;
                let changed = changed.and_then(|text| parse_iso(&text));
                let age = changed.map_or(0.0, |at| (now - at.utc_us) as f64 / 1e6 / 86400.0);
                let score = importance(row.get(1)?, tags, row.get(4)?, age, weights);
                scores.push((score, row.get(0)?));
            }
            let mut write = db.prepare("UPDATE chunks SET importance_score = ? WHERE id = ?")?;
            for (score, id) in &scores {
                write.execute(params![score, id])?;
            }
            Ok(scores.len())
        })
    }
}
