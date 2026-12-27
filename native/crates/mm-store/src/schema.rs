//! What a store at schema version 3 holds, creating one, and whether one has to be upgraded.

use std::collections::HashSet;

use mm_core::isotime::now_us;
use rusqlite::{Connection, OptionalExtension, params};

use crate::error::{StoreError, StoreResult};
use crate::identity::{Configured, Stamp, complete};
use crate::write::utc_stamp;

pub const SCHEMA_VERSION: i64 = 3;

const DDL: &str = include_str!("../schema/v3.sql");
const OBJECTS: &str = include_str!("../schema/v3.objects");

/// The keys that record the one-time passes of `create_tables` over old rows.
const PASSES: [&str; 5] = [
    "chunk_links_backfill_v1",
    "tags_unicode_repair_v1",
    "chunk_timestamps_utc_repair_v1",
    "fts_source_text_v1",
    "origin_backfill_v1",
];

pub(crate) fn meta(db: &Connection, key: &str) -> rusqlite::Result<Option<String>> {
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

/// `check_schema_downgrade`.
pub(crate) fn check_downgrade(db: &Connection) -> StoreResult<()> {
    match version(db)? {
        Some((Some(stored), _)) if stored > SCHEMA_VERSION => {
            Err(StoreError::SchemaDowngrade(format!(
                "This database has schema version {stored}, but this memtomem binary only \
                 supports up to {SCHEMA_VERSION}. The database was created or migrated by a \
                 newer memtomem release. Upgrade memtomem to open it: 'uv tool upgrade \
                 memtomem' or 'pip install -U memtomem'."
            )))
        }
        _ => Ok(()),
    }
}

pub(crate) fn is_empty(db: &Connection) -> rusqlite::Result<bool> {
    db.query_row("SELECT NOT EXISTS (SELECT 1 FROM sqlite_master)", [], |r| {
        r.get(0)
    })
}

/// Whether `create_tables` would change this store. The answer is `false` only when none of its
/// statements would.
pub(crate) fn outdated(db: &Connection, cfg: &Configured) -> StoreResult<bool> {
    match version(db)? {
        Some((_, text)) if text == SCHEMA_VERSION.to_string() => {}
        _ => return Ok(true),
    }
    let mut found: HashSet<String> = HashSet::new();
    let mut run_index = String::new();
    let mut stmt = db.prepare("SELECT type, name, sql FROM sqlite_master")?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let (kind, name): (String, String) = (row.get(0)?, row.get(1)?);
        if name == "idx_query_history_run_id" {
            run_index = row.get::<_, Option<String>>(2)?.unwrap_or_default();
        }
        found.insert(format!("{kind}\t{name}"));
    }
    drop(rows);
    if run_index.to_uppercase().contains("WHERE") {
        return Ok(true);
    }
    let mut columns = db.prepare("SELECT name FROM pragma_table_info(?)")?;
    for line in OBJECTS.lines() {
        let mut cells = line.split('\t');
        let (kind, name) = (cells.next().unwrap_or(""), cells.next().unwrap_or(""));
        if !found.contains(&format!("{kind}\t{name}")) {
            return Ok(true);
        }
        if kind != "table" {
            continue;
        }
        let have: HashSet<String> = columns
            .query_map([name], |r| r.get(0))?
            .collect::<Result<_, _>>()?;
        let mut wanted = cells.next().unwrap_or("").split(',');
        if wanted.any(|c| !have.contains(c)) {
            return Ok(true);
        }
    }
    for key in PASSES {
        if meta(db, key)?.as_deref() != Some("done") {
            return Ok(true);
        }
    }
    if db.query_row(
        "SELECT EXISTS (SELECT 1 FROM memory_candidates \
         WHERE status='writing' AND claim_started_at IS NULL)",
        [],
        |r| r.get(0),
    )? {
        return Ok(true);
    }
    let stamp = stamp(db)?;
    match crate::identity::stamp_int(stamp.dimension.as_ref()) {
        None => return Ok(true),
        Some(dim) if dim > 0 && !found.contains("table\tchunks_vec") => return Ok(true),
        Some(_) => {}
    }
    let recorded = stamp.provider.is_some() || stamp.model.is_some();
    let named = !(cfg.provider.is_empty() && cfg.model.is_empty());
    let policy = stamp.policy.is_some() || cfg.policy.is_empty();
    // Either is written only under conditions that the upgrade itself reads.
    Ok((!recorded && named) || !policy)
}

/// One object of a store at this version.
pub(crate) struct Statement {
    pub name: &'static str,
    head: &'static str,
    rest: &'static str,
}

impl Statement {
    pub(crate) fn if_not_exists(&self) -> String {
        format!("{}IF NOT EXISTS {}", self.head, self.rest)
    }
}

/// Every object in the order `create_tables` makes them, but for the vector table, whose
/// definition has the store's dimension in it.
pub(crate) fn statements() -> impl Iterator<Item = Statement> {
    let names = OBJECTS.lines().filter_map(|line| line.split('\t').nth(1));
    DDL.split("\n;;\n").zip(names).map(|(sql, name)| {
        let (head, rest) = sql.split_at(sql.find(name).unwrap_or(0));
        Statement { name, head, rest }
    })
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
    put(&tx, "embedding_dimension", &cfg.dimension.to_string())?;
    put_identity(&tx, cfg)?;
    for key in PASSES {
        put(&tx, key, "done")?;
    }
    put(&tx, "schema_version", &SCHEMA_VERSION.to_string())?;
    record_migration(&tx, "none", now_us())?;
    if extract_entities {
        put(&tx, "entity_backfill_v1", "done")?;
    }
    tx.commit()?;
    Ok(true)
}

/// Sets one row of `_memtomem_meta`.
pub(crate) fn put(db: &Connection, key: &str, value: &str) -> rusqlite::Result<()> {
    db.prepare_cached("INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)")?
        .execute(params![key, value])?;
    Ok(())
}

/// `_record_schema_migration`: when, from what and by which release the schema stamp moved.
pub(crate) fn record_migration(db: &Connection, from: &str, at: i64) -> rusqlite::Result<()> {
    put(db, "schema_migrated_at", &utc_stamp(at))?;
    put(db, "schema_migrated_from", from)?;
    put(db, "schema_migrated_by", env!("CARGO_PKG_VERSION"))
}

pub(crate) fn create_vectors(db: &Connection, dimension: i64) -> rusqlite::Result<()> {
    db.execute_batch(&format!(
        "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec\n            USING vec0(embedding float[{dimension}])"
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
            put(db, key, value)?;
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
