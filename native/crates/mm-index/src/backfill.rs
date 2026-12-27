//! `tools/entity_backfill.py`: entities for the chunks stored before indexing extracted them.

use crate::entities;
use mm_store::Store;
use mm_store::write::{Bare, EntityRow, WriteError};

const PAGE: usize = 500;
/// What one start of the program does at most; the next goes on from there.
const MAX_CHUNKS: usize = 25_000;

struct Progress {
    resumed_from: i64,
    processed: usize,
    written: usize,
    run: Option<i64>,
}

impl Progress {
    /// The `summary` of the maintenance run, with its keys in order.
    fn summary(&self, completed: Option<bool>) -> String {
        let completed = completed.map_or(String::new(), |c| format!("\"completed\": {c}, "));
        format!(
            "{{{completed}\"entities_written\": {}, \"resumed_from\": {}}}",
            self.written, self.resumed_from
        )
    }
}

/// Gives each chunk without entities one extraction, once per store. A failure is recorded in the
/// store and goes no further: what was asked of the store is answered without the entities.
pub fn backfill_entities(store: &Store, enabled: bool) {
    if !enabled {
        return;
    }
    let state = match store.entity_backfill() {
        Ok(state) => state.unwrap_or_default(),
        Err(_) => return,
    };
    if state == "done" || state == "stale" {
        return;
    }
    let digits = !state.is_empty() && state.bytes().all(|b| b.is_ascii_digit());
    let from = digits.then(|| state.parse().ok()).flatten().unwrap_or(0);
    let mut progress = Progress {
        resumed_from: from,
        processed: 0,
        written: 0,
        run: None,
    };
    let ended = walk(store, from, &mut progress);
    let Some(run) = progress.run else {
        return;
    };
    let (summary, error) = match ended {
        Ok(done) => (progress.summary(Some(done)), None),
        Err(error) => (progress.summary(None), Some(error.to_string())),
    };
    let _ = store.transaction::<_, WriteError>(|w| {
        w.finish_maintenance(run, progress.processed, &summary, error.as_deref())
    });
}

/// Returns whether no chunk is left.
fn walk(store: &Store, mut cursor: i64, progress: &mut Progress) -> Result<bool, WriteError> {
    while progress.processed < MAX_CHUNKS {
        let limit = PAGE.min(MAX_CHUNKS - progress.processed);
        let page = store.chunks_missing_entities(cursor, limit)?;
        let Some(last) = page.last() else {
            store.transaction(|w| w.set_entity_backfill("done"))?;
            return Ok(true);
        };
        if progress.run.is_none() {
            progress.run =
                Some(store.transaction(|w| w.start_maintenance("entity_backfill", "startup"))?);
        }
        let rows = extract(&page)?;
        progress.written += store.transaction(|w| {
            // Read again under the write lock: a richer extraction may have come first.
            let ids: Vec<&str> = page.iter().map(|chunk| chunk.id.as_str()).collect();
            let bare = w.without_entities(&ids)?;
            let rows: Vec<_> = rows.into_iter().filter(|r| bare.contains(r.0)).collect();
            w.replace_entities(&rows)
        })?;
        progress.processed += page.len();
        cursor = last.rowid;
        // After the batch: a stop between the two repeats it, and finds nothing left to do.
        store.transaction(|w| w.set_entity_backfill(&cursor.to_string()))?;
    }
    Ok(false)
}

fn extract(page: &[Bare]) -> Result<Vec<(&str, Vec<EntityRow>)>, WriteError> {
    page.iter()
        .map(|chunk| {
            let found = entities::extract(&chunk.content).map_err(WriteError::Storage)?;
            Ok((chunk.id.as_str(), found.into_iter().map(row).collect()))
        })
        .collect()
}

/// An extracted entity as it is stored.
pub(crate) fn row(e: entities::Entity) -> EntityRow {
    EntityRow {
        entity_type: e.entity_type.to_string(),
        value: e.value,
        confidence: e.confidence,
        position: e.position as i64,
    }
}
