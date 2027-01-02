"""SQLite storage backend with FTS5 (BM25) + sqlite-vec (vector search)."""

from __future__ import annotations

from memtomem.config import IndexingConfig

import asyncio
import functools
import contextvars
import errno
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Collection
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterator, Mapping, Sequence, TypeGuard, TypeVar
from uuid import UUID

import sqlite_vec

from memtomem._store_identity import is_file_uri_target
from memtomem.embedding.identity import (
    STALE_PROCESS_FIX,
    EmbeddingIdentity,
    embedding_identity_complete,
    model_mismatch_for_stamp,
)
from memtomem.config import StorageConfig
from memtomem.errors import (
    ConfigError,
    EmbeddingDimensionMismatchError,
    EmbeddingPolicyChangedError,
    SchemaDowngradeError,
    SearchDeadlineExceeded,
    StaleQueryEmbeddingError,
    StorageError,
    StorageStartupError,
    TransactionOwnedError,
)
from memtomem.storage.base import (
    WRITER_WAIT_S,
    ChunkKeyRow,
    NamespaceAssignResult,
    NamespaceChunkCandidate,
    NamespaceRenameResult,
    VisiblePool,
)
from memtomem.models import (
    CONSOLIDATED_SUFFIX,
    ORIGIN_CONSOLIDATION_POLICY,
    Chunk,
    ChunkMetadata,
    ChunkType,
    NamespaceFilter,
    ScopeFilter,
)
from memtomem.storage import fts_tokenizer as _fts
from memtomem.storage.fts_tokenizer_record import (
    fts_index_is_empty,
    note_fts_rows_written,
    read_fts_tokenizers,
    replace_fts_tokenizers,
)
from memtomem.storage.sqlite_helpers import (
    decode_tags_column,
    deserialize_f32,
    fold_path_form,
    fts_source_text,
    match_source_filter_value,
    namespace_sql,
    norm_path,
    placeholders,
    quote_ident,
    serialize_f32,
    source_namespaces_admit_sql,
    tags_column_is_empty,
    utc_stamp,
)
from memtomem.storage.orphan_gc import (
    OrphanProjectReport,
    SweepResult,
    find_orphan_project_roots,
    sweep_orphan_project_root,
)
from memtomem.storage.legacy_source_keys import (
    SourceKeyLookup,
    StoredSpelling,
    probe_legacy_source_keys,
    rekey_legacy_source_keys,
    use_preprobed_legacy_keys,
)
from memtomem.storage.sqlite_meta import MetaManager
from memtomem.storage.sqlite_namespace import NamespaceOps
from memtomem.storage.sqlite_scope import scope_context_sql
from memtomem.storage.sqlite_search_ops import (  # noqa: F401
    EXACT_FALLBACK_MAX_CANDIDATES,
    VEC_MAX_KNN_K,
    _FTS_CONTENT_COLUMN,
    _FTS_SOURCE_COLUMN,
    _VEC_K_TOO_LARGE,
    _VISIBLE_SOURCE,
    _VISIBLE_SOURCE_C,
    SearchOpsMixin,
    _chunk_ids_param,
    _chunk_ids_sql,
    _column_match,
    _metadata_filter_sql,
    _restrict_to_column,
    _tags_any_param,
    _tags_any_sql,
)
from memtomem.storage.sqlite_source_holds_ops import SourceHoldOps, _existing_store_uri
from memtomem.storage.sqlite_visibility import (
    NOT_WITHHELD_CHUNKS,
    VISIBLE_SOURCE_PATH,
    project_local_path_sql,
    visible_path_sql,
)
from memtomem.storage.mixins import (
    AnalyticsMixin,
    DeferredReindexMixin,
    EntityMixin,
    EvalCaseMixin,
    FormationMixin,
    HermesMirrorMixin,
    HistoryMixin,
    IdempotencyMixin,
    MaintenanceRunMixin,
    PolicyMixin,
    RelationMixin,
    UpdateCoverageMixin,
    ScheduleMixin,
    ScratchMixin,
    SessionMixin,
    ShareLinkMixin,
)
from memtomem.storage.schema_peers import refuse_migration_under_live_peers
from memtomem.storage.sqlite_schema import (
    CREATE_CHUNKS_FTS_SQL,
    LEGACY_CHUNKS_FTS_STORED_SQL,
    check_schema_downgrade,
    create_tables,
)

logger = logging.getLogger(__name__)

# Ids per ``IN (...)`` batch. SQLite's default host-parameter ceiling is 999
# before 3.32 and 32766 after; staying under the lower one keeps the query
# valid on every runtime this package supports rather than on the newest.
_SQL_MAX_PARAMS = 900

# Chunk-size buckets of ``get_chunk_size_distribution`` and ``get_listed_stats``,
# by a token estimate of ``LENGTH(content) / 3``.
_CHUNK_SIZE_BUCKETS = ("0-32", "32-64", "64-128", "128-256", "256-512", "512-1024", "1024+")
_CHUNK_SIZE_BUCKET_SQL = (
    "CASE "
    "WHEN LENGTH(content)/3 < 32 THEN '0-32' "
    "WHEN LENGTH(content)/3 < 64 THEN '32-64' "
    "WHEN LENGTH(content)/3 < 128 THEN '64-128' "
    "WHEN LENGTH(content)/3 < 256 THEN '128-256' "
    "WHEN LENGTH(content)/3 < 512 THEN '256-512' "
    "WHEN LENGTH(content)/3 < 1024 THEN '512-1024' "
    "ELSE '1024+' END"
)

_T = TypeVar("_T")


def _path_held_or_pending(db: sqlite3.Connection, source: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM held_sources WHERE source_file=? "
            "UNION ALL SELECT 1 FROM pending_source_checks WHERE source_file=? LIMIT 1",
            (source, source),
        ).fetchone()
        is not None
    )


def _param_batches(values: Sequence[_T]) -> Iterator[Sequence[_T]]:
    """Slice *values* into runs that fit one ``IN (...)`` clause.

    Every caller of this hands over a list whose length is chosen by the data
    rather than by the code — a file's whole row set, a namespace's, an MCP
    argument — so a single ``IN (?, ?, ...)`` turns a large input into
    ``too many SQL variables`` instead of a slow call (#2265). Reads
    ``_SQL_MAX_PARAMS`` at call time so a test can shrink it and observe the
    split on a build whose real ceiling is 32766.
    """
    for start in range(0, len(values), _SQL_MAX_PARAMS):
        yield values[start : start + _SQL_MAX_PARAMS]


__all__ = ["SqliteBackend"]


# Batch size for streaming rebuild_fts — bounds peak memory regardless of
# corpus size (issue #278). 1000 rows × typical chunk width stays well under
# a megabyte while keeping round-trip overhead negligible.
_REBUILD_FTS_BATCH_SIZE = 1000

# How many times one rebuild_fts call redoes its pass when the backend's
# tokenizer changes underneath it before it gives up (see rebuild_fts).
_REBUILD_FTS_ATTEMPTS = 3


# Prefix for per-source AI summary records in the ``_memtomem_meta`` k/v
# table. The full key is ``ai_summary:<norm_path(source)>`` so a prefix
# scan (``key LIKE 'ai_summary:%'``) cleanly separates summary rows from
# the embedding-meta keys that share the same table.
_AI_SUMMARY_KEY_PREFIX = "ai_summary:"

# Ids per ``… IN (?, ?, …)`` when counting vector-less chunks. SQLite's
# host-parameter limit is 999 on builds older than 3.32, and one index run can
# skip far more chunks than that. Mirrors ``_DELETE_BATCH`` in
# ``sqlite_namespace.py``.
_MISSING_VECTOR_BATCH = 500


#: Identifier quoting for interpolated table/column names. Defined in
#: ``sqlite_helpers`` so the ops modules can share it; the module-local name
#: is kept because every call site here reads ``_quote_ident``.
_quote_ident = quote_ident


def _is_virtual_table_sql(sql: str | None) -> bool:
    """True if a ``sqlite_master.sql`` string declares a virtual table.

    Token-based (not ``startswith``) so casing/whitespace of the stored DDL
    cannot misclassify. The ``sql`` text is present regardless of whether the
    virtual table's module is currently registered on the connection.
    """
    if not sql:
        return False
    return sql.upper().split()[:3] == ["CREATE", "VIRTUAL", "TABLE"]


def _is_missing_module_error(exc: sqlite3.OperationalError) -> bool:
    """True only for the ``no such module`` case (a vtab whose module is absent).

    Used to positively classify the fail-closed fallback path in ``reset_all``
    so unrelated ``OperationalError``s (corruption, I/O, locking) re-raise
    instead of triggering shadow-table surgery.
    """
    return "no such module" in str(exc).lower()


# The backend opens ``sqlite_path`` without URI parsing, so on a build where URI
# filenames are off a ``file:`` spelling is a literal name relative to the cwd,
# and on one where they are on, the name ``database_list`` reports drops the
# URI's options. Neither can be pinned for the connections opened after the
# writer, and whether URI filenames are on cannot be read reliably (#3977).
FILE_URI_STORE_REFUSAL = (
    "storage.sqlite_path is a `file:` URI, which memtomem does not support: "
    "set it to the absolute filesystem path of the database."
)


def _classify_startup_error(exc: BaseException, stage: str) -> StorageStartupError:
    sqlite_code = getattr(exc, "sqlite_errorcode", None)
    base_code = sqlite_code & 0xFF if isinstance(sqlite_code, int) else None
    os_errno = getattr(exc, "errno", None)

    if (
        isinstance(exc, PermissionError)
        or os_errno in {errno.EACCES, errno.EPERM}
        or base_code == sqlite3.SQLITE_READONLY
    ):
        reason = "storage_permission_denied"
    elif base_code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        reason = "storage_locked"
    elif (
        isinstance(exc, (FileNotFoundError, NotADirectoryError))
        or os_errno in {errno.ENOENT, errno.ENOTDIR}
        or base_code in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR}
    ):
        reason = "storage_path_unavailable"
    else:
        # Some Python/SQLite builds omit ``sqlite_errorcode``. Keep a narrow
        # compatibility fallback without exposing the original message.
        text = str(exc).lower()
        if "readonly" in text or "permission denied" in text:
            reason = "storage_permission_denied"
        elif "database is locked" in text or "database table is locked" in text:
            reason = "storage_locked"
        elif "unable to open database" in text or "disk i/o" in text:
            reason = "storage_path_unavailable"
        else:
            reason = "storage_unavailable"

    return StorageStartupError(
        reason_code=reason,
        stage=stage,
        retryable=reason == "storage_locked",
        sqlite_code=sqlite_code if isinstance(sqlite_code, int) else None,
    )


def _ai_summary_key(source_file: Path | str, *, as_stored: bool = False) -> str:
    # ``as_stored``: the caller already holds the stored key (taken before a
    # slow step), and resolving it again could name a different file.
    key = str(source_file) if as_stored else norm_path(Path(source_file))
    return f"{_AI_SUMMARY_KEY_PREFIX}{key}"


def _rebuild_fts_retrieval(content: str, hierarchy_json: str) -> str:
    """Prefix ``content`` with its heading hierarchy for FTS indexing."""
    if hierarchy_json:
        try:
            h = json.loads(hierarchy_json)
            if h:
                return " > ".join(h) + "\n\n" + content
        except (ValueError, TypeError):
            pass
    return content


def _policies_differ(stored: str | None, configured: str) -> TypeGuard[str]:
    """Whether two policy fingerprints conflict; a missing side is unknown, not a conflict."""
    return bool(configured and stored is not None and stored != configured)


def _stamp_int(rows: Mapping[str, str], key: str) -> int | None:
    """An integer stamp row, or None when it is absent or malformed."""
    try:
        return int(rows[key])
    except (KeyError, TypeError, ValueError):
        return None


class SqliteBackend(
    SearchOpsMixin,
    SessionMixin,
    ScratchMixin,
    IdempotencyMixin,
    RelationMixin,
    ShareLinkMixin,
    AnalyticsMixin,
    HistoryMixin,
    EvalCaseMixin,
    EntityMixin,
    PolicyMixin,
    ScheduleMixin,
    FormationMixin,
    MaintenanceRunMixin,
    UpdateCoverageMixin,
    HermesMirrorMixin,
    DeferredReindexMixin,
):
    def __init__(
        self,
        config: StorageConfig,
        dimension: int = 768,
        embedding_provider: str = "",
        embedding_model: str = "",
        *,
        embedding_policy_fingerprint: str = "",
        embedding_max_sequence_tokens: int | None = None,
        strict_dim_check: bool = True,
        adopt_unpopulated_embedding_stamp: bool = False,
        chunk_budget_config: "IndexingConfig | None" = None,
        fts_tokenizer: str = "unicode61",
        bm25_path_fallback: bool = True,
        rejected_embedding_config: Sequence[str] = (),
    ) -> None:
        self._config = config
        # Files whose embedding settings were left out of the ones given here.
        # Advice about a mismatch names them, because a reset is refused (#4458).
        self.set_rejected_embedding_config(rejected_embedding_config)
        # This backend's FTS tokenizer, from ``search.tokenizer``. Index-time
        # and query-time tokenization have to agree per database, and the
        # backend that indexes a database is the one that queries it, so the
        # choice lives here rather than in a process global (#3018).
        self._fts_tokenizer = _fts.validate_tokenizer(fts_tokenizer)
        # Whether ``bm25_search`` falls back to the ``source_file`` column when
        # no chunk's content matches (#2224). Off for a store whose file names
        # are its own bookkeeping, which can still spell a word a caller types
        # (#3205).
        self._bm25_path_fallback = bm25_path_fallback
        self._chunk_budget_config = chunk_budget_config
        self._configured_dimension = dimension
        self._dimension = dimension
        self._chunk_column_positions: dict[str, int] = {}
        self._embedding_provider = embedding_provider
        self._embedding_model = embedding_model
        self._embedding_policy_fingerprint = embedding_policy_fingerprint
        self._embedding_max_sequence_tokens = embedding_max_sequence_tokens
        # Relaxed mode is used by recovery tooling (``mm embedding-reset``)
        # to observe and fix a dim=0 / real-provider mismatch; production
        # entry points keep the default strict behavior so startup fails
        # fast with a remediation message. See issue #298.
        self._strict_dim_check = strict_dim_check
        # Ordinary component builds let a store that is stamped dim=0 and
        # currently holds no chunks take the configured embedding identity
        # instead of reporting a mismatch whose reset would destroy nothing
        # (#2416). Recovery and probe opens keep the default so they observe
        # the stamp as recorded.
        self._adopt_unpopulated_embedding_stamp = adopt_unpopulated_embedding_stamp
        self._db: sqlite3.Connection | None = None
        self._dim_mismatch: tuple[int, int] | None = None  # (stored, configured)
        self._model_mismatch: tuple[str, str, str, str] | None = (
            None  # (stored_prov, stored_model, cfg_prov, cfg_model)
        )
        self._policy_mismatch: tuple[str, str, int | None, int | None] | None = None
        # (provider, model) as recorded when this backend opened the store.
        # ``_model_mismatch`` is not set when the configured provider or model is
        # empty, as with ``provider="none"``, and the stored identity can still
        # differ from the configured one then (#4094).
        self._stored_identity: tuple[str, str] | None = None
        # Whether the store recorded a policy row when this backend opened it
        # (#2619). Read only while a mismatch is being reported, and never
        # updated: a successful reset or revert clears the report, so the
        # snapshot cannot outlive it there. After a failed one it can at worst
        # report a row that was written as unknown, never a missing row as
        # recorded.
        self._stored_policy_recorded = True
        # The stamp rows this backend last read at open or wrote itself, and
        # whether a refused write then found others (#4444). See
        # ``_stamp_left_baseline``.
        self._stamp_baseline: dict[str, str] = {}
        # Full stamp snapshot from the open or last refused write (#4466), so
        # ``embedding_mismatch["stored"]`` reflects one coherent store state
        # rather than mixing fields across opens/refusals.
        self._stored_stamp: dict[str, str] | None = None
        self._mismatch_changed_while_open = False
        self._meta: MetaManager | None = None
        self._holds: SourceHoldOps | None = None
        self._ns: NamespaceOps | None = None
        # ``transaction()`` is task-affine.  The owner is also the guard for
        # the single shared writer connection: another coroutine must never
        # observe, commit, or roll back this task's pending writes.
        self._transaction_owner: asyncio.Task[Any] | None = None
        # Held for the whole owner span: acquired before ``_transaction_owner``
        # is set, released after it is cleared. Its FIFO queue is where
        # ``transaction(wait=...)`` callers wait (#2860).
        self._writer_lock: asyncio.Lock = asyncio.Lock()
        self._read_pool: list[sqlite3.Connection] = []
        self._read_pool_idx = 0
        self._read_pool_lock = threading.Lock()
        self._in_use_readers: set[int] = set()
        # Readers opened for one owner lease on an exhausted pool (#2863), by
        # ``id(conn)`` while open, so their SQL is offloaded as a pooled reader's is.
        self._private_readers: set[int] = set()
        # What every connection opened after the writer opens: the readers, the
        # FTS rebuild and the watcher's journal writer. For a file path, the file
        # the writer opened, as SQLite names it: spelling ``sqlite_path`` again
        # could name another file after a chdir or a symlink retarget.
        self._reader_target: str | None = None
        # The path ``initialize`` opened, made absolute once against the cwd
        # it read (symlinks not resolved): what ``db_path`` reports while open.
        self._opened_path: Path | None = None
        self._active_readers: int = 0
        self._readers_drained: asyncio.Event = asyncio.Event()
        self._readers_drained.set()
        self._reader_waiters: deque[asyncio.Future[None]] = deque()
        self._closing: bool = False
        # In-process serialization for tag-management read-modify-write
        # paths (rename / delete / merge) and ``auto_tag_storage`` so they
        # can't interleave on the same chunks.tags column. Cross-process
        # safety still falls back to SQLite's WAL file lock — this is a
        # single-process invariant only.
        self._tag_write_lock: asyncio.Lock = asyncio.Lock()
        # Invariant: _has_vec_table is True iff sqlite_master contains 'chunks_vec',
        # which holds iff self._dimension > 0. Maintained by initialize(),
        # reset_embedding_meta(), and reset_all() — all three must update this
        # flag in lockstep with the underlying DROP/CREATE.
        self._has_vec_table: bool = False
        # Per-read-connection memo of ``count(*) FROM chunks_vec``, keyed by
        # ``id(conn)`` and guarded by that connection's ``PRAGMA data_version``
        # — see _cached_vec_row_count for why this is safe to cache at all.
        self._vec_count_cache: dict[int, tuple[int, int]] = {}
        # Last ``PRAGMA data_version`` at which each connection's schema stamp
        # was checked, and the refusal once another process migrated past us.
        self._schema_checked_at: dict[int, int] = {}
        self._schema_superseded: str | None = None
        # The same refusal as callers may see it (``Mem2MemError.public_message``),
        # built from the vetted text of the error that tripped it — never from
        # its ``str()``, so an unvetted refusal stays unvetted when re-raised.
        self._schema_superseded_public: str | None = None

    async def initialize(self) -> None:
        db_path = Path(self._config.sqlite_path).expanduser()
        if is_file_uri_target(db_path):
            # Before anything is created or opened and before any state changes,
            # and outside the ``try`` below, which would reclassify it as a
            # storage failure.
            raise ConfigError.vetted(FILE_URI_STORE_REFUSAL)
        self._closing = False
        self._reader_target = None
        self._opened_path = None
        stage = "parent"
        try:
            # One read of the cwd decides every use below and ``db_path``: a
            # relative spelling joined to the cwd again later could name another
            # directory (#4014). Inside the ``try``, so a removed cwd is
            # classified like any other startup failure.
            if str(db_path) != ":memory:":
                db_path = db_path.absolute()
            db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

            stage = "open"
            self._db = sqlite3.connect(str(db_path), timeout=10)
            self._opened_path = db_path
            # SQLite's absolute, symlink-resolved name for the file it opened.
            # ``:memory:`` reports "".
            opened = next(
                (row[2] for row in self._db.execute("PRAGMA database_list") if row[1] == "main"),
                "",
            )
            self._reader_target = opened or str(db_path)
            self._db.create_function(
                "memtomem_source_match", 2, match_source_filter_value, deterministic=True
            )
            self._db.create_function(
                "memtomem_list_admit", 3, source_namespaces_admit_sql, deterministic=True
            )
            # Writer only: used by the conditional tag ``UPDATE``.
            self._db.create_function(
                "memtomem_tags_empty", 1, tags_column_is_empty, deterministic=True
            )
            # Restrict DB file to owner-only access
            try:
                db_path.chmod(0o600)
            except OSError:
                pass  # May fail on some filesystems

            stage = "extension"
            self._db.enable_load_extension(True)
            try:
                sqlite_vec.load(self._db)
            finally:
                self._db.enable_load_extension(False)
            # Downgrade fence before any write — the journal-mode PRAGMAs
            # below mutate the DB file, and a refused open (newer DB, older
            # binary) must leave it byte-identical for the newer release.
            check_schema_downgrade(self._db)
            # Still read-only: refuse to migrate while an older server has the
            # file open, before anything below can write to it (#2564).
            await refuse_migration_under_live_peers(self._db, db_path)

            stage = "journal"
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA wal_autocheckpoint=1000")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA foreign_keys=ON")

            # Read-only connection pool for concurrent search operations
            stage = "read_pool"
            for _ in range(3):
                try:
                    rconn = self._open_read_connection()
                except Exception as exc:
                    # Never publish a reader that lacks sqlite-vec: round-robin
                    # dense searches would then fail nondeterministically only
                    # when they land on that one connection.
                    logger.warning("Discarding unusable read pool connection: %s", exc)
                    continue
                self._read_pool.append(rconn)
            if not self._read_pool:
                raise StorageError("No SQLite read connection could load sqlite-vec")

            stage = "schema"
            self._meta = MetaManager(
                self._get_db,
                commit=self._commit_if_standalone,
                write_guard=self._rolls_back_if_standalone,
            )
            self._holds = SourceHoldOps(
                self._get_db,
                commit=self._commit_if_standalone,
                write_guard=self._rolls_back_if_standalone,
                in_transaction=lambda: self._in_transaction,
                lease_read_db=self._lease_read_db,
                lease_txn_read_db=self._lease_txn_read_db,
                check_schema_current=self._check_schema_current,
                sqlite_path_getter=lambda: self._reader_target,
            )
            self._ns = NamespaceOps(
                self._get_db,
                lambda: self._has_vec_table,
                lambda: self._in_transaction,
                lease_txn_read_db=self._lease_txn_read_db,
                get_db_after_wait=lambda: self._get_db_after_wait(wait=WRITER_WAIT_S),
            )

            # A second ``initialize()`` on one instance reports this open only.
            self.clear_embedding_mismatch()
            self._dimension = self._configured_dimension
            if self._adopt_unpopulated_embedding_stamp:
                self._adopt_unpopulated_embedding_stamp_if_eligible()
            stamp: dict[str, str] = {}
            self._dimension, self._dim_mismatch, self._model_mismatch = create_tables(
                self._db,
                self._meta,
                self._dimension,
                self._embedding_provider,
                self._embedding_model,
                embedding_policy_fingerprint=self._embedding_policy_fingerprint,
                embedding_max_sequence_tokens=self._embedding_max_sequence_tokens,
                strict_dim_check=self._strict_dim_check,
                stamp_out=stamp,
            )
            # Captured inside create_tables()'s snapshot transaction (#4466).
            self._stamp_baseline = self._identity_rows(stamp)
            self._record_stored_stamp(stamp)
            # Main and bounded-chunking installations appended different columns
            # at position 24. SELECT * readers must follow this DB's actual order.
            self._chunk_column_positions = {
                column[1]: column[0] for column in self._db.execute("PRAGMA table_info(chunks)")
            }
            stored_policy = stamp.get("embedding_policy_fingerprint")
            stored_max_raw = stamp.get("embedding_max_sequence_tokens")
            stored_max = int(stored_max_raw) if stored_max_raw is not None else None
            if self._policy_differs(stored_policy):
                self._set_policy_mismatch(stored_policy, stored_max)
            self._has_vec_table = self._dimension > 0
            # Every open, not once: keys written unfolded later (by a build
            # from before folding, or on a platform that does not fold) are
            # moved the next time this one opens the store (#2926).
            preprobed = await probe_legacy_source_keys(self._db)
            with use_preprobed_legacy_keys(preprobed):
                rekey_legacy_source_keys(self._db)
            self._source_keys = SourceKeyLookup(self._db)
        except (EmbeddingDimensionMismatchError, SchemaDowngradeError):
            self._discard_partial_connections()
            raise
        except BaseException as exc:
            self._discard_partial_connections()
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            raise _classify_startup_error(exc, stage) from exc

    def _policy_differs(self, stored_policy: str | None) -> TypeGuard[str]:
        """Whether *stored_policy* disagrees with the policy this backend embeds under.

        The one comparison both the open-time check and the write-time fence
        use, so the two cannot disagree. Only the fingerprint is compared:
        an empty configured fingerprint or an absent stored row is not a
        mismatch, and neither is a ``max_sequence_tokens``-only difference.
        """
        return _policies_differ(stored_policy, self._embedding_policy_fingerprint)

    def _record_stored_stamp(self, rows: Mapping[str, str]) -> None:
        """Record the stored stamp snapshot read at open or on a fence refusal (#4466)."""
        self._stored_stamp = dict(rows)
        stored_provider = rows.get("embedding_provider")
        stored_model = rows.get("embedding_model")
        self._stored_identity = (
            (stored_provider or "", stored_model or "")
            if (stored_provider is not None or stored_model is not None)
            else None
        )
        self._stored_policy_recorded = rows.get("embedding_policy_fingerprint") is not None

    def _set_policy_mismatch(self, stored_policy: str, stored_max: int | None) -> None:
        self._policy_mismatch = (
            stored_policy,
            self._embedding_policy_fingerprint,
            stored_max,
            self._embedding_max_sequence_tokens,
        )

    _STAMP_KEYS = (
        "embedding_dimension",
        "embedding_provider",
        "embedding_model",
        "embedding_policy_fingerprint",
        "embedding_max_sequence_tokens",
    )

    def _read_stamp_rows(self, db: sqlite3.Connection) -> dict[str, str]:
        """The embedding stamp as *db* sees it now; absent rows are absent keys."""
        return dict(
            db.execute(
                "SELECT key, value FROM _memtomem_meta WHERE key IN (?,?,?,?,?)",
                self._STAMP_KEYS,
            ).fetchall()
        )

    @staticmethod
    def _identity_rows(rows: Mapping[str, str]) -> dict[str, str]:
        """The rows that say which vectors a store holds; the token cap is only reported."""
        return {key: value for key, value in rows.items() if key != "embedding_max_sequence_tokens"}

    def _stamp_left_baseline(self, rows: Mapping[str, str]) -> bool:
        """Whether *rows* are not the stamp this backend last read at open or wrote itself.

        What separates a mismatch that was there when this process opened the
        store from one that appeared under it. The first is the operator's to
        resolve from here, by a reset if they choose. After the second this
        process holds settings the store has moved away from, and a reset from
        it would drop the vectors built since (#4444). Sticky once a refused
        write has seen it, until the record is cleared: a stamp that returns to
        the baseline has still been somewhere else.
        """
        return self._mismatch_changed_while_open or (
            self._identity_rows(rows) != self._stamp_baseline
        )

    def _stale_probe_error(
        self, db: sqlite3.Connection, probe: EmbeddingIdentity
    ) -> StaleQueryEmbeddingError | None:
        """The refusal for a query made under *probe*, or None when the stamp fits it.

        Uses the write fence's predicates. Unlike the fence it records nothing
        on the backend: a search in flight across this process's own reset or
        revert would set the flags just after they were cleared, and they would
        stick. Every search reads the stamp again instead.
        """
        rows = self._read_stamp_rows(db)
        stored_dim = _stamp_int(rows, "embedding_dimension")
        stored_policy = rows.get("embedding_policy_fingerprint")
        dim_differs = stored_dim is not None and stored_dim != probe.dimension
        model_differs = (
            model_mismatch_for_stamp(
                rows.get("embedding_provider"),
                rows.get("embedding_model"),
                probe.provider,
                probe.model,
            )
            is not None
        )
        policy_differs = _policies_differ(stored_policy, probe.policy_fingerprint)
        if not (dim_differs or model_differs or policy_differs):
            return None
        error = StaleQueryEmbeddingError.vetted(
            "The stored embedding identity or policy differs from the one this query was "
            "embedded with, so its vector matches were discarded."
        )
        error.mismatch = {
            "dimension_mismatch": dim_differs,
            "model_mismatch": model_differs,
            "policy_mismatch": policy_differs,
            "stored": {
                "dimension": stored_dim,
                "provider": rows.get("embedding_provider"),
                "model": rows.get("embedding_model"),
                "policy_fingerprint": stored_policy,
                "max_sequence_tokens": _stamp_int(rows, "embedding_max_sequence_tokens"),
            },
            "configured": {
                "dimension": probe.dimension,
                "provider": probe.provider,
                "model": probe.model,
                "policy_fingerprint": probe.policy_fingerprint,
            },
            # With nothing recorded this backend believed the store was its
            # own until this read (#4439); with a record, the rows decide.
            "changed_while_open": (
                self.embedding_mismatch is None or self._stamp_left_baseline(rows)
            ),
        }
        return error

    @asynccontextmanager
    async def _verified_probe(
        self, db: sqlite3.Connection, probe: EmbeddingIdentity | None
    ) -> AsyncIterator[None]:
        """Refuse the enclosed vector read when the store left *probe*'s identity (#4439).

        The stamp is read on *db* after the read, not before it. Another model's
        vectors exist only once the reset that restamped the store committed, so
        a read that saw them is followed by one that sees the new stamp; checking
        first would leave a gap between the check and the read. A read that
        failed is checked too, because a reset also changes the vector table's
        width or drops it. An expired deadline and a cancellation pass through.
        """
        if probe is None:
            yield
            return
        try:
            yield
        except SearchDeadlineExceeded:
            raise
        except Exception as exc:
            try:
                stale = self._stale_probe_error(db, probe)
            except sqlite3.Error:
                stale = None  # the read's own failure is the one to report
            if stale is not None:
                raise stale from exc
            raise
        stale = self._stale_probe_error(db, probe)
        if stale is not None:
            raise stale

    def _fence_vector_write(self, db: sqlite3.Connection) -> None:
        """Refuse to write vectors under an embedding stamp that no longer matches (#2620, #3294).

        The identity and policy are read at open and cached, and the vectors
        about to be written were embedded under that cache, before the write
        lock was taken. Another process — or another backend on this file —
        can restamp the rows in between, and the vectors would then land under
        rows that do not describe them. Called on *db* immediately before a
        ``chunks_vec`` mutation, after the call's first write statement, so the
        write lock is held (``BEGIN IMMEDIATE`` inside ``transaction()``, the
        implicit ``BEGIN`` of that first DML otherwise) and the rows read here
        cannot change before the insert commits.

        Compares the full stored identity (dimension, provider, model under
        ``same_embedding_model``, policy) with the backend's cached one using
        the open-time predicates, keeping the missing/partial "unknown" rules
        from #2619 and #2422. Runs on every vector write, including after a
        refusal: a degraded backend's cache still differs from the rows, and
        callers that passed the mismatch gates before the refusal must not get
        through. Chunk reads never carry vectors, so metadata-only re-upserts
        do not reach it. On a mismatch the backend enters the open-time
        degraded mode.
        """
        rows = self._read_stamp_rows(db)

        cfg_dim = self._configured_dimension
        stored_dim = _stamp_int(rows, "embedding_dimension")
        dim_mismatch = (
            (stored_dim, cfg_dim) if stored_dim is not None and stored_dim != cfg_dim else None
        )

        model_mismatch = model_mismatch_for_stamp(
            rows.get("embedding_provider"),
            rows.get("embedding_model"),
            self._embedding_provider,
            self._embedding_model,
        )

        stored_policy = rows.get("embedding_policy_fingerprint")
        if self._policy_differs(stored_policy):
            # The stored limit is only reported, never compared. A malformed one
            # must not stop the mismatch from being recorded and raised.
            stored_max = _stamp_int(rows, "embedding_max_sequence_tokens")
            policy_mismatch: tuple[str, str, int | None, int | None] | None = (
                stored_policy,
                self._embedding_policy_fingerprint,
                stored_max,
                self._embedding_max_sequence_tokens,
            )
        else:
            policy_mismatch = None

        if dim_mismatch is None and model_mismatch is None and policy_mismatch is None:
            if (
                self._dim_mismatch is not None
                or self._model_mismatch is not None
                or self._policy_mismatch is not None
            ):
                # Another process resolved the mismatch to match this backend's
                # identity (#4466): clear the stale mismatch record and re-anchor
                # the baseline/dimension to the stamp we are now writing under.
                # Require present matching rows for any kind that had mismatched
                # so deleting meta rows cannot falsely clear an active mismatch.
                dim_resolved = self._dim_mismatch is None or stored_dim == cfg_dim
                model_resolved = (
                    self._model_mismatch is None
                    or rows.get("embedding_provider") is not None
                    or rows.get("embedding_model") is not None
                )
                policy_resolved = self._policy_mismatch is None or stored_policy is not None
                stamp_moved_to_match = self._stored_stamp is not None and self._identity_rows(
                    rows
                ) != self._identity_rows(self._stored_stamp)
                if dim_resolved and model_resolved and policy_resolved and stamp_moved_to_match:
                    self._dimension = cfg_dim
                    self._has_vec_table = self._dimension > 0
                    self.clear_embedding_mismatch()
                    self._stored_policy_recorded = stored_policy is not None
                    self._stamp_baseline = self._identity_rows(rows)
            return

        self._mismatch_changed_while_open = self._stamp_left_baseline(rows)
        self._dim_mismatch = dim_mismatch
        self._model_mismatch = model_mismatch
        self._policy_mismatch = policy_mismatch
        self._record_stored_stamp(rows)

        not_written = (
            "The stored embedding identity or policy differs from the one this process "
            "embeds with, so its vectors were not written."
        )
        if self._mismatch_changed_while_open:
            raise EmbeddingPolicyChangedError.vetted(
                f"{not_written} To fix it, {STALE_PROCESS_FIX}."
            )
        raise EmbeddingPolicyChangedError.vetted(
            f"{not_written} Run 'mm embedding-reset' (CLI) "
            "or mem_embedding_reset (MCP) to see the stored and configured settings "
            "and the recovery options."
        )

    def _discard_partial_connections(self) -> None:
        """Close a failed initialization without checkpointing/mutating the DB."""
        for conn in self._read_pool:
            try:
                conn.close()
            except Exception:
                logger.debug("Failed to close partial read connection", exc_info=True)
        self._read_pool.clear()
        self._in_use_readers.clear()
        self._active_readers = 0
        self._readers_drained.set()
        self._vec_count_cache.clear()
        if self._db is not None:
            try:
                self._db.close()
            except Exception:
                logger.debug("Failed to close partial write connection", exc_info=True)
            self._db = None
        self._reader_target = None
        self._opened_path = None

    def _get_db(self) -> sqlite3.Connection:
        if getattr(self, "_closing", False):
            raise StorageError("Database is closing")
        if self._db is None:
            raise StorageError("Database not initialized. Call initialize() first.")
        owner = self._transaction_owner
        if owner is not None and owner is not self._current_task():
            raise TransactionOwnedError(
                "SQLite transaction is owned by another task; retry after it completes"
            )
        self._check_schema_current(self._db)
        return self._db

    async def _wait_for_writer_idle(self, *, wait: float) -> None:
        """Return once no other task owns the writer, waiting at most ``wait`` seconds.

        The lock-wait half of :meth:`_get_db_when_idle`, for callers that do
        not read through the writer connection themselves but are refused
        while another task owns it: ``rebuild_fts`` and
        ``reset_embedding_meta`` through ``_require_transaction_idle``, and the
        synchronous ``stored_embedding_info`` property. It waits in
        ``_writer_lock``'s FIFO queue only while a foreign task owns the
        writer, then hands the lock straight on, so nothing can become owner
        before the caller's next synchronous step. The caller must reach the
        guarded access without an ``await`` in between. Raises
        ``TransactionOwnedError`` when the wait runs out, or "Database is
        closing" on a closing store.
        """
        owner = self._transaction_owner
        if owner is None or owner is self._current_task():
            return
        # ``wait > 0`` rather than ``wait <= 0`` so NaN refuses too.
        budget = wait if wait > 0 else 0.0
        try:
            async with asyncio.timeout(budget):
                await self._writer_lock.acquire()
        except TimeoutError:
            if getattr(self, "_closing", False):
                raise StorageError("Database is closing") from None
            raise TransactionOwnedError(
                "SQLite transaction is owned by another task; timed out waiting for writer lock"
            ) from None
        self._writer_lock.release()

    async def _get_db_after_wait(self, *, wait: float) -> sqlite3.Connection:
        """``_get_db()`` after :meth:`_wait_for_writer_idle`.

        For writer reads that used ``_get_db()`` and should wait for another
        task's transaction instead of being refused at once (#3182). Unlike
        :meth:`_get_db_when_idle` it adds no refusal of a connection left in an
        unowned transaction, so such a read behaves as it did, only later. The
        caller must read without an ``await`` in between.
        """
        await self._wait_for_writer_idle(wait=wait)
        return self._get_db()

    async def _get_db_when_idle(self, *, wait: float) -> sqlite3.Connection:
        """The writer connection for synchronous reads, once no other task owns it.

        ``_get_db()`` refuses at once while another task owns ``transaction()``.
        This waits instead, in ``_writer_lock``'s FIFO queue, for at most
        ``wait`` seconds, then hands the lock straight on and returns the
        connection. Nothing suspends between that release and the hand-out, so
        no task can become owner in between; the caller's reads must run
        without an ``await`` in between, as with any ``_get_db()`` result.

        It waits only while another task owns the writer. It does not queue
        behind a writer that has been granted the lock but has not resumed:
        it never holds the lock, so a read in that moment delays nobody, and
        it sees no uncommitted state, since the last owner has finished and
        the next has not begun. It takes no SQLite lock, so other processes
        are not held up either.

        Like ``transaction()``, it refuses a connection left in a transaction
        that no task owns, rather than read another writer's uncommitted rows,
        and leaves that transaction as it is.
        """
        await self._wait_for_writer_idle(wait=wait)
        db = self._get_db()
        if db.in_transaction and not self._in_transaction:
            raise StorageError(
                "writer read refused: the connection already has an open transaction"
            )
        return db

    def _check_schema_current(self, conn: sqlite3.Connection, *, force: bool = False) -> None:
        """Stop this process once another one has migrated the DB past it (#2564).

        The open-time fence never runs again for a long-lived process, so a
        newer release migrating the file underneath would leave this one
        reading and writing without the newer invariants. ``data_version``
        moves exactly when a *different* connection commits a write (see
        :meth:`_cached_vec_row_count`), so the stamp is re-read only then.

        Once tripped the refusal is sticky: the process must restart on the
        newer release. The check runs when a connection is handed out, not
        around the statements run on it, so one operation can still race a
        migration that commits between the check and its statements: a
        standalone writer can land one write, and a read can be served from
        the pre-check view. The next handout refuses. ``transaction()``
        re-checks under the write lock (``force``) and has no such gap.
        """
        if self._schema_superseded is not None:
            raise SchemaDowngradeError(
                self._schema_superseded, public_message=self._schema_superseded_public
            )
        key = id(conn)
        version: int | None = None
        if not force:
            version = conn.execute("PRAGMA data_version").fetchone()[0]
            if self._schema_checked_at.get(key) == version:
                return
        try:
            check_schema_downgrade(conn)
        except SchemaDowngradeError as exc:
            restart = (
                " This process opened the database under the older schema "
                "and has stopped using it; restart it on the newer release."
            )
            self._schema_superseded = f"{exc}{restart}"
            self._schema_superseded_public = (
                f"{exc.public_message}{restart}" if exc.public_message else None
            )
            raise SchemaDowngradeError(
                self._schema_superseded, public_message=self._schema_superseded_public
            ) from exc
        if version is not None:
            self._schema_checked_at[key] = version

    @staticmethod
    def _current_task() -> asyncio.Task[Any] | None:
        """Return the running task, or ``None`` for defensive sync callers."""
        try:
            return asyncio.current_task()
        except RuntimeError:
            return None

    @property
    def _in_transaction(self) -> bool:
        """Whether the current task owns this backend's write transaction."""
        owner = self._transaction_owner
        return owner is not None and owner is self._current_task()

    def _commit_if_standalone(self, db: sqlite3.Connection) -> None:
        """Commit a writer's own work, unless it is running inside ``transaction()``.

        Every storage writer must reach the connection's commit through this
        (or through the ``owns_transaction`` shape, for writers that run their
        own ``BEGIN``). A bare ``db.commit()`` inside an owner's transaction
        ends it early and strands a partial write (#2158, #2162);
        ``test_mixin_commit_guard.py`` enforces that.
        """
        if not self._in_transaction:
            db.commit()

    def _rollback_if_standalone(self, db: sqlite3.Connection) -> None:
        """Discard a writer's own work, unless it is running inside ``transaction()``.

        Inside a transaction the owner decides what a failure means, and a
        rollback here would throw away work the owner has not seen fail.
        """
        if not self._in_transaction:
            db.rollback()

    @contextmanager
    def _rolls_back_if_standalone(self, db: sqlite3.Connection) -> Iterator[None]:
        """Close a writer's failed transaction instead of stranding it (#2167).

        Wrap a writer's statements together with its ``_commit_if_standalone``.
        Without this, an exception raised between the first ``execute`` and the
        commit leaves the implicit transaction open on the shared, process-lived
        writer connection, where the next unrelated commit flushes the failed
        writer's half-written rows along with its own (#1572).

        The exception is re-raised unchanged, so callers keep catching the exact
        types they already catch. ``test_mixin_commit_guard.py`` enforces that
        every ``_commit_if_standalone`` call site — and every write statement
        that reaches it — sits inside one of these, and that the region holds no
        ``await``: the protection is only as task-affine as the region is
        uninterrupted.
        """
        try:
            yield
        except BaseException:
            try:
                self._rollback_if_standalone(db)
            except Exception:
                # A rollback that itself fails must not replace the failure the
                # caller is about to see: it would rename the bug and lose the
                # traceback that explains it. The transaction stays open, which
                # is the hazard this helper exists to close, so it is logged at
                # ERROR rather than swallowed silently.
                logger.error(
                    "rollback after a failed write raised; the writer's transaction "
                    "may still be open on the shared connection (#2167)",
                    exc_info=True,
                )
            raise

    def _require_transaction_idle(self, operation: str) -> None:
        """Reject operations that bypass the guarded writer connection."""
        if self._transaction_owner is not None:
            raise StorageError(f"{operation} cannot run while a transaction is active")

    def _increment_active_readers(self) -> None:
        self._active_readers += 1
        self._readers_drained.clear()

    def _decrement_active_readers(self) -> None:
        self._active_readers = max(0, self._active_readers - 1)
        if self._active_readers == 0:
            self._readers_drained.set()

    def _notify_reader_waiters(self, *, all_waiters: bool = False) -> None:
        while self._reader_waiters:
            waiter = self._reader_waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
                if not all_waiters:
                    break

    @asynccontextmanager
    async def _lease_read_db(
        self, *, deadline: float | None = None
    ) -> AsyncIterator[sqlite3.Connection]:
        """Lease an idle read-pool connection with exclusive checkout and drain tracking.

        ``deadline`` (a ``time.monotonic()`` instant, from a search's
        ``deadline_ms``) bounds only the wait for a free connection: past it the
        lease raises ``SearchDeadlineExceeded`` having acquired nothing. A read
        that already holds a connection is never cut short by it.

        The task that owns ``transaction()`` never waits for a pooled reader
        (#2863). Waiting would hold the writer while the owner sits idle, so
        every other ``transaction()`` is refused or spends its wait on it.
        When the pool is exhausted, the owner reads on a private connection
        opened for this lease and closed after it, as the sync lease does. It
        still reads committed rows only, as a pooled reader would, and
        ``_run_read_in_thread`` offloads its SQL as it does a pooled reader's.
        Its release wakes no waiter, since it frees no pooled reader.
        """
        if getattr(self, "_closing", False):
            raise StorageError("Database is closing")
        if deadline is None:
            # The budget of a search running in this task, for the reads it makes itself
            # (visibility epoch, hidden counts, summary lookup, boosts) — see search/deadline.py.
            from memtomem.search.deadline import ambient_read_deadline

            deadline = ambient_read_deadline()
        if deadline is not None and time.monotonic() >= deadline:
            raise SearchDeadlineExceeded(
                "search deadline exceeded before a read connection was taken; "
                "no results were returned"
            )
        conn: sqlite3.Connection | None = None
        private = False
        while conn is None:
            if getattr(self, "_closing", False):
                raise StorageError("Database is closing")
            # Admission, not only the wait: an expired request takes no reader, free or not,
            # and one woken after its deadline does not take the reader it was woken for.
            if deadline is not None and time.monotonic() >= deadline:
                self._notify_reader_waiters()
                raise SearchDeadlineExceeded(
                    "search deadline exceeded before a read connection was taken; "
                    "no results were returned"
                )
            if not self._read_pool:
                fallback = self._get_db()
                self._increment_active_readers()
                try:
                    yield fallback
                finally:
                    self._decrement_active_readers()
                return
            with self._read_pool_lock:
                pool_len = len(self._read_pool)
                for _ in range(pool_len):
                    candidate = self._read_pool[self._read_pool_idx % pool_len]
                    self._read_pool_idx += 1
                    if id(candidate) not in self._in_use_readers:
                        self._in_use_readers.add(id(candidate))
                        conn = candidate
                        break
            if conn is None and self._in_transaction:
                # Opened without an await, so the owner never suspends here.
                conn = self._open_read_connection()
                private = True
                self._private_readers.add(id(conn))
            elif conn is None:
                loop = asyncio.get_running_loop()
                waiter: asyncio.Future[None] = loop.create_future()
                self._reader_waiters.append(waiter)
                try:
                    if deadline is None:
                        await waiter
                    else:
                        await self._await_reader_until(waiter, deadline)
                except BaseException:
                    if waiter.done() and not waiter.cancelled():
                        self._notify_reader_waiters()
                    raise
                finally:
                    try:
                        self._reader_waiters.remove(waiter)
                    except ValueError:
                        pass

        self._increment_active_readers()
        try:
            if getattr(self, "_closing", False):
                raise StorageError("Database is closing")
            self._check_schema_current(conn)
            yield conn
        finally:
            if private:
                # Both caches key by ``id(conn)``, which a later connection can reuse.
                try:
                    self._private_readers.discard(id(conn))
                    self._schema_checked_at.pop(id(conn), None)
                    self._vec_count_cache.pop(id(conn), None)
                    conn.close()
                finally:
                    self._decrement_active_readers()
            else:
                with self._read_pool_lock:
                    self._in_use_readers.discard(id(conn))
                self._decrement_active_readers()
                self._notify_reader_waiters()

    @staticmethod
    async def _await_reader_until(waiter: asyncio.Future[None], deadline: float) -> None:
        """Wait for a free reader until ``deadline``; the caller's handler settles the waiter."""
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                await waiter
        except TimeoutError:
            raise SearchDeadlineExceeded(
                "search deadline exceeded while waiting for a read connection; "
                "no results were returned"
            ) from None

    @asynccontextmanager
    async def _lease_txn_read_db(self) -> AsyncIterator[sqlite3.Connection]:
        """Lease a reader connection, or yield the writer when inside ``transaction()``."""
        if self._in_transaction:
            yield self._get_db()
            return
        async with self._lease_read_db() as conn:
            yield conn

    def _open_read_connection(self) -> sqlite3.Connection:
        """Open one query-only reader with the functions and sqlite-vec a pooled reader carries."""
        target = self._reader_target
        if target is None:
            raise StorageError("Database not initialized. Call initialize() first.")
        if target == ":memory:":
            # No file: each reader stays its own private in-memory database.
            rconn = sqlite3.connect(target, timeout=10, check_same_thread=False)
        else:
            # Without create permission: a store file removed while the backend
            # is open is an error, not a new empty database at its path (#4062).
            rconn = sqlite3.connect(
                _existing_store_uri(target), uri=True, timeout=10, check_same_thread=False
            )
        try:
            rconn.create_function(
                "memtomem_source_match", 2, match_source_filter_value, deterministic=True
            )
            rconn.create_function(
                "memtomem_list_admit", 3, source_namespaces_admit_sql, deterministic=True
            )
            rconn.execute("PRAGMA journal_mode=WAL")
            rconn.enable_load_extension(True)
            sqlite_vec.load(rconn)
            rconn.enable_load_extension(False)
            rconn.execute("PRAGMA query_only=ON")
        except Exception:
            try:
                rconn.enable_load_extension(False)
            except Exception:
                # Re-locking the extension loader is hygiene on a
                # connection already being discarded; the close below
                # is what actually matters.
                logger.debug(
                    "Could not re-lock extension loading on a discarded reader",
                    exc_info=True,
                )
            rconn.close()
            raise
        return rconn

    @contextmanager
    def _lease_read_db_sync(self) -> Iterator[sqlite3.Connection]:
        """Synchronous read-pool lease for sync callers (e.g. eval fingerprint readers)."""
        if getattr(self, "_closing", False):
            raise StorageError("Database is closing")
        if not self._read_pool:
            direct_conn = self._get_db()
            self._increment_active_readers()
            try:
                yield direct_conn
            finally:
                self._decrement_active_readers()
            return

        leased_exclusive = False
        with self._read_pool_lock:
            pool_len = len(self._read_pool)
            conn: sqlite3.Connection | None = None
            for _ in range(pool_len):
                candidate = self._read_pool[self._read_pool_idx % pool_len]
                self._read_pool_idx += 1
                if id(candidate) not in self._in_use_readers:
                    self._in_use_readers.add(id(candidate))
                    conn = candidate
                    leased_exclusive = True
                    break
        private = False
        if conn is None:
            # Every pooled reader is leased, possibly to a worker thread
            # mid-query. A sync caller cannot await one, and handing it a
            # leased connection would run two threads on one sqlite3
            # handle, so it reads on a connection of its own.
            conn = self._open_read_connection()
            private = True
        self._increment_active_readers()
        try:
            self._check_schema_current(conn)
            yield conn
        finally:
            if leased_exclusive:
                with self._read_pool_lock:
                    self._in_use_readers.discard(id(conn))
            if private:
                self._schema_checked_at.pop(id(conn), None)
                conn.close()
            self._decrement_active_readers()
            self._notify_reader_waiters()

    async def _run_read_in_thread(
        self,
        db: sqlite3.Connection,
        fn: Callable[[sqlite3.Connection], _T],
    ) -> _T:
        """Run a synchronous read callable on a leased connection in a worker thread.

        Pool connections, and the private reader an owner leases on an
        exhausted pool, are opened with ``check_same_thread=False`` and
        ``PRAGMA query_only=ON``. Run the writer inline on the current thread
        when the pool is empty or the caller is reading its own transaction.

        Cancellation waits for the worker. A thread cannot be stopped, so
        letting the cancel unwind the caller's lease at once would hand ``db``
        to the next lease, or to ``close()``, while the worker still queries
        it. The caller is cancelled only after the worker has returned.

        The worker is an executor future, not a Task: ``asyncio.run`` cancels
        every Task when it shuts down, and a cancelled Task wrapping the thread
        reports done while the thread is still running.
        """
        offloadable = id(db) in self._private_readers or any(
            rconn is db for rconn in self._read_pool
        )
        if db is self._db or not offloadable:
            return fn(db)
        loop = asyncio.get_running_loop()
        # ``asyncio.to_thread`` carries the caller's contextvars; keep that.
        ctx = contextvars.copy_context()
        worker = loop.run_in_executor(None, functools.partial(ctx.run, fn, db))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            while not worker.done():
                try:
                    await asyncio.wait({worker})
                except asyncio.CancelledError:
                    continue
            if not worker.cancelled():
                # Retrieved so it is not logged as never retrieved; the
                # caller's cancellation is what propagates.
                worker.exception()
            raise

    def _cached_vec_row_count(self, db: sqlite3.Connection) -> int:
        """``count(*) FROM chunks_vec``, memoized behind ``PRAGMA data_version``.

        ``chunks_vec`` is a vec0 virtual table: SQLite keeps no row-count stat
        for a vtab, so a bare ``COUNT(*)`` scans it on every dense query. The
        memo is safe because ``data_version`` increments on this connection
        exactly when a *different* connection commits a change to the file —
        which covers the shared writer connection, the other pool readers,
        and other processes (CLI index runs, a second server). It does NOT
        move for this connection's own writes, so the memo is bypassed on the
        writer connection (the fallback when there are no pooled readers).
        """
        if db is self._db:
            return db.execute("SELECT count(*) FROM chunks_vec").fetchone()[0] or 0
        version = db.execute("PRAGMA data_version").fetchone()[0]
        key = id(db)
        cached = self._vec_count_cache.get(key)
        if cached is not None and cached[0] == version:
            return cached[1]
        count = db.execute("SELECT count(*) FROM chunks_vec").fetchone()[0] or 0
        self._vec_count_cache[key] = (version, count)
        return count

    async def close(self) -> None:
        self._require_transaction_idle("close")
        self._closing = True
        self._notify_reader_waiters(all_waiters=True)
        # A cancel while readers drain is held until the cleanup below has run.
        # Leaving early would strand every connection open with ``_closing``
        # set, so the store refuses all later leases and nothing closes it.
        cancelled = False
        if hasattr(self, "_readers_drained"):
            while not self._readers_drained.is_set():
                try:
                    await self._readers_drained.wait()
                except asyncio.CancelledError:
                    cancelled = True
        for rconn in getattr(self, "_read_pool", []):
            try:
                rconn.close()
            except Exception:
                # Teardown best-effort: a connection that won't close is
                # being discarded anyway. DEBUG (not WARNING) is deliberate
                # per feedback_silent_except_log_level — this is expected
                # noise on shutdown, not an operational footgun.
                logger.debug("Failed to close read pool connection", exc_info=True)
        if hasattr(self, "_read_pool"):
            self._read_pool.clear()
        if hasattr(self, "_in_use_readers"):
            self._in_use_readers.clear()
        self._vec_count_cache.clear()
        self._schema_checked_at.clear()
        if self._db:
            try:
                self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                # Best-effort checkpoint on close; the DB closes regardless
                # and the WAL is replayed on next open. DEBUG by design
                # (feedback_silent_except_log_level): benign shutdown case.
                logger.debug("WAL checkpoint failed during close", exc_info=True)
            self._db.close()
            self._db = None
        # A watcher callback that outlives ``stop()`` reaches the journal writer
        # through this; once closed, it is refused instead of reopening the store.
        self._reader_target = None
        self._opened_path = None
        if cancelled:
            raise asyncio.CancelledError

    # ---- transaction ---------------------------------------------------------

    @asynccontextmanager
    async def transaction(self, *, wait: float = 0.0) -> AsyncIterator[None]:
        """Async context manager for atomic multi-operation transactions.

        The context takes SQLite's write lock before yielding and is owned by
        the task that entered it. Transaction-aware methods called by that
        task suppress their individual commits/rollbacks.

        While another task owns the writer, ``wait`` decides what a competing
        entry does. At the default ``0`` it raises ``TransactionOwnedError``
        at once and may retry after the owner exits. With ``wait > 0`` it
        waits in the FIFO queue of ``_writer_lock`` and raises
        ``TransactionOwnedError`` only if the lock is not free within
        ``wait`` seconds. Callers opt in one by one (#2860).

        Newcomers never overtake the queue. A lock that has just been
        released to a waiter that has not yet resumed is not free:
        ``asyncio.Lock`` keeps it for that waiter. In that moment a ``wait=0``
        entry yields once and is refused, and a ``wait > 0`` entry queues
        behind the waiter. So a default caller behaves as it did before the
        queue existed only while nobody has queued. ``delete_by_namespace``
        is the production default caller that can meet that moment: its own
        ``_get_db()`` sees no owner, so the refusal comes from here.

        ``close()`` does not wake queued entries. Each one acquires the lock in
        turn, is refused by the closing store, and releases it to the next. A
        queued entry whose wait runs out on a closing store gets "Database is
        closing", not an ownership error. Nested same-task entry, an
        unowned open transaction on the writer, and a closing store are
        refused at once, whatever ``wait`` is.

        Composition depends on every participating writer suppressing its own
        commit and rollback, which most storage writers do not yet do (#2162).
        On exit this checks that the connection is still in a transaction: if
        it is not, a participant ended it from underneath the owner, and the
        owner's commit here would be a silent no-op over whatever that
        participant decided, so it raises instead. ``in_transaction`` says only
        that the transaction ended, not whether the work was committed or
        discarded, so neither outcome may be reported as certain.

        The check also cannot see a participant that ends the transaction and
        then re-opens an implicit one with further writes — ``in_transaction``
        reads True again and only the tail is committed here. sqlite3 exposes
        no connection state that would distinguish that case; it is closed by
        guarding the writers themselves, not by this net.
        """
        task = self._current_task()
        if task is None:
            raise StorageError("transaction() requires a running asyncio task")
        if getattr(self, "_closing", False):
            raise StorageError("Database is closing")
        if self._transaction_owner is task:
            raise StorageError("Nested transactions are not supported")
        # Checked again after admission; checked here too so that nobody
        # queues behind a transaction no task owns.
        if self._transaction_owner is None and self._db is not None and self._db.in_transaction:
            raise StorageError(
                "transaction() refused: the connection already has an open transaction"
            )
        # ``wait > 0`` rather than ``wait <= 0`` so NaN refuses too.
        budget = wait if wait > 0 else 0.0
        if budget == 0 and self._writer_lock.locked():
            # Without an await, exactly as before the queue: the lock is held
            # for the owner's whole span.
            raise TransactionOwnedError(
                "SQLite transaction is owned by another task; retry after it completes"
            )
        try:
            # ``asyncio.timeout(0)`` still lets a free lock be taken: an
            # uncontended ``acquire()`` returns without suspending.
            async with asyncio.timeout(budget):
                await self._writer_lock.acquire()
        except TimeoutError:
            if getattr(self, "_closing", False):
                raise StorageError("Database is closing") from None
            if budget == 0:
                raise TransactionOwnedError(
                    "SQLite transaction is owned by another task; retry after it completes"
                ) from None
            raise TransactionOwnedError(
                "SQLite transaction is owned by another task; timed out waiting for writer lock"
            ) from None
        try:
            db = self._get_db()
            if db.in_transaction:
                raise StorageError(
                    "transaction() refused: the connection already has an open transaction"
                )
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StorageError(f"transaction() could not take the write lock: {exc}") from exc
        except BaseException:
            self._writer_lock.release()
            raise

        self._transaction_owner = task
        try:
            # Under the write lock, so no migration can commit before the
            # block's writes; inside the ``try`` so a refusal rolls back.
            self._check_schema_current(db, force=True)
            yield
            if not db.in_transaction:
                raise StorageError(
                    "transaction() integrity violation: a participating writer ended this "
                    "transaction from underneath its owner; the work done inside it was "
                    "either committed or discarded by that writer, and this commit would "
                    "silently cover up whichever it was (#2162)"
                )
            db.commit()
        except BaseException:
            if db.in_transaction:
                db.rollback()
            else:
                # Do not wrap or replace the in-flight exception: callers
                # catch specific types from inside the block. Report the
                # stolen transaction and let the original error propagate.
                logger.error(
                    "transaction() rollback skipped: a participating writer already ended "
                    "this transaction, so the work done inside it may already be durable "
                    "and this failure cannot roll it back (#2162)"
                )
            raise
        finally:
            self._transaction_owner = None
            self._writer_lock.release()

    # ---- meta delegation -----------------------------------------------------

    def _get_meta(self, key: str) -> str | None:
        assert self._meta is not None
        return self._meta.get_meta(key)

    def _set_meta(self, key: str, value: str) -> None:
        assert self._meta is not None
        self._meta.set_meta(key, value)

    def _get_stored_dimension(self) -> int | None:
        assert self._meta is not None
        return self._meta.get_stored_dimension()

    def _store_dimension(self, dim: int) -> None:
        assert self._meta is not None
        self._meta.store_dimension(dim)

    @property
    def db_path(self) -> Path:
        """Filesystem path of the SQLite database file (``~`` expanded).

        While open, the path :meth:`initialize` opened: made absolute against
        the working directory it had then, so a later chdir does not move it,
        and not symlink-resolved, so the key of a symlinked database stays
        beside the configured name (#4014). Before :meth:`initialize` and after
        :meth:`close`, the configured spelling. Used by the export/import
        provenance marker to locate its sidecar key next to the DB
        (``memtomem.provenance.key_path_for_db``).
        """
        if self._opened_path is not None:
            return self._opened_path
        return Path(self._config.sqlite_path).expanduser()

    @property
    def store_file_path(self) -> Path | None:
        """Writer's ``PRAGMA database_list`` file path while open, or ``None``.

        Unlike :attr:`db_path`, this resolves symlinks to the file SQLite
        actually opened and returns ``None`` for non-file stores (``:memory:``)
        or when closed. Callers that need store identity or open sibling
        connections use this so neither a later ``chdir`` nor a repointed
        symlink moves the target (#4061).
        """
        target = self._reader_target
        if not target or target == ":memory:":
            return None
        return Path(target)

    @property
    def fts_tokenizer(self) -> str:
        """The FTS tokenizer this backend is configured with."""
        return self._fts_tokenizer

    @property
    def bm25_path_fallback(self) -> bool:
        """Whether ``bm25_search`` falls back to matching chunk paths."""
        return self._bm25_path_fallback

    @property
    def fts_tokenizer_effective(self) -> str:
        """The tokenizer this backend's FTS calls actually run.

        Differs from :attr:`fts_tokenizer` only once ``kiwipiepy`` has failed
        to import in this process (see ``fts_tokenizer.effective_tokenizer``).
        """
        return _fts.effective_tokenizer(self._fts_tokenizer)

    def set_fts_tokenizer(self, name: str) -> None:
        """Switch this backend's FTS tokenizer; the caller rebuilds the index.

        A running server switches through ``rebuild_fts(tokenizer=...)``
        instead, which calls this only once the rebuild is admitted (#3193).

        It switches this backend only. Another backend open on the same
        database — another component stack in this process, or another
        process such as ``mm web`` beside the MCP server — keeps the
        tokenizer it was built with until it is recreated; stacks sharing a
        database must be configured alike.
        """
        self._fts_tokenizer = _fts.validate_tokenizer(name)

    @property
    def stored_embedding_info(self) -> dict:
        """Return the embedding config actually stored in the DB."""
        assert self._meta is not None
        return self._meta.stored_embedding_info(
            self._dimension,
            self._embedding_provider,
            self._embedding_model,
            self._embedding_max_sequence_tokens,
        )

    @property
    def embedding_mismatch(self) -> dict | None:
        """Return mismatch info dict if stored embedding config differs from current config, else None."""
        if (
            self._dim_mismatch is None
            and self._model_mismatch is None
            and self._policy_mismatch is None
        ):
            return None
        stored_stamp = self._stored_stamp
        if self._dim_mismatch is not None:
            stored_dim: int | None = self._dim_mismatch[0]
        elif stored_stamp is not None:
            stored_dim = _stamp_int(stored_stamp, "embedding_dimension")
        else:
            stored_dim = self._dimension
        cfg_dim = self._dim_mismatch[1] if self._dim_mismatch else self._configured_dimension

        if self._model_mismatch is not None:
            stored_prov, stored_model = self._model_mismatch[:2]
        elif self._stored_identity is not None:
            stored_prov, stored_model = self._stored_identity
        elif stored_stamp is not None:
            stored_prov, stored_model = "", ""
        else:
            stored_prov, stored_model = self._embedding_provider, self._embedding_model
        cfg_prov = self._model_mismatch[2] if self._model_mismatch else self._embedding_provider
        cfg_model = self._model_mismatch[3] if self._model_mismatch else self._embedding_model
        # Without a policy mismatch the stored row equals the configured
        # policy, or was missing at open; a missing row is reported as unknown
        # (#2619). The open-time or last-refusal snapshot, not a live read:
        # this property is read on the search path, where a live read would take
        # the writer connection another task may own, and a row another process
        # wrote since would be reported as this backend's own policy.
        if self._policy_mismatch is not None:
            stored_policy: str | None = self._policy_mismatch[0]
            stored_max: int | None = self._policy_mismatch[2]
        elif stored_stamp is not None:
            stored_policy = stored_stamp.get("embedding_policy_fingerprint")
            stored_max = (
                _stamp_int(stored_stamp, "embedding_max_sequence_tokens")
                if stored_policy is not None
                else None
            )
        else:
            policy_recorded = self._stored_policy_recorded
            stored_policy = self._embedding_policy_fingerprint if policy_recorded else None
            stored_max = self._embedding_max_sequence_tokens if policy_recorded else None
        cfg_policy = (
            self._policy_mismatch[1]
            if self._policy_mismatch
            else self._embedding_policy_fingerprint
        )
        cfg_max = (
            self._policy_mismatch[3]
            if self._policy_mismatch
            else self._embedding_max_sequence_tokens
        )
        return {
            "dimension_mismatch": self._dim_mismatch is not None,
            "model_mismatch": self._model_mismatch is not None,
            "policy_mismatch": self._policy_mismatch is not None,
            # The stamp is not the one this backend opened or wrote: advice
            # built from this record names a restart, never a reset (#4444).
            "changed_while_open": self._mismatch_changed_while_open,
            "rejected_config": list(self._rejected_embedding_config),
            "stored": {
                "dimension": stored_dim,
                "provider": stored_prov,
                "model": stored_model,
                "policy_fingerprint": stored_policy,
                "max_sequence_tokens": stored_max,
            },
            "configured": {
                "dimension": cfg_dim,
                "provider": cfg_prov,
                "model": cfg_model,
                "policy_fingerprint": cfg_policy,
                "max_sequence_tokens": cfg_max,
            },
        }

    def set_rejected_embedding_config(self, files: Sequence[str]) -> None:
        """Record which config files a mismatch's advice has to name.

        ``mm web`` calls it again when it reloads the config under this backend.
        """
        self._rejected_embedding_config = tuple(files)

    def clear_embedding_mismatch(self) -> None:
        """Clear cached embedding mismatch flags.

        Call after resolving a mismatch either by resetting DB meta
        (handled automatically by ``reset_embedding_meta``) or by switching
        the runtime config to match stored DB values.
        """
        self._dim_mismatch = None
        self._model_mismatch = None
        self._policy_mismatch = None
        self._stored_identity = None
        self._stored_stamp = None
        self._mismatch_changed_while_open = False

    def _adopt_unpopulated_embedding_stamp_if_eligible(self) -> bool:
        """Stamp the configured embedding identity over an empty dim=0 store.

        A store opened while ``embedding`` was rejected — or under
        ``provider="none"`` — is stamped dim=0. Once the config names a real
        provider, ``create_tables`` reports that as a mismatch whose only
        remedy is ``embedding-reset --mode apply-current``. When the store has
        no ``chunks_vec`` and no chunk rows that reset has nothing to destroy
        and nothing to re-index, so it is done here instead (#2416). The check
        is current emptiness, not history: a dim=0 store whose chunks were all
        deleted qualifies too, since it holds no vectors or chunks now.

        Eligibility is read under ``BEGIN IMMEDIATE``: a chunk written or a
        second adopter's stamp committed after an unlocked check would
        otherwise be overwritten or left disagreeing with ``chunks_vec``. Meta
        rows and the vector table commit together. A missing ``chunks`` or
        meta table is not eligible — a fresh DB is stamped by ``create_tables``
        itself, and anything else stays reported. Returns whether it adopted.
        """
        assert self._meta is not None
        if self._dimension <= 0 or (self._embedding_provider or "").lower() in ("", "none"):
            return False
        if not embedding_identity_complete(self._embedding_provider, self._embedding_model):
            return False
        self._require_transaction_idle("adopt_unpopulated_embedding_stamp")
        task = self._current_task()
        if task is None:
            raise StorageError("adopt_unpopulated_embedding_stamp requires a running asyncio task")
        db = self._get_db()
        if db.in_transaction:
            raise StorageError(
                "adopt_unpopulated_embedding_stamp refused: the connection already has "
                "an open transaction this task does not own"
            )
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise StorageError(
                f"adopt_unpopulated_embedding_stamp could not take the write lock: {exc}"
            ) from exc
        self._transaction_owner = task
        try:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('_memtomem_meta', 'chunks', 'chunks_vec')"
                )
            }
            eligible = (
                tables == {"_memtomem_meta", "chunks"}
                and self._meta.get_meta("embedding_dimension") == "0"
                and db.execute("SELECT 1 FROM chunks LIMIT 1").fetchone() is None
            )
            if not eligible:
                db.rollback()
                return False
            provider = self._meta.get_meta("embedding_provider")
            model = self._meta.get_meta("embedding_model")
            if (provider is not None or model is not None) and not embedding_identity_complete(
                provider, model
            ):
                # Even an empty store keeps a partial identity unknown (#2422).
                db.rollback()
                return False
            db.execute("DROP TABLE IF EXISTS chunks_vec_info")
            self._meta.reset_embedding_meta(
                self._dimension,
                self._embedding_provider,
                self._embedding_model,
                self._embedding_policy_fingerprint,
                self._embedding_max_sequence_tokens,
            )
            db.execute(f"""
                CREATE VIRTUAL TABLE chunks_vec
                USING vec0(embedding float[{self._dimension}])
            """)
            db.commit()
        except BaseException:
            if db.in_transaction:
                try:
                    db.rollback()
                except Exception:
                    # Same contract as reset_embedding_meta: preserve the
                    # adoption's own failure rather than the rollback's.
                    logger.error(
                        "rollback after a failed embedding-stamp adoption raised; the "
                        "transaction may still be open on the shared connection (#2167)",
                        exc_info=True,
                    )
            raise
        finally:
            self._transaction_owner = None
        logger.info(
            "Adopted configured embedding %s/%s (dimension %d) for a store stamped "
            "dimension 0 that holds no chunks.",
            self._embedding_provider,
            self._embedding_model,
            self._dimension,
        )
        return True

    async def reset_embedding_meta(
        self,
        dimension: int,
        provider: str = "",
        model: str = "",
        policy_fingerprint: str = "",
        max_sequence_tokens: int | None = None,
    ) -> None:
        """Drop and recreate chunks_vec with *dimension*, updating all meta.

        This is the only sanctioned way to change the embedding model/dimension
        after initial creation.  All existing vector data is lost — a
        re-index is required afterwards.

        Owns its transaction (REFUSES mode): it mutates in-memory embedding
        state (``_dimension``, ``_has_vec_table``, provider/model fields)
        alongside the DB, so participating in an outer ``transaction()`` would
        leave that state pointing at the new config after an owner rollback
        restored the old schema. Registering itself as the transaction owner
        makes ``MetaManager.set_meta``'s injected commit defer, so the DROP
        cannot become durable before the CREATE succeeds. Synchronous on
        purpose — no ``await`` may land between the DROP and the commit, or a
        concurrent ``dense_search`` could observe ``chunks_vec`` missing
        (``test_qa_audit_pins.py::test_reset_embedding_meta_is_single_atomic_transaction``).
        A caller that should wait out another task's transaction calls
        ``_wait_for_writer_idle`` immediately before this method; with no
        ``await`` in here, nothing can take the writer in between.
        """
        assert self._meta is not None
        self._require_transaction_idle("reset_embedding_meta")
        task = self._current_task()
        if task is None:
            raise StorageError("reset_embedding_meta requires a running asyncio task")
        db = self._get_db()
        if db.in_transaction:
            raise StorageError(
                "reset_embedding_meta refused: the connection already has an open "
                "transaction this task does not own"
            )
        prior_state = (
            self._dimension,
            self._configured_dimension,
            self._embedding_provider,
            self._embedding_model,
            self._embedding_policy_fingerprint,
            self._embedding_max_sequence_tokens,
            self._has_vec_table,
        )
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise StorageError(
                f"reset_embedding_meta could not take the write lock: {exc}"
            ) from exc
        self._transaction_owner = task
        try:
            # Check under the write lock before dropping chunks_vec: if another
            # process restamped the store after this backend opened (or after a
            # prior reset/revert), applying this process's older config would
            # delete the newer vectors (#4465).
            if self._stamp_left_baseline(self._read_stamp_rows(db)):
                raise EmbeddingPolicyChangedError.vetted(
                    f"Embedding reset refused; nothing was changed. To fix it, {STALE_PROCESS_FIX}."
                )
            db.execute("DROP TABLE IF EXISTS chunks_vec")
            db.execute("DROP TABLE IF EXISTS chunks_vec_info")
            self._dimension = dimension
            self._configured_dimension = dimension
            self._meta.reset_embedding_meta(
                dimension,
                provider,
                model,
                policy_fingerprint,
                max_sequence_tokens,
            )
            if provider:
                self._embedding_provider = provider
            if model:
                self._embedding_model = model
            if policy_fingerprint:
                self._embedding_policy_fingerprint = policy_fingerprint
            if max_sequence_tokens is not None:
                self._embedding_max_sequence_tokens = max_sequence_tokens
            if self._dimension > 0:
                db.execute(f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec
                    USING vec0(embedding float[{self._dimension}])
                """)
                self._has_vec_table = True
            else:
                self._has_vec_table = False
            # Read under the write lock, as this transaction leaves the rows: a
            # read after the commit could be another process's stamp, which a
            # later refusal would then take for this backend's own (#4444).
            baseline = self._identity_rows(self._read_stamp_rows(db))
            db.commit()
            self._stamp_baseline = baseline
        except BaseException:
            (
                self._dimension,
                self._configured_dimension,
                self._embedding_provider,
                self._embedding_model,
                self._embedding_policy_fingerprint,
                self._embedding_max_sequence_tokens,
                self._has_vec_table,
            ) = prior_state
            if db.in_transaction:
                try:
                    db.rollback()
                except Exception:
                    # Preserve the reset's own failure (same contract as
                    # _rolls_back_if_standalone): a rollback that also fails
                    # must not rename the bug, so it is logged, not raised.
                    logger.error(
                        "rollback after a failed embedding reset raised; the reset "
                        "transaction may still be open on the shared connection (#2167)",
                        exc_info=True,
                    )
            raise
        finally:
            self._transaction_owner = None
        self.clear_embedding_mismatch()

    async def reset_vec_dimension(self, new_dimension: int) -> None:
        """Backward-compatible wrapper around reset_embedding_meta()."""
        await self.reset_embedding_meta(dimension=new_dimension)

    def _classify_tables(
        self, rows: list[tuple[str, str | None]]
    ) -> tuple[set[str], set[str], list[str]]:
        """Split ``sqlite_master`` rows into (virtual, shadow, user) name sets.

        - ``virtual`` — tables whose ``sql`` declares ``CREATE VIRTUAL TABLE``.
        - ``shadow`` — the internal b-tree tables backing a virtual table.
          ``PRAGMA main.table_list``'s ``shadow`` classification is authoritative
          and preferred: it distinguishes a genuine shadow (which a direct
          ``DELETE`` would corrupt, and which is cleared via the vtab's own
          ``DELETE``/``DROP``) from a real user table that merely shares the
          ``<vtab>_`` prefix (e.g. ``chunks_fts_private``), which MUST be wiped.
          Two narrow additions cover its gaps:
            * vec0 reports its ``<vtab>_vector_chunks<NN>`` store as a plain
              ``table``, so that specific suffix is added back.
            * When ``table_list`` is unavailable (SQLite < 3.37) the ``<vtab>_``
              prefix is the only signal — it over-skips prefix-collision real
              tables, but that is the lesser evil vs. corrupting a real shadow
              with a direct ``DELETE`` on ancient SQLite. Schema-qualified
              (``main.``) so an attached DB's shadow can't mask a ``main`` table.
        - ``user`` — everything else except ``sqlite_%`` internals and the
          preserved ``_memtomem_meta``.
        """
        db = self._get_db()
        all_names = {name for name, _ in rows}
        virtual = {name for name, sql in rows if _is_virtual_table_sql(sql)}

        shadow: set[str] = set()
        table_list_ok = False
        try:
            for row in db.execute("PRAGMA main.table_list").fetchall():
                table_list_ok = True
                tname, ttype = row[1], row[2]
                if ttype == "shadow":
                    shadow.add(tname)
        except sqlite3.OperationalError:
            table_list_ok = False

        if table_list_ok:
            # vec0's vector store is typed ``table`` by table_list — add it back.
            shadow |= {
                name
                for name in all_names
                if name not in virtual
                and any(name.startswith(v + "_vector_chunks") for v in virtual)
            }
        else:
            # No authoritative signal — fall back to the prefix rule.
            shadow |= {
                name
                for name in all_names
                if name not in virtual and any(name.startswith(v + "_") for v in virtual)
            }

        user = [
            name
            for name in all_names
            if not name.startswith("sqlite_")
            and name != "_memtomem_meta"
            and name not in virtual
            and name not in shadow
        ]
        return virtual, shadow, user

    def _reset_unknown_virtual_table(
        self,
        db: sqlite3.Connection,
        name: str,
        shadow_names: set[str],
        allow_fallback: bool,
    ) -> tuple[int, bool]:
        """Clear a virtual table the running binary didn't create.

        Returns ``(row_count, incomplete)``. If the vtab's module is registered
        the table is dropped cleanly (``create_tables`` recreates it on a newer
        binary). If the module is **absent** (older binary opening a newer DB —
        the #1826 downgrade case), ``COUNT``/``DROP`` raise ``no such module``;
        we fall back to deleting rows from the vtab's shadow tables (plain
        b-trees to a module-less connection) and return ``incomplete=True`` so
        the caller can fail closed. Any non-missing-module error re-raises.

        Takes ``db`` explicitly (rather than ``self._get_db()``) so the failure
        path is testable against a real module-less connection. Never commits —
        transaction ownership stays with ``reset_all``.
        """
        q = _quote_ident(name)
        try:
            count = db.execute(f"SELECT COUNT(*) FROM {q}").fetchone()[0]
            db.execute(f"DROP TABLE {q}")
            return count, False
        except sqlite3.OperationalError as exc:
            if not _is_missing_module_error(exc):
                raise
            if not allow_fallback:
                # Inside a transaction() CM an inner commit would break the
                # CM's rollback contract, and a best-effort wipe can't be
                # proven complete — refuse and let the outer block roll back.
                raise StorageError(
                    f"reset incomplete: table {name!r} uses an unknown module; "
                    "re-run reset standalone (not inside a transaction) on an "
                    "up-to-date binary"
                ) from exc
            for shadow in sorted(s for s in shadow_names if s.startswith(name + "_")):
                db.execute(f"DELETE FROM {_quote_ident(shadow)}")
            return 0, True

    async def reset_all(self) -> dict[str, int]:
        """Drop all user data and reinitialize an empty schema.

        Version-agnostic: enumerates every non-system table from
        ``sqlite_master`` rather than a hardcoded list, so tables added by a
        newer binary (or missed from an older list) are cleared too — closing
        the downgrade→reset→upgrade privacy gap in #1826. The ``_memtomem_meta``
        table is preserved so embedding config survives, *except* for
        ``ai_summary:*`` rows — those carry user-derived prose generated from
        indexed source content and must respect the "Delete ALL data" contract
        just like the chunks they were summarising.

        Runs inside a single write transaction with ``defer_foreign_keys=ON``
        so deletion order is irrelevant (every table ends empty by commit). The
        pragma must be set inside a real transaction — set with no open
        transaction it survives a rollback — so an owned reset issues
        ``BEGIN IMMEDIATE`` first; when borrowed by ``transaction()`` the prior
        pragma value is restored before returning.

        Returns a dict mapping table name → pre-reset row count (per-table, not
        aliased). ``sqlite_stat*``/``sqlite_sequence`` bookkeeping is wiped but
        omitted from the dict. If a virtual table's module is unavailable the
        wipe is best-effort and the method raises ``StorageError`` after
        committing what it could — success is never reported for a reset that
        can't be proven complete.
        """
        db = self._get_db()
        owns_txn = not self._in_transaction
        if owns_txn and db.in_transaction:
            # Mirrors transaction()'s refusal. Without this, a pending
            # transaction this task does not own is adopted silently: the
            # BEGIN below is skipped, every DELETE joins the stranger's
            # transaction, and the commit at the end of the owned branch ends
            # it — flushing whatever that other writer had half-written along
            # with the wipe. Raised before the try so the StorageError handler
            # cannot roll the stranger's transaction back either.
            raise StorageError(
                "reset_all refused: the connection already has an open "
                "transaction this task does not own"
            )
        prior_defer = db.execute("PRAGMA defer_foreign_keys").fetchone()[0]
        deleted: dict[str, int] = {}
        incomplete: list[str] = []
        try:
            # Take the write lock before enumerating, so a concurrent writer
            # can't add a table between enumeration and deletion. An enclosing
            # ``transaction()`` has already issued ``BEGIN IMMEDIATE``; a
            # standalone reset must acquire the same lock itself. Gated on the
            # same flag as the commit/rollback below: the refusal above has
            # already established that an unowned transaction is not pending.
            if owns_txn:
                db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA defer_foreign_keys = ON")

            rows: list[tuple[str, str | None]] = db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table'"
            ).fetchall()
            all_names = {name for name, _ in rows}
            virtual_names, shadow_names, user_tables = self._classify_tables(rows)

            # Snapshot ALL counts before any DELETE. Cascades fire immediately
            # even under deferred FKs, so counting lazily would under-report
            # children emptied via ON DELETE CASCADE (e.g. chunk_links).
            for tbl in user_tables:
                deleted[tbl] = db.execute(f"SELECT COUNT(*) FROM {_quote_ident(tbl)}").fetchone()[0]
            # Known virtual tables are always module-backed on the running
            # binary; snapshot their real counts (no chunk_count aliasing).
            if "chunks_fts" in virtual_names:
                deleted["chunks_fts"] = db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
            deleted["chunks_vec"] = (
                db.execute("SELECT COUNT(*) FROM chunks_vec").fetchone()[0]
                if "chunks_vec" in virtual_names
                else 0
            )

            # Virtual tables this binary didn't create (newer-schema tables).
            # Processed BEFORE the plain-table deletes: an external-content FTS5
            # table counts by reading its backing table, so emptying plain
            # tables first would zero its pre-reset count.
            for name in sorted(virtual_names - {"chunks_fts", "chunks_vec"}):
                count, was_incomplete = self._reset_unknown_virtual_table(
                    db, name, shadow_names, owns_txn
                )
                deleted[name] = count
                if was_incomplete:
                    incomplete.append(name)

            # Plain user tables.
            for tbl in user_tables:
                db.execute(f"DELETE FROM {_quote_ident(tbl)}")

            # FTS virtual table — DELETE removes all content rows.
            if "chunks_fts" in virtual_names:
                db.execute("DELETE FROM chunks_fts")

            # Vector virtual table — drop + recreate is safest for vec0.
            db.execute("DROP TABLE IF EXISTS chunks_vec")
            db.execute("DROP TABLE IF EXISTS chunks_vec_info")
            if self._dimension > 0:
                db.execute(f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec
                    USING vec0(embedding float[{self._dimension}])
                """)
                self._has_vec_table = True
            else:
                self._has_vec_table = False

            # Query-planner statistics and AUTOINCREMENT counters carry
            # user-derived state; wipe so a reset DB matches a fresh one.
            # Omitted from the returned receipt (bookkeeping, not user tables).
            for name in all_names:
                if name.startswith("sqlite_stat"):
                    db.execute(f"DELETE FROM {_quote_ident(name)}")
            if "sqlite_sequence" in all_names:
                db.execute("DELETE FROM sqlite_sequence")

            # AI summary cache lives in ``_memtomem_meta`` (the table is
            # otherwise preserved for embedding config). Rows under the
            # ``ai_summary:`` prefix carry LLM-generated prose derived from
            # indexed sources, so they must be cleared with the rest of
            # the user data — leaving them behind would let
            # ``get_all_ai_summaries`` keep returning content for chunks
            # that no longer exist, and break the "Delete ALL data" UI
            # contract.
            ai_summary_count = db.execute(
                "SELECT COUNT(*) FROM _memtomem_meta WHERE key LIKE ?",
                (f"{_AI_SUMMARY_KEY_PREFIX}%",),
            ).fetchone()[0]
            db.execute(
                "DELETE FROM _memtomem_meta WHERE key LIKE ?",
                (f"{_AI_SUMMARY_KEY_PREFIX}%",),
            )
            deleted["ai_summaries"] = ai_summary_count

            if owns_txn:
                db.commit()
            else:
                # Borrowed transaction: restore the caller's FK-check timing.
                db.execute(f"PRAGMA defer_foreign_keys = {int(prior_defer)}")
        except StorageError:
            # A fail-closed refusal from inside a transaction() CM — preserve
            # its remediation message (the outer CM performs the rollback).
            if owns_txn:
                db.rollback()
            raise
        except Exception as exc:
            if owns_txn:
                db.rollback()
            raise StorageError(f"reset_all failed, transaction rolled back: {exc}") from exc

        # Raised OUTSIDE the try/except: the wipe above is committed, so this
        # must not be no-op-rolled-back or rewrapped as "transaction rolled
        # back". Best-effort shadow deletion of an unknown-module vtab can't be
        # proven complete, so fail closed rather than report success.
        if incomplete:
            raise StorageError(
                "reset incomplete: table(s) "
                + ", ".join(sorted(incomplete))
                + " use unknown module(s); re-run reset on an up-to-date binary"
            )
        return deleted

    # ---- chunk CRUD ----------------------------------------------------------

    async def configure_chunk_budget(self, config: IndexingConfig) -> None:
        if config.hard_max_chunk_tokens:
            from memtomem.chunking.bounded import TokenBudget

            TokenBudget(config)
        self._chunk_budget_config = config.model_copy(deep=True)

    async def upsert_chunks(
        self, chunks: Sequence[Chunk], *, source_key: str | None = None, importing: bool = False
    ) -> int:
        """Insert or update ``chunks``; return how many of their ids are stored afterwards.

        ``source_key`` is the stored key of the one file the chunks come from, as
        an index pass captured it with the content it read. Every row of the
        call is written under it as given, and nothing is resolved: resolved
        again here, a leaf swapped for a link and put back inside this call
        would file the chunks under the link target's key (#3305). Without it,
        each chunk's ``source_file`` is resolved with ``norm_path``.
        """
        if not chunks:
            return 0
        if source_key is not None and len({str(c.metadata.source_file) for c in chunks}) > 1:
            # Strings, not paths: Windows ``Path`` equality ignores case, which
            # would let two spellings in a case-sensitive directory through.
            raise ValueError("upsert_chunks: a source_key is for the chunks of one file")

        # One tokenizer for the whole call, so a switch cannot split its rows.
        tokenizer = self._fts_tokenizer
        db = self._get_db()
        try:
            chunk_ids = [str(c.id) for c in chunks]

            # Batch fetch existing rows (P1) — one query per host-parameter
            # batch, because a single ``IN (...)`` would raise ``too many SQL
            # variables`` on a file large enough to fill it (#2265), and the id
            # list here is the file's whole upsert bucket.
            #
            # ``content`` is read only when a chunk budget is active, because
            # that is the only case that needs it and it is the file's entire
            # text. It is read as the stored *string*, not as ``content_hash``:
            # the hash is taken over NFC-normalised text, so two bodies with
            # different byte lengths — and different token counts — hash the
            # same. Grandfathering on the hash let a 60-token row be replaced
            # by a 90-token one under an active 64-token ceiling.
            enforce_budget = bool(
                self._chunk_budget_config is not None
                and self._chunk_budget_config.hard_max_chunk_tokens
            )
            existing_rowid_map: dict[str, int] = {}
            existing_bodies: dict[str, str] = {}
            for id_batch in _param_batches(chunk_ids):
                if enforce_budget:
                    rows = db.execute(
                        f"SELECT id, rowid, content FROM chunks "
                        f"WHERE id IN ({placeholders(len(id_batch))})",
                        id_batch,
                    ).fetchall()
                else:
                    rows = db.execute(
                        f"SELECT id, rowid, '' FROM chunks "
                        f"WHERE id IN ({placeholders(len(id_batch))})",
                        id_batch,
                    ).fetchall()
                for row in rows:
                    existing_rowid_map[row[0]] = row[1]
                    existing_bodies[row[0]] = row[2]

            if enforce_budget:
                assert self._chunk_budget_config is not None
                from memtomem.chunking.bounded import TokenBudget

                budget = TokenBudget(self._chunk_budget_config)
                for chunk in chunks:
                    # Grandfather bodies the store already holds, and only
                    # those. A budget switched on over an existing DB leaves
                    # oversized rows behind by design (``mm index --force``
                    # converts them), so a caller changing only tags or a
                    # namespace must still be able to write that row back —
                    # auto-tag, dedup and the consolidation engine all rebuild a
                    # Chunk from the stored content and re-upsert it.
                    #
                    # The exemption is narrow twice over.
                    #
                    # By *component*: it waives the body and composed-input
                    # checks, never the description, which is new text the
                    # caller chose on this write.
                    #
                    # And by *condition*: only a body that cannot pass is
                    # exempt. "Unchanged" is not the same test — a row written
                    # under the current budget also has an unchanged body, and
                    # waiving anything for it would let a caller push a valid
                    # row past a ceiling by growing only its description.
                    #
                    # What is waived is the *per-chunk* ceiling alone, because
                    # that is the one a legacy row violates by construction.
                    # The model ceiling still holds: a body over the per-chunk
                    # limit can compose well under the model limit, so exempting
                    # it there would reopen the same growing-description hole
                    # one level up. The only escape is a body that on its own
                    # exceeds the model budget — no description makes that fit,
                    # so demanding it would make the row unwritable, which is
                    # the failure this exemption exists to prevent.
                    stored = existing_bodies.get(str(chunk.id))
                    body_tokens = budget.count(chunk.content)
                    try:
                        if (
                            stored is not None
                            and stored == chunk.content
                            and body_tokens > budget.body
                        ):
                            budget.validate_description(chunk)
                            if body_tokens <= budget.model:
                                budget.validate_composed(chunk)
                        else:
                            budget.validate(chunk)
                    except ValueError as exc:
                        # Callers map ``StorageError``; a bare ``ValueError``
                        # from inside a write would escape every one of them,
                        # and inside ``storage.transaction()`` it aborts the
                        # whole group.
                        raise StorageError(
                            f"chunk {chunk.id} from {chunk.metadata.source_file}: {exc}"
                        ) from exc

            # ``norm_path`` resolves on disk; a batch is usually one file's chunks.
            norm_sources = {
                source: norm_path(Path(source)) if source_key is None else source_key
                for source in {str(c.metadata.source_file) for c in chunks}
            }
            from memtomem.storage.sqlite_helpers import cited_source_stem_key

            norm_stems = {source: cited_source_stem_key(ns) for source, ns in norm_sources.items()}
            to_update = [
                (c, existing_rowid_map[str(c.id)])
                for c in chunks
                if str(c.id) in existing_rowid_map
            ]
            to_insert = [c for c in chunks if str(c.id) not in existing_rowid_map]

            if to_update:
                db.executemany(
                    """UPDATE chunks SET content=?, content_hash=?, source_file=?, source_stem_cf=?,
                       heading_hierarchy=?, section_start_line=?, chunk_type=?, start_line=?, end_line=?,
                       language=?, tags=?, namespace=?, updated_at=?,
                       valid_from_unix=?, valid_to_unix=?,
                       scope=?, project_root=?, origin=?, source_span_hash=?, retrieval_context=?, redaction_count=?, overlap_before=?, overlap_after=?, source_read_only=?, open_code_fence=?
                       WHERE id=?""",
                    [
                        (
                            c.content,
                            c.content_hash,
                            norm_sources[str(c.metadata.source_file)],
                            norm_stems[str(c.metadata.source_file)],
                            json.dumps(list(c.metadata.heading_hierarchy)),
                            c.metadata.section_start_line,
                            c.metadata.chunk_type.value,
                            c.metadata.start_line,
                            c.metadata.end_line,
                            c.metadata.language,
                            json.dumps(list(c.metadata.tags)),
                            c.metadata.namespace,
                            utc_stamp(c.updated_at),
                            c.metadata.valid_from_unix,
                            c.metadata.valid_to_unix,
                            c.metadata.scope,
                            str(c.metadata.project_root) if c.metadata.project_root else None,
                            c.metadata.origin,
                            c.metadata.source_span_hash,
                            c.metadata.retrieval_context,
                            c.metadata.redaction_count,
                            c.metadata.overlap_before,
                            c.metadata.overlap_after,
                            int(c.metadata.source_read_only),
                            c.metadata.open_code_fence,
                            str(c.id),
                        )
                        for c, _ in to_update
                    ],
                )
                fts_updates = db.executemany(
                    "UPDATE chunks_fts SET content=?, source_file=? WHERE rowid=?",
                    [
                        (
                            _fts.tokenize_for_fts(
                                c.retrieval_content,
                                tokenizer=tokenizer,
                                camel_subtokens=_fts.indexes_name_parts(c.metadata.chunk_type),
                            ),
                            fts_source_text(norm_sources[str(c.metadata.source_file)]),
                            rowid,
                        )
                        for c, rowid in to_update
                    ],
                )
                # Recorded before anything else can fail: inside a borrowed
                # transaction the caller may catch a later error and commit
                # these rows. A chunk without its sidecar row matched nothing.
                if fts_updates.rowcount > 0:
                    note_fts_rows_written(
                        db,
                        _fts.tokenizer_identity(_fts.usable_tokenizer(tokenizer)),
                        index_was_empty=False,
                    )
                vec_updates = [(c, rowid) for c, rowid in to_update if c.embedding]
                if vec_updates and self._has_vec_table:
                    self._fence_vector_write(db)
                    # DELETE + INSERT, not UPDATE: after
                    # ``reset_embedding_meta`` drops and recreates
                    # ``chunks_vec``, the chunk rows survive but their vector
                    # rows do not. A bare ``UPDATE ... WHERE rowid=?`` then
                    # matches nothing and reports success, so the documented
                    # recovery (``mm embedding-reset --mode apply-current``
                    # followed by ``mm index --force``) left every
                    # pre-existing chunk permanently BM25-only. The DELETE
                    # keeps this idempotent when the vector row does exist.
                    update_rowids = [rowid for _, rowid in vec_updates]
                    for rowid_batch in _param_batches(update_rowids):
                        db.execute(
                            f"DELETE FROM chunks_vec "
                            f"WHERE rowid IN ({placeholders(len(rowid_batch))})",
                            rowid_batch,
                        )
                    db.executemany(
                        "INSERT INTO chunks_vec(rowid, embedding) VALUES (?,?)",
                        [(rowid, serialize_f32(c.embedding)) for c, rowid in vec_updates],  # type: ignore[arg-type]
                    )

            new_rowid_map: dict[str, int] = {}
            if to_insert:
                # ``INSERT OR IGNORE``: the UNIQUE index on
                # ``(namespace, source_file, content_hash, start_line)`` is
                # the multi-process race guard for #691. Two processes
                # (mm web watcher + mm CLI / MCP) each call ``upsert_chunks``
                # with their own freshly-generated chunk ids; whichever
                # commits first wins, the loser's row is silently dropped.
                # The follow-up ``SELECT id, rowid WHERE id IN (...)`` below
                # then naturally skips dropped ids when populating
                # ``chunks_fts`` and ``chunks_vec``, so no orphan sidecars
                # are created for race losers.
                db.executemany(
                    """INSERT OR IGNORE INTO chunks
                       (id, content, content_hash, source_file, source_stem_cf, heading_hierarchy, section_start_line,
                        chunk_type, start_line, end_line, language, tags,
                        namespace, created_at, updated_at,
                        overlap_before, overlap_after,
                        valid_from_unix, valid_to_unix,
                        scope, project_root, origin, source_span_hash, retrieval_context, redaction_count, source_read_only, open_code_fence)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    [
                        (
                            str(c.id),
                            c.content,
                            c.content_hash,
                            norm_sources[str(c.metadata.source_file)],
                            norm_stems[str(c.metadata.source_file)],
                            json.dumps(list(c.metadata.heading_hierarchy)),
                            c.metadata.section_start_line,
                            c.metadata.chunk_type.value,
                            c.metadata.start_line,
                            c.metadata.end_line,
                            c.metadata.language,
                            json.dumps(list(c.metadata.tags)),
                            c.metadata.namespace,
                            utc_stamp(c.created_at),
                            utc_stamp(c.updated_at),
                            c.metadata.overlap_before,
                            c.metadata.overlap_after,
                            c.metadata.valid_from_unix,
                            c.metadata.valid_to_unix,
                            c.metadata.scope,
                            str(c.metadata.project_root) if c.metadata.project_root else None,
                            c.metadata.origin,
                            c.metadata.source_span_hash,
                            c.metadata.retrieval_context,
                            c.metadata.redaction_count,
                            int(c.metadata.source_read_only),
                            c.metadata.open_code_fence,
                        )
                        for c in to_insert
                    ],
                )
                # Fetch newly assigned rowids, batched like the lookup above
                new_ids = [str(c.id) for c in to_insert]
                for id_batch in _param_batches(new_ids):
                    new_rowid_map.update(
                        {
                            row[0]: row[1]
                            for row in db.execute(
                                f"SELECT id, rowid FROM chunks "
                                f"WHERE id IN ({placeholders(len(id_batch))})",
                                id_batch,
                            ).fetchall()
                        }
                    )

                # Defensive cleanup: remove orphaned FTS/vec entries for these
                # rowids. Orphans can arise from interrupted concurrent operations
                # (e.g. MCP + Web server sharing the same DB). Skipped when
                # ``new_rowid_map`` is empty — that path fires when every row in
                # ``to_insert`` was dropped by ``INSERT OR IGNORE`` (the #691
                # race-loser case): there are no rowids to scrub or repopulate.
                new_rowids = list(new_rowid_map.values())
                if new_rowids:
                    vec_inserts = [
                        (new_rowid_map[str(c.id)], serialize_f32(c.embedding))
                        for c in to_insert
                        if c.embedding and str(c.id) in new_rowid_map
                    ]
                    # Fence before touching chunks_vec so a peer reset to dim=0
                    # (which drops chunks_vec) degrades cleanly instead of failing
                    # on a missing table.
                    if vec_inserts and self._has_vec_table:
                        self._fence_vector_write(db)
                    for rowid_batch in _param_batches(new_rowids):
                        db.execute(
                            f"DELETE FROM chunks_fts "
                            f"WHERE rowid IN ({placeholders(len(rowid_batch))})",
                            rowid_batch,
                        )
                        if self._has_vec_table:
                            db.execute(
                                f"DELETE FROM chunks_vec "
                                f"WHERE rowid IN ({placeholders(len(rowid_batch))})",
                                rowid_batch,
                            )

                    # After the scrub above, which can remove the last row.
                    fts_was_empty = fts_index_is_empty(db)
                    db.executemany(
                        "INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?,?,?)",
                        [
                            (
                                new_rowid_map[str(c.id)],
                                _fts.tokenize_for_fts(
                                    c.retrieval_content,
                                    tokenizer=tokenizer,
                                    camel_subtokens=_fts.indexes_name_parts(c.metadata.chunk_type),
                                ),
                                fts_source_text(norm_sources[str(c.metadata.source_file)]),
                            )
                            for c in to_insert
                            if str(c.id) in new_rowid_map
                        ],
                    )
                    # Before the vectors, for the reason given at the update.
                    note_fts_rows_written(
                        db,
                        _fts.tokenizer_identity(_fts.usable_tokenizer(tokenizer)),
                        index_was_empty=fts_was_empty,
                    )
                    if vec_inserts and self._has_vec_table:
                        db.executemany(
                            "INSERT INTO chunks_vec(rowid, embedding) VALUES (?,?)",
                            vec_inserts,
                        )

            # Only bundle restores must reject twins. Metadata writers can
            # legitimately update a store that already has both spellings.
            if importing:
                self._source_keys.reject_twins(db, set(norm_sources.values()))
            if not self._in_transaction:
                db.commit()
        except StorageError:
            # Already the caller-facing error (the chunk-budget refusal above,
            # raised before any write). Roll back like any other failure, but
            # do not re-wrap it as "transaction rolled back: …" — that reads as
            # a storage fault and buries which chunk was refused and why.
            if not self._in_transaction:
                db.rollback()
            raise
        except Exception as exc:
            if not self._in_transaction:
                db.rollback()
            if "Dimension mismatch" in str(exc):
                raise StorageError(
                    f"Embedding dimension mismatch during upsert: "
                    f"DB expects {self._dimension}d vectors. "
                    f"Run 'mm embedding-reset' (CLI) or mem_embedding_reset (MCP) to resolve."
                ) from exc
            raise StorageError(f"upsert_chunks failed, transaction rolled back: {exc}") from exc
        # ``INSERT OR IGNORE`` can reject a new ID when another process won
        # the content-identity UNIQUE race.  Report rows that actually exist
        # under the supplied IDs, not attempted operations, so callers do not
        # announce or post-process a race loser that was never persisted.
        return len(set(existing_rowid_map).intersection(chunk_ids) | set(new_rowid_map))

    async def update_chunk_line_ranges(self, chunks: Sequence[Chunk]) -> int:
        """Refresh line metadata for hash-matched chunks without rewriting content.

        Incremental indexing reuses the stored UUID when content hashes match.
        A sibling edit can still shift that chunk's source lines, though, so the
        diff path must refresh the chunk range and section start while leaving
        vectors, timestamps, and personalization untouched (#1788). The keyword
        row is written again only when the chunk type changes between one that
        has name parts and one that has not. The original
        source-span hash is refreshed in the same transaction, even when only
        that evidence changed or was missing on a legacy row (#2371).

        The temporary negative line numbers avoid UNIQUE collisions when two
        identical-content chunks move through one another: the uniqueness key
        includes ``content_hash`` and ``start_line`` and SQLite checks it row by
        row, even inside one transaction.
        """
        if not chunks:
            return 0

        db = self._get_db()
        chunk_by_id = {str(chunk.id): chunk for chunk in chunks}
        ids = list(chunk_by_id)
        try:
            # Batched (#2265): ``ids`` is every hash-matched chunk of one file.
            rows: list[tuple[Any, ...]] = []
            for id_batch in _param_batches(ids):
                rows.extend(
                    db.execute(
                        f"SELECT id, rowid, start_line, end_line, source_span_hash, "
                        f"source_read_only, chunk_type, language, open_code_fence, "
                        f"overlap_before, overlap_after, section_start_line "
                        f"FROM chunks WHERE id IN ({placeholders(len(id_batch))})",
                        id_batch,
                    ).fetchall()
                )
            from memtomem.storage.sqlite_helpers import coerce_nonneg_int_overlap

            def _overlap_differs(raw: object, expected: int) -> bool:
                val, ok = coerce_nonneg_int_overlap(raw)
                return (not ok) or (raw is None) or (val != expected)

            changed = [
                (chunk_by_id[row[0]], row[1])
                for row in rows
                if (
                    row[2] != chunk_by_id[row[0]].metadata.start_line
                    or row[3] != chunk_by_id[row[0]].metadata.end_line
                    or row[4] != chunk_by_id[row[0]].metadata.source_span_hash
                    or row[5] not in (0, 1)
                    or bool(row[5]) != chunk_by_id[row[0]].metadata.source_read_only
                    or row[6] != str(chunk_by_id[row[0]].metadata.chunk_type)
                    or row[7] != chunk_by_id[row[0]].metadata.language
                    or (row[8] is not None and not isinstance(row[8], str))
                    or (row[8] or "") != chunk_by_id[row[0]].metadata.open_code_fence
                    or _overlap_differs(row[9], chunk_by_id[row[0]].metadata.overlap_before)
                    or _overlap_differs(row[10], chunk_by_id[row[0]].metadata.overlap_after)
                    or row[11] != chunk_by_id[row[0]].metadata.section_start_line
                )
            ]
            if not changed:
                return 0

            db.executemany(
                "UPDATE chunks SET start_line=?, end_line=? WHERE id=?",
                [(-rowid - 1, -rowid - 1, str(chunk.id)) for chunk, rowid in changed],
            )
            db.executemany(
                "UPDATE chunks SET start_line=?, end_line=?, source_span_hash=?, "
                "source_read_only=?, chunk_type=?, language=?, open_code_fence=?, "
                "overlap_before=?, overlap_after=?, section_start_line=? WHERE id=?",
                [
                    (
                        chunk.metadata.start_line,
                        chunk.metadata.end_line,
                        chunk.metadata.source_span_hash,
                        int(chunk.metadata.source_read_only),
                        str(chunk.metadata.chunk_type),
                        chunk.metadata.language,
                        chunk.metadata.open_code_fence,
                        chunk.metadata.overlap_before,
                        chunk.metadata.overlap_after,
                        chunk.metadata.section_start_line,
                        str(chunk.id),
                    )
                    for chunk, _ in changed
                ],
            )
            stored_type = {row[1]: row[6] for row in rows}
            retyped = [
                (chunk, rowid)
                for chunk, rowid in changed
                if _fts.indexes_name_parts(stored_type[rowid])
                != _fts.indexes_name_parts(chunk.metadata.chunk_type)
            ]
            if retyped:
                tokenizer = self._fts_tokenizer
                db.executemany(
                    "UPDATE chunks_fts SET content=? WHERE rowid=?",
                    [
                        (
                            _fts.tokenize_for_fts(
                                chunk.retrieval_content,
                                tokenizer=tokenizer,
                                camel_subtokens=_fts.indexes_name_parts(chunk.metadata.chunk_type),
                            ),
                            rowid,
                        )
                        for chunk, rowid in retyped
                    ],
                )
                note_fts_rows_written(
                    db,
                    _fts.tokenizer_identity(_fts.usable_tokenizer(tokenizer)),
                    index_was_empty=False,
                )
            if not self._in_transaction:
                db.commit()
        except Exception as exc:
            if not self._in_transaction:
                db.rollback()
            raise StorageError(
                f"update_chunk_line_ranges failed, transaction rolled back: {exc}"
            ) from exc
        return len(changed)

    async def update_chunk_metadata(self, chunks: Sequence[Chunk]) -> int:
        """Refresh retrieval metadata for hash-matched chunks, content untouched.

        The metadata sibling of :meth:`update_chunk_line_ranges`, and the write
        behind the differ's ``metadata_only`` bucket. It covers the columns a
        search reads that a chunk's own text cannot speak for, because both are
        stamped on from outside it:

        * ``tags`` — a section's ``> tags: [...]`` blockquote, promoted to
          metadata and stripped from the text (#2124);
        * ``valid_from_unix`` / ``valid_to_unix`` — the file-level frontmatter
          validity window, applied to every chunk the file produces (#2140).

        Editing either moves neither the content hash nor the heading hierarchy,
        so a plain re-index used to leave every hash-matched row carrying the old
        value. Only these columns are touched — FTS, vectors, timestamps and
        personalization stay as they are, the same contract
        ``update_chunk_line_ranges`` keeps. ``updated_at`` deliberately does not
        advance: it is not a re-index watermark (#2078), and bumping it here
        would move time-decay scoring for an edit that changed no content.

        Takes ``_tag_write_lock`` so an index run cannot interleave with the
        read-modify-write tag ops (rename / delete / merge / per-chunk replace)
        on the same column.

        Returns the number of rows whose metadata actually moved.
        """
        if not chunks:
            return 0

        db = self._get_db()
        chunk_by_id = {str(chunk.id): chunk for chunk in chunks}
        ids = list(chunk_by_id)
        async with self._tag_write_lock:
            try:
                # Batched (#2265): ``ids`` is one file's metadata-only bucket.
                rows: list[tuple[Any, ...]] = []
                for id_batch in _param_batches(ids):
                    rows.extend(
                        db.execute(
                            f"SELECT id, tags, valid_from_unix, valid_to_unix FROM chunks "
                            f"WHERE id IN ({placeholders(len(id_batch))})",
                            id_batch,
                        ).fetchall()
                    )
                changed = []
                for chunk_id, stored_json, valid_from, valid_to in rows:
                    chunk = chunk_by_id[chunk_id]
                    # Only an array holds tags: the chunk reader and the search
                    # and recall tag filters see an object or a string as
                    # untagged, so it is rewritten even when iterating it would
                    # give the new tags.
                    decoded = decode_tags_column(stored_json)
                    try:
                        stored_tags: set[str] | None = None if decoded is None else set(decoded)
                    except TypeError:
                        stored_tags = None  # an array holding objects or arrays
                    if stored_tags is None:
                        # Corrupt tags are exactly a row that should be
                        # rewritten from the file, not one to skip.
                        logger.warning("Corrupted tags for chunk %s", chunk_id)
                    if (
                        stored_tags is None
                        or stored_tags != set(chunk.metadata.tags)
                        or (valid_from, valid_to)
                        != (chunk.metadata.valid_from_unix, chunk.metadata.valid_to_unix)
                    ):
                        changed.append(chunk)
                if not changed:
                    return 0

                db.executemany(
                    "UPDATE chunks SET tags=?, valid_from_unix=?, valid_to_unix=? WHERE id=?",
                    [
                        (
                            json.dumps(list(chunk.metadata.tags)),
                            chunk.metadata.valid_from_unix,
                            chunk.metadata.valid_to_unix,
                            str(chunk.id),
                        )
                        for chunk in changed
                    ],
                )
                if not self._in_transaction:
                    db.commit()
            except Exception as exc:
                if not self._in_transaction:
                    db.rollback()
                raise StorageError(
                    f"update_chunk_metadata failed, transaction rolled back: {exc}"
                ) from exc
        return len(changed)

    async def get_chunk(
        self, chunk_id: UUID, *, exclude_withheld: bool = False, read_writer: bool = False
    ) -> Chunk | None:
        """Fetch one chunk by id.

        ``exclude_withheld=True`` is the read for a caller that will hand the
        row out by id (#2777): the redaction-hold predicate is part of this
        statement, so a returned row was not withheld at the instant it was
        read. A separate check afterwards could not say that — a hold can be
        committed, or released together with the row's deletion, in between.

        ``read_writer=True`` is the read for a caller about to act on the row:
        the re-fetch under a source's locks, whose scope decides the Gate-B
        consent check and whose line range decides what is cut from the file.
        It reads on the writer after any other owner finishes (#3202), waiting
        up to ``WRITER_WAIT_S`` and then raising ``TransactionOwnedError``.
        """
        withheld = f" AND {NOT_WITHHELD_CHUNKS}" if exclude_withheld else ""
        sql = f"SELECT * FROM chunks WHERE id=?{withheld}"  # nosec B608
        if read_writer:
            writer = await self._get_db_when_idle(wait=WRITER_WAIT_S)
            row = writer.execute(sql, (str(chunk_id),)).fetchone()
        else:
            async with self._lease_read_db() as db:
                row = db.execute(sql, (str(chunk_id),)).fetchone()
        if not row:
            return None
        return self._row_to_chunk(row)

    async def get_chunks_batch(
        self,
        chunk_ids: Sequence[UUID],
        *,
        exclude_withheld: bool = False,
        read_writer: bool = False,
    ) -> dict[UUID, Chunk]:
        """Fetch multiple chunks by ID.

        One query where the id list fits SQLite's host-parameter ceiling, and
        several where it does not. Callers reach this with lists they did not
        choose the length of — an MCP argument, a chunk's relation fan-out —
        so a single ``IN (...)`` would turn a large input into a hard error
        rather than a slow call. Ids are deduplicated first: repeats cost a
        placeholder each and collapse in the returned mapping anyway.
        ``exclude_withheld`` is :meth:`get_chunk`'s, applied in each query.
        Inside the caller's own ``transaction()`` this reads the writer, so a
        write gate taken under that lock sees this task's uncommitted writes.
        ``read_writer`` is :meth:`get_chunk`'s,
        for a caller outside a transaction about to act on the rows.
        """
        if not chunk_ids:
            return {}
        # ``dict.fromkeys`` rather than ``set`` so the query sees a stable
        # order — same rows either way, but reproducible in a log or a trace.
        ids_str = list(dict.fromkeys(str(cid) for cid in chunk_ids))
        withheld = f" AND {NOT_WITHHELD_CHUNKS}" if exclude_withheld else ""
        if read_writer:
            # The batches run with no ``await`` between them, as the writer
            # handout requires.
            return self._chunks_by_id(
                await self._get_db_when_idle(wait=WRITER_WAIT_S), ids_str, withheld
            )
        async with self._lease_txn_read_db() as db:
            return self._chunks_by_id(db, ids_str, withheld)

    def _chunks_by_id(
        self, db: sqlite3.Connection, ids_str: list[str], withheld: str
    ) -> dict[UUID, Chunk]:
        out: dict[UUID, Chunk] = {}
        for batch in _param_batches(ids_str):
            rows = db.execute(
                f"SELECT * FROM chunks WHERE id IN ({placeholders(len(batch))}){withheld}",  # nosec B608
                batch,
            ).fetchall()
            out.update({UUID(row[0]): self._row_to_chunk(row) for row in rows})
        return out

    async def delete_chunks(
        self, chunk_ids: Sequence[UUID], *, finalize_emptied: bool = False
    ) -> int:
        """Delete chunks by id and return how many existed.

        ``finalize_emptied=True`` runs the cleanup for a source that lost its
        last chunk even inside the caller's ``transaction()``, for a caller
        whose delete is final there (a dedup merge) rather than half of a
        delete-and-re-upsert.
        """
        if not chunk_ids:
            return 0

        db = self._get_db()
        # Deduplicated before batching, like ``get_chunks_batch``: a repeat
        # costs a placeholder each, and once the lookup is split a duplicate
        # landing in two batches would come back as two rows — inflating the
        # count this method returns, which purge and the web routes report as
        # "deleted N". One ``IN`` clause collapsed repeats on its own.
        ids_str = list(dict.fromkeys(str(cid) for cid in chunk_ids))

        # Batch fetch rowids + source_file ahead of the delete (P2). The
        # ``source_file`` column travels along so that *after* the delete
        # we can check which sources lost their last chunk and need their
        # AI summary cache cleared — partial deletions leave the summary
        # in place (the signature drifts and gets refreshed on the next
        # reindex), but a fully-emptied source has no future reindex to
        # rely on, so its cached prose has to go now.
        #
        # Batched (#2265): the id list is chosen by the caller's data — an
        # index run's whole delete bucket, a decay or dedup sweep's — so one
        # ``IN (...)`` would raise ``too many SQL variables`` rather than
        # delete.
        rows: list[tuple[Any, ...]] = []
        for id_batch in _param_batches(ids_str):
            rows.extend(
                db.execute(
                    f"SELECT id, rowid, source_file FROM chunks "
                    f"WHERE id IN ({placeholders(len(id_batch))})",
                    id_batch,
                ).fetchall()
            )

        if not rows:
            return 0

        affected_sources = {row[2] for row in rows if row[2]}

        policy_summaries_deleted = 0
        try:
            # Every batch inside this one try/except, so the rollback below
            # still covers the whole delete.
            for batch in _param_batches(rows):
                found_ids = [row[0] for row in batch]
                rowids = [row[1] for row in batch]
                db.execute(
                    f"DELETE FROM chunks WHERE id IN ({placeholders(len(found_ids))})", found_ids
                )
                db.execute(
                    f"DELETE FROM chunks_fts WHERE rowid IN ({placeholders(len(rowids))})", rowids
                )
                if self._has_vec_table:
                    db.execute(
                        f"DELETE FROM chunks_vec WHERE rowid IN ({placeholders(len(rowids))})",
                        rowids,
                    )

            # AI summary cache cleanup for sources that just lost their
            # last chunk — but only when this delete is the *final*
            # word. The reindex path in ``IndexingEngine._index_file``
            # wraps a delete+upsert pair in a single transaction; if a
            # source has no unchanged chunks the delete temporarily
            # empties it before the upsert lands, and clearing here
            # would drop a still-valid summary. The fail-soft contract
            # for AI summaries (LLM error → keep old prose, indexing
            # continues) requires that we don't pre-emptively flush
            # the cache for what is really a rewrite.
            #
            # Skip cleanup when ``_in_transaction`` is True; the
            # outer scope (post-upsert ``maybe_update_ai_summary``,
            # explicit ``delete_by_source``, or session-end
            # ``reset_all``) is responsible for resolving the cache
            # state once the multi-step operation completes. Standalone
            # ``delete_chunks`` calls (web chunk-delete fallback, decay
            # sweeps) and a ``finalize_emptied`` caller (dedup, whose
            # delete runs in its own transaction) hit the cleanup branch.
            #
            # ``source_file`` is already in normalised form in the
            # chunks table (see ``upsert_chunks`` → ``norm_path``),
            # so we feed it directly to the meta-key prefix without
            # re-resolving (resolving here would mismatch on macOS
            # symlink cases like ``/tmp`` → ``/private/tmp`` because
            # the original chunk row was stored as resolved already).
            if finalize_emptied or not self._in_transaction:
                for source_norm in affected_sources:
                    remaining = db.execute(
                        "SELECT 1 FROM chunks WHERE source_file=? LIMIT 1",
                        (source_norm,),
                    ).fetchone()
                    if remaining is None:
                        policy_summaries_deleted += self._delete_policy_summaries_for_source(
                            db, source_norm
                        )
                        db.execute(
                            "DELETE FROM _memtomem_meta WHERE key IN (?, ?)",
                            (
                                f"{_AI_SUMMARY_KEY_PREFIX}{source_norm}",
                                f"chunk_descriptions:{_AI_SUMMARY_KEY_PREFIX}{source_norm}",
                            ),
                        )
                        self._clear_source_visibility(db, source_norm)

            if not self._in_transaction:
                db.commit()
        except Exception as exc:
            if not self._in_transaction:
                db.rollback()
            raise StorageError(f"delete_chunks failed, transaction rolled back: {exc}") from exc
        if policy_summaries_deleted:
            if self._in_transaction:
                # Not durable yet: the caller's transaction can still roll the
                # removal back (a dedup merge does when it would take the keeper).
                logger.info(
                    "Removing %d policy summary chunks with their source, "
                    "pending the caller's commit",
                    policy_summaries_deleted,
                )
            else:
                logger.info(
                    "Deleted %d policy summary chunks with their source", policy_summaries_deleted
                )
        return len(rows)

    def _delete_policy_summaries_for_source(self, db: sqlite3.Connection, source: str) -> int:
        """Remove policy-owned derived chunks after their last source chunk goes.

        A summary path that is held or pending in its own right is kept, with
        its hold, for recovery like any other held source (#3120);
        ``delete_by_source`` on its parent still removes it. The check is in the
        statement that selects the rows, under the writer lock the caller's
        delete already holds.
        """
        summary_source = source + CONSOLIDATED_SUFFIX
        rows = db.execute(
            "SELECT id, rowid FROM chunks WHERE source_file=? AND origin=? "
            "AND NOT EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file=?) "
            "AND NOT EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.source_file=?)",
            (summary_source, ORIGIN_CONSOLIDATION_POLICY, summary_source, summary_source),
        ).fetchall()
        for batch in _param_batches(rows):
            ids = [row[0] for row in batch]
            rowids = [row[1] for row in batch]
            db.execute(f"DELETE FROM chunks WHERE id IN ({placeholders(len(ids))})", ids)
            db.execute(
                f"DELETE FROM chunks_fts WHERE rowid IN ({placeholders(len(rowids))})", rowids
            )
            if self._has_vec_table:
                db.execute(
                    f"DELETE FROM chunks_vec WHERE rowid IN ({placeholders(len(rowids))})", rowids
                )
        if (
            rows
            and db.execute(
                "SELECT 1 FROM chunks WHERE source_file=? LIMIT 1", (summary_source,)
            ).fetchone()
            is None
        ):
            self._clear_source_visibility(db, summary_source)
        return len(rows)

    async def delete_by_source(self, source_file: Path, *, as_stored: bool = False) -> int:
        """Delete every chunk of one source, with its summary, receipt and holds.

        ``as_stored`` takes ``source_file`` as a key read back from the chunks
        table and deletes the rows stored under that exact string. Without it
        the path is normalized first, which resolves symlinks: a stored path
        that has since become a link would delete its target's rows and leave
        its own (#2835). The key is computed once and used for every table.
        """
        db = self._get_db()
        source = str(source_file) if as_stored else norm_path(source_file)
        summary_source = source + CONSOLIDATED_SUFFIX
        rows = db.execute(
            "SELECT id, rowid FROM chunks WHERE source_file=? OR (source_file=? AND origin=?)",
            (source, summary_source, ORIGIN_CONSOLIDATION_POLICY),
        ).fetchall()

        if not rows:
            # Even with no chunks, an orphaned ai_summary cache row from a
            # prior generation could linger — clear it unconditionally so
            # the source-tab preview doesn't keep referencing a deleted
            # file. Cheap (single row by primary key) so we don't gate it.
            with self._rolls_back_if_standalone(db):
                db.execute(
                    "DELETE FROM _memtomem_meta WHERE key IN (?, ?)",
                    (
                        _ai_summary_key(source, as_stored=True),
                        "chunk_descriptions:" + _ai_summary_key(source, as_stored=True),
                    ),
                )
                db.execute(
                    "DELETE FROM source_index_receipts WHERE source_file=?",
                    (source,),
                )
                self._clear_source_visibility(db, source)
                if (
                    db.execute(
                        "SELECT 1 FROM chunks WHERE source_file=? LIMIT 1", (summary_source,)
                    ).fetchone()
                    is None
                ):
                    self._clear_source_visibility(db, summary_source)
                self._commit_if_standalone(db)
            return 0

        try:
            # Batched, and every batch inside this one try/except: the list is
            # the file's own row count, so a single ``IN (...)`` made a large
            # enough source undeletable through every caller — purge, the web
            # source tab, re-index replacement — with ``too many SQL
            # variables`` (#2265). The transaction still spans all of them, so
            # the rollback below keeps covering the whole delete.
            for batch in _param_batches(rows):
                ids = [row[0] for row in batch]
                rowids = [row[1] for row in batch]
                db.execute(f"DELETE FROM chunks WHERE id IN ({placeholders(len(ids))})", ids)
                db.execute(
                    f"DELETE FROM chunks_fts WHERE rowid IN ({placeholders(len(rowids))})", rowids
                )
                if self._has_vec_table:
                    db.execute(
                        f"DELETE FROM chunks_vec WHERE rowid IN ({placeholders(len(rowids))})",
                        rowids,
                    )
            db.execute(
                "DELETE FROM _memtomem_meta WHERE key IN (?, ?)",
                (
                    _ai_summary_key(source, as_stored=True),
                    "chunk_descriptions:" + _ai_summary_key(source, as_stored=True),
                ),
            )
            # The completed-source receipt describes chunks that no longer
            # exist. Leaving it is not a correctness risk — ``source_receipt``
            # re-derives the stored state and refuses to honour a receipt whose
            # chunks are gone — but the row would then outlive every source
            # this database ever indexed and deleted.
            db.execute(
                "DELETE FROM source_index_receipts WHERE source_file=?",
                (source,),
            )
            self._clear_source_visibility(db, source)
            if (
                db.execute(
                    "SELECT 1 FROM chunks WHERE source_file=? LIMIT 1", (summary_source,)
                ).fetchone()
                is None
            ):
                self._clear_source_visibility(db, summary_source)
            if not self._in_transaction:
                db.commit()
        except Exception as exc:
            if not self._in_transaction:
                db.rollback()
            raise StorageError(f"delete_by_source failed, transaction rolled back: {exc}") from exc
        return len(rows)

    # ---- source holds delegation ---------------------------------------------

    @staticmethod
    def _bump_source_visibility(db: sqlite3.Connection, source: str) -> None:
        SourceHoldOps._bump_source_visibility(db, source)

    def _clear_source_visibility(self, db: sqlite3.Connection, source_file: Path | str) -> bool:
        return SourceHoldOps._clear_source_visibility(db, source_file)

    async def hold_source(self, source_file: Path, reason: str, *, as_stored: bool = False) -> bool:
        assert self._holds is not None
        return await self._holds.hold_source(source_file, reason, as_stored=as_stored)

    async def hold_pending_source(self, source_file: Path, reason: str) -> bool:
        """Hold a source only while its journaled delete is still pending (#3228).

        Takes a filesystem path, normalised as :meth:`hold_source` does. The
        pending row is read under the writer lock in the transaction that
        holds, never on a pool snapshot that may predate its release.
        """
        assert self._holds is not None
        return await self._holds.hold_source(source_file, reason, if_pending=True)

    async def release_source_hold(
        self,
        source_file: Path,
        *,
        expected_generation: int | None = None,
        validated: bool = True,
        as_stored: bool = False,
    ) -> bool:
        assert self._holds is not None
        return await self._holds.release_source_hold(
            source_file,
            expected_generation=expected_generation,
            validated=validated,
            as_stored=as_stored,
        )

    async def release_absence_hold(self, source_key: str) -> bool:
        assert self._holds is not None
        return await self._holds.release_absence_hold(source_key)

    async def get_held_sources(self) -> list[Path]:
        assert self._holds is not None
        return await self._holds.get_held_sources()

    async def get_hidden_source_files(self) -> set[Path]:
        assert self._holds is not None
        return await self._holds.get_hidden_source_files()

    async def is_source_hidden(self, source_file: Path) -> bool:
        assert self._holds is not None
        return await self._holds.is_source_hidden(source_file)

    async def is_source_held(self, source_file: Path) -> bool:
        assert self._holds is not None
        return await self._holds.is_source_held(source_file)

    async def is_source_pending(self, source_file: Path) -> bool:
        assert self._holds is not None
        return await self._holds.is_source_pending(source_file)

    async def source_visibility_epoch(self) -> int:
        assert self._holds is not None
        return await self._holds.source_visibility_epoch()

    async def source_hold_generation(self, source_file: Path) -> int:
        assert self._holds is not None
        return await self._holds.source_hold_generation(source_file)

    async def source_hold_snapshot(
        self, source_file: Path, *, as_stored: bool = False
    ) -> int | None:
        assert self._holds is not None
        return await self._holds.source_hold_snapshot(source_file, as_stored=as_stored)

    def queue_source_check_sync(self, source_file: Path) -> bool:
        assert self._holds is not None
        return self._holds.queue_source_check_sync(source_file)

    async def get_pending_source_checks(self) -> list[Path]:
        assert self._holds is not None
        return await self._holds.get_pending_source_checks()

    async def find_orphan_project_roots(
        self, *, keep: Callable[[str], bool] | None = None
    ) -> list[OrphanProjectReport]:
        """Detect project-tier chunks whose ``project_root`` no longer exists on disk.

        Thin async wrapper around :func:`memtomem.storage.orphan_gc.find_orphan_project_roots`
        so the CLI (``mm gc orphan-projects``) can call it via the
        Components stack while the underlying pure function stays
        unit-testable against a synthetic ``sqlite3.Connection``. See
        ADR-0011 follow-up #884 for the surface contract.
        """
        async with self._lease_read_db() as db:
            return find_orphan_project_roots(db, keep=keep)

    async def sweep_orphan_project_root(
        self, project_root: str, *, keep: Callable[[str], bool] | None = None
    ) -> SweepResult:
        """Delete every project-tier chunk under ``project_root`` in one transaction.

        Thin async wrapper around
        :func:`memtomem.storage.orphan_gc.sweep_orphan_project_root` that
        threads in :attr:`_has_vec_table` so the helper need not poke at
        the backend's invariants. See ADR-0011 follow-up #884.
        """
        self._require_transaction_idle("sweep_orphan_project_root")
        return sweep_orphan_project_root(
            self._get_db(),
            project_root,
            has_vec_table=self._has_vec_table,
            keep=keep,
        )

    async def find_source_key(self, spelling: str) -> Path | None:
        """The stored source key a caller's path string names, or ``None``.

        :func:`~memtomem.storage.sqlite_helpers.stored_key_for` against the
        store: each candidate spelling is looked up by the ``source_file``
        index, and only a miss where keys fold Unicode forms reads every key.
        """
        from memtomem.storage import sqlite_helpers

        candidates = sqlite_helpers.stored_key_spellings(spelling)
        async with self._lease_read_db() as db:
            for candidate in candidates:
                if db.execute(
                    "SELECT 1 FROM chunks WHERE source_file=? LIMIT 1", (candidate,)
                ).fetchone():
                    return Path(candidate)
            if not sqlite_helpers.FOLDS_UNICODE_FORMS:
                return None
            keys = [row[0] for row in db.execute("SELECT DISTINCT source_file FROM chunks")]
        return sqlite_helpers.stored_key_for(spelling, keys)

    async def list_scopes_by_source(
        self, source_file: Path, *, as_stored: bool = False
    ) -> set[str]:
        """Return the distinct persisted scopes for chunks from ``source_file``.

        ``as_stored`` as in :meth:`delete_by_source`, so a consent probe reads the
        rows that the delete it guards removes. A caller that owns
        ``transaction()`` reads the writer: a pool connection can still hold a
        snapshot from before a commit made while the caller waited for the
        writer, and the consent decision would then judge rows the delete no
        longer removes (#3182).
        """
        key = str(source_file) if as_stored else norm_path(source_file)
        async with self._lease_txn_read_db() as db:
            rows = db.execute(
                "SELECT DISTINCT COALESCE(scope, 'user') FROM chunks WHERE source_file=?",
                (key,),
            ).fetchall()
        return {str(row[0] or "user") for row in rows}

    async def list_scopes_by_namespace(self, namespace: str) -> set[str]:
        """Return the distinct persisted scopes for chunks in ``namespace``.

        ADR-0011 PR-D: ``mem_delete(namespace=...)`` uses this to refuse
        bulk deletes that would remove ``project_shared`` chunks without
        ``confirm_project_shared=True``. Project-shared memories can sit
        in the same default namespace as user memories, so the
        namespace string alone does not imply the trust tier. A caller that
        owns ``transaction()`` reads the writer, so the probe sees the rows the
        delete it guards removes (#3202).
        """
        async with self._lease_txn_read_db() as db:
            rows = db.execute(
                "SELECT DISTINCT COALESCE(scope, 'user') FROM chunks WHERE namespace=?",
                (namespace,),
            ).fetchall()
        return {str(row[0] or "user") for row in rows}

    async def list_sources_by_namespace(self, namespace: str) -> list[Path]:
        """Return the distinct source files holding chunks in ``namespace``.

        Issue #1570: ``mem_delete(namespace=...)`` locks each of these files
        before the bulk delete so a concurrent per-file CRUD span cannot
        re-index one of them afterwards and resurrect the deleted rows.
        """
        async with self._lease_read_db() as db:
            rows = db.execute(
                "SELECT DISTINCT source_file FROM chunks WHERE namespace=?",
                (namespace,),
            ).fetchall()
        return [Path(str(row[0])) for row in rows]

    async def update_chunks_scope_for_source(
        self,
        old_path: Path,
        new_path: Path,
        new_scope: str,
        new_project_root: Path | None,
        *,
        resolved: bool = False,
    ) -> int:
        """Move indexed chunks to a new source path and scope without changing IDs.

        ADR-0011 PR-D round 10 (B2 partial fix): the SELECT-then-UPDATE
        pair is wrapped in an explicit ``BEGIN IMMEDIATE`` so a
        concurrent writer (e.g. the indexer watcher firing
        ``index_file(new_path)`` between our two statements) cannot
        sneak in INSERTs for ``new_path`` and end up with duplicate
        chunks at the destination. ``BEGIN IMMEDIATE`` acquires a
        ``RESERVED`` lock up front, blocking other writers but not
        readers — Python's default lazy transaction start would only
        promote on the first DML, leaving the SELECT phase exposed.

        Pass ``resolved=True`` for paths resolved before the file was moved.
        The old name is free by now, and a link created there would make
        ``norm_path`` name another note's rows (#4320). Such paths are only
        folded, as ``norm_path`` folds its result.
        """
        db = self._get_db()
        if resolved:
            old_norm = fold_path_form(str(old_path))
            new_norm = fold_path_form(str(new_path))
        else:
            old_norm = norm_path(old_path)
            new_norm = norm_path(new_path)
        project_root = str(new_project_root) if new_project_root else None
        # Take an explicit RESERVED lock before the SELECT so the
        # rowid set we read can't be invalidated by a concurrent
        # watcher INSERT before we UPDATE. An outer ``transaction()`` already
        # owns that lock, so only the standalone path begins and finalizes one.
        owns_txn = not self._in_transaction
        if owns_txn:
            if db.in_transaction:
                # Mirrors transaction()'s refusal: beginning on top of a
                # pending transaction this task does not own would raise
                # "cannot start a transaction within a transaction" below —
                # outside this writer's try, stranding it a second time
                # (#2167). Refuse with the named error instead.
                raise StorageError(
                    "update_chunks_scope_for_source refused: the connection already "
                    "has an open transaction this task does not own"
                )
            db.execute("BEGIN IMMEDIATE")
        try:
            rows = db.execute(
                "SELECT rowid FROM chunks WHERE source_file=?",
                (old_norm,),
            ).fetchall()
            if not rows:
                if owns_txn:
                    db.commit()
                return 0
            rowids = [row[0] for row in rows]
            from datetime import datetime, timezone

            # A bound parameter, not CURRENT_TIMESTAMP: SQLite renders that as
            # a space-separated, offset-less string, which sorts before every
            # canonical ISO row and skews lexical MAX(updated_at) orderings.
            from memtomem.storage.sqlite_helpers import cited_source_stem_key

            stamp = utc_stamp(datetime.now(timezone.utc))
            db.execute(
                "UPDATE chunks SET source_file=?, scope=?, project_root=?, "
                "updated_at=? WHERE source_file=?",
                (
                    new_norm,
                    new_scope,
                    project_root,
                    stamp,
                    old_norm,
                ),
            )
            db.execute(
                "UPDATE chunks SET source_stem_cf=? WHERE source_file=?",
                (cited_source_stem_key(new_norm), new_norm),
            )
            # Batched (#2265): ``rowids`` is the file's whole row set. The
            # extra ``new_norm`` parameter rides along in each batch, so the
            # bound count is ``_SQL_MAX_PARAMS + 1`` — still under the 999
            # ceiling the constant is sized against.
            for rowid_batch in _param_batches(rowids):
                db.execute(
                    f"UPDATE chunks_fts SET source_file=? "
                    f"WHERE rowid IN ({placeholders(len(rowid_batch))})",
                    [fts_source_text(new_norm), *rowid_batch],
                )
            # Move the AI summary cache row alongside the chunks. The
            # cache key is derived from the source path, so an in-place
            # path rewrite would otherwise leave an ``ai_summary:<old>``
            # row attached to chunks that now live at <new> — the new
            # path would render with no AI summary while the orphan row
            # kept contributing to ``count_language_drift`` and
            # ``get_all_ai_summaries``. The summary describes the same
            # *content*, so renaming (rather than dropping) is the
            # correct semantic: a path migration via ``mm context
            # memory migrate`` doesn't change what the file is about,
            # only where it lives.
            #
            # ``INSERT OR REPLACE`` against the new key is necessary
            # because the destination path could already have its own
            # cache row in pathological cases (e.g., the user moved
            # files in opposite directions across two migrations); the
            # source-of-truth for the migrated chunks is the row keyed
            # by ``old`` because that's the one whose signature matched
            # the chunk hashes we just rewrote. After the swap, delete
            # the old key so the orphan can't drift back in.
            self._move_ai_summary_cache(db, old_norm, new_norm)
            self._carry_policy_summary(db, old_norm, new_norm, new_scope, project_root, stamp)
            if owns_txn:
                db.commit()
        except Exception as exc:
            if owns_txn:
                db.rollback()
            raise StorageError(
                f"update_chunks_scope_for_source failed, transaction rolled back: {exc}"
            ) from exc
        return len(rowids)

    @staticmethod
    def _move_ai_summary_cache(db: sqlite3.Connection, old_norm: str, new_norm: str) -> None:
        for prefix in (_AI_SUMMARY_KEY_PREFIX, f"chunk_descriptions:{_AI_SUMMARY_KEY_PREFIX}"):
            old_key = f"{prefix}{old_norm}"
            row = db.execute("SELECT value FROM _memtomem_meta WHERE key=?", (old_key,)).fetchone()
            if row is not None:
                db.execute(
                    "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
                    (f"{prefix}{new_norm}", row[0]),
                )
                db.execute("DELETE FROM _memtomem_meta WHERE key=?", (old_key,))

    def _carry_policy_summary(
        self,
        db: sqlite3.Connection,
        old_norm: str,
        new_norm: str,
        new_scope: str,
        project_root: str | None,
        stamp: str,
    ) -> None:
        """Move a source's policy summary with it, inside the caller's transaction (#3128).

        Left behind, the summary is detached: an orphan scan holds it, and the
        originals' ``consolidated_into`` edges point at a summary that is not at
        the source's summary path, so the policy reads them as another
        summary's coverage and never consolidates the source again. Ids are
        kept, so those edges follow. The summary stays where it is when the
        old path also holds rows the policy does not own, when it is held or
        pending in its own right (#3120), or when the new path is occupied.
        """
        old_summary = old_norm + CONSOLIDATED_SUFFIX
        new_summary = new_norm + CONSOLIDATED_SUFFIX
        rows = db.execute(
            "SELECT rowid, origin FROM chunks WHERE source_file=?", (old_summary,)
        ).fetchall()
        if not rows:
            return
        reason = None
        if any(row[1] != ORIGIN_CONSOLIDATION_POLICY for row in rows):
            reason = "the path also holds rows the policy does not own"
        elif _path_held_or_pending(db, old_summary):
            reason = "its path is held or pending"
        elif db.execute(
            "SELECT 1 FROM chunks WHERE source_file=? LIMIT 1", (new_summary,)
        ).fetchone() is not None or _path_held_or_pending(db, new_summary):
            reason = "the destination path is occupied"
        if reason is not None:
            logger.info("Not moving the policy summary of %s with it: %s", old_norm, reason)
            return
        from memtomem.storage.sqlite_helpers import cited_source_stem_key

        db.execute(
            "UPDATE chunks SET source_file=?, scope=?, project_root=?, updated_at=? "
            "WHERE source_file=?",
            (
                new_summary,
                new_scope,
                project_root,
                stamp,
                old_summary,
            ),
        )
        db.execute(
            "UPDATE chunks SET source_stem_cf=? WHERE source_file=?",
            (cited_source_stem_key(new_summary), new_summary),
        )
        for rowid_batch in _param_batches([row[0] for row in rows]):
            db.execute(
                f"UPDATE chunks_fts SET source_file=? "
                f"WHERE rowid IN ({placeholders(len(rowid_batch))})",
                [fts_source_text(new_summary), *rowid_batch],
            )
        self._move_ai_summary_cache(db, old_summary, new_summary)

    async def rebuild_fts(self, *, tokenizer: str | Callable[[], str] | None = None) -> int:
        """Rebuild the FTS5 index from the chunks table with this backend's tokenizer.

        Returns the number of rows rebuilt.

        ``tokenizer`` switches the backend to that tokenizer first, but only
        once the rebuild is admitted: after the writer wait and the idle check
        pass, with no ``await`` before the worker is dispatched. A refusal
        before that point leaves the live tokenizer as it was, so queries keep
        matching the index that is there (#3193). A callable is called at
        admission, so a caller that queued behind other writers gets the value
        current then, not the one current when it queued. The wait is the only
        source of ``TransactionOwnedError`` here, so a caller that catches it
        knows the switch did not happen. A failure after admission leaves the
        new tokenizer in place over the old index.

        Runs the heavy I/O in a worker thread via :func:`asyncio.to_thread`
        so the event loop stays responsive during the rebuild, and streams
        rows in batches of ``_REBUILD_FTS_BATCH_SIZE`` so memory stays bounded
        even for corpora with hundreds of thousands of chunks (issue #278).
        The worker opens its own writer connection against the same SQLite
        file; WAL + SQLite's file-level lock serialise it against writes on
        the main connection. Running it while this backend owns a transaction
        is rejected before dispatch so the worker cannot self-contend or evade
        the backend's task-affine transaction contract.

        Each pass drops ``chunks_fts`` and creates it again with the options a
        new store gets, then fills it, all in one transaction: a pass that fails
        or is redone leaves the table it found, options included. A store
        created before the prefix index gets it this way (#3331). ``chunks_fts``
        is this schema's name: whatever table holds it is replaced, including
        one made by hand.

        Each pass commits rows in one tokenizer. The worker reads the tokenizer
        after the pass holds the write lock, so a rebuild that queued
        behind a newer one uses the newer value, and reads it again before
        committing: if the backend was switched during the pass, the pass is
        rolled back and redone with the new value. A switch landing between
        that check and the commit is not caught here; the rebuild that switch
        schedules waits on the write lock and then rewrites the index. Once
        the rebuilds for overlapping runtime switches finish, the index is in
        the tokenizer that won, never the one that lost (#3018).

        While another task owns ``transaction()``, it first waits for the
        writer, up to ``WRITER_WAIT_S``, instead of being refused at once
        (#3182). A caller that owns a transaction itself is still refused.
        """
        await self._wait_for_writer_idle(wait=WRITER_WAIT_S)
        self._require_transaction_idle("rebuild_fts")
        # ``close()`` drains readers before it takes the writer, so neither
        # check above refuses while it does.
        if getattr(self, "_closing", False):
            raise StorageError("Database is closing")
        assert self._db is not None
        if tokenizer is not None:
            self.set_fts_tokenizer(tokenizer() if callable(tokenizer) else tokenizer)
        db_path = self._reader_target
        if db_path is None:
            raise StorageError("Database not initialized. Call initialize() first.")

        def _run() -> int:
            if db_path == ":memory:":
                # No file to reopen: the rebuild runs on a private memory
                # database, as before.
                conn = sqlite3.connect(db_path, timeout=10)
            else:
                # Without create permission: a store file removed while the
                # backend is open is an error, not a new empty database at its
                # path (#4062).
                conn = sqlite3.connect(_existing_store_uri(db_path), uri=True, timeout=10)
            try:
                self._check_schema_current(conn, force=True)
                conn.execute("PRAGMA journal_mode=WAL")
                for _attempt in range(_REBUILD_FTS_ATTEMPTS):
                    if conn.in_transaction:
                        raise StorageError("rebuild_fts: its connection has a transaction open")
                    # Explicit, because ``sqlite3`` opens its implicit
                    # transaction before DML only: a bare DROP would commit on
                    # its own and a failed pass would leave no index at all.
                    conn.execute("BEGIN IMMEDIATE")
                    # Under the write lock, as in ``transaction()``: a newer
                    # release that migrated while this pass waited must not
                    # have its table replaced by this one's.
                    self._check_schema_current(conn, force=True)
                    # Recreated, not emptied: the table's options cannot be
                    # altered in place, so this is how a store created before
                    # the prefix index gets it (#3331). Settings stored in the
                    # table's own config go with it; nothing here writes any.
                    conn.execute("DROP TABLE IF EXISTS chunks_fts")
                    conn.execute(CREATE_CHUNKS_FTS_SQL)
                    tokenizer = self._fts_tokenizer
                    cursor = conn.execute(
                        "SELECT rowid, content, source_file, heading_hierarchy,"
                        " retrieval_context, chunk_type FROM chunks"
                    )
                    total = 0
                    try:
                        while True:
                            batch = cursor.fetchmany(_REBUILD_FTS_BATCH_SIZE)
                            if not batch:
                                break
                            conn.executemany(
                                "INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?,?,?)",
                                [
                                    (
                                        r[0],
                                        _fts.tokenize_for_fts(
                                            (
                                                f"{r[4]}\n\n{r[1]}"
                                                if r[4]
                                                else _rebuild_fts_retrieval(r[1], r[3])
                                            ),
                                            tokenizer=tokenizer,
                                            camel_subtokens=_fts.indexes_name_parts(r[5]),
                                        ),
                                        fts_source_text(r[2]),
                                    )
                                    for r in batch
                                ],
                            )
                            total += len(batch)
                    finally:
                        cursor.close()
                    if tokenizer == self._fts_tokenizer:
                        replace_fts_tokenizers(
                            conn,
                            _fts.tokenizer_identity(_fts.usable_tokenizer(tokenizer))
                            if total
                            else None,
                        )
                        conn.commit()
                        return total
                    conn.rollback()
                raise RuntimeError(
                    "the FTS tokenizer changed during every rebuild attempt; "
                    "the index was left as it was — run the rebuild again"
                )
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        return await asyncio.to_thread(_run)

    async def get_embeddings_for_chunks(self, chunk_ids: Sequence[str]) -> dict[str, list[float]]:
        """Fetch embeddings for a list of chunk IDs. Returns {id: embedding}.

        Ids with no vector row, or whose vector cannot be decoded, are omitted.
        Batched: the dedup scan hands over its whole pool, whose size comes from
        an MCP/web argument (#2265).
        """
        if not chunk_ids or not self._has_vec_table:
            return {}
        # The owner needs read-your-writes; every other task uses a WAL reader
        # and therefore cannot observe the owner's uncommitted vector rows.
        rows = []
        async with self._lease_txn_read_db() as db:
            for batch in _param_batches(chunk_ids):
                rows.extend(
                    db.execute(
                        f"""SELECT c.id, v.embedding FROM chunks c
                            JOIN chunks_vec v ON v.rowid = c.rowid
                            WHERE c.id IN ({placeholders(len(batch))})""",
                        list(batch),
                    ).fetchall()
                )
        result = {}
        for row in rows:
            try:
                result[row[0]] = deserialize_f32(row[1])
            except Exception:
                logger.warning(
                    "Failed to deserialize embedding for chunk %s",
                    row[0],
                    exc_info=True,
                )
        return result

    # ---- query helpers -------------------------------------------------------

    async def get_chunk_hashes(self, source_file: Path) -> dict[str, str]:
        db = self._get_db()
        rows = db.execute(
            "SELECT id, content_hash FROM chunks WHERE source_file=?",
            (norm_path(source_file),),
        ).fetchall()
        return {row[0]: row[1] for row in rows}

    async def source_alias_snapshot(self, source: str) -> dict[str, StoredSpelling]:
        """Read committed spellings before stat, without waiting for the writer."""
        if self._transaction_owner is not None or (
            self._db is not None and self._db.in_transaction
        ):
            async with self._lease_read_db() as reader:
                return SourceKeyLookup().snapshot(reader, source)
        # No await between the ownership check and the cached lookup.
        return self._source_keys.snapshot(self._get_db(), source)

    def legacy_keys_for_hold(self, source: str) -> list[str]:
        """Discover keys on the writer after acquiring the privacy hold transaction."""
        return self._source_keys.legacy_keys(self._get_db(), source)

    def check_source_aliases(self, source: str, snapshot: dict[str, StoredSpelling]) -> None:
        """Recheck even an empty snapshot under the writer lock (#3409)."""
        from memtomem.storage.legacy_source_keys import validate_source_aliases

        validate_source_aliases(self._source_keys, self._get_db(), source, snapshot)

    async def get_chunk_index_state(
        self, source_file: Path, *, as_stored: bool = False
    ) -> dict[str, tuple[str, tuple[str, ...], tuple[str, ...], int | None, int | None, str]]:
        """Return hash, hierarchy and retrieval metadata for a source's chunks.

        The fields the differ compares. Beyond hash and hierarchy it carries the
        columns a search reads that the chunk text cannot speak for, because
        they are stamped on from outside it: ``tags``, promoted from a section
        blockquote that is then stripped (#2124), and the file-level validity
        window (#2140). Anything else with that property belongs here too.
        """
        db = self._get_db()
        rows = db.execute(
            "SELECT id, content_hash, heading_hierarchy, tags, valid_from_unix, valid_to_unix, retrieval_context"
            " FROM chunks WHERE source_file=?",
            (str(source_file) if as_stored else norm_path(source_file),),
        ).fetchall()
        state: dict[
            str, tuple[str, tuple[str, ...], tuple[str, ...], int | None, int | None, str]
        ] = {}
        for chunk_id, content_hash, heading_json, tags_json, valid_from, valid_to, context in rows:
            try:
                hierarchy = tuple(json.loads(heading_json))
            except (json.JSONDecodeError, TypeError):
                logger.warning("Corrupted heading_hierarchy for chunk %s", chunk_id)
                hierarchy = ()
            try:
                tags = tuple(json.loads(tags_json))
            except (json.JSONDecodeError, TypeError):
                logger.warning("Corrupted tags for chunk %s", chunk_id)
                tags = ()
            state[chunk_id] = (content_hash, hierarchy, tags, valid_from, valid_to, context)
        return state

    async def get_chunk_rows_by_hashes(
        self, content_hashes: Sequence[str]
    ) -> dict[str, list[ChunkKeyRow]]:
        """Return every row holding each hash, with its uniqueness key, in rowid order.

        Used by import to dedup by content across instances (cross-PC merge,
        idempotent re-import). A hash can sit on several rows — the same text
        at two lines of one file, or in two namespaces — and import has to
        pick the one a bundle record *is*, so all of them come back.
        """
        if not content_hashes:
            return {}
        unique = list(set(content_hashes))
        # Batched: an import bundle hands over every hash it carries.
        rows: list[tuple] = []
        async with self._lease_txn_read_db() as db:
            for batch in _param_batches(unique):
                rows += db.execute(
                    f"SELECT content_hash, id, namespace, source_file, start_line, rowid, scope, project_root "
                    f"FROM chunks WHERE content_hash IN ({placeholders(len(batch))})",
                    batch,
                ).fetchall()
        found: dict[str, list[ChunkKeyRow]] = {}
        for (
            content_hash,
            chunk_id,
            namespace,
            source_file,
            start_line,
            _,
            scope,
            project_root,
        ) in sorted(rows, key=lambda row: row[5]):
            found.setdefault(content_hash, []).append(
                ChunkKeyRow(UUID(chunk_id), namespace, source_file, start_line, scope, project_root)
            )
        return found

    async def get_stats(self) -> dict[str, int]:
        def _query(conn: sqlite3.Connection) -> tuple[int, int]:
            total = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            sources = conn.execute("SELECT COUNT(DISTINCT source_file) FROM chunks").fetchone()[0]
            return total, sources

        async with self._lease_read_db() as db:
            total, sources = await self._run_read_in_thread(db, _query)
        return {"total_chunks": total, "total_sources": sources}

    async def keyword_index_is_legacy(self) -> bool:
        """Whether ``chunks_fts`` is the table stores had before the prefix index (#4428).

        True only when the statement SQLite stored for the table is that
        earlier one. A table with the prefix index, one with any other
        definition and a missing one are all ``False``: the caller reports
        a state it can name, and ``rebuild_fts`` is what changes it.
        """

        def _stored_statement(conn: sqlite3.Connection) -> str | None:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'chunks_fts'"
            ).fetchone()
            return row[0] if row is not None else None

        async with self._lease_read_db() as db:
            stored = await self._run_read_in_thread(db, _stored_statement)
        return stored is not None and " ".join(stored.split()) == LEGACY_CHUNKS_FTS_STORED_SQL

    async def keyword_index_tokenizers(self) -> frozenset[str] | None:
        """The tokenizers known to have written the keyword index (#3404).

        See :func:`read_fts_tokenizers`. Read from the store on every call:
        another process can change it.
        """
        async with self._lease_read_db() as db:
            return await self._run_read_in_thread(db, read_fts_tokenizers)

    async def get_dense_coverage(self, project_context_root: Path | None = None) -> dict[str, int]:
        """Return dense-vector coverage: ``{"total": N, "with_dense": M}``.

        Store-wide by default. Pass ``project_context_root`` to count only the
        rows a scoped read would see, so the rollup qualifies that search
        rather than the whole database.

        ``M < N`` when chunks were indexed before the embedder finished
        loading (NoopEmbedder dimension==0 path, or an init-time failure
        that fell through to BM25-only). ``M == 0`` also when
        ``chunks_vec`` is absent — typical right after
        ``mm embedding-reset --mode purge`` or before the first indexing
        run creates the virtual table.

        ``with_dense`` joins ``chunks`` ⋈ ``chunks_vec`` on rowid so the
        count tracks **retrievable** chunks only. A raw
        ``COUNT(*) FROM chunks_vec`` would over-report when an
        interrupted upsert or concurrent writer leaves stale vec
        sidecars behind (orphan_gc.py already treats this state as
        possible) — the rollup would then show ``with_dense == total``
        even with some current chunks missing a vector, hiding the
        BM25-only condition this telemetry exists to surface.

        Surface used by ``/api/embedding-status`` and ``mem_status`` so
        operators can see at a glance whether dense retrieval is going
        to find anything before they wonder why semantic search is
        returning only BM25-flavored results.
        """
        has_vec = self._has_vec_table
        if project_context_root is None:

            def _query_all(conn: sqlite3.Connection) -> dict[str, int]:
                total = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                with_dense = 0
                if has_vec:
                    with_dense = conn.execute(
                        "SELECT COUNT(*) FROM chunks c INNER JOIN chunks_vec v ON v.rowid = c.rowid"
                    ).fetchone()[0]
                return {"total": total, "with_dense": with_dense}

            async with self._lease_read_db() as db:
                return await self._run_read_in_thread(db, _query_all)

        # Scoped counts must use the same always-on context fragment
        # ``dense_search`` applies (ADR-0011 §6), or the rollup would describe
        # a different corpus than the search it is meant to qualify: another
        # project's vectors would report this one as covered.
        frag, params = scope_context_sql(None, project_context_root, column_alias="c.")

        def _query_scoped(conn: sqlite3.Connection) -> dict[str, int]:
            total = conn.execute(
                f"SELECT COUNT(*) FROM chunks c WHERE ({frag})", params
            ).fetchone()[0]
            with_dense = 0
            if has_vec:
                with_dense = conn.execute(
                    "SELECT COUNT(*) FROM chunks c INNER JOIN chunks_vec v ON v.rowid = c.rowid "
                    f"WHERE ({frag})",
                    params,
                ).fetchone()[0]
            return {"total": total, "with_dense": with_dense}

        async with self._lease_read_db() as db:
            return await self._run_read_in_thread(db, _query_scoped)

    async def get_vector_count(self) -> int:
        """Return the raw count of rows in ``chunks_vec`` (0 when table absent).

        Unlike ``get_dense_coverage()["with_dense"]``, which joins with ``chunks``
        to count retrievable chunks, this queries the physical row count of
        ``chunks_vec`` directly. This reflects the exact number of vector rows
        that ``reset_embedding_meta`` will drop, including any orphan vectors.
        """
        if not self._has_vec_table:
            return 0
        async with self._lease_read_db() as db:
            return int(self._cached_vec_row_count(db))

    @classmethod
    def _stamp_on_disk(cls, db: sqlite3.Connection) -> dict[str, Any]:
        """The embedding stamp and vector count as the file has them now.

        Keys match ``embedding_mismatch["stored"]`` plus ``vectors``. Values
        are the raw rows (``None`` / ``""`` for a missing one), not
        canonicalized, so two reads compare exactly.
        """
        rows = dict(
            db.execute(
                "SELECT key, value FROM _memtomem_meta WHERE key IN (?,?,?,?,?)",
                cls._STAMP_KEYS,
            ).fetchall()
        )
        dimension = rows.get("embedding_dimension")
        max_tokens = rows.get("embedding_max_sequence_tokens")
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_vec'"
        ).fetchone()
        vectors = (
            int(db.execute("SELECT count(*) FROM chunks_vec").fetchone()[0] or 0)
            if has_table is not None
            else 0
        )
        return {
            "dimension": int(dimension) if dimension is not None else None,
            "provider": rows.get("embedding_provider") or "",
            "model": rows.get("embedding_model") or "",
            "policy_fingerprint": rows.get("embedding_policy_fingerprint") or "",
            "max_sequence_tokens": int(max_tokens) if max_tokens is not None else None,
            "vectors": vectors,
        }

    async def read_embedding_stamp_fresh(self) -> dict[str, Any]:
        """Read the embedding stamp and ``chunks_vec`` row count from the file.

        ``embedding_mismatch`` is the stamp as this instance saw it at open,
        and :meth:`get_vector_count` answers from an instance flag that only
        this instance's resets update. Another process can restamp or fill the
        store after either. Revert-to-stored decides what the stored vectors
        were built with, so it reads the file (#2617); the reads are not one
        snapshot, and :meth:`confirm_embedding_stamp` re-checks them under the
        write lock before the revert publishes.
        """
        async with self._lease_read_db() as db:
            return await self._run_read_in_thread(db, self._stamp_on_disk)

    def confirm_embedding_stamp(
        self,
        expected: Mapping[str, Any],
        *,
        adopt_policy: str | None = None,
        max_sequence_tokens: int | None = None,
    ) -> bool:
        """Re-check the stamp a revert decided on; optionally record a policy.

        Under one ``BEGIN IMMEDIATE``: compare the stamp rows with *expected*
        (a :meth:`read_embedding_stamp_fresh` result) and whether the store
        holds vectors with whether it did then. Any difference returns False
        with nothing written: another process restamped or filled the store
        while the revert was checking it.

        With *adopt_policy*, *expected* must describe an empty store. The
        policy and token-cap rows are then rewritten, because an empty store's
        row may be a backfill from whichever config first opened it, and the
        vectors the revert goes on to index would sit under it. Provider, model
        and dimension rows, the tables, and ``_has_vec_table`` are left alone.

        Synchronous on purpose, like :meth:`reset_embedding_meta`: the revert
        calls it inside a phase that must not yield to the event loop (#2433).
        """
        assert self._meta is not None
        if adopt_policy is not None and expected["vectors"]:
            raise ValueError("adopt_policy requires an expected stamp with no vectors")
        self._require_transaction_idle("confirm_embedding_stamp")
        task = self._current_task()
        if task is None:
            raise StorageError("confirm_embedding_stamp requires a running asyncio task")
        db = self._get_db()
        if db.in_transaction:
            raise StorageError(
                "confirm_embedding_stamp refused: the connection already has an "
                "open transaction this task does not own"
            )
        prior_state = (self._embedding_policy_fingerprint, self._embedding_max_sequence_tokens)
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise StorageError(
                f"confirm_embedding_stamp could not take the write lock: {exc}"
            ) from exc
        self._transaction_owner = task
        try:
            current = self._stamp_on_disk(db)
            unchanged = {k: v for k, v in current.items() if k != "vectors"} == {
                k: v for k, v in expected.items() if k != "vectors"
            } and bool(current["vectors"]) == bool(expected["vectors"])
            if not unchanged:
                db.rollback()
                return False
            if adopt_policy is not None:
                self._meta.set_meta("embedding_policy_fingerprint", adopt_policy)
                if max_sequence_tokens is not None:
                    self._meta.set_meta("embedding_max_sequence_tokens", str(max_sequence_tokens))
                self._embedding_policy_fingerprint = adopt_policy
                if max_sequence_tokens is not None:
                    self._embedding_max_sequence_tokens = max_sequence_tokens
            # Under the write lock, for the reason given in reset_embedding_meta.
            baseline = self._identity_rows(self._read_stamp_rows(db))
            db.commit()
            self._stamp_baseline = baseline
            return True
        except BaseException:
            self._embedding_policy_fingerprint, self._embedding_max_sequence_tokens = prior_state
            if db.in_transaction:
                try:
                    db.rollback()
                except Exception:
                    logger.error(
                        "rollback after a failed stamp confirmation raised; the transaction "
                        "may still be open on the shared connection (#2167)",
                        exc_info=True,
                    )
            raise
        finally:
            self._transaction_owner = None

    async def count_chunks_missing_vectors(self, chunk_ids: Sequence[str]) -> int:
        """Count how many of ``chunk_ids`` currently have no dense vector.

        Scoped by id rather than by source path or store-wide: the caller is
        an index run reporting on the chunks *it* left untouched, and its
        remedy re-embeds exactly those. A store-wide count would blame this
        run for holes in a directory it never looked at, and a path-prefix
        count would include rows for files discovery excludes — either way the
        number and the suggested fix would describe different sets.

        ``chunks_vec`` absent means every chunk is missing one: that is the
        state right after ``reset_embedding_meta`` drops and recreates it.

        Counts rows that still exist — an id deleted concurrently is not a
        missing vector, it is a missing chunk.
        """
        ids = list(chunk_ids)
        if not ids:
            return 0
        missing = 0
        async with self._lease_read_db() as db:
            for start in range(0, len(ids), _MISSING_VECTOR_BATCH):
                batch = ids[start : start + _MISSING_VECTOR_BATCH]
                placeholders = ",".join("?" * len(batch))
                if self._has_vec_table:
                    sql = (
                        "SELECT COUNT(*) FROM chunks c "
                        "LEFT JOIN chunks_vec v ON v.rowid = c.rowid "
                        f"WHERE c.id IN ({placeholders}) AND v.rowid IS NULL"
                    )
                else:
                    sql = f"SELECT COUNT(*) FROM chunks c WHERE c.id IN ({placeholders})"
                missing += db.execute(sql, batch).fetchone()[0]
        return missing

    async def get_chunk_size_distribution(
        self,
        source_file: Path | None = None,
        *,
        exclude_hidden: bool = False,
        as_stored: bool = False,
    ) -> list[dict]:
        """Return chunk count per token-size bucket.

        Token estimate: LENGTH(content) / 3.
        If source_file is given, filter to that source only. ``exclude_hidden``
        and ``as_stored`` apply to that filter, as on
        :meth:`count_chunks_by_source`.
        """
        where = ""
        params: list = []
        if source_file is not None:
            where = "WHERE source_file = ?"
            params.append(str(source_file) if as_stored else norm_path(source_file))
            if exclude_hidden:
                where += f" AND {VISIBLE_SOURCE_PATH}"

        sql = (
            f"SELECT {_CHUNK_SIZE_BUCKET_SQL} AS bucket, "
            f"  COUNT(*) AS cnt FROM chunks {where} GROUP BY bucket"
        )
        async with self._lease_txn_read_db() as db:
            rows = await self._run_read_in_thread(
                db, lambda conn: conn.execute(sql, params).fetchall()
            )
        counts = {row[0]: row[1] for row in rows}
        return [{"bucket": b, "count": counts.get(b, 0)} for b in _CHUNK_SIZE_BUCKETS]

    async def get_listed_stats(
        self,
        *,
        distribution: bool = True,
        project_local_roots: Collection[Path] = frozenset(),
    ) -> dict[str, Any]:
        """Chunk and source counts as the Sources tree lists them, beside the stored ones.

        ``listed_*`` leave out every source ``GET /api/sources`` drops by
        default, judged on the stored path: one the path-level hold rule hides
        (``visible_path_sql``: held or pending, or a policy summary of such a
        source), and one in the
        ``project_local`` tier under a registered root (``project_local_roots``,
        resolved, as :func:`~memtomem.config.resolve_project_memory_dirs` gives
        them; see ``project_local_path_sql`` for where the SQL and
        ``classify_scope`` can differ). With no roots no source is
        ``project_local``. ``stored_*`` count every row, as :meth:`get_stats` does.
        ``distribution`` is the listed chunks per size bucket, as
        :meth:`get_chunk_size_distribution` buckets them, or ``[]`` when not
        asked for (that skips reading every chunk's content).

        One statement, so the totals and the buckets describe one snapshot (a
        lease hands out a connection, not a snapshot). The rule runs once per
        source, not once per row: ``s`` is materialised per source key.
        """
        # ``visible_path_sql`` names its own tables ``h``, ``p`` and ``o``; an
        # outer alias of the same name would capture its correlated column
        # (an outer ``p`` made every source hidden once one check was pending).
        visible = visible_path_sql("src.source_file")
        local, params = project_local_path_sql("src.source_file", project_local_roots)
        listed = f"{visible} AND NOT {local}"
        if distribution:
            # Wrapped in ``SELECT * FROM (...)`` so it reads as a read: a
            # leading ``WITH`` could also open a write.
            sql = (
                "SELECT * FROM (WITH g AS MATERIALIZED ("  # nosec B608
                f"SELECT source_file, {_CHUNK_SIZE_BUCKET_SQL} AS bucket, COUNT(*) AS n "
                "FROM chunks GROUP BY source_file, bucket), "
                "s AS MATERIALIZED (SELECT src.source_file, "
                f"CASE WHEN {listed} THEN 1 ELSE 0 END AS ok FROM ("
                "SELECT DISTINCT source_file FROM g) src) "
                "SELECT g.bucket, SUM(g.n), SUM(g.n * s.ok) "
                "FROM g JOIN s ON s.source_file = g.source_file GROUP BY g.bucket "
                "UNION ALL SELECT NULL, COUNT(*), SUM(ok) FROM s)"
            )
        else:
            # ``s`` is materialised: a plain subquery is flattened, and the
            # rule then runs once for each of ``SUM(ok)`` and ``SUM(n * ok)``.
            sql = (
                "SELECT * FROM (WITH s AS MATERIALIZED ("  # nosec B608
                f"SELECT src.n, CASE WHEN {listed} THEN 1 ELSE 0 END AS ok FROM ("
                "SELECT source_file, COUNT(*) AS n FROM chunks GROUP BY source_file) src) "
                "SELECT COUNT(*), SUM(ok), SUM(n), SUM(n * ok) FROM s)"
            )
        async with self._lease_txn_read_db() as db:
            rows = await self._run_read_in_thread(
                db, lambda conn: conn.execute(sql, params).fetchall()
            )
        if not distribution:
            stored_sources, listed_sources, stored_chunks, listed_chunks = rows[0]
            dist: list[dict] = []
        else:
            _, stored_sources, listed_sources = next(row for row in rows if row[0] is None)
            buckets = {row[0]: (row[1], row[2]) for row in rows if row[0] is not None}
            stored_chunks = sum(stored for stored, _ in buckets.values())
            listed_chunks = sum(listed for _, listed in buckets.values())
            dist = [
                {"bucket": b, "count": int(buckets[b][1]) if b in buckets else 0}
                for b in _CHUNK_SIZE_BUCKETS
            ]
        # ``SUM`` over no rows is NULL: an empty store counts zero.
        return {
            "listed_chunks": int(listed_chunks or 0),
            "listed_sources": int(listed_sources or 0),
            "stored_chunks": int(stored_chunks or 0),
            "stored_sources": int(stored_sources or 0),
            "distribution": dist,
        }

    async def list_chunks_by_source(
        self,
        source_file: Path,
        limit: int | None = 50,
        *,
        exclude_hidden: bool = False,
        as_stored: bool = False,
        exclude_consolidated: bool = False,
    ) -> list[Chunk]:
        # ``limit=None`` reads the whole source in one snapshot — for callers
        # that must cover it completely (the entity scan), where paging would
        # let a concurrent re-index between pages skip or repeat rows. SQLite
        # treats a negative LIMIT as unbounded. ``rowid`` tie-break: chunks of
        # a virtual source can share one ``start_line``. ``exclude_hidden``
        # judges the path-level hold in this statement, so a hold committed
        # after a caller's own check still returns no rows. ``as_stored`` is
        # for a path read back from the store: it is matched as stored, since
        # resolving it again would follow a symlink placed at that path and
        # read some other file's rows under this file's name.
        # ``exclude_consolidated`` drops originals of a ``consolidated_into``
        # edge in the statement, so a summarised head of the file cannot use up
        # the limit and hide the rows after it. Only the outgoing side counts: a
        # summary is the edge's target and stays listed.
        filters = f" AND {VISIBLE_SOURCE_PATH}" if exclude_hidden else ""
        if exclude_consolidated:
            filters += (
                " AND NOT EXISTS (SELECT 1 FROM chunk_relations r WHERE r.source_id = chunks.id"
                " AND r.relation_type = 'consolidated_into')"
            )
        # The writer inside this task's own transaction, so a caller that merges
        # onto these rows there does not merge onto an older snapshot.
        async with self._lease_txn_read_db() as db:
            rows = db.execute(
                f"SELECT * FROM chunks WHERE source_file=?{filters} "  # nosec B608
                "ORDER BY start_line, rowid LIMIT ?",
                (
                    str(source_file) if as_stored else norm_path(source_file),
                    -1 if limit is None else limit,
                ),
            ).fetchall()
        return [self._row_to_chunk(row) for row in rows]

    async def namespaces_for_source(
        self, source_file: Path, *, as_stored: bool = False
    ) -> list[str]:
        # Issue #2005: the add surfaces refuse a write whose namespace differs
        # from what the target file already holds. Only the distinct namespace
        # set is needed, so this does not go through ``list_chunks_by_source``
        # (which caps at 50 rows and materialises full chunks — a cap would
        # silently narrow the guard on a large file).
        async with self._lease_read_db() as db:
            rows = db.execute(
                "SELECT DISTINCT namespace FROM chunks WHERE source_file=?",
                (str(source_file) if as_stored else norm_path(source_file),),
            ).fetchall()
        return sorted(str(row[0]) for row in rows)

    async def source_has_redacted_chunks(self, source_file: Path) -> bool:
        # ``!= 0``, not ``> 0``: the listing it replaced refused on any truthy
        # count, and the column takes any integer.
        # Matched as ``list_chunks_by_source`` matches by default (the path is
        # normalised) and read through the same lease, so this answers for the
        # rows that listing would have returned without building a ``Chunk``
        # for each of them. Normalize off the event loop before leasing a DB
        # connection so a slow mount neither blocks the loop nor holds a reader
        # lease (#3094).
        normalized = await asyncio.to_thread(norm_path, source_file)
        async with self._lease_txn_read_db() as db:
            row = db.execute(
                "SELECT 1 FROM chunks WHERE source_file=? AND redaction_count != 0 LIMIT 1",
                (normalized,),
            ).fetchone()
        return row is not None

    async def count_chunks_by_source(
        self, source_file: Path, *, exclude_hidden: bool = False, as_stored: bool = False
    ) -> int:
        # ``as_stored`` as on :meth:`list_chunks_by_source`: a key read back
        # from the store counts its own rows, not those of a symlink's target.
        hidden_clause = f" AND {VISIBLE_SOURCE_PATH}" if exclude_hidden else ""
        async with self._lease_read_db() as db:
            row = db.execute(
                f"SELECT COUNT(*) FROM chunks WHERE source_file=?{hidden_clause}",  # nosec B608
                (str(source_file) if as_stored else norm_path(source_file),),
            ).fetchone()
        return int(row[0]) if row else 0

    async def count_chunks_by_sources(
        self, source_files: Sequence[Path], *, as_stored: bool = False
    ) -> dict[Path, int]:
        """How many chunks each of ``source_files`` holds, in one pass per batch.

        The batch sibling of :meth:`count_chunks_by_source`, for callers holding
        a set of paths that is not bounded by anything — ``mm purge`` matches
        against every source in the store. Counting them by listing the chunks
        and taking ``len()`` was what capped ``mm purge``'s preview at 10,000
        per file (#2261) while the delete it previews had no such cap.

        Two contract details worth stating, both from the ``norm_path``
        round-trip that keys the result back to the caller's own ``Path``
        objects:

        - **Sparse.** A file with no chunks is absent rather than ``0``; read a
          missing key as zero. Callers that want a total just ``sum(...)``.
        - **Aliases collapse.** Two inputs that normalise to the same stored
          path (symlink; NFC/NFD spelling on macOS) yield one entry, keyed by whichever
          the caller passed last. Paths that came out of the store can collapse
          too, once one of them has become a symlink to another, so a caller
          holding stored keys passes ``as_stored`` and each key counts its own
          rows (#2835).
        """
        if not source_files:
            return {}

        norm_to_path = {(str(sf) if as_stored else norm_path(sf)): sf for sf in source_files}
        norm_paths = list(norm_to_path)

        result: dict[Path, int] = {}
        # Batched like ``get_chunks_batch``: ``source_files`` is caller-sized,
        # and one ``IN`` clause per host-parameter ceiling is the difference
        # between a purge that reports and one that raises "too many SQL
        # variables" before printing anything.
        async with self._lease_read_db() as db:
            for batch in _param_batches(norm_paths):
                rows = db.execute(
                    f"SELECT source_file, COUNT(*) FROM chunks "
                    f"WHERE source_file IN ({placeholders(len(batch))}) GROUP BY source_file",
                    batch,
                ).fetchall()
                for stored_path, count in rows:
                    sf_key = norm_to_path.get(str(stored_path))
                    if sf_key is not None:
                        result[sf_key] = int(count)

        return result

    async def count_chunk_links_for_source(self, source_file: Path) -> int:
        # ADR-0011 #886: `mm context memory-migrate` reports the size of the
        # chunk_links "neighborhood" attached to a moving source. For v1
        # single-DB chunk-id-stable rename the entire neighborhood is
        # preserved (chunks.id never changes, FK rows are untouched), so
        # the displayed "N preserved, 0 dropped" line is computed from this
        # value rather than hard-coded. Cross-DB migration (deferred) is
        # where the dropped half would start to matter.
        norm = norm_path(source_file)
        async with self._lease_read_db() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM chunk_links "
                "WHERE source_id IN (SELECT id FROM chunks WHERE source_file=?) "
                "   OR target_id IN (SELECT id FROM chunks WHERE source_file=?)",
                (norm, norm),
            ).fetchone()
        return int(row[0]) if row else 0

    async def list_chunks_by_tag(self, tag: str, limit: int = 10) -> list[Chunk]:
        # Dry-run sample for the global tag-management ops (rename / delete /
        # merge). Those ops mutate EVERY chunk carrying the tag regardless of
        # scope tier, and ``count_chunks_by_tag`` counts globally to match, so
        # the sample must draw from the same global row set. Routing through
        # ``recall_chunks`` looked tidy (#750) but it always appends the
        # ADR-0011 §6 scope-context fragment, which silently narrowed samples
        # to ``scope='user'`` when no project context was pinned — a
        # project-only tag then previewed as "N affected, 0 samples" while the
        # apply still wiped N rows. Mirror ``count_chunks_by_tag``'s
        # ``EXISTS(json_each)`` membership here so sample / count / apply agree
        # on one row set (#688). ``id`` breaks created_at ties deterministically.
        # Whole-store across scope tiers, but not across holds: a held source's
        # chunks are outside all three, the way the tag listing leaves them out.
        async with self._lease_read_db() as db:
            rows = db.execute(
                "SELECT * FROM chunks WHERE EXISTS "
                "(SELECT 1 FROM json_each(chunks.tags) WHERE value = ?) "
                f"AND {_VISIBLE_SOURCE} "  # nosec B608
                "ORDER BY created_at DESC, id LIMIT ?",
                (tag, limit),
            ).fetchall()
        return [self._row_to_chunk(row) for row in rows]

    async def count_chunks_by_tag(self, tag: str) -> int:
        async with self._lease_read_db() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM chunks WHERE EXISTS "
                "(SELECT 1 FROM json_each(chunks.tags) WHERE value = ?) "
                f"AND {_VISIBLE_SOURCE}",  # nosec B608
                (tag,),
            ).fetchone()
        return int(row[0]) if row else 0

    async def count_chunks_by_any_tag(self, tags: Sequence[str]) -> int:
        # Single-query union count for the merge dry-run path. Counting per
        # tag and Python-side deduping would either cap at the per-tag scan
        # limit (under-reports) or fetch every row (slow); the EXISTS+IN
        # form lets SQLite de-dup once per chunk regardless of how many
        # source tags overlap on the same row.
        if not tags:
            return 0
        placeholders = ",".join("?" for _ in tags)
        async with self._lease_read_db() as db:
            row = db.execute(
                "SELECT COUNT(*) FROM chunks WHERE EXISTS "
                f"(SELECT 1 FROM json_each(chunks.tags) WHERE value IN ({placeholders})) "
                f"AND {_VISIBLE_SOURCE}",  # nosec B608
                tuple(tags),
            ).fetchone()
        return int(row[0]) if row else 0

    async def get_all_source_files(self) -> set[Path]:
        async with self._lease_txn_read_db() as db:
            rows = db.execute("SELECT DISTINCT source_file FROM chunks").fetchall()
        return {Path(row[0]) for row in rows}

    async def list_visible_chunks_by_id(self, limit: int, after: str | None = None) -> VisiblePool:
        """The first ``limit`` visible chunks in ascending id order, with the counts around them.

        ``after`` is an exclusive cursor: only chunks whose stored id text
        sorts above it are read. It need not name a stored chunk, so a walk
        continues from the position of a chunk deleted since the last read.

        The order is a property of the stored rows alone, so every process
        selects the same chunks from the same store. The visibility rule is the
        path-level one a listing uses (``VISIBLE_SOURCE_PATH``). One statement
        returns the rows and both counts, so all three describe one snapshot
        (a lease hands out a connection, not a snapshot, so two statements
        could straddle a commit). The counts sit on their own row with the pool
        joined to it, so they come back when the pool is empty: with a cursor
        that no longer means nothing is visible. The statement reads stored
        keys and takes no path as input, so there is none to resolve.
        """
        above = "" if after is None else " AND chunks.id > ?"
        sql = (
            "SELECT n.visible, n.above_cursor, pool.* FROM ("  # nosec B608
            f"SELECT (SELECT COUNT(*) FROM chunks WHERE {VISIBLE_SOURCE_PATH}) AS visible, "
            f"(SELECT COUNT(*) FROM chunks WHERE {VISIBLE_SOURCE_PATH}{above}) AS above_cursor"
            ") AS n LEFT JOIN ("
            f"SELECT chunks.* FROM chunks WHERE {VISIBLE_SOURCE_PATH}{above} "
            "ORDER BY chunks.id LIMIT ?"
            ") AS pool ON 1 ORDER BY pool.id"
        )
        params = (limit,) if after is None else (after, after, limit)
        async with self._lease_txn_read_db() as db:
            rows = db.execute(sql, params).fetchall()
        # The counts row always comes back; an empty pool leaves its chunk
        # columns NULL.
        return VisiblePool(
            chunks=[self._row_to_chunk(row[2:]) for row in rows if row[2] is not None],
            visible=int(rows[0][0]),
            above_cursor=int(rows[0][1]),
        )

    async def get_orphan_candidate_source_files(self) -> set[Path]:
        """Exclude attached virtual summaries from filesystem checks.

        The trusted origin stamp, rather than a filename suffix, identifies
        summary-only sources. A detached summary or a user chunk sharing that
        path stays eligible for cleanup.
        """
        async with self._lease_read_db() as db:
            rows = db.execute(
                "SELECT DISTINCT c.source_file FROM chunks c "
                "WHERE c.origin IS NULL OR c.origin <> ? OR NOT EXISTS ("
                "SELECT 1 FROM chunks parent WHERE parent.source_file="
                "substr(c.source_file, 1, length(c.source_file) - length(?)) "
                "AND (parent.origin IS NULL OR parent.origin <> ?))",
                (ORIGIN_CONSOLIDATION_POLICY, CONSOLIDATED_SUFFIX, ORIGIN_CONSOLIDATION_POLICY),
            ).fetchall()
        return {Path(row[0]) for row in rows}

    async def get_source_files_with_counts(
        self,
    ) -> list[tuple[Path, int, str | None, str | None, int, int, int]]:
        """Return (path, chunk_count, last_updated, namespaces, avg_tokens, min_tokens, max_tokens)."""
        sql = (
            "SELECT source_file, COUNT(*), MAX(updated_at), GROUP_CONCAT(DISTINCT namespace),"
            " CAST(AVG(LENGTH(content)/3) AS INTEGER),"
            " MIN(LENGTH(content)/3),"
            " MAX(LENGTH(content)/3)"
            " FROM chunks GROUP BY source_file ORDER BY source_file"
        )
        async with self._lease_txn_read_db() as db:
            rows = await self._run_read_in_thread(db, lambda conn: conn.execute(sql).fetchall())
        return [
            (Path(row[0]), row[1], row[2], row[3], row[4] or 0, row[5] or 0, row[6] or 0)
            for row in rows
        ]

    # ---- AI summary cache (per-source LLM-generated preview) ----------------

    async def get_chunk_descriptions(
        self, source: Path, *, as_stored: bool = False
    ) -> dict[str, str]:
        assert self._meta is not None
        raw = self._meta.get_meta(
            "chunk_descriptions:" + _ai_summary_key(source, as_stored=as_stored)
        )
        try:
            data = json.loads(raw) if raw else {}
            return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}
        except (ValueError, AttributeError):
            return {}

    async def set_chunk_descriptions(
        self, source: Path, descriptions: dict[str, str], *, as_stored: bool = False
    ) -> None:
        assert self._meta is not None
        key = str(source) if as_stored else norm_path(source)
        # Never leave a cache orphan when a first-time embedding fails. Existing
        # sources have a lifecycle owner; a new source can cache on its next pass.
        if (
            self._get_db()
            .execute("SELECT 1 FROM chunks WHERE source_file=? LIMIT 1", (key,))
            .fetchone()
            is None
        ):
            return
        # One bounded record per source; replace the previous generation in full.
        self._meta.set_meta(
            "chunk_descriptions:" + _ai_summary_key(key, as_stored=True),
            json.dumps(dict(list(descriptions.items())[:256])),
        )

    async def get_ai_summary(self, source_file: Path, *, as_stored: bool = False) -> dict | None:
        """Return the cached AI summary record for ``source_file``, or None.

        Record shape: ``{"summary": str, "signature": str, "language": str,
        "generated_at": str}``. Returns None when no row exists or the JSON
        is corrupt — callers treat both as "no cache, regenerate".
        """
        assert self._meta is not None
        key = _ai_summary_key(source_file, as_stored=as_stored)
        raw = self._meta.get_meta(key)
        if not raw:
            return None
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            # Source paths can be secret-shaped, so log a fingerprint of
            # the key rather than the path itself (matches the bulk
            # get_all_ai_summaries path; feedback_canonical_path_leak_resolved_root).
            fingerprint = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:12]
            logger.warning("Corrupt ai_summary record (key %s)", fingerprint)
            return None
        if not isinstance(obj, dict):
            return None
        return obj

    async def set_ai_summary(
        self,
        source_file: Path,
        summary: str,
        signature: str,
        language: str,
        *,
        as_stored: bool = False,
    ) -> None:
        """Persist an AI summary record. Overwrites any prior value."""
        from datetime import datetime, timezone

        assert self._meta is not None
        record = {
            "summary": summary,
            "signature": signature,
            "language": language,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._meta.set_meta(_ai_summary_key(source_file, as_stored=as_stored), json.dumps(record))

    async def delete_ai_summary(self, source_file: Path, *, as_stored: bool = False) -> None:
        """Drop the AI summary cache row for ``source_file``, if any.

        Called from the indexing pipeline when a refresh determines the
        cache is stale — e.g., a reindex produced zero chunks (source
        emptied / became unchunkable), or the LLM failed on a content-
        drifted source. Idempotent: deleting a missing row is a no-op.
        Standalone from ``delete_by_source`` so the summarizer can clear
        the prose without also tearing down the chunk rows.
        """
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            db.execute(
                "DELETE FROM _memtomem_meta WHERE key=?",
                (_ai_summary_key(source_file, as_stored=as_stored),),
            )
            self._commit_if_standalone(db)

    async def get_all_ai_summaries(self, *, exclude_hidden: bool = False) -> dict[str, dict]:
        """Return ``{normalised_path: record}`` for every cached AI summary.

        Prefix-scans ``_memtomem_meta`` for keys starting with
        ``ai_summary:`` so unrelated meta rows (embedding dimension etc.)
        don't leak in. A record with corrupt JSON is dropped (the
        Source-tab API treats it as "no preview") but logged at DEBUG —
        a shrinking result set was previously invisible. Neither the raw
        value nor the key is logged: the key embeds a source path, which
        can be secret-shaped (feedback_canonical_path_leak_resolved_root,
        feedback_no_secret_in_validation_log), so only a short opaque
        fingerprint of the key is emitted to correlate repeat failures.

        ``exclude_hidden`` drops the summary of a hidden source in this
        statement: the prose is derived from the source's content.
        """
        hidden_clause = ""
        if exclude_hidden:
            stored = f"substr(_memtomem_meta.key, {len(_AI_SUMMARY_KEY_PREFIX) + 1})"
            hidden_clause = f" AND {visible_path_sql(stored)}"
        sql = f"SELECT key, value FROM _memtomem_meta WHERE key LIKE ?{hidden_clause}"  # nosec B608
        sql_params = (f"{_AI_SUMMARY_KEY_PREFIX}%",)
        async with self._lease_read_db() as db:
            rows = await self._run_read_in_thread(
                db, lambda conn: conn.execute(sql, sql_params).fetchall()
            )
        result: dict[str, dict] = {}
        for key, value in rows:
            path = key[len(_AI_SUMMARY_KEY_PREFIX) :]
            try:
                obj = json.loads(value)
            except (json.JSONDecodeError, TypeError):
                fingerprint = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:12]
                logger.debug("skipping AI-summary row with corrupt JSON (key %s)", fingerprint)
                continue
            if isinstance(obj, dict):
                result[path] = obj
        return result

    async def count_language_drift(self, target_language: str) -> int:
        """Count cached summaries whose ``language`` is not ``target_language``.

        Drives the Source-tab "N summaries are in <X> (setting: <Y>)" banner.
        Records missing a ``language`` field count as drift — treated as
        legacy entries that need an explicit regeneration to resolve.
        """
        all_summaries = await self.get_all_ai_summaries()
        return sum(1 for rec in all_summaries.values() if rec.get("language") != target_language)

    async def list_language_drift_paths(self, target_language: str) -> list[Path]:
        """Return paths whose cached summary language ≠ ``target_language``.

        Bulk-regenerate endpoint consumes this to avoid touching entries
        that already match the requested language.
        """
        all_summaries = await self.get_all_ai_summaries()
        return [
            Path(p) for p, rec in all_summaries.items() if rec.get("language") != target_language
        ]

    async def get_tag_counts(
        self,
        *,
        project_context_root: Path | None = None,
        scope_filter: ScopeFilter | None = None,
        namespace_filter: NamespaceFilter | None = None,
    ) -> list[tuple[str, int]]:
        """Tag counts within one search boundary.

        ``scope_filter`` and ``namespace_filter`` are the outer search's, so
        query expansion names only tags that search could return. Without
        them the count is the project-context boundary alone, as for the tag
        listings.
        """
        scope_frag, scope_params = scope_context_sql(
            scope_filter, project_context_root, column_alias="c."
        )
        ns_frag: str = ""
        ns_params: list = []
        if namespace_filter is not None:
            # ``json_each`` has no ``namespace`` column, so the bare name is
            # the chunk's.
            ns_frag, ns_params = namespace_sql(namespace_filter)
        ns_clause = f"AND ({ns_frag}) " if ns_frag else ""
        sql = (
            "SELECT value, COUNT(*) as cnt "
            "FROM chunks c, json_each(c.tags) "
            # Held sources are out of the counts like they are out of search:
            # a tag only held chunks carry would otherwise list a tag no
            # query can return, and name it in query expansion.
            f"WHERE {scope_frag} {ns_clause}{_VISIBLE_SOURCE_C} "  # nosec B608
            # ``value ASC`` breaks count ties deterministically so tag-strategy
            # query expansion (which truncates to max_terms) is order-stable
            # across runs — a replay-determinism requirement (#1802). Completes
            # the #516/#1817 tie-break series for the tags leg.
            "GROUP BY value ORDER BY cnt DESC, value ASC"
        )
        sql_params = scope_params + ns_params
        async with self._lease_read_db() as db:
            rows = await self._run_read_in_thread(
                db, lambda conn: conn.execute(sql, sql_params).fetchall()
            )
        return [(row[0], row[1]) for row in rows]

    async def increment_access(self, chunk_ids: Sequence[UUID]) -> None:
        """Increment access_count and update last_accessed_at for given chunks."""
        if not chunk_ids:
            return
        from datetime import datetime, timezone

        db = self._get_db()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._rolls_back_if_standalone(db):
            db.executemany(
                "UPDATE chunks SET access_count = access_count + 1, "
                "last_accessed_at = ? WHERE id = ?",
                [(now, str(cid)) for cid in chunk_ids],
            )
            self._commit_if_standalone(db)

    async def get_access_counts(self, chunk_ids: Sequence[UUID]) -> dict[str, int]:
        """Return access_count for the given chunk IDs."""
        if not chunk_ids:
            return {}
        # Batched: a filter-only search asks about its whole candidate pool,
        # ``max(top_k * 5, 100)`` rows, before trimming to ``top_k``.
        counts: dict[str, int] = {}
        async with self._lease_read_db() as db:
            for batch in _param_batches([str(cid) for cid in chunk_ids]):
                rows = db.execute(
                    f"SELECT id, access_count FROM chunks WHERE id IN ({placeholders(len(batch))})",
                    batch,
                ).fetchall()
                counts.update({row[0]: row[1] for row in rows})
        return counts

    # ---- session, scratch, relations, tags, history, analytics ──────────
    # These methods are provided by Mixin classes:
    #   SessionMixin, ScratchMixin, RelationMixin, AnalyticsMixin, HistoryMixin
    # See storage/mixins/ for implementations.

    # ---- REMOVED: session methods (now in SessionMixin) ──────────────
    # ---- REMOVED: scratch methods (now in ScratchMixin) ──────────────
    # ---- REMOVED: relation + tag methods (now in RelationMixin) ──────
    # ---- REMOVED: history methods (now in HistoryMixin) ──────────────
    # ---- REMOVED: analytics methods (now in AnalyticsMixin) ──────────

    # ---- namespace delegation ────────────────────────────────────────
    # (kept here — not a mixin candidate due to _ns dependency)

    # ---- namespace delegation ------------------------------------------------

    async def list_namespaces(self) -> list[tuple[str, int]]:
        assert self._ns is not None
        return await self._ns.list_namespaces()

    async def list_listed_namespaces(self) -> list[tuple[str, int]]:
        assert self._ns is not None
        return await self._ns.list_listed_namespaces()

    async def count_namespace_stored_and_listed(
        self, namespace: str, *, writer: bool = False
    ) -> tuple[int, int]:
        assert self._ns is not None
        return await self._ns.count_namespace_stored_and_listed(namespace, writer=writer)

    async def count_chunks_by_namespace(self, namespace: str) -> int:
        assert self._ns is not None
        return await self._ns.count_chunks_by_namespace(namespace)

    async def count_chunks_by_ns_prefix(self, prefixes: Sequence[str]) -> int:
        assert self._ns is not None
        return await self._ns.count_chunks_by_ns_prefix(prefixes)

    async def count_chunks_by_ns_prefix_detail(
        self,
        prefixes: Sequence[str],
        *,
        boundary: tuple[ScopeFilter | None, Path | None] | None = None,
    ) -> tuple[int, dict[str, int]]:
        assert self._ns is not None
        return await self._ns.count_chunks_by_ns_prefix_detail(prefixes, boundary=boundary)

    async def delete_by_namespace(self, namespace: str) -> int:
        ns = self._ns
        assert ns is not None

        async def _delete_and_clear_empty_sources() -> int:
            db = self._get_db()
            sources = [
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT source_file FROM chunks WHERE namespace=?", (namespace,)
                ).fetchall()
            ]
            deleted = await ns.delete_by_namespace(namespace)
            for source in sources:
                if (
                    db.execute(
                        "SELECT 1 FROM chunks WHERE source_file=? LIMIT 1", (source,)
                    ).fetchone()
                    is None
                ):
                    self._clear_source_visibility(db, source)
            return deleted

        if self._in_transaction:
            return await _delete_and_clear_empty_sources()
        self._get_db()
        async with self.transaction():
            return await _delete_and_clear_empty_sources()

    async def list_namespace_chunk_candidates(
        self,
        *,
        source_filter: str | None = None,
        namespace: str | None = None,
        exclude_namespace: str | None = None,
    ) -> list[NamespaceChunkCandidate]:
        assert self._ns is not None
        return await self._ns.list_namespace_chunk_candidates(
            source_filter=source_filter,
            namespace=namespace,
            exclude_namespace=exclude_namespace,
        )

    async def rename_namespace(
        self,
        old: str,
        new: str,
        *,
        merge: bool = False,
        candidates: Sequence[NamespaceChunkCandidate] | None = None,
    ) -> NamespaceRenameResult:
        assert self._ns is not None
        return await self._ns.rename_namespace(
            old,
            new,
            merge=merge,
            candidates=candidates,
        )

    async def get_namespace_meta(self, namespace: str) -> dict | None:
        assert self._ns is not None
        return await self._ns.get_namespace_meta(namespace)

    async def set_namespace_meta(
        self,
        namespace: str,
        description: str | None = None,
        color: str | None = None,
        *,
        surface: str = "storage",
    ) -> None:
        assert self._ns is not None
        return await self._ns.set_namespace_meta(namespace, description, color, surface=surface)

    async def list_namespace_meta(self, *, listed: bool = False) -> list[dict]:
        assert self._ns is not None
        return await self._ns.list_namespace_meta(listed=listed)

    async def assign_namespace(
        self,
        namespace: str,
        source_filter: str | None = None,
        old_namespace: str | None = None,
        *,
        merge: bool = False,
        candidates: Sequence[NamespaceChunkCandidate] | None = None,
    ) -> NamespaceAssignResult:
        assert self._ns is not None
        return await self._ns.assign_namespace(
            namespace,
            source_filter,
            old_namespace,
            merge=merge,
            candidates=candidates,
        )

    # ---- row deserialization -------------------------------------------------

    def _row_to_chunk(self, row: tuple) -> Chunk:
        # Core 13 columns + optional personalization columns (access_count, use_count, last_accessed_at)
        (
            chunk_id,
            content,
            content_hash,
            source_file,
            heading_hierarchy,
            chunk_type,
            start_line,
            end_line,
            language,
            tags,
            namespace,
            created_at,
            updated_at,
        ) = row[:13]

        from datetime import datetime, timezone

        # --- heading_hierarchy ---
        try:
            hh = tuple(json.loads(heading_hierarchy))
        except (json.JSONDecodeError, TypeError):
            logger.warning("Corrupted heading_hierarchy for chunk %s", chunk_id)
            hh = ()

        # --- chunk_type ---
        try:
            ct = ChunkType(chunk_type)
        except ValueError:
            logger.warning("Unknown chunk_type '%s' for chunk %s", chunk_type, chunk_id)
            ct = ChunkType.RAW_TEXT

        # --- tags ---
        # A non-list shape is corruption too, not just unparseable text: a
        # bare JSON string would decode into its characters and an object
        # into its keys, so this reader would "carry" tags that the SQL tag
        # filter (which requires ``json_type = 'array'``) excludes (#2191).
        # Both sides degrade the same way — to no tags at all.
        decoded = decode_tags_column(tags)
        if decoded is not None:
            parsed_tags = tuple(decoded)
        else:
            logger.warning("Corrupted tags for chunk %s", chunk_id)
            parsed_tags = ()

        # Overlap columns (may not exist in older DBs — columns 16,17 after personalization cols 13,14,15)
        ob, oa = 0, 0
        if len(row) >= 18:
            ob = row[16] or 0
            oa = row[17] or 0

        # Validity-window columns (may not exist in older DBs) — columns 19,20
        # after importance_score (18). NULL → unbounded on that side.
        vfrom: int | None = None
        vto: int | None = None
        if len(row) >= 21:
            vfrom = row[19]
            vto = row[20]

        # Scope axis columns (may not exist in older DBs) — columns 21,22
        # after validity. ADR-0011: ``user`` is the default for legacy rows;
        # ``project_root`` is NULL for user scope, an absolute path for
        # project tiers.
        scope_val: str = "user"
        project_root_val: Path | None = None
        if len(row) >= 22:
            scope_val = row[21] or "user"
        if len(row) >= 23:
            raw_pr = row[22]
            if raw_pr:
                project_root_val = Path(raw_pr)

        # Writer provenance (#2161) — column 23, may not exist in older DBs.
        # NULL for every user/agent write; only the consolidation policy stamps
        # it. An unrecognised value decodes verbatim and simply never matches a
        # known origin, so ownership stays fail-closed.
        origin_val: str | None = None
        if len(row) >= 24:
            origin_val = row[23]

        extra = {
            name: row[position]
            for name, position in self._chunk_column_positions.items()
            if position >= 24 and position < len(row)
        }

        metadata = ChunkMetadata(
            source_file=Path(source_file),
            heading_hierarchy=hh,
            section_start_line=extra.get("section_start_line"),
            chunk_type=ct,
            start_line=start_line,
            end_line=end_line,
            language=language,
            tags=parsed_tags,
            namespace=namespace,
            overlap_before=ob,
            overlap_after=oa,
            valid_from_unix=vfrom,
            valid_to_unix=vto,
            scope=scope_val,
            project_root=project_root_val,
            origin=origin_val,
            source_span_hash=extra.get("source_span_hash"),
            retrieval_context=extra.get("retrieval_context") or "",
            redaction_count=int(extra.get("redaction_count") or 0),
            source_read_only=bool(extra.get("source_read_only")),
            open_code_fence=str(extra.get("open_code_fence") or ""),
        )

        # --- timestamps (always timezone-aware) ---
        try:
            ca = datetime.fromisoformat(created_at)
            if ca.tzinfo is None:
                ca = ca.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            logger.warning("Corrupted created_at for chunk %s", chunk_id)
            ca = datetime.now(timezone.utc)

        try:
            ua = datetime.fromisoformat(updated_at)
            if ua.tzinfo is None:
                ua = ua.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            logger.warning("Corrupted updated_at for chunk %s", chunk_id)
            ua = datetime.now(timezone.utc)

        return Chunk(
            content=content,
            metadata=metadata,
            id=UUID(chunk_id),
            content_hash=content_hash,
            created_at=ca,
            updated_at=ua,
        )

    # ---- search history, importance, analytics, sessions, scratch, relations ──
    # All provided by Mixin classes. See storage/mixins/ for implementations.
