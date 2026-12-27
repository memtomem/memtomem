//! Several read connections on one state of the database, for a statement split across threads.

use std::sync::atomic::{AtomicUsize, Ordering};

use rusqlite::Connection;

use crate::error::StoreResult;
use crate::open::{Store, map_file};

/// Read connections, each inside a transaction that sees the same commit.
pub(crate) struct Snapshot<'s> {
    store: &'s Store,
    conns: Vec<Connection>,
}

/// Rows that are worth another thread. A connection costs as much as reading some thousands.
pub(crate) const ROWS_PER_CONNECTION: usize = 4000;

/// How often a commit may land between the openings before the plain statement is used instead.
const ATTEMPTS: usize = 3;

fn begin(db: &Connection) -> rusqlite::Result<()> {
    db.execute_batch("BEGIN")?;
    // A deferred transaction has no snapshot until something is read.
    db.query_row("SELECT count(*) FROM sqlite_master", [], |_| Ok(()))
}

/// The highest row number, which is no less than the count and is found without counting.
pub(crate) fn rows(db: &Connection) -> rusqlite::Result<usize> {
    let highest: Option<i64> = db.query_row("SELECT max(rowid) FROM chunks", [], |r| r.get(0))?;
    Ok(usize::try_from(highest.unwrap_or(0)).unwrap_or(0))
}

fn data_version(db: &Connection) -> rusqlite::Result<i64> {
    db.query_row("PRAGMA data_version", [], |r| r.get(0))
}

impl<'s> Snapshot<'s> {
    /// At most `width` connections, as many as the store is large enough to keep busy. `None`
    /// when other connections kept committing while this was being taken.
    pub fn take(store: &'s Store, width: usize) -> StoreResult<Option<Self>> {
        let guard = store.lease()?;
        let width = width.clamp(1, 1 + rows(&guard)? / ROWS_PER_CONNECTION);
        if width == 1 {
            begin(&guard)?;
            let conns = vec![guard];
            return Ok(Some(Self { store, conns }));
        }
        let mut conns = open_all(store, width)?;
        for _ in 0..ATTEMPTS {
            // `data_version` moves on `guard` exactly when another connection commits. Unmoved
            // across every BEGIN, no commit separates any two of the snapshots.
            let before = data_version(&guard)?;
            for db in &conns {
                begin(db)?;
            }
            if data_version(&guard)? == before {
                store.give_back(guard);
                return Ok(Some(Self { store, conns }));
            }
            for db in &mut conns {
                db.execute_batch("ROLLBACK")?;
            }
        }
        store.give_back(guard);
        Ok(None)
    }

    /// [`map_file`] for every connection.
    pub fn map_file(&self) -> StoreResult<()> {
        for db in &self.conns {
            map_file(db)?;
        }
        Ok(())
    }

    /// The connection for the statements that are not split.
    pub fn first(&self) -> &Connection {
        &self.conns[0]
    }

    /// `f` over `items` on as many threads as there are connections; results keep the order.
    pub fn map<T, R, F>(&mut self, items: &[T], f: F) -> StoreResult<Vec<R>>
    where
        T: Sync,
        R: Send,
        F: Fn(&Connection, &T) -> StoreResult<R> + Sync,
    {
        let threads = self.conns.len().min(items.len());
        if threads <= 1 {
            return items.iter().map(|item| f(&self.conns[0], item)).collect();
        }
        let next = AtomicUsize::new(0);
        let work = |db: &Connection| -> StoreResult<Vec<(usize, R)>> {
            let mut done = Vec::new();
            loop {
                let i = next.fetch_add(1, Ordering::Relaxed);
                let Some(item) = items.get(i) else {
                    return Ok(done);
                };
                done.push((i, f(db, item)?));
            }
        };
        let work = &work;
        let (own, others) = self.conns.split_at_mut(1);
        let parts = std::thread::scope(|scope| {
            let running: Vec<_> = others[..threads - 1]
                .iter_mut()
                .map(|db| scope.spawn(move || work(db)))
                .collect();
            let mut parts = vec![work(&own[0])];
            parts.extend(running.into_iter().map(|t| match t.join() {
                Ok(part) => part,
                Err(panic) => std::panic::resume_unwind(panic),
            }));
            parts
        });
        let mut all: Vec<(usize, R)> = Vec::with_capacity(items.len());
        for part in parts {
            all.extend(part?);
        }
        all.sort_unstable_by_key(|(i, _)| *i);
        Ok(all.into_iter().map(|(_, r)| r).collect())
    }
}

fn open_all(store: &Store, width: usize) -> StoreResult<Vec<Connection>> {
    let mut conns = Vec::with_capacity(width);
    while conns.len() < width {
        let Some(idle) = store.idle() else {
            break;
        };
        conns.push(idle);
    }
    let missing = width - conns.len();
    if missing == 1 {
        conns.push(store.open_reader()?);
    } else if missing > 1 {
        let opened: Vec<StoreResult<Connection>> = std::thread::scope(|scope| {
            let running: Vec<_> = (0..missing)
                .map(|_| scope.spawn(|| store.open_reader()))
                .collect();
            running
                .into_iter()
                .map(|t| match t.join() {
                    Ok(db) => db,
                    Err(panic) => std::panic::resume_unwind(panic),
                })
                .collect()
        });
        for db in opened {
            conns.push(db?);
        }
    }
    Ok(conns)
}

impl Drop for Snapshot<'_> {
    fn drop(&mut self) {
        for db in self.conns.drain(..) {
            if db.execute_batch("ROLLBACK").is_ok() {
                self.store.give_back(db);
            }
        }
    }
}
