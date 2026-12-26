//! What a store at schema version 3 holds, and creating one.
//!
//! Opening a store in Python also migrates it. Only two of those writes are done here: creating
//! a store where there is none, and stamping an empty one. For every other one [`outdated`]
//! names the reason, and the store is left as it is for the Python program to open once.

use std::collections::{HashMap, HashSet};

use mm_core::isotime::{now_us, utc_isoformat};
use rusqlite::{Connection, OptionalExtension, params};

use crate::error::StoreResult;
use crate::identity::{Configured, Stamp, complete};

pub const SCHEMA_VERSION: i64 = 3;

const DDL: &str = include_str!("../schema/v3.sql");
const OBJECTS: &str = include_str!("../schema/v3.objects");

/// The one-time passes over old rows that `create_tables` runs, by the key that records them.
const PASSES: [(&str, &str); 5] = [
    (
        "chunk_links_backfill_v1",
        "share links have not been back-filled",
    ),
    (
        "tags_unicode_repair_v1",
        "escaped tags have not been repaired",
    ),
    (
        "chunk_timestamps_utc_repair_v1",
        "timestamps have not been rewritten as UTC",
    ),
    (
        "fts_source_text_v1",
        "the keyword index still holds full paths",
    ),
    (
        "origin_backfill_v1",
        "consolidation summaries have not been adopted",
    ),
];

fn meta(db: &Connection, key: &str) -> rusqlite::Result<Option<String>> {
    db.query_row(
        "SELECT value FROM _memtomem_meta WHERE key = ?",
        [key],
        |r| r.get(0),
    )
    .optional()
}

pub(crate) fn stamp(db: &Connection) -> rusqlite::Result<Stamp> {
    let mut stmt = db.prepare(
        "SELECT key, value FROM _memtomem_meta WHERE key IN ('embedding_dimension',\
         'embedding_provider','embedding_model','embedding_policy_fingerprint',\
         'embedding_max_sequence_tokens')",
    )?;
    let mut out = Stamp::default();
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let value: Option<String> = row.get(1)?;
        match row.get::<_, String>(0)?.as_str() {
            "embedding_dimension" => out.dimension = value,
            "embedding_provider" => out.provider = value,
            "embedding_model" => out.model = value,
            "embedding_policy_fingerprint" => out.policy = value,
            _ => out.max_tokens = value,
        }
    }
    Ok(out)
}

/// The stored schema version as Python's `int()` reads it, and its text.
pub(crate) fn version(db: &Connection) -> StoreResult<Option<(Option<i64>, String)>> {
    let has_meta: bool = db.query_row(
        "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE type='table' AND name='_memtomem_meta')",
        [],
        |r| r.get(0),
    )?;
    if !has_meta {
        return Ok(None);
    }
    Ok(meta(db, "schema_version")?.map(|text| (crate::identity::stamp_int(Some(&text)), text)))
}

pub(crate) fn is_empty(db: &Connection) -> rusqlite::Result<bool> {
    db.query_row("SELECT NOT EXISTS (SELECT 1 FROM sqlite_master)", [], |r| {
        r.get(0)
    })
}

/// Why Python would write to this store on opening it; empty when it would not.
pub(crate) fn outdated(
    db: &Connection,
    stamp: &Stamp,
    cfg: &Configured,
    extract_entities: bool,
) -> StoreResult<Vec<String>> {
    let mut why: Vec<String> = Vec::new();
    match version(db)? {
        Some((_, text)) if text == SCHEMA_VERSION.to_string() => {}
        Some((Some(v), _)) if v < SCHEMA_VERSION => why.push(format!("its schema version is {v}")),
        _ => why.push("it has no readable schema version".into()),
    }
    let mut found: HashSet<String> = HashSet::new();
    let mut index_sql: HashMap<String, String> = HashMap::new();
    let mut stmt = db.prepare("SELECT type, name, sql FROM sqlite_master")?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let (kind, name): (String, String) = (row.get(0)?, row.get(1)?);
        if name == "idx_query_history_run_id" {
            index_sql.insert(
                name.clone(),
                row.get::<_, Option<String>>(2)?.unwrap_or_default(),
            );
        }
        found.insert(format!("{kind}\t{name}"));
    }
    drop(rows);
    let mut columns = db.prepare("SELECT name FROM pragma_table_info(?)")?;
    for line in OBJECTS.lines() {
        let mut cells = line.split('\t');
        let (kind, name) = (cells.next().unwrap_or(""), cells.next().unwrap_or(""));
        if !found.contains(&format!("{kind}\t{name}")) {
            why.push(format!("{kind} {name} is missing"));
            continue;
        }
        if kind != "table" {
            continue;
        }
        let have: HashSet<String> = columns
            .query_map([name], |r| r.get(0))?
            .collect::<Result<_, _>>()?;
        for column in cells
            .next()
            .unwrap_or("")
            .split(',')
            .filter(|c| !have.contains(*c))
        {
            why.push(format!("column {name}.{column} is missing"));
        }
    }
    if !why.is_empty() {
        return Ok(why);
    }
    if index_sql
        .values()
        .any(|sql| sql.to_uppercase().contains("WHERE"))
    {
        why.push("the query history index is a partial one".into());
    }
    for (key, reason) in PASSES {
        if meta(db, key)?.as_deref() != Some("done") {
            why.push(reason.into());
        }
    }
    let entities = meta(db, "entity_backfill_v1")?;
    if extract_entities && !matches!(entities.as_deref(), Some("done" | "stale")) {
        why.push("entities have not been extracted from its older chunks".into());
    }
    if db.query_row(
        "SELECT EXISTS (SELECT 1 FROM memory_candidates \
         WHERE status='writing' AND claim_started_at IS NULL)",
        [],
        |r| r.get(0),
    )? {
        why.push("a memory candidate has no claim time".into());
    }
    let vectors = found.contains("table\tchunks_vec");
    match crate::identity::stamp_int(stamp.dimension.as_ref()) {
        None => why.push("its embedding dimension is not recorded".into()),
        Some(dim) if dim > 0 && !vectors => why.push("its vector table is missing".into()),
        Some(_) => {}
    }
    if stamp.max_tokens.is_some() && crate::identity::stamp_int(stamp.max_tokens.as_ref()).is_none()
    {
        why.push("its embedding token limit is unreadable".into());
    }
    let recorded = stamp.provider.is_some() || stamp.model.is_some();
    if !recorded && !(cfg.provider.is_empty() && cfg.model.is_empty()) {
        why.push("its embedding model is not recorded".into());
    }
    if stamp.policy.is_none() && !cfg.policy.is_empty() && recorded {
        let provider = stamp.provider.as_deref().unwrap_or("");
        let fold = |p: &str| mm_core::py::strip(p).to_lowercase();
        let other = !complete(provider, stamp.model.as_deref().unwrap_or(""))
            || fold(provider) != fold(&cfg.provider);
        if !(vectors && other) {
            why.push("its embedding policy is not recorded".into());
        }
    }
    Ok(why)
}

/// `create_tables` on an empty database, and the entity marker its first open leaves.
pub(crate) fn create(
    db: &Connection,
    cfg: &Configured,
    extract_entities: bool,
) -> StoreResult<bool> {
    let tx = rusqlite::Transaction::new_unchecked(db, rusqlite::TransactionBehavior::Immediate)?;
    if !is_empty(&tx)? {
        return Ok(false);
    }
    for sql in DDL.split("\n;;\n") {
        tx.execute_batch(sql)?;
        if cfg.dimension > 0 && sql.starts_with("CREATE VIRTUAL TABLE chunks_fts") {
            create_vectors(&tx, cfg.dimension)?;
        }
    }
    let put = |key: &str, value: &str| {
        tx.execute(
            "INSERT INTO _memtomem_meta(key, value) VALUES (?, ?)",
            params![key, value],
        )
    };
    put("embedding_dimension", &cfg.dimension.to_string())?;
    put_identity(&tx, cfg)?;
    for (key, _) in PASSES {
        put(key, "done")?;
    }
    put("schema_version", &SCHEMA_VERSION.to_string())?;
    let now = now_us();
    let mut at = utc_isoformat(now);
    if now % 1_000_000 == 0 {
        at = at.replace("+00:00", ".000000+00:00");
    }
    put("schema_migrated_at", &at)?;
    put("schema_migrated_from", "none")?;
    put("schema_migrated_by", env!("CARGO_PKG_VERSION"))?;
    if extract_entities {
        put("entity_backfill_v1", "done")?;
    }
    tx.commit()?;
    Ok(true)
}

fn create_vectors(db: &Connection, dimension: i64) -> rusqlite::Result<()> {
    db.execute_batch(&format!(
        "CREATE VIRTUAL TABLE chunks_vec\n            USING vec0(embedding float[{dimension}])"
    ))
}

fn put_identity(db: &Connection, cfg: &Configured) -> rusqlite::Result<()> {
    let max = cfg
        .max_tokens
        .filter(|_| !cfg.policy.is_empty())
        .map(|m| m.to_string());
    for (key, value) in [
        ("embedding_provider", Some(cfg.provider.as_str())),
        ("embedding_model", Some(cfg.model.as_str())),
        ("embedding_policy_fingerprint", Some(cfg.policy.as_str())),
        ("embedding_max_sequence_tokens", max.as_deref()),
    ] {
        if let Some(value) = value.filter(|v| !v.is_empty()) {
            db.execute(
                "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
                params![key, value],
            )?;
        }
    }
    Ok(())
}

/// `_adopt_unpopulated_embedding_stamp_if_eligible`: a store without chunks, stamped while no
/// provider was configured, takes the configured identity. Returns whether it did.
pub(crate) fn adopt_stamp(db: &Connection, cfg: &Configured) -> StoreResult<bool> {
    if cfg.dimension <= 0
        || matches!(cfg.provider.to_lowercase().as_str(), "" | "none")
        || !complete(&cfg.provider, &cfg.model)
    {
        return Ok(false);
    }
    let eligible = |db: &Connection| -> rusqlite::Result<bool> {
        let tables: i64 = db.query_row(
            "SELECT sum(CASE name WHEN 'chunks_vec' THEN 10 ELSE 1 END) FROM sqlite_master \
             WHERE type='table' AND name IN ('_memtomem_meta', 'chunks', 'chunks_vec')",
            [],
            |r| r.get::<_, Option<i64>>(0).map(|n| n.unwrap_or(0)),
        )?;
        if tables != 2 || meta(db, "embedding_dimension")?.as_deref() != Some("0") {
            return Ok(false);
        }
        if db.query_row("SELECT EXISTS (SELECT 1 FROM chunks)", [], |r| r.get(0))? {
            return Ok(false);
        }
        let (provider, model) = (
            meta(db, "embedding_provider")?,
            meta(db, "embedding_model")?,
        );
        Ok((provider.is_none() && model.is_none())
            || complete(
                provider.as_deref().unwrap_or(""),
                model.as_deref().unwrap_or(""),
            ))
    };
    if !eligible(db)? {
        return Ok(false);
    }
    let tx = rusqlite::Transaction::new_unchecked(db, rusqlite::TransactionBehavior::Immediate)?;
    if !eligible(&tx)? {
        return Ok(false);
    }
    tx.execute_batch("DROP TABLE IF EXISTS chunks_vec_info")?;
    tx.execute(
        "UPDATE _memtomem_meta SET value = ? WHERE key = 'embedding_dimension'",
        [cfg.dimension.to_string()],
    )?;
    put_identity(&tx, cfg)?;
    create_vectors(&tx, cfg.dimension)?;
    tx.commit()?;
    Ok(true)
}
