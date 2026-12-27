//! `legacy_source_keys.py`: sources stored under a spelling from before Unicode folding move to
//! the folded key every writer and every lookup uses.
//!
//! A source moves only when nothing else answers to the folded key, when the two spellings are
//! not two files on disk, and when the move changes no row that a hold hides.

use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::path::Path;
use std::sync::mpsc::{self, RecvTimeoutError};
use std::time::Duration;

use mm_core::instance;
use mm_core::paths::fold_path_form;
use rusqlite::{Connection, ErrorCode, Transaction, TransactionBehavior};

use crate::error::StoreResult;
use crate::sql::{not_withheld, policy_parent, visible_source};
use crate::write::{bump_visibility, fts_source_text};

const SUFFIX: &str = ".consolidated.md";
/// Tables that keep one source's state under its key, beside `chunks`.
const KEYED: [&str; 3] = [
    "held_sources",
    "pending_source_checks",
    "source_index_receipts",
];
/// `_memtomem_meta` keys of a source's cached summaries, by what comes before its own.
const CACHES: [&str; 2] = ["ai_summary:", "chunk_descriptions:ai_summary:"];
const PROBE_WAIT: Duration = Duration::from_secs(2);
const MAX_STALLED: usize = 8;

type Family = Vec<String>;
type Pair = (String, String);

/// `_root`: the key without the suffixes that make it a summary, of a summary, of a source.
fn root(mut key: &str) -> &str {
    while let Some(parent) = key.strip_suffix(SUFFIX) {
        key = parent;
    }
    key
}

fn fold(key: &str) -> String {
    fold_path_form(key).into_owned()
}

fn texts(db: &Connection, sql: &str) -> rusqlite::Result<Vec<String>> {
    db.prepare(sql)?.query_map([], |r| r.get(0))?.collect()
}

/// `_keys_with_state`.
fn keys_with_state(db: &Connection) -> StoreResult<BTreeSet<String>> {
    let mut keys = BTreeSet::from_iter(texts(db, "SELECT DISTINCT source_file FROM chunks")?);
    for table in KEYED {
        keys.extend(texts(db, &format!("SELECT source_file FROM {table}"))?);
    }
    for prefix in CACHES {
        let found = texts(
            db,
            &format!(
                "SELECT key FROM _memtomem_meta WHERE substr(key, 1, length('{prefix}')) = '{prefix}'"
            ),
        )?;
        keys.extend(
            found
                .iter()
                .filter_map(|k| Some(k.strip_prefix(prefix)?.to_owned())),
        );
    }
    Ok(keys)
}

/// `_cut_linked_keys`: both ends of each link between a summary and its source that the
/// visibility SQL draws and the suffix does not show.
fn cut_linked(db: &Connection, keys: &BTreeSet<String>) -> StoreResult<HashSet<String>> {
    let mut linked = HashSet::new();
    let sql = format!(
        "SELECT DISTINCT source_file, {} FROM chunks WHERE origin = 'consolidation_policy'",
        policy_parent("source_file")
    );
    let mut rows = db.prepare(&sql)?;
    let mut rows = rows.query([])?;
    while let Some(row) = rows.next()? {
        let (key, parent): (String, String) = (row.get(0)?, row.get(1)?);
        if keys.contains(&parent) && key.strip_suffix(SUFFIX) != Some(&parent) {
            linked.extend([key, parent]);
        }
    }
    Ok(linked)
}

/// `_movable_candidates`.
fn movable(db: &Connection) -> StoreResult<Vec<Family>> {
    let keys = keys_with_state(db)?;
    let linked = cut_linked(db, &keys)?;
    let legacy: BTreeSet<String> = texts(db, "SELECT DISTINCT source_file FROM chunks")?
        .iter()
        .filter(|key| fold(key) != **key)
        .map(|key| fold(root(key)))
        .collect();
    let mut families: BTreeMap<String, Family> = BTreeMap::new();
    for key in keys {
        let name = fold(root(&key));
        if legacy.contains(&name) {
            families.entry(name).or_default().push(key);
        }
    }
    Ok(families
        .into_values()
        .filter(|family| {
            let one_root = family.iter().all(|key| root(key) == root(&family[0]));
            one_root && !family.iter().any(|key| linked.contains(key))
        })
        .collect())
}

/// `_same_file_or_absent_legacy`: whether the legacy spelling names nothing on disk, or the
/// file the folded one names.
fn same_file((legacy, folded): &Pair) -> bool {
    use std::io::ErrorKind::{InvalidInput, NotADirectory, NotFound};
    let id = |path: &str| instance::file_id(Path::new(path));
    match id(legacy) {
        Err(e) => matches!(e.kind(), NotFound | NotADirectory | InvalidInput),
        Ok(None) => false,
        Ok(Some(found)) => id(folded).is_ok_and(|other| other == Some(found)),
    }
}

/// `_probe_pairs_sync`: a mount that does not answer leaves its sources where they are.
fn probe(pairs: Vec<Pair>) -> HashMap<Pair, bool> {
    let mut results = HashMap::new();
    let mut rest = pairs;
    let mut stalled = 0;
    while !rest.is_empty() && stalled < MAX_STALLED {
        let (send, answers) = mpsc::channel();
        let batch = rest.clone();
        let started = std::thread::Builder::new().spawn(move || {
            for pair in batch {
                if send.send(same_file(&pair)).is_err() {
                    return;
                }
            }
        });
        if started.is_err() {
            break;
        }
        let mut answered = 0;
        while answered < rest.len() {
            match answers.recv_timeout(PROBE_WAIT) {
                Ok(same) => {
                    results.insert(rest[answered].clone(), same);
                    answered += 1;
                }
                Err(RecvTimeoutError::Timeout | RecvTimeoutError::Disconnected) => {
                    stalled += 1;
                    answered += 1;
                    break;
                }
            }
        }
        rest.drain(..answered);
    }
    results
}

/// The rows ranked search leaves out, and the rows a read by id refuses.
fn hidden(db: &Connection) -> rusqlite::Result<[BTreeSet<i64>; 2]> {
    let rows = |visible: String| -> rusqlite::Result<BTreeSet<i64>> {
        db.prepare(&format!("SELECT rowid FROM chunks WHERE NOT ({visible})"))?
            .query_map([], |r| r.get(0))?
            .collect()
    };
    Ok([
        rows(visible_source("chunks."))?,
        rows(not_withheld("chunks."))?,
    ])
}

/// `_move`.
fn move_key(db: &Connection, old: &str, new: &str) -> rusqlite::Result<()> {
    // The keyword rows first, while the chunks still carry the old key.
    db.execute(
        "UPDATE chunks_fts SET source_file=? \
         WHERE rowid IN (SELECT rowid FROM chunks WHERE source_file=?)",
        [fts_source_text(new), old],
    )?;
    let mut changed = 0;
    for table in ["chunks"].iter().chain(&KEYED) {
        changed += db.execute(
            &format!("UPDATE {table} SET source_file=? WHERE source_file=?"),
            [new, old],
        )?;
    }
    for prefix in CACHES {
        changed += db.execute(
            "UPDATE _memtomem_meta SET key=? WHERE key=?",
            [format!("{prefix}{new}"), format!("{prefix}{old}")],
        )?;
    }
    if changed > 0 {
        // A release prepared against either spelling must not lift a hold placed afterwards.
        bump_visibility(db, old)?;
        bump_visibility(db, new)?;
    }
    Ok(())
}

/// `_moves_that_keep_hidden`: moves as many families as change nothing hidden. A batch that does
/// is taken back and each half of it tried.
fn move_families(
    db: &Connection,
    families: &[Family],
    before: &[BTreeSet<i64>; 2],
) -> StoreResult<usize> {
    if families.is_empty() {
        return Ok(0);
    }
    db.execute_batch("SAVEPOINT legacy_source_keys")?;
    for key in families.iter().flatten() {
        move_key(db, key, &fold(key))?;
    }
    let kept = hidden(db)? == *before;
    if !kept {
        db.execute_batch("ROLLBACK TO legacy_source_keys")?;
    }
    db.execute_batch("RELEASE legacy_source_keys")?;
    if kept {
        return Ok(families.len());
    }
    if families.len() == 1 {
        return Ok(0);
    }
    let (first, second) = families.split_at(families.len() / 2);
    Ok(move_families(db, first, before)? + move_families(db, second, before)?)
}

/// `rekey_legacy_source_keys`, for a store known to hold a legacy key. Returns how many sources
/// moved: none while another process writes, which the next opening tries again.
pub(crate) fn run(db: &Connection) -> StoreResult<usize> {
    let pair = |family: &Family| {
        let root = root(&family[0]);
        (root.to_owned(), fold(root))
    };
    // The disk is asked before the write lock is taken.
    let pairs: BTreeSet<Pair> = movable(db)?.iter().map(pair).collect();
    let same = probe(pairs.into_iter().collect());
    let tx = match Transaction::new_unchecked(db, TransactionBehavior::Immediate) {
        Err(e)
            if matches!(
                e.sqlite_error_code(),
                Some(ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked)
            ) =>
        {
            return Ok(0);
        }
        other => other?,
    };
    let families: Vec<Family> = movable(&tx)?
        .into_iter()
        .filter(|family| same.get(&pair(family)) == Some(&true))
        .collect();
    let moved = if families.is_empty() {
        0
    } else {
        move_families(&tx, &families, &hidden(&tx)?)?
    };
    tx.commit()?;
    Ok(moved)
}
