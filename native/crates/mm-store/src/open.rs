//! `SqliteBackend.initialize` for a search: the open, the version fence and the mismatch record.

use std::ffi::CStr;
use std::path::Path;
use std::sync::{Mutex, MutexGuard, PoisonError};
use std::time::Duration;

use mm_core::paths::{expanduser, fold_path_form, py_path};
use mm_core::sources::match_source_filter_value;
use rusqlite::functions::FunctionFlags;
use rusqlite::{Connection, OpenFlags};
use serde_json::Value;

use crate::desk::Messenger;
use crate::error::{StoreError, StoreResult};
use crate::identity::{
    Configured, Mismatch, Stamp, model_mismatch_for_stamp, policies_differ, stamp_int,
};
use crate::listed::namespaces_admit;
use crate::row::Columns;
use crate::snapshot::{ROWS_PER_CONNECTION, rows};
use crate::{ffi, rekey, schema, upgrade};

/// How long a statement waits for another process's lock, as in Python.
pub(crate) const BUSY_TIMEOUT: Duration = Duration::from_secs(10);

/// What `create_storage` passes to the backend.
#[derive(Debug, Clone)]
pub struct StoreConfig {
    /// `storage.sqlite_path` as configured; `~` is expanded here.
    pub sqlite_path: String,
    pub dimension: usize,
    pub embedding_provider: String,
    pub embedding_model: String,
    /// `embedding_policy_fingerprint(config.embedding)`.
    pub embedding_policy_fingerprint: String,
    pub embedding_max_sequence_tokens: Option<i64>,
    /// `search.tokenizer`.
    pub fts_tokenizer: String,
    pub bm25_path_fallback: bool,
    /// `indexing.extract_entities`.
    pub extract_entities: bool,
}

/// How the large scans run. Both give the same rows, scores and order.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum Scan {
    /// Split over threads, falling back to [`Scan::Sql`] for a store of an unexpected shape.
    #[default]
    Parallel,
    /// The statements Python runs.
    Sql,
}

pub struct Store {
    pub(crate) path: String,
    pub(crate) columns: Columns,
    /// The stored dimension, which the vector table has.
    pub(crate) dimension: usize,
    pub(crate) has_vectors: bool,
    pub(crate) stamp: Stamp,
    pub(crate) mismatch: Mismatch,
    pub(crate) configured: Configured,
    pub(crate) bm25_path_fallback: bool,
    pub(crate) scan: Scan,
    /// The keyword index has the definition whose ranks the parallel form reproduces.
    pub(crate) known_fts: bool,
    readers: Mutex<Vec<Connection>>,
    writer: Mutex<Option<Connection>>,
    /// The source keys have been looked at.
    keys: Mutex<bool>,
    /// Reaches a process that reads faster than this one can.
    pub(crate) messenger: Option<Messenger>,
    /// Readers map the file, which pays for a store that is read again and again.
    mapped: bool,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

pub(crate) fn connect(path: &str, flags: OpenFlags) -> rusqlite::Result<Connection> {
    let db = Connection::open_with_flags(path, flags | OpenFlags::SQLITE_OPEN_NO_MUTEX)?;
    db.busy_timeout(BUSY_TIMEOUT)?;
    Ok(db)
}

fn connect_with(vfs: &CStr, path: &str, flags: OpenFlags) -> rusqlite::Result<Connection> {
    let flags = flags | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let db = Connection::open_with_flags_and_vfs(path, flags, vfs)?;
    db.busy_timeout(BUSY_TIMEOUT)?;
    Ok(db)
}

fn equip(db: &Connection) -> rusqlite::Result<()> {
    db.create_scalar_function(
        "memtomem_source_match",
        2,
        FunctionFlags::SQLITE_UTF8 | FunctionFlags::SQLITE_DETERMINISTIC,
        |ctx| {
            let (filter, source) = (ctx.get_raw(0).as_str()?, ctx.get_raw(1).as_str()?);
            Ok(match_source_filter_value(filter, source))
        },
    )?;
    db.create_scalar_function(
        "memtomem_list_admit",
        3,
        FunctionFlags::SQLITE_UTF8 | FunctionFlags::SQLITE_DETERMINISTIC,
        |ctx| {
            let namespaces = ctx.get_raw(0).as_str_or_null()?;
            let hidden = ctx.get_or_create_aux(2, |value| {
                serde_json::from_str::<Vec<String>>(value.as_str().unwrap_or("[]"))
            })?;
            let asked = ctx.get_raw(1).as_str_or_null()?;
            Ok(namespaces_admit(namespaces, asked, &hidden))
        },
    )?;
    ffi::register_vec(db)?;
    ffi::register_fts(db)?;
    rusqlite::vtab::array::load_module(db)
}

/// Maps the database into memory, which pays only for a read of a large part of it: every
/// connection has a mapping of its own.
pub(crate) fn map_file(db: &Connection) -> rusqlite::Result<()> {
    if cfg!(unix) {
        db.pragma_update(None, "mmap_size", 1_i64 << 34)?;
    }
    Ok(())
}

const LEGACY_FTS: &str =
    "CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file, tokenize='unicode61')";

/// The stored definition of the keyword table with its white space folded.
fn fts_definition(db: &Connection) -> rusqlite::Result<String> {
    let sql: Option<String> = db.query_row(
        "SELECT sql FROM sqlite_master WHERE name='chunks_fts'",
        [],
        |r| r.get(0),
    )?;
    let words: Vec<_> = sql.iter().flat_map(|sql| sql.split_whitespace()).collect();
    Ok(words.join(" "))
}

/// `keyword_index_is_legacy`: the keyword table is the one stores had before its prefix index.
pub(crate) fn keyword_index_is_legacy(db: &Connection) -> rusqlite::Result<bool> {
    Ok(fts_definition(db)? == LEGACY_FTS)
}

fn known_fts(db: &Connection) -> rusqlite::Result<bool> {
    let sql = fts_definition(db)?;
    let base = LEGACY_FTS.trim_end_matches(')');
    Ok(sql == LEGACY_FTS || sql == format!("{base}, prefix='1 2 3')"))
}

impl Store {
    /// Opens the configured store as the Python CLI does, creating it when there is none.
    ///
    /// A store an older memtomem made is upgraded, as Python does on opening it. The entities of
    /// its notes are left to the caller ([`Store::entity_backfill`]), as Python leaves them to
    /// what it starts after the store.
    pub fn open(cfg: &StoreConfig) -> StoreResult<Self> {
        if cfg.fts_tokenizer != "unicode61" {
            return Err(StoreError::NeedsPython(format!(
                "search.tokenizer is {}, whose analyser exists only for Python",
                cfg.fts_tokenizer
            )));
        }
        let path = expanduser(Path::new(&py_path(&cfg.sqlite_path)))
            .map_err(|e| StoreError::Config(e.to_string()))?
            .to_string_lossy()
            .into_owned();
        if path.starts_with("file:") {
            return Err(StoreError::Config(
                "storage.sqlite_path is a `file:` URI, which memtomem does not support: set it \
                 to the absolute filesystem path of the database."
                    .into(),
            ));
        }
        if path == ":memory:" {
            return Err(StoreError::NeedsPython(
                "the store is an in-memory database".into(),
            ));
        }
        let path = std::path::absolute(&path)
            .map(|p| py_path(&p.to_string_lossy()))
            .map_err(|e| StoreError::startup_io(&e, "parent"))?;
        prepare_parent(Path::new(&path)).map_err(|e| StoreError::startup_io(&e, "parent"))?;

        let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE;
        let db = connect(&path, flags).map_err(|e| StoreError::from(e).startup("open"))?;
        owner_only(Path::new(&path));
        equip(&db).map_err(|e| StoreError::from(e).startup("extension"))?;
        schema::check_downgrade(&db).map_err(|e| e.startup("extension"))?;
        upgrade::refuse_under_live_peers(&db, Path::new(&path))
            .map_err(|e| e.startup("extension"))?;
        let configured = Configured {
            dimension: cfg.dimension as i64,
            provider: cfg.embedding_provider.clone(),
            model: cfg.embedding_model.clone(),
            policy: cfg.embedding_policy_fingerprint.clone(),
            max_tokens: cfg.embedding_max_sequence_tokens,
        };
        Self::load(db, path, cfg, configured)
    }

    fn load(
        db: Connection,
        path: String,
        cfg: &StoreConfig,
        configured: Configured,
    ) -> StoreResult<Self> {
        let at_schema = |e: StoreError| e.startup("schema");
        writable_wal(&db)?;
        let ready = (|| {
            // Another process may create the store meanwhile; what it made is judged then.
            if schema::is_empty(&db)? && schema::create(&db, &configured, cfg.extract_entities)? {
                return Ok(());
            }
            schema::adopt_stamp(&db, &configured)?;
            if schema::outdated(&db, &configured)? {
                upgrade::run(&db, &configured)?;
            }
            Ok(())
        })();
        ready.map_err(at_schema)?;
        Self::describe(db, path, cfg, configured).map_err(at_schema)
    }

    fn describe(
        db: Connection,
        path: String,
        cfg: &StoreConfig,
        configured: Configured,
    ) -> StoreResult<Self> {
        let stamp = schema::stamp(&db)?;
        if stamp.max_tokens.is_some() && stamp_int(stamp.max_tokens.as_ref()).is_none() {
            return Err(upgrade::unreadable());
        }
        let dim = stamp_int(stamp.dimension.as_ref()).unwrap_or(configured.dimension);
        let mismatch = Mismatch {
            dimension: (dim != configured.dimension).then_some((dim, configured.dimension)),
            model: model_mismatch_for_stamp(
                stamp.provider.as_deref(),
                stamp.model.as_deref(),
                &configured.provider,
                &configured.model,
            ),
            policy: stamp
                .policy
                .clone()
                .filter(|p| policies_differ(Some(p), &configured.policy))
                .map(|p| (p, stamp_int(stamp.max_tokens.as_ref()))),
        };
        let names: Vec<String> = db
            .prepare("SELECT name FROM pragma_table_info('chunks')")?
            .query_map([], |r| r.get(0))?
            .collect::<Result<_, _>>()?;
        let has_vectors = db.query_row(
            "SELECT EXISTS (SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_vec')",
            [],
            |r| r.get(0),
        )?;
        let known_fts = known_fts(&db)?;
        Ok(Self {
            path,
            columns: Columns::new(&names),
            dimension: usize::try_from(dim).unwrap_or(0),
            has_vectors,
            stamp,
            mismatch,
            configured,
            bm25_path_fallback: cfg.bm25_path_fallback,
            scan: Scan::default(),
            known_fts,
            readers: Mutex::new(Vec::new()),
            writer: Mutex::new(Some(db)),
            keys: Mutex::new(false),
            messenger: None,
            mapped: false,
        })
    }

    /// The part of a store that the large reads need, for a [`crate::Desk`]. Nothing is judged:
    /// the process that asks has opened the store itself.
    pub(crate) fn attach(path: &str, dimension: usize) -> StoreResult<Self> {
        let db = connect(path, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
        equip(&db)?;
        let cfg = StoreConfig {
            sqlite_path: path.to_owned(),
            dimension,
            embedding_provider: String::new(),
            embedding_model: String::new(),
            embedding_policy_fingerprint: String::new(),
            embedding_max_sequence_tokens: None,
            fts_tokenizer: String::new(),
            bm25_path_fallback: true,
            extract_entities: false,
        };
        let configured = Configured {
            dimension: dimension as i64,
            provider: String::new(),
            model: String::new(),
            policy: String::new(),
            max_tokens: None,
        };
        let mut store = Self::describe(db, path.to_owned(), &cfg, configured)?;
        // Nothing here writes.
        *lock(&store.writer) = None;
        store.dimension = dimension;
        store.mapped = true;
        Ok(store)
    }

    pub(crate) fn schema_version(&self) -> StoreResult<i64> {
        self.read(|db| Ok(db.query_row("PRAGMA schema_version", [], |r| r.get(0))?))
    }

    /// Lets another process make the large reads.
    pub fn with_messenger(mut self, messenger: Messenger) -> Self {
        self.messenger = Some(messenger);
        self
    }

    /// Chooses how the large scans run.
    pub fn with_scan(mut self, scan: Scan) -> Self {
        self.scan = scan;
        self
    }

    /// The database file, absolute.
    pub fn path(&self) -> &str {
        &self.path
    }

    /// `SqliteBackend.embedding_mismatch`.
    pub fn embedding_mismatch(&self) -> Option<Value> {
        self.mismatch
            .to_value(&self.stamp, self.dimension as i64, &self.configured)
    }

    /// The provider, model and dimension of `stored_embedding_info`.
    pub(crate) fn stored_embedding(&self) -> (String, String, i64) {
        let (stamp, dimension) = (&self.stamp, self.dimension as i64);
        if stamp.provider.is_none() && stamp.model.is_none() {
            let configured = &self.configured;
            return (
                configured.provider.clone(),
                configured.model.clone(),
                dimension,
            );
        }
        let text = |value: &Option<String>| value.clone().unwrap_or_default();
        (text(&stamp.provider), text(&stamp.model), dimension)
    }

    /// `SqliteBackend.dense_enabled`.
    pub fn dense_enabled(&self) -> bool {
        self.has_vectors
    }

    /// Whether reading all of it takes less than opening another connection.
    pub fn is_small(&self) -> StoreResult<bool> {
        self.read(|db| Ok(rows(db)? < ROWS_PER_CONNECTION))
    }

    /// Moves the sources stored under a key Python would move on opening the store: on macOS, one
    /// spelled in a Unicode form that is not NFC. Returns whether any did, which what was read
    /// before does not show. Only the first call looks; it reads every source key once and is
    /// best made while something else runs.
    pub fn settle_source_keys(&self) -> StoreResult<bool> {
        if !mm_core::paths::FOLDS_UNICODE_FORMS {
            return Ok(false);
        }
        let mut settled = lock(&self.keys);
        if *settled {
            return Ok(false);
        }
        if self.ask_keys() {
            *settled = true;
            return Ok(false);
        }
        let moved = if self.read(legacy_key)? {
            self.write(rekey::run).map_err(|e| e.startup("schema"))? > 0
        } else {
            false
        };
        *settled = true;
        Ok(moved)
    }

    /// Opens a query-only connection, as `_open_read_connection` does.
    pub(crate) fn open_reader(&self) -> StoreResult<Connection> {
        // Without CREATE: a store removed meanwhile is an error, not a new empty one.
        let flags = OpenFlags::SQLITE_OPEN_READ_WRITE;
        let db = match ffi::map_vfs().filter(|_| self.mapped) {
            Some(vfs) => connect_with(vfs, &self.path, flags)?,
            None => connect(&self.path, flags)?,
        };
        equip(&db)?;
        db.pragma_update(None, "query_only", true)?;
        if self.mapped {
            map_file(&db)?;
        }
        Ok(db)
    }

    /// An idle reader, if there is one.
    pub(crate) fn idle(&self) -> Option<Connection> {
        lock(&self.readers).pop()
    }

    pub(crate) fn lease(&self) -> StoreResult<Connection> {
        self.idle().map_or_else(|| self.open_reader(), Ok)
    }

    pub(crate) fn give_back(&self, db: Connection) {
        lock(&self.readers).push(db);
    }

    /// `f` on a query-only connection. A statement that returns chunks to a caller carries the
    /// fragments of [`crate::sql`].
    pub fn read<T>(&self, f: impl FnOnce(&Connection) -> StoreResult<T>) -> StoreResult<T> {
        let db = self.lease()?;
        let out = f(&db);
        self.give_back(db);
        out
    }

    /// [`Store::write`], waiting at most `wait` for another process's lock.
    pub(crate) fn write_within<T>(
        &self,
        wait: Duration,
        f: impl FnOnce(&Connection) -> StoreResult<T>,
    ) -> StoreResult<T> {
        self.write(|db| {
            db.busy_timeout(wait)?;
            let out = f(db);
            db.busy_timeout(BUSY_TIMEOUT)?;
            out
        })
    }

    /// `f` on the connection that may write. It opens its own transaction.
    pub fn write<T>(&self, f: impl FnOnce(&Connection) -> StoreResult<T>) -> StoreResult<T> {
        let mut slot = lock(&self.writer);
        if slot.is_none() {
            let db = connect(&self.path, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
            equip(&db)?;
            db.execute_batch("PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON")?;
            *slot = Some(db);
        }
        match slot.as_ref() {
            Some(db) => f(db),
            None => Err(StoreError::NeedsPython("the store is closed".into())),
        }
    }
}

/// The connection settings of the writer. Python stamps the schema under the write lock on every
/// open, so it fails on a store it may not write to, and so does this.
fn writable_wal(db: &Connection) -> StoreResult<()> {
    db.execute_batch(
        "PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=1000; \
         PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON",
    )
    .map_err(|e| StoreError::from(e).startup("journal"))?;
    if db
        .is_readonly(rusqlite::MAIN_DB)
        .map_err(|e| StoreError::from(e).startup("schema"))?
    {
        return Err(StoreError::Startup {
            reason_code: "storage_permission_denied",
            stage: "schema",
            sqlite_code: Some(rusqlite::ffi::SQLITE_READONLY),
        });
    }
    Ok(())
}

/// Whether any stored source key is not the key this platform folds it to.
pub(crate) fn legacy_key(db: &Connection) -> StoreResult<bool> {
    // One transaction for all the statements: beginning one costs more than the statement.
    let _snapshot = match db.is_autocommit() {
        true => Some(db.unchecked_transaction()?),
        false => None,
    };
    let mut next = db.prepare(
        "SELECT source_file FROM chunks WHERE source_file > ? \
                               ORDER BY source_file LIMIT 1",
    )?;
    let mut key = String::new();
    loop {
        let mut rows = next.query([key.as_str()])?;
        let Some(row) = rows.next()? else {
            return Ok(false);
        };
        let found: String = row.get(0)?;
        if fold_path_form(&found) != found {
            return Ok(true);
        }
        key = found;
    }
}

fn prepare_parent(path: &Path) -> std::io::Result<()> {
    let Some(parent) = path.parent() else {
        return Ok(());
    };
    if parent.exists() {
        return if parent.is_dir() {
            Ok(())
        } else {
            Err(std::io::ErrorKind::AlreadyExists.into())
        };
    }
    if let Some(above) = parent.parent() {
        std::fs::create_dir_all(above)?;
    }
    #[cfg(unix)]
    let made = {
        use std::os::unix::fs::DirBuilderExt;
        std::fs::DirBuilder::new().mode(0o700).create(parent)
    };
    #[cfg(not(unix))]
    let made = std::fs::create_dir(parent);
    match made {
        Err(e) if e.kind() != std::io::ErrorKind::AlreadyExists => Err(e),
        _ => Ok(()),
    }
}

/// Restricts the database file to its owner, where the filesystem allows it.
fn owner_only(path: &Path) {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(path).map(|m| m.permissions().mode() & 0o7777);
        if mode.is_ok_and(|m| m != 0o600) {
            let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
        }
    }
    #[cfg(windows)]
    let _ = path;
}
