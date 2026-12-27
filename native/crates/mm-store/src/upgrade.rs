//! `create_tables` on a store that an older memtomem made, and `refuse_migration_under_live_peers`.
//!
//! The statements run in Python's order and end their transactions where Python's do: a statement
//! that defines something commits on its own, a repair commits together with the marker that
//! records it. A process stopped anywhere therefore leaves a store from which both programs go on.

use std::path::Path;

use mm_core::instance;
use mm_core::isotime::{days_from_civil, now_unix, now_us, parse_iso, utc_isoformat_seconds};
use mm_core::py;
use mm_core::pyjson::{self, HALF_PAIR, JsonError, Val};
use rusqlite::types::{Value, ValueRef};
use rusqlite::{Connection, Transaction, TransactionBehavior, params};

use crate::error::{StoreError, StoreResult};
use crate::identity::{Configured, complete, model_mismatch_for_stamp, stamp_int};
use crate::schema::{self, SCHEMA_VERSION, meta, put, statements};
use crate::write::{fts_source_text, utc_stamp};

/// Rows of one read of the walks over every chunk.
const BATCH: i64 = 1000;
/// Rows of one `DELETE` of the duplicate cleanups.
const DELETES: usize = 500;

/// A failure Python meets as an exception that carries no SQLite code.
pub(crate) fn unreadable() -> StoreError {
    StoreError::Startup {
        reason_code: "storage_unavailable",
        stage: "schema",
        sqlite_code: None,
    }
}

/// `_migrates`: whether opening this store would move its schema stamp.
fn migrates(db: &Connection) -> StoreResult<bool> {
    Ok(match schema::version(db)? {
        Some((Some(v), _)) => v < SCHEMA_VERSION,
        _ => !schema::is_empty(db)?,
    })
}

/// `refuse_migration_under_live_peers`: a server that opened the store under the older schema
/// would go on writing without the newer one's safeguards.
pub(crate) fn refuse_under_live_peers(db: &Connection, path: &Path) -> StoreResult<()> {
    if !migrates(db)? {
        return Ok(());
    }
    let Some((pids, all)) = instance::live_peers(path) else {
        return Ok(());
    };
    // Read again after the listing: a peer registers only once it has stamped the store, so one
    // that was listed before the stamp was still old opened it under that older schema.
    schema::check_downgrade(db)?;
    if !migrates(db)? {
        return Ok(());
    }
    let current = match schema::version(db)? {
        Some((Some(v), _)) => format!("schema version {v}"),
        _ => "an unversioned schema".into(),
    };
    if !pids.is_empty() {
        let list: Vec<String> = pids.iter().map(u64::to_string).collect();
        return Err(StoreError::MigrationBlocked(format!(
            "This database is at {current}, and opening it would migrate it to schema version \
             {SCHEMA_VERSION}. {} running memtomem process(es) (MCP servers or `mm web`; pid {}) \
             have it open under the older schema and would keep writing without the newer \
             schema's safeguards. Nothing was migrated. Stop those processes, then retry.",
            pids.len(),
            list.join(", ")
        )));
    }
    if !all {
        return Err(StoreError::MigrationBlocked(format!(
            "This database is at {current}, and opening it would migrate it to schema version \
             {SCHEMA_VERSION}, but the server registry could not be fully read, so it is unknown \
             whether an older memtomem server still has it open. Nothing was migrated. Retry \
             once other memtomem processes have finished starting; if it keeps failing, 'mm \
             upgrade --dry-run' lists the registry problems without stopping or installing \
             anything."
        )));
    }
    Ok(())
}

/// `create_tables` where the store exists already.
pub(crate) fn run(db: &Connection, cfg: &Configured) -> StoreResult<()> {
    for statement in statements() {
        match statement.name {
            "idx_chunks_unique_content" => {
                unique_chunks(db)?;
                continue;
            }
            "idx_entities_unique" => {
                unique_entities(db)?;
                continue;
            }
            "idx_query_history_run_id" => drop_partial_run_index(db)?,
            _ => {}
        }
        db.execute_batch(&statement.if_not_exists())?;
        match statement.name {
            "_memtomem_meta" => schema::check_downgrade(db)?,
            "source_index_receipts" => add_columns(db, "source_index_receipts", RECEIPTS)?,
            "invalidate_receipt_on_chunk_insert" => add_columns(db, "chunks", CHUNKS)?,
            "chunks_fts" => stamps_and_vectors(db, cfg)?,
            "query_history" => add_columns(db, "query_history", HISTORY)?,
            "idx_session_events_session" => {
                add_columns(db, "session_events", &["metadata TEXT DEFAULT '{}'"])?
            }
            "idx_chunk_links_namespace" => {
                link_shares(db)?;
                repair_tags(db)?;
                repair_timestamps(db)?;
                name_keyword_sources(db)?;
            }
            "memory_candidates" => {
                add_columns(db, "memory_candidates", &["claim_started_at TEXT"])?;
                // From here to the stamp Python holds one transaction, which the marker of
                // `adopt_summaries` ends early when it is written.
                begin_write(db)?;
                db.execute(
                    "UPDATE memory_candidates SET claim_started_at=? \
                     WHERE status='writing' AND claim_started_at IS NULL",
                    [utc_isoformat_seconds(now_unix())],
                )?;
            }
            "memory_policies" => adopt_summaries(db)?,
            "schedules" => {
                add_columns(db, "schedules", &["last_run_result TEXT", "job_state TEXT"])?
            }
            _ => {}
        }
    }
    stamp_version(db)
}

const RECEIPTS: &[&str] = &["keyed_by_pass INTEGER"];

const CHUNKS: &[&str] = &[
    "namespace TEXT NOT NULL DEFAULT 'default'",
    "access_count INTEGER NOT NULL DEFAULT 0",
    "use_count INTEGER NOT NULL DEFAULT 0",
    "last_accessed_at TEXT",
    "overlap_before INTEGER NOT NULL DEFAULT 0",
    "overlap_after INTEGER NOT NULL DEFAULT 0",
    "importance_score REAL NOT NULL DEFAULT 0.0",
    "valid_from_unix INTEGER",
    "valid_to_unix INTEGER",
    "scope TEXT NOT NULL DEFAULT 'user'",
    "project_root TEXT",
    "origin TEXT",
    "source_span_hash TEXT",
    "retrieval_context TEXT NOT NULL DEFAULT ''",
    "redaction_count INTEGER NOT NULL DEFAULT 0",
    "source_read_only INTEGER NOT NULL DEFAULT 0",
];

const HISTORY: &[&str] = &[
    "run_id TEXT",
    "observation_json TEXT NOT NULL DEFAULT '{}'",
    "result_snapshot_json TEXT NOT NULL DEFAULT '[]'",
    "project_key TEXT",
    "effective_scope_json TEXT NOT NULL DEFAULT '[]'",
    // Rows from before projects were kept apart: no scoped reader may return them.
    "legacy_unscoped INTEGER NOT NULL DEFAULT 1 CHECK (legacy_unscoped IN (0, 1))",
];

/// Adds each column the table does not have. The statement itself says whether it is there, so
/// that two processes that open one store at once both succeed.
fn add_columns(db: &Connection, table: &str, columns: &[&str]) -> StoreResult<()> {
    for column in columns {
        match db.execute_batch(&format!("ALTER TABLE {table} ADD COLUMN {column}")) {
            Err(e) if !e.to_string().to_lowercase().contains("duplicate column") => {
                return Err(e.into());
            }
            _ => {}
        }
    }
    Ok(())
}

/// The transaction Python's `sqlite3` opens before a statement that changes rows.
fn begin_write(db: &Connection) -> rusqlite::Result<()> {
    if db.is_autocommit() {
        db.execute_batch("BEGIN")?;
    }
    Ok(())
}

/// `MetaManager.set_meta`: ends the open transaction, if there is one.
fn set_meta(db: &Connection, key: &str, value: &str) -> StoreResult<()> {
    begin_write(db)?;
    put(db, key, value)?;
    db.execute_batch("COMMIT")?;
    Ok(())
}

fn exists(db: &Connection, kind: &str, name: &str) -> rusqlite::Result<bool> {
    db.query_row(
        "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE type=? AND name=?)",
        [kind, name],
        |r| r.get(0),
    )
}

/// The dimension in `float[N]` of the vector table's definition.
fn defined_dimension(db: &Connection) -> StoreResult<Option<i64>> {
    let sql: Option<String> = db.query_row(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='chunks_vec'",
        [],
        |r| r.get(0),
    )?;
    let sql = sql.unwrap_or_default();
    Ok(sql.split("float[").skip(1).find_map(|rest| {
        let digits = rest.split(']').next()?;
        let number = !digits.is_empty()
            && digits.len() < rest.len()
            && digits.bytes().all(|b| b.is_ascii_digit());
        number.then(|| digits.parse().ok()).flatten()
    }))
}

/// The embedding stamp, and the vector table where the store has a dimension for one.
fn stamps_and_vectors(db: &Connection, cfg: &Configured) -> StoreResult<()> {
    let vectors = exists(db, "table", "chunks_vec")?;
    let mut dimension = cfg.dimension;
    match meta(db, "embedding_dimension")? {
        Some(text) => dimension = stamp_int(Some(&text)).ok_or_else(unreadable)?,
        None if vectors => {
            if let Some(found) = defined_dimension(db)? {
                dimension = found;
                set_meta(db, "embedding_dimension", &found.to_string())?;
            }
        }
        None => set_meta(db, "embedding_dimension", &dimension.to_string())?,
    }
    let provider = meta(db, "embedding_provider")?;
    let model = meta(db, "embedding_model")?;
    let mismatch = model_mismatch_for_stamp(
        provider.as_deref(),
        model.as_deref(),
        &cfg.provider,
        &cfg.model,
    );
    if mismatch.is_none() && provider.is_none() && model.is_none() {
        if !cfg.provider.is_empty() {
            set_meta(db, "embedding_provider", &cfg.provider)?;
        }
        if !cfg.model.is_empty() {
            set_meta(db, "embedding_model", &cfg.model)?;
        }
    }
    if !cfg.policy.is_empty() && meta(db, "embedding_policy_fingerprint")?.is_none() {
        let provider = meta(db, "embedding_provider")?;
        let model = meta(db, "embedding_model")?;
        let fold = |p: &str| py::strip(p).to_lowercase();
        let other = (provider.is_some() || model.is_some())
            && (!complete(
                provider.as_deref().unwrap_or(""),
                model.as_deref().unwrap_or(""),
            ) || fold(provider.as_deref().unwrap_or("")) != fold(&cfg.provider));
        if vectors && !other && cfg.provider.to_lowercase() == "onnx" {
            // These vectors were made before there was a limit.
            let policy = "onnx:v1:max_sequence_tokens=0";
            set_meta(db, "embedding_policy_fingerprint", policy)?;
            set_meta(db, "embedding_max_sequence_tokens", "0")?;
        } else if !(vectors && other) {
            set_meta(db, "embedding_policy_fingerprint", &cfg.policy)?;
            if let Some(max) = cfg.max_tokens {
                set_meta(db, "embedding_max_sequence_tokens", &max.to_string())?;
            }
        }
    }
    if dimension > 0 {
        schema::create_vectors(db, dimension)?;
    }
    Ok(())
}

fn row_ids(db: &Connection, sql: &str) -> rusqlite::Result<Vec<i64>> {
    db.prepare(sql)?.query_map([], |r| r.get(0))?.collect()
}

fn delete_rows(db: &Connection, table: &str, rows: &[i64]) -> rusqlite::Result<()> {
    let marks = crate::sql::marks(rows.len());
    db.execute(
        &format!("DELETE FROM {table} WHERE rowid IN ({marks})"),
        rusqlite::params_from_iter(rows),
    )?;
    Ok(())
}

/// `_migrate_chunks_uniqueness`: of the rows two processes stored for one chunk, the most used
/// and then the oldest stays.
fn unique_chunks(db: &Connection) -> StoreResult<()> {
    const INDEX: &str = "idx_chunks_unique_content";
    if exists(db, "index", INDEX)? {
        return Ok(());
    }
    let vectors = exists(db, "table", "chunks_vec")?;
    let tx = Transaction::new_unchecked(db, TransactionBehavior::Immediate)?;
    if exists(&tx, "index", INDEX)? {
        return Ok(());
    }
    let losers = row_ids(
        &tx,
        "SELECT rowid FROM (SELECT rowid, ROW_NUMBER() OVER (\
         PARTITION BY namespace, source_file, content_hash, start_line \
         ORDER BY (access_count + use_count) DESC, created_at ASC, id ASC) AS rn FROM chunks) \
         WHERE rn > 1",
    )?;
    for batch in losers.chunks(DELETES) {
        delete_rows(&tx, "chunks_fts", batch)?;
        if vectors {
            delete_rows(&tx, "chunks_vec", batch)?;
        }
        delete_rows(&tx, "chunks", batch)?;
    }
    tx.execute_batch(
        "CREATE UNIQUE INDEX idx_chunks_unique_content \
         ON chunks(namespace, source_file, content_hash, start_line)",
    )?;
    Ok(tx.commit()?)
}

/// `_migrate_entity_uniqueness`.
fn unique_entities(db: &Connection) -> StoreResult<()> {
    const INDEX: &str = "idx_entities_unique";
    if exists(db, "index", INDEX)? {
        return Ok(());
    }
    let tx = Transaction::new_unchecked(db, TransactionBehavior::Immediate)?;
    if exists(&tx, "index", INDEX)? {
        return Ok(());
    }
    let losers = row_ids(
        &tx,
        "SELECT rowid FROM (SELECT rowid, ROW_NUMBER() OVER (\
         PARTITION BY chunk_id, entity_type, entity_value COLLATE NOCASE \
         ORDER BY confidence DESC, id ASC) AS rn FROM chunk_entities) WHERE rn > 1",
    )?;
    for batch in losers.chunks(DELETES) {
        delete_rows(&tx, "chunk_entities", batch)?;
    }
    tx.execute_batch(
        "CREATE UNIQUE INDEX idx_entities_unique \
         ON chunk_entities(chunk_id, entity_type, entity_value COLLATE NOCASE)",
    )?;
    Ok(tx.commit()?)
}

/// A foreign key cannot refer to a partial unique index, which this one once was.
fn drop_partial_run_index(db: &Connection) -> StoreResult<()> {
    let partial: bool = db.query_row(
        "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE type='index' \
         AND name='idx_query_history_run_id' AND upper(sql) LIKE '%WHERE%')",
        [],
        |r| r.get(0),
    )?;
    if partial {
        db.execute_batch("DROP INDEX idx_query_history_run_id")?;
    }
    Ok(())
}

/// A stored text as Python gets it; `None` for a value that is not text.
fn text(value: &Value) -> StoreResult<Option<&str>> {
    match value {
        Value::Text(text) => Ok(Some(text)),
        // `json.loads` takes bytes too.
        Value::Blob(bytes) if bytes.contains(&0) => Err(StoreError::NeedsPython(
            "one of its older notes has a field stored in a form only the Python program reads"
                .into(),
        )),
        Value::Blob(bytes) => Ok(std::str::from_utf8(bytes).ok()),
        _ => Ok(None),
    }
}

/// `json.loads(raw) if raw else []`, `None` where it fails, and whether [`HALF_PAIR`] may stand
/// for half a surrogate pair in the result.
fn json(value: &Value) -> StoreResult<Option<(Val, bool)>> {
    let Some(raw) = text(value)? else {
        return Ok(None);
    };
    if raw.is_empty() {
        return Ok(Some((Val::List(Vec::new()), false)));
    }
    match pyjson::loads_replacing(raw) {
        Ok((value, replaced)) => Ok(Some((value, replaced.is_some()))),
        Err(JsonError::Decode(_)) => Ok(None),
        Err(JsonError::Unsupported(what)) => Err(StoreError::NeedsPython(format!(
            "one of its older notes has a field only the Python program reads ({what})"
        ))),
    }
}

/// Every row of a query, read before the first of them is changed.
fn rows<const N: usize>(
    db: &Connection,
    sql: &str,
    params: impl rusqlite::Params,
) -> StoreResult<Vec<[Value; N]>> {
    let mut statement = db.prepare_cached(sql)?;
    let mut found = statement.query(params)?;
    let mut out = Vec::new();
    while let Some(row) = found.next()? {
        let mut cells = [const { Value::Null }; N];
        for (i, cell) in cells.iter_mut().enumerate() {
            *cell = match row.get_ref(i)? {
                ValueRef::Text(bytes) => Value::Text(
                    std::str::from_utf8(bytes)
                        .map_err(|_| unreadable())?
                        .to_owned(),
                ),
                other => other.try_into().map_err(|_| unreadable())?,
            };
        }
        out.push(cells);
    }
    Ok(out)
}

fn done(db: &Connection, key: &str) -> StoreResult<bool> {
    Ok(meta(db, key)?.as_deref() == Some("done"))
}

/// `_backfill_chunk_links`: a row for each share that only a `shared-from=<id>` tag records.
fn link_shares(db: &Connection) -> StoreResult<()> {
    const KEY: &str = "chunk_links_backfill_v1";
    const TAG: &str = "shared-from=";
    if done(db, KEY)? {
        return Ok(());
    }
    let now = utc_isoformat_seconds(now_unix());
    let shares: Vec<[Value; 3]> = rows(
        db,
        "SELECT id, namespace, tags FROM chunks WHERE tags LIKE '%shared-from=%'",
        [],
    )?;
    for [target, namespace, tags] in shares {
        let Some((Val::List(tags), replaced)) = json(&tags)? else {
            continue;
        };
        let source = tags
            .iter()
            .filter_map(|tag| tag.as_str()?.strip_prefix(TAG))
            .map(py::strip)
            .find(|source| !source.is_empty());
        let Some(source) = source else {
            continue;
        };
        if replaced && source.contains(HALF_PAIR) {
            return Err(unreadable());
        }
        begin_write(db)?;
        db.prepare_cached(
            "INSERT OR IGNORE INTO chunk_links \
             (source_id, target_id, link_type, namespace_target, created_at) \
             VALUES ((SELECT ?1 WHERE EXISTS (SELECT 1 FROM chunks WHERE id = ?1)), \
             ?2, 'shared', ?3, ?4)",
        )?
        .execute(params![source, target, namespace, now])?;
    }
    set_meta(db, KEY, "done")
}

/// The strings of a JSON list that holds nothing else, as code points: half a surrogate pair is
/// a value here, as it is in Python. The text has been parsed before.
fn json_strings(raw: &str) -> Vec<Vec<u32>> {
    let unit = |hex: Option<&str>| hex.and_then(|h| u32::from_str_radix(h, 16).ok());
    let mut out = Vec::new();
    let mut rest = raw;
    while let Some(open) = rest.find('"') {
        rest = &rest[open + 1..];
        let mut found = Vec::new();
        loop {
            let Some(c) = rest.chars().next() else {
                return out;
            };
            rest = &rest[c.len_utf8()..];
            match c {
                '"' => break,
                '\\' => {
                    let escape = rest.chars().next().unwrap_or('\\');
                    rest = &rest[escape.len_utf8()..];
                    found.push(match escape {
                        'b' => 8,
                        'f' => 12,
                        'n' => 10,
                        'r' => 13,
                        't' => 9,
                        'u' => {
                            let mut code = unit(rest.get(..4)).unwrap_or(0xFFFD);
                            rest = rest.get(4..).unwrap_or("");
                            let low = rest
                                .strip_prefix("\\u")
                                .and_then(|r| unit(r.get(..4)))
                                .filter(|low| (0xDC00..0xE000).contains(low));
                            if let (0xD800..0xDC00, Some(low)) = (code, low) {
                                code = paired(code, low);
                                rest = &rest[6..];
                            }
                            code
                        }
                        other => other as u32,
                    });
                }
                other => found.push(other as u32),
            }
        }
        out.push(found);
    }
    out
}

fn paired(high: u32, low: u32) -> u32 {
    0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00)
}

/// `_decode_unicode_escaped`: the text with each `\uXXXX` written out in it as the character it
/// names. Where half a pair is left over, no pair is joined.
fn decode_escapes(text: &[u32]) -> Vec<u32> {
    let hex = |c: &u32| char::from_u32(*c).and_then(|c| c.to_digit(16));
    let mut out = Vec::with_capacity(text.len());
    let mut i = 0;
    while i < text.len() {
        let digits: Option<Vec<u32>> = (text[i] == '\\' as u32
            && text.get(i + 1) == Some(&('u' as u32)))
        .then(|| text.get(i + 2..i + 6)?.iter().map(hex).collect())
        .flatten();
        match digits {
            Some(d) => {
                out.push(d.iter().fold(0, |code, digit| code << 4 | digit));
                i += 6;
            }
            None => {
                out.push(text[i]);
                i += 1;
            }
        }
    }
    if out == text {
        return out;
    }
    let mut joined = Vec::with_capacity(out.len());
    let mut i = 0;
    while i < out.len() {
        match (out[i], out.get(i + 1)) {
            (high @ 0xD800..0xDC00, Some(low @ 0xDC00..0xE000)) => {
                joined.push(paired(high, *low));
                i += 2;
            }
            (0xD800..0xE000, _) => return out,
            (code, _) => {
                joined.push(code);
                i += 1;
            }
        }
    }
    joined
}

/// The tags of a row whose tags hold escapes for characters, repaired; `None` to leave the row.
fn repaired_tags(raw: &str) -> Option<String> {
    let tags = json_strings(raw);
    let mut fixed: Vec<Vec<u32>> = Vec::with_capacity(tags.len());
    let mut seen = std::collections::HashSet::new();
    for tag in &tags {
        let tag = decode_escapes(tag);
        if seen.insert(tag.clone()) {
            fixed.push(tag);
        }
    }
    if fixed == tags {
        return None;
    }
    let texts: Option<Vec<Val>> = fixed
        .iter()
        .map(|tag| {
            let text: Option<String> = tag.iter().map(|c| char::from_u32(*c)).collect();
            text.map(Val::Str)
        })
        .collect();
    Some(pyjson::dumps(&Val::List(texts?), None, false))
}

/// `_repair_unicode_escaped_tags`.
fn repair_tags(db: &Connection) -> StoreResult<()> {
    const KEY: &str = "tags_unicode_repair_v1";
    if done(db, KEY)? {
        return Ok(());
    }
    let found: Vec<[Value; 2]> = rows(
        db,
        r"SELECT id, tags FROM chunks WHERE tags LIKE '%\u%'",
        [],
    )?;
    for [id, tags] in found {
        let Some((Val::List(items), _)) = json(&tags)? else {
            continue;
        };
        if !items.iter().all(|item| item.as_str().is_some()) {
            continue;
        }
        if let Some(fixed) = text(&tags)?.and_then(repaired_tags) {
            begin_write(db)?;
            db.prepare_cached("UPDATE chunks SET tags=? WHERE id=?")?
                .execute(params![fixed, id])?;
        }
    }
    set_meta(db, KEY, "done")
}

/// `_canonical_utc_or_none`: the stored form of a timestamp that is not in it.
fn canonical_utc(value: &Value) -> Option<String> {
    const DAY: i64 = 86_400_000_000;
    let Value::Text(text) = value else {
        return None;
    };
    let us = parse_iso(text)?.utc_us;
    // `datetime.min` and `datetime.max`.
    if !(days_from_civil(1, 1, 1) * DAY..days_from_civil(10_000, 1, 1) * DAY).contains(&us) {
        return None;
    }
    Some(utc_stamp(us)).filter(|stamp| stamp != text)
}

/// `_repair_non_utc_chunk_timestamps`.
fn repair_timestamps(db: &Connection) -> StoreResult<()> {
    const KEY: &str = "chunk_timestamps_utc_repair_v1";
    if done(db, KEY)? {
        return Ok(());
    }
    let tx = Transaction::new_unchecked(db, TransactionBehavior::Immediate)?;
    if done(&tx, KEY)? {
        return Ok(());
    }
    let mut after = Value::Integer(0);
    loop {
        let page: Vec<[Value; 4]> = rows(
            &tx,
            "SELECT rowid, id, created_at, updated_at FROM chunks \
             WHERE rowid > ? ORDER BY rowid LIMIT ?",
            params![after, BATCH],
        )?;
        let Some(last) = page.last() else {
            break;
        };
        after = last[0].clone();
        for [_, id, created, updated] in page {
            let (new_created, new_updated) = (canonical_utc(&created), canonical_utc(&updated));
            if new_created.is_none() && new_updated.is_none() {
                continue;
            }
            tx.prepare_cached("UPDATE chunks SET created_at=?, updated_at=? WHERE id=?")?
                .execute(params![
                    new_created.map_or(created, Value::Text),
                    new_updated.map_or(updated, Value::Text),
                    id
                ])?;
        }
    }
    put(&tx, KEY, "done")?;
    Ok(tx.commit()?)
}

/// `_rewrite_fts_source_text`: the keyword index holds a file's name where it held its path.
fn name_keyword_sources(db: &Connection) -> StoreResult<()> {
    const KEY: &str = "fts_source_text_v1";
    if done(db, KEY)? {
        return Ok(());
    }
    let tx = Transaction::new_unchecked(db, TransactionBehavior::Immediate)?;
    let mut after = Value::Integer(0);
    loop {
        let page: Vec<[Value; 3]> = rows(
            &tx,
            "SELECT f.rowid, c.source_file, f.source_file \
             FROM chunks_fts f JOIN chunks c ON c.rowid = f.rowid \
             WHERE f.rowid > ? ORDER BY f.rowid LIMIT ?",
            params![after, BATCH],
        )?;
        let Some(last) = page.last() else {
            break;
        };
        after = last[0].clone();
        for [row, source, current] in &page {
            let Value::Text(source) = source else {
                return Err(unreadable());
            };
            let name = fts_source_text(source);
            if !matches!(current, Value::Text(current) if current == name) {
                tx.prepare_cached("UPDATE chunks_fts SET source_file=? WHERE rowid=?")?
                    .execute(params![name, row])?;
            }
        }
    }
    put(&tx, KEY, "done")?;
    Ok(tx.commit()?)
}

/// `_backfill_summary_origin`: summaries that a consolidation policy wrote before rows recorded
/// who wrote them. A row is one only if it has the whole shape of a summary, the namespace a
/// policy writes to and a link from what it summarises.
fn adopt_summaries(db: &Connection) -> StoreResult<()> {
    const KEY: &str = "origin_backfill_v1";
    const SUFFIX: &str = ".consolidated.md";
    if done(db, KEY)? {
        return Ok(());
    }
    let mut namespaces = vec!["archive:summary".to_owned()];
    let policies: Vec<[Value; 1]> = rows(
        db,
        "SELECT config FROM memory_policies WHERE policy_type = 'auto_consolidate'",
        [],
    )?;
    for [config] in policies {
        if let Some((config, _)) = json(&config)?
            && let Some(Val::Str(name)) = config
                .as_dict()
                .and_then(|c| pyjson::get(c, "summary_namespace"))
            && !name.is_empty()
        {
            namespaces.push(name.clone());
        }
    }
    let found: Vec<[Value; 5]> = rows(
        db,
        "SELECT id, source_file, tags, heading_hierarchy, namespace FROM chunks \
         WHERE origin IS NULL AND source_file LIKE '%.consolidated.md' \
         AND EXISTS (SELECT 1 FROM chunk_relations r WHERE r.target_id = chunks.id \
         AND r.relation_type = 'consolidated_into')",
        [],
    )?;
    for [id, source, tags, headings, namespace] in found {
        let (Value::Text(source), Value::Text(namespace)) = (&source, &namespace) else {
            continue;
        };
        if !namespaces.contains(namespace) || !source.ends_with(SUFFIX) {
            continue;
        }
        let (Some((Val::List(tags), _)), Some((Val::List(headings), _))) =
            (json(&tags)?, json(&headings)?)
        else {
            continue;
        };
        let tagged = |name: &str| tags.iter().any(|tag| tag.as_str() == Some(name));
        if !["consolidated", "summary", "heuristic"]
            .iter()
            .all(|t| tagged(t))
        {
            continue;
        }
        let base = source.rsplit(['/', '\\']).next().unwrap_or(source);
        let heading = format!(
            "Consolidated: {}",
            base.strip_suffix(SUFFIX).unwrap_or(base)
        );
        if !matches!(&headings[..], [only] if only.as_str() == Some(&heading)) {
            continue;
        }
        begin_write(db)?;
        db.execute(
            "UPDATE chunks SET origin = 'consolidation_policy' WHERE id = ?",
            [id],
        )?;
    }
    set_meta(db, KEY, "done")
}

/// The schema stamp, and what `_record_schema_migration` notes when it moves.
fn stamp_version(db: &Connection) -> StoreResult<()> {
    if db.is_autocommit() {
        db.execute_batch("BEGIN IMMEDIATE")?;
    }
    let prior = meta(db, "schema_version")?;
    let moved = db.execute(
        "INSERT INTO _memtomem_meta(key, value) VALUES('schema_version', ?) \
         ON CONFLICT(key) DO UPDATE SET value = excluded.value \
         WHERE CAST(_memtomem_meta.value AS INTEGER) < CAST(excluded.value AS INTEGER) \
         OR _memtomem_meta.value != CAST(CAST(_memtomem_meta.value AS INTEGER) AS TEXT)",
        [SCHEMA_VERSION.to_string()],
    )?;
    if moved == 1 {
        schema::record_migration(db, prior.as_deref().unwrap_or("none"), now_us())?;
    }
    db.execute_batch("COMMIT")?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Store, StoreConfig};

    /// The tables of a first release, as far as an upgrade reads them.
    const OLD: &str = "
        CREATE TABLE _memtomem_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE chunks (id TEXT PRIMARY KEY, content TEXT NOT NULL, content_hash TEXT NOT NULL,
            source_file TEXT NOT NULL, heading_hierarchy TEXT NOT NULL DEFAULT '[]',
            chunk_type TEXT NOT NULL DEFAULT 'raw_text', start_line INTEGER NOT NULL DEFAULT 0,
            end_line INTEGER NOT NULL DEFAULT 0, language TEXT NOT NULL DEFAULT 'en',
            tags TEXT NOT NULL DEFAULT '[]', namespace TEXT NOT NULL DEFAULT 'default',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file, tokenize='unicode61');
        CREATE TABLE query_history (id INTEGER PRIMARY KEY AUTOINCREMENT, query_text TEXT NOT NULL,
            query_embedding BLOB NOT NULL, result_chunk_ids TEXT NOT NULL,
            result_scores TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO query_history VALUES (1, 'q', x'', '[]', '[]', 'x');
        INSERT INTO chunks VALUES
            ('00000000-0000-4000-8000-000000000001', 'one', 'h', '/n/a.tar.md', '[]', 'raw_text', 1, 1,
             'en', '[\"shared-from=00000000-0000-4000-8000-000000000003\"]', 'default',
             '2026-01-02T03:04:05+09:00', '2026-01-02 03:04:05'),
            ('00000000-0000-4000-8000-000000000002', 'one', 'h', '/n/a.tar.md', '[]', 'raw_text', 1, 1,
             'en', '[]', 'default', '2026-01-03T00:00:00+00:00', 'x'),
            ('00000000-0000-4000-8000-000000000003', 'two', 'i', '/n/a.tar.md', '[]', 'raw_text', 2, 2,
             'en', '[\"\\\\ucee4\", \"커\"]', 'default', '2026-01-02T00:00:00.5Z', 'y');
        INSERT INTO chunks_fts(rowid, content, source_file)
            SELECT rowid, content, source_file FROM chunks;";

    fn config(name: &str) -> StoreConfig {
        let path = std::env::temp_dir().join(format!("mm-upgrade-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&path);
        std::fs::create_dir_all(&path).unwrap();
        StoreConfig {
            sqlite_path: path.join("s.db").to_string_lossy().into_owned(),
            dimension: 0,
            embedding_provider: "none".into(),
            embedding_model: String::new(),
            embedding_policy_fingerprint: "none:v1".into(),
            embedding_max_sequence_tokens: Some(1024),
            fts_tokenizer: "unicode61".into(),
            bm25_path_fallback: true,
            extract_entities: true,
        }
    }

    fn all(store: &Store, sql: &str) -> Vec<String> {
        store
            .read(|db| {
                Ok(db
                    .prepare(sql)?
                    .query_map([], |r| r.get(0))?
                    .collect::<Result<_, _>>()?)
            })
            .unwrap()
    }

    #[test]
    fn a_store_of_a_first_release_ends_like_a_new_one() {
        let cfg = config("old");
        Connection::open(&cfg.sqlite_path)
            .unwrap()
            .execute_batch(OLD)
            .unwrap();
        let store = Store::open(&cfg).unwrap();
        let names = "SELECT type || name FROM sqlite_master ORDER BY 1";
        let new = Store::open(&config("new")).unwrap();
        assert_eq!(all(&store, names), all(&new, names));
        assert_eq!(
            all(
                &store,
                "SELECT id || tags || created_at || updated_at FROM chunks ORDER BY id"
            ),
            [
                "00000000-0000-4000-8000-000000000001\
                 [\"shared-from=00000000-0000-4000-8000-000000000003\"]\
                 2026-01-01T18:04:05.000000+00:002026-01-02T03:04:05.000000+00:00",
                "00000000-0000-4000-8000-000000000003[\"커\"]2026-01-02T00:00:00.500000+00:00y",
            ]
        );
        assert_eq!(
            all(&store, "SELECT source_file FROM chunks_fts"),
            ["a.tar", "a.tar"]
        );
        assert_eq!(
            all(&store, "SELECT source_id FROM chunk_links"),
            ["00000000-0000-4000-8000-000000000003"]
        );
        // Rows from before projects were kept apart stay out of every scoped read.
        assert_eq!(
            all(&store, "SELECT '' || legacy_unscoped FROM query_history"),
            ["1"]
        );
        store
            .write(|db| {
                assert!(!schema::outdated(db, &store.configured)?);
                Ok(())
            })
            .unwrap();
    }

    #[test]
    fn a_failed_repair_leaves_no_marker_and_no_row() {
        let cfg = config("failed");
        let db = Connection::open(&cfg.sqlite_path).unwrap();
        db.execute_batch(OLD).unwrap();
        db.execute_batch(
            "CREATE TRIGGER stop BEFORE UPDATE OF created_at ON chunks WHEN old.rowid = 3 \
             BEGIN SELECT RAISE(ABORT, 'stop'); END",
        )
        .unwrap();
        assert!(Store::open(&cfg).is_err());
        let left: (String, i64) = db
            .query_row(
                "SELECT created_at, (SELECT count(*) FROM _memtomem_meta \
                 WHERE key IN ('chunk_timestamps_utc_repair_v1', 'schema_version')) \
                 FROM chunks WHERE rowid = 1",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert_eq!(left, ("2026-01-02T03:04:05+09:00".into(), 0));
        db.execute_batch("DROP TRIGGER stop").unwrap();
        assert!(Store::open(&cfg).is_ok());
    }

    #[test]
    fn halves_of_pairs_are_kept_apart_as_python_keeps_them() {
        assert_eq!(
            repaired_tags(r#"["\\ud83d\\ude00", "a"]"#).unwrap(),
            "[\"😀\", \"a\"]"
        );
        assert_eq!(repaired_tags(r#"["\ud83d\\ude00"]"#).unwrap(), "[\"😀\"]");
        assert_eq!(repaired_tags(r#"["\\ud83d", "\\u0041"]"#), None);
        assert_eq!(repaired_tags(r#"["\ud83d\ude00", "결제"]"#), None);
    }

    #[test]
    fn a_step_hangs_on_every_statement_it_names() {
        let names: Vec<&str> = statements().map(|s| s.name).collect();
        for name in [
            "_memtomem_meta",
            "source_index_receipts",
            "invalidate_receipt_on_chunk_insert",
            "chunks_fts",
            "idx_chunks_unique_content",
            "query_history",
            "idx_query_history_run_id",
            "idx_session_events_session",
            "idx_chunk_links_namespace",
            "idx_entities_unique",
            "memory_candidates",
            "memory_policies",
            "schedules",
        ] {
            assert!(names.contains(&name), "{name}");
        }
        assert!(statements().all(|s| s.if_not_exists().contains(" IF NOT EXISTS ")));
    }
}
