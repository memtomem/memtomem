"""SQLite table creation and schema migration logic."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone

from memtomem._runtime_paths import scrub_text
from memtomem.embedding.identity import (
    embedding_identity_complete,
    identity_config_fix,
    model_mismatch_for_stamp,
)
from memtomem.errors import EmbeddingDimensionMismatchError, SchemaDowngradeError
from memtomem.models import ORIGIN_CONSOLIDATION_POLICY
from memtomem.storage.fts_tokenizer import (
    _SUBTOKEN_SENTINEL,
    _SUBTOKEN_SEP,
    extract_camel_subtokens,
    indexes_name_parts,
)
from memtomem.storage.sqlite_helpers import fts_source_text, utc_stamp
from memtomem.storage.sqlite_meta import MetaManager

logger = logging.getLogger(__name__)

# ``chunk_links.link_type`` values recognised by the back-fill and (in PR-2)
# the writer. Validation lives in Python so adding a new type is one PR not
# two — see ``planning/mem-agent-share-chunk-links-rfc.md`` §Storage.
_VALID_LINK_TYPES: frozenset[str] = frozenset({"shared", "summarizes"})

# Bumping this key (e.g. ``..._v2``) triggers a re-run of the back-fill on
# the next startup — used if a future release tightens what counts as a
# share-tag (e.g. namespace prefix on the source UUID).
_CHUNK_LINKS_BACKFILL_KEY = "chunk_links_backfill_v1"

_SHARED_FROM_TAG_PREFIX = "shared-from="

# One-shot repair key for tags that were stored as their literal ``\uXXXX``
# escape text instead of the characters they encode (pre ``ensure_ascii=False``
# memory_writer fix). Bump (``..._v2``) to force a re-run.
_TAGS_UNICODE_REPAIR_KEY = "tags_unicode_repair_v1"

# One-shot repair key for chunk timestamps stored in a non-canonical form —
# an offset other than ``+00:00`` (imported bundles), a naive value, or the
# space-separated shape SQLite's ``CURRENT_TIMESTAMP`` emitted from the old
# scope-move UPDATE. Bump (``..._v2``) to force a re-run. (#2203)
_CHUNK_TS_UTC_REPAIR_KEY = "chunk_timestamps_utc_repair_v1"

# Rows per batch in that repair's rowid walk. It has no pre-filter to narrow
# it, so the batch is what keeps a large store's startup off a full
# materialization of the table's timestamp columns.
_TS_REPAIR_BATCH = 1000

# One-shot rewrite key for ``chunks_fts.source_file``, which held the chunk's
# full path before #3208 and holds ``fts_source_text`` of it since. Bump
# (``..._v2``) to force a re-run if that function's output changes.
_FTS_SOURCE_TEXT_KEY = "fts_source_text_v1"

# Resumable migration key for appending camelCase/PascalCase/ACRONYMCase
# subtoken tails to ``chunks_fts.content`` without re-tokenizing existing FTS
# heads (holds ``"cursor:<rowid>"`` while in progress, ``"done"`` once complete).
_FTS_SUBTOKENS_KEY = "fts_subtokens_v1"

# Rows per short ``BEGIN IMMEDIATE`` batch during ``_rewrite_fts_subtokens``.
_FTS_SUBTOKEN_BATCH = 1000

# The keyword index. Every plain query word is a prefix term (``w*``, see
# ``fts_tokenizer._format_query_token``), and without a prefix index FTS5
# answers one by merging the doclist of every vocabulary term under it, once
# per statement. ``prefix='1 2 3'`` stores that merge for prefixes of one to
# three characters. On a 48,519-chunk store and 14-word queries the empty AND
# statement went from 113 to 4 ms and the OR statement from 388 to 194 ms, with
# the same rows and scores; the index grew from 23 to 65 MB. ``'1 2'`` saved
# less and ``'1 2 3 4'`` cost more space for no further gain (#3331).
#
# ``IF NOT EXISTS`` leaves a table created without the option as it is: FTS5
# options cannot be altered in place, so such a store gets them when
# ``SqliteBackend.rebuild_fts`` recreates the table with this statement.
CREATE_CHUNKS_FTS_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts "
    "USING fts5(content, source_file, tokenize='unicode61', prefix='1 2 3')"
)

# What ``sqlite_master`` holds for the table of a store created before the
# prefix index, with each run of whitespace as one space: SQLite keeps the
# statement's text from the table name on, and that statement was written over
# two indented lines. ``SqliteBackend.keyword_index_is_legacy`` compares with
# this and nothing else: only a table with that definition matches (#4428).
LEGACY_CHUNKS_FTS_STORED_SQL = (
    "CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file, tokenize='unicode61')"
)

# One-shot adoption key for consolidation summaries written before
# ``chunks.origin`` existed (#2161). Bump (``..._v2``) to re-run.
_ORIGIN_BACKFILL_KEY = "origin_backfill_v1"

# The shape ``consolidation_engine._make_summary_chunk`` has always written,
# duplicated here rather than imported so storage keeps no dependency on
# ``tools``. Only the backfill reads these: the live ownership predicate is the
# ``origin`` column, and this fingerprint exists solely to decide which
# pre-column rows may be adopted. It is deliberately the *whole* shape — path
# suffix, all three tags, and the derived heading — because each part alone is
# reproducible by a user chunk, which is the bug being fixed.
_CONSOLIDATED_SUFFIX = ".consolidated.md"
_DEFAULT_SUMMARY_NAMESPACE = "archive:summary"
_LEGACY_SUMMARY_TAGS: frozenset[str] = frozenset({"consolidated", "summary", "heuristic"})
_LEGACY_SUMMARY_HEADING_PREFIX = "Consolidated: "

# Matches a single ``\uXXXX`` BMP escape sequence as literal text (a backslash,
# a ``u``, then four hex digits) — what a mis-decoded tag still carries.
_UNICODE_ESCAPE_RE = re.compile(r"\\u[0-9a-fA-F]{4}")

# Monotonic schema generation for the downgrade fence (#1614). Bump by 1
# whenever create_tables gains a migration an older binary must not run
# under. Same-or-older stored versions always pass (migrations stay
# additive + idempotent); only stored > SCHEMA_VERSION is fatal.
#
# Adding a plain user-data table needs no bump: SqliteBackend.reset_all is
# version-agnostic (enumerates sqlite_master), so an older binary resetting a
# newer DB still wipes tables it doesn't know by name (#1826). This holds only
# for disposable user-data tables — a new virtual-table module an older binary
# can't DROP, or a trigger that repopulates a cleared table, falls outside that
# envelope and DOES require a bump.
# Older writers cannot maintain source_span_hash alongside line ranges (#2371),
# and older readers cannot hide held/pending source chunks (#2498). Older
# writers also leave out what code search reads (#4604): the ``camelCase``
# parts in the ``chunks_fts.content`` of code chunks, ``chunks.source_stem_cf``,
# and ``source_read_only`` on chunks that share a physical line.
# Writers before schema 5 update line ranges on hash matches without moving
# section_start_line, leaving a plausible but stale section coordinate (#3003).
SCHEMA_VERSION = 5

_SCHEMA_VERSION_KEY = "schema_version"
SCHEMA_MIGRATED_AT_KEY = "schema_migrated_at"
SCHEMA_MIGRATED_FROM_KEY = "schema_migrated_from"
SCHEMA_MIGRATED_BY_KEY = "schema_migrated_by"


def read_schema_version(db: sqlite3.Connection) -> int | None:
    """Return the stored schema version, or ``None`` when there is none to trust.

    Read-only. ``None`` covers a missing meta table, a missing key (fresh or
    pre-versioning DB), and non-integer text. That last case cannot be a
    legitimate newer version (all binaries write integers); it is evidence of
    corruption or hand-editing, so it is logged loudly and treated as
    pre-versioning — the stamp at the end of ``create_tables`` overwrites it.
    """
    try:
        row = db.execute(
            "SELECT value FROM _memtomem_meta WHERE key = ?", (_SCHEMA_VERSION_KEY,)
        ).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return None
        raise
    if row is None:
        return None
    try:
        return int(row[0])
    except ValueError:
        logger.warning(
            "Non-integer schema_version %r in _memtomem_meta — treating as "
            "pre-versioning and restamping to %d.",
            row[0],
            SCHEMA_VERSION,
        )
        return None


def check_schema_downgrade(db: sqlite3.Connection) -> None:
    """Raise :class:`SchemaDowngradeError` if the DB records a newer schema version.

    Read-only — safe to call before any mutating setup (journal-mode PRAGMAs,
    table creation), so a refused open leaves the DB file untouched. A fresh,
    pre-versioning, or non-integer stamp passes (see :func:`read_schema_version`).
    """
    stored_ver = read_schema_version(db)
    if stored_ver is not None and stored_ver > SCHEMA_VERSION:
        raise SchemaDowngradeError.vetted(
            f"This database has schema version {stored_ver}, but this "
            f"memtomem binary only supports up to {SCHEMA_VERSION}. "
            f"The database was created or migrated by a newer memtomem "
            f"release. Upgrade memtomem to open it: "
            f"'uv tool upgrade memtomem' or 'pip install -U memtomem'."
        )


def create_tables(
    db: sqlite3.Connection,
    meta: MetaManager,
    dimension: int,
    embedding_provider: str,
    embedding_model: str,
    *,
    embedding_policy_fingerprint: str = "",
    embedding_max_sequence_tokens: int | None = None,
    strict_dim_check: bool = True,
    stamp_out: dict[str, str] | None = None,
) -> tuple[int, tuple[int, int] | None, tuple[str, str, str, str] | None]:
    """Create all required tables and return effective (dimension, dim_mismatch, model_mismatch).

    When ``strict_dim_check`` is True (default), a contradictory state —
    effective ``dimension == 0`` with a non-``none`` configured provider —
    raises :class:`EmbeddingDimensionMismatchError`. Recovery tooling
    (``mm embedding-reset``) passes ``strict_dim_check=False`` so it can
    observe the broken state and reset it.

    Returns:
        A 3-tuple of ``(effective_dimension, dim_mismatch_or_None, model_mismatch_or_None)``.
    """
    dim_mismatch: tuple[int, int] | None = None
    model_mismatch: tuple[str, str, str, str] | None = None

    # Meta table for persisting configuration (e.g. embedding dimension)
    db.execute("""
        CREATE TABLE IF NOT EXISTS _memtomem_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    # ---- schema-version downgrade fence (#1614) ----
    # Must run before any migration touches user data. SqliteBackend also
    # runs this check earlier, before its journal-mode PRAGMAs, so a refused
    # open never writes; this second call covers direct callers.
    check_schema_downgrade(db)

    db.execute("""
        CREATE TABLE IF NOT EXISTS source_index_receipts (
            source_file TEXT PRIMARY KEY, source_hash TEXT NOT NULL,
            policy TEXT NOT NULL, state_hash TEXT NOT NULL
        )
    """)
    # Provenance of a receipt (#4002). ``record`` writes 1. A receipt without
    # it came from code that did not write the mark, which includes every
    # version that could misfile a receipt under another source's key (#3991).
    # Rows from older code, including a peer process still running it against
    # this store, keep NULL: older code names four columns. Nullable and
    # unstamped, so older code still opens the store. Added by ALTER rather
    # than a pre-check, so that two processes opening the same store at once
    # both succeed.
    try:
        db.execute("ALTER TABLE source_index_receipts ADD COLUMN keyed_by_pass INTEGER")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    # A held source retains its chunks but must be invisible to older search
    # code. The schema fence above prevents an older binary from opening this
    # database and returning those chunks (#2498).
    db.execute("""
        CREATE TABLE IF NOT EXISTS held_sources (
            source_file TEXT PRIMARY KEY,
            first_seen_at TEXT NOT NULL,
            last_checked_at TEXT NOT NULL,
            reason TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pending_source_checks (
            source_file TEXT PRIMARY KEY,
            queued_at TEXT NOT NULL
        )
    """)
    # Edits the file watcher could not index yet (#4047). Unlike the two
    # tables above, a row here hides nothing. Plain user-data table: no
    # SCHEMA_VERSION bump.
    db.execute("""
        CREATE TABLE IF NOT EXISTS deferred_reindexes (
            path TEXT PRIMARY KEY,
            token TEXT NOT NULL,
            deferred_at TEXT NOT NULL
        )
    """)
    # Retain a source-local token after release to avoid ABA when a source is
    # held, released, then held again during one indexing pass.
    db.execute("""
        CREATE TABLE IF NOT EXISTS source_visibility_generations (
            source_file TEXT PRIMARY KEY,
            generation INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS chunks (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            source_file TEXT NOT NULL,
            heading_hierarchy TEXT NOT NULL DEFAULT '[]',
            chunk_type TEXT NOT NULL DEFAULT 'raw_text',
            start_line INTEGER NOT NULL DEFAULT 0,
            end_line INTEGER NOT NULL DEFAULT 0,
            language TEXT NOT NULL DEFAULT 'en',
            tags TEXT NOT NULL DEFAULT '[]',
            namespace TEXT NOT NULL DEFAULT 'default',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            access_count INTEGER NOT NULL DEFAULT 0,
            use_count INTEGER NOT NULL DEFAULT 0,
            last_accessed_at TEXT,
            overlap_before INTEGER NOT NULL DEFAULT 0,
            overlap_after INTEGER NOT NULL DEFAULT 0,
            importance_score REAL NOT NULL DEFAULT 0.0,
            valid_from_unix INTEGER,
            valid_to_unix INTEGER,
            scope TEXT NOT NULL DEFAULT 'user',
            project_root TEXT,
            origin TEXT,
            source_span_hash TEXT
        )
    """)

    # Receipts pin the NFC content_hash, which can stay the same across a
    # byte-level edit. Invalidate the destination's receipt on write so reuse
    # and dedup removal can still check the rows without reading every body.
    # An insert (including a replacement) or a move back to a previous source
    # can also restore a certified rowid with a different spelling.
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS invalidate_receipt_on_chunk_update
        AFTER UPDATE OF content, source_file ON chunks
        WHEN NEW.content IS NOT OLD.content OR NEW.source_file IS NOT OLD.source_file
        BEGIN
            DELETE FROM source_index_receipts WHERE source_file = NEW.source_file;
        END
    """)
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS invalidate_receipt_on_chunk_insert
        AFTER INSERT ON chunks
        BEGIN
            DELETE FROM source_index_receipts WHERE source_file = NEW.source_file;
        END
    """)

    # Idempotent migration: add namespace column to existing DBs
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN namespace TEXT NOT NULL DEFAULT 'default'")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    # Idempotent migration: personalization columns
    for col_sql in (
        "ALTER TABLE chunks ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE chunks ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE chunks ADD COLUMN last_accessed_at TEXT",
    ):
        try:
            db.execute(col_sql)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    # Idempotent migration: overlap columns for chunk_overlap_tokens
    for col_sql in (
        "ALTER TABLE chunks ADD COLUMN overlap_before INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE chunks ADD COLUMN overlap_after INTEGER NOT NULL DEFAULT 0",
    ):
        try:
            db.execute(col_sql)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    # Idempotent migration: importance_score column
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN importance_score REAL NOT NULL DEFAULT 0.0")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    # Idempotent migration: temporal-validity window columns (RFC: temporal-validity).
    # NULL on either side means "no bound on this side"; both NULL means
    # always-valid (RFC §Goal 4 — chunks without frontmatter validity fields
    # stay backward-compatible).
    for col_sql in (
        "ALTER TABLE chunks ADD COLUMN valid_from_unix INTEGER",
        "ALTER TABLE chunks ADD COLUMN valid_to_unix INTEGER",
    ):
        try:
            db.execute(col_sql)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    # Idempotent migration: scope hierarchy columns (ADR-0011).
    # ``scope`` is one of "user" / "project_shared" / "project_local"; all
    # existing rows default to "user" so search behavior is unchanged for
    # users who do not opt into project tiers. ``project_root`` is the
    # absolute path of the canonical project root for project-scoped chunks
    # (NULL for user scope) — required so one user-local DB can hold chunks
    # from multiple worktrees without path-prefix collisions.
    for col_sql in (
        "ALTER TABLE chunks ADD COLUMN scope TEXT NOT NULL DEFAULT 'user'",
        "ALTER TABLE chunks ADD COLUMN project_root TEXT",
    ):
        try:
            db.execute(col_sql)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise

    # Idempotent migration: writer provenance (#2161). NULL for everything a
    # user or agent writes; the consolidation policy stamps
    # ``ORIGIN_CONSOLIDATION_POLICY`` on the summaries it owns, which is what
    # lets it delete them without inferring ownership from tags. Summaries
    # written before this column exists are adopted by
    # ``_backfill_summary_origin`` below.
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN origin TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    # Do not backfill from files during migration: that would bless stale rows
    # with evidence from the very replacement they must refuse (#2371).
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN source_span_hash TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    try:
        db.execute("ALTER TABLE chunks ADD COLUMN retrieval_context TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    try:
        db.execute("ALTER TABLE chunks ADD COLUMN redaction_count INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    try:
        db.execute("ALTER TABLE chunks ADD COLUMN source_read_only INTEGER NOT NULL DEFAULT 0")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    # A split chunk may start partway through a section. Leave existing rows
    # NULL until indexing can read the actual boundaries.
    try:
        db.execute("ALTER TABLE chunks ADD COLUMN section_start_line INTEGER")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    try:
        db.execute("ALTER TABLE chunks ADD COLUMN open_code_fence TEXT NOT NULL DEFAULT ''")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    try:
        db.execute("ALTER TABLE chunks ADD COLUMN source_stem_cf TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise

    db.execute(CREATE_CHUNKS_FTS_SQL)

    # Read and backfill the embedding stamp under one transaction so a peer
    # reset cannot commit between dimension, provider/model, policy, and the
    # backend's baseline snapshot (#4466). Writes go inline rather than through
    # ``meta.set_meta`` / ``meta.store_dimension``, which commit on standalone
    # connections.
    owns_stamp_txn = not db.in_transaction
    if owns_stamp_txn:
        db.execute("BEGIN IMMEDIATE")
    try:
        # Determine effective dimension: stored meta > config
        stored_dim = meta.get_stored_dimension()
        vec_exists = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_vec'"
            ).fetchone()
            is not None
        )

        def _write_stamp_meta(key: str, value: str) -> None:
            db.execute(
                "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
                (key, value),
            )

        if stored_dim is not None:
            # DB already has a recorded dimension — honour it to preserve data
            if stored_dim != dimension:
                logger.warning(
                    "Stored embedding dimension %d differs from configured %d — "
                    "using stored dimension to preserve indexed data. "
                    "Run 'mm embedding-reset' (CLI) or mem_embedding_reset (MCP) to change.",
                    stored_dim,
                    dimension,
                )
                dim_mismatch = (stored_dim, dimension)
            dimension = stored_dim
        elif vec_exists:
            # Legacy DB: vec table exists but no meta row yet.
            existing_vec_sql = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='chunks_vec'"
            ).fetchone()
            m = re.search(
                r"float\[(\d+)\]", (existing_vec_sql[0] or "") if existing_vec_sql else ""
            )
            if m:
                legacy_dim = int(m.group(1))
                if legacy_dim != dimension:
                    logger.warning(
                        "Legacy DB: chunks_vec dimension %d differs from configured %d — "
                        "using stored dimension to preserve indexed data.",
                        legacy_dim,
                        dimension,
                    )
                dimension = legacy_dim
                _write_stamp_meta("embedding_dimension", str(legacy_dim))
        else:
            # Fresh DB — store the configured dimension
            _write_stamp_meta("embedding_dimension", str(dimension))

        # ---- embedding provider/model validation ----------------------------
        stored_provider = meta.get_meta("embedding_provider")
        stored_model = meta.get_meta("embedding_model")

        model_mismatch = model_mismatch_for_stamp(
            stored_provider, stored_model, embedding_provider, embedding_model
        )
        if model_mismatch is not None:
            logger.warning(
                "Stored embedding model %s/%s is incomplete or differs from configured %s/%s. "
                "Search quality may be degraded. "
                "Run 'mm embedding-reset' (CLI) or mem_embedding_reset (MCP) to resolve.",
                scrub_text(model_mismatch[0] or "unknown"),
                scrub_text(
                    model_mismatch[1] or ("" if model_mismatch[0].lower() == "none" else "unknown")
                ),
                scrub_text(embedding_provider),
                scrub_text(embedding_model),
            )
        elif stored_provider is None and stored_model is None:
            # Neither row exists: retain new/legacy DB initialization.
            if embedding_provider:
                _write_stamp_meta("embedding_provider", embedding_provider)
            if embedding_model:
                _write_stamp_meta("embedding_model", embedding_model)

        # ---- embedding policy validation -----------------------------------
        # Pre-policy ONNX databases contain vectors generated at the model's
        # native limit. Record that legacy policy as cap=0 instead of silently
        # claiming the newly configured safety cap. Fresh DBs and non-ONNX
        # legacy DBs can safely adopt the current policy metadata.
        #
        # The row is the only record of the policy the stored vectors were built
        # with, so it is written only by an opener that matches their recorded
        # identity (#2619). A populated store whose identity rows name another
        # provider, or are only half there, keeps the row missing until a matching
        # opener or ``embedding-reset --mode apply-current`` writes it. Rows a
        # mismatched opener already wrote cannot be told from genuine ones and are
        # left alone.
        if embedding_policy_fingerprint:
            stored_policy = meta.get_meta("embedding_policy_fingerprint")
            recorded_provider = meta.get_meta("embedding_provider")
            recorded_model = meta.get_meta("embedding_model")
            identity_recorded = recorded_provider is not None or recorded_model is not None
            opener_mismatch = identity_recorded and (
                not embedding_identity_complete(recorded_provider, recorded_model)
                or (recorded_provider or "").strip().lower()
                != (embedding_provider or "").strip().lower()
            )
            if stored_policy is None and not (vec_exists and opener_mismatch):
                if vec_exists and (embedding_provider or "").lower() == "onnx":
                    _write_stamp_meta(
                        "embedding_policy_fingerprint", "onnx:v1:max_sequence_tokens=0"
                    )
                    _write_stamp_meta("embedding_max_sequence_tokens", "0")
                else:
                    _write_stamp_meta("embedding_policy_fingerprint", embedding_policy_fingerprint)
                    if embedding_max_sequence_tokens is not None:
                        _write_stamp_meta(
                            "embedding_max_sequence_tokens", str(embedding_max_sequence_tokens)
                        )

        if dimension > 0:
            db.execute(f"""
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec
                USING vec0(embedding float[{dimension}])
            """)

        has_vec_table = (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_vec'"
            ).fetchone()
            is not None
        )
        if stamp_out is not None:
            stamp_out.clear()
            stamp_out.update(
                db.execute(
                    "SELECT key, value FROM _memtomem_meta WHERE key IN (?,?,?,?,?)",
                    (
                        "embedding_dimension",
                        "embedding_provider",
                        "embedding_model",
                        "embedding_policy_fingerprint",
                        "embedding_max_sequence_tokens",
                    ),
                ).fetchall()
            )
        if owns_stamp_txn:
            db.commit()
    except BaseException:
        if owns_stamp_txn and db.in_transaction:
            db.rollback()
        raise

    # ---- dim=0 / real-provider mismatch -- fail fast at startup ---------
    # Catches the legacy NoopEmbedder → real-provider switch: stored
    # dimension is 0 (so ``chunks_vec`` was never created) but the runtime
    # embedder is configured to produce real vectors. Without this gate,
    # startup succeeds and every subsequent ``upsert_chunks`` crashes with
    # ``no such table: chunks_vec``. See issue #298.
    # Checked after committing the initial stamp so a fresh dim=0 store
    # retains its stamped metadata when startup refuses it (#4466 / #2416).
    if dimension == 0 and (embedding_provider or "").lower() not in ("", "none"):
        config_fix = identity_config_fix(embedding_provider, embedding_model)
        if strict_dim_check:
            fix = (
                f"To fix it, {config_fix}."
                if config_fix
                else "Run 'mm embedding-reset --mode apply-current' "
                "(CLI) or mem_embedding_reset (MCP) to recreate chunks_vec "
                "with the configured dimension."
            )
            raise EmbeddingDimensionMismatchError(
                f"DB embedding_dimension=0 but configured provider is "
                f"'{embedding_provider}'. This usually means the DB was "
                f"initialized with provider=none (NoopEmbedder) and the "
                f"config was later switched to a real provider without "
                f"resetting. {fix}"
            )
        logger.warning(
            "DB embedding_dimension=0 but configured provider is '%s' — "
            "continuing in recovery mode (strict_dim_check=False). %s",
            embedding_provider,
            f"To fix it, {config_fix}."
            if config_fix
            else "Run 'mm embedding-reset --mode apply-current' to fix.",
        )

    # Idempotent migration (#691): collapse duplicate-hash rows and add a
    # UNIQUE constraint so multi-process indexing (mm web watcher + mm CLI /
    # MCP) cannot insert ghost rows that share
    # ``(namespace, source_file, content_hash, start_line)``. The cleanup
    # only runs once — its presence/absence is gated by
    # ``idx_chunks_unique_content`` so subsequent startups are a no-op.
    _migrate_chunks_uniqueness(db, has_vec_table=has_vec_table)

    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_source
        ON chunks(source_file)
    """)
    db.execute("DROP INDEX IF EXISTS idx_chunks_nonascii_source")
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_source_stem_cf
        ON chunks(source_stem_cf)
    """)
    # Builds of this change from before SCHEMA_VERSION 4 created a trigger
    # that cleared the key when an older process moved a file. No older
    # process writes to this store any more, and the trigger would clear the
    # key on a move that keeps the file name.
    db.execute("DROP TRIGGER IF EXISTS clear_source_stem_cf_on_source_update")
    _backfill_source_stem_cf(db)
    # Context-window expansion (#2237) seeks the rows adjacent to an anchor by
    # ``(source_file, start_line, rowid)`` and counts a file's rows in that
    # order. The single-column index above answers the equality but leaves
    # both to a sort of every row of the file. Additive and idempotent, so no
    # SCHEMA_VERSION bump.
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_source_start
        ON chunks(source_file, start_line)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_hash
        ON chunks(content_hash)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_namespace
        ON chunks(namespace)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_chunk_type
        ON chunks(chunk_type)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_language
        ON chunks(language COLLATE NOCASE)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_created_at
        ON chunks(created_at)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_access_count
        ON chunks(access_count)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_importance
        ON chunks(importance_score)
    """)
    # Composite index for (scope, project_root) lookups (ADR-0011 §6 always-on
    # scope-context filter). Default search pins ``project_root = <current>``
    # for project context; cheap composite scan beats full table scan once
    # any user opts into project_memory_dirs.
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_scope
        ON chunks(scope, project_root)
    """)
    # ADR-0011 PR-D review round 7: partial sibling index on
    # ``project_root`` alone. The dominant in-project filter shape is
    # ``(scope='user' OR project_root=?)`` — the OR's second leg cannot
    # use ``idx_chunks_scope`` because ``project_root`` is the trailing
    # column behind ``scope``. Without this partial index the second
    # leg degrades to a full scan once a user accumulates project-tier
    # chunks. Partial (``WHERE project_root IS NOT NULL``) keeps the
    # index small for the user-tier majority case.
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_chunks_project_root
        ON chunks(project_root)
        WHERE project_root IS NOT NULL
    """)
    # The path-level hold screen asks, per row it reads, whether the row's
    # file holds a consolidation-policy summary (#2781). Only policy rows are
    # indexed, so the index stays small and the probe is one seek instead of
    # a scan of the file. The predicate must match ``visible_path_sql``'s
    # literal for SQLite to use it. Additive and idempotent: no bump.
    db.execute(f"""
        CREATE INDEX IF NOT EXISTS idx_chunks_policy_source
        ON chunks(source_file)
        WHERE origin = '{ORIGIN_CONSOLIDATION_POLICY}'
    """)  # nosec B608

    # --- Personalization tables ---
    db.execute("""
        CREATE TABLE IF NOT EXISTS access_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk_id TEXT NOT NULL,
            action TEXT NOT NULL,
            query_hash TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (chunk_id) REFERENCES chunks(id) ON DELETE CASCADE
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_access_log_chunk ON access_log(chunk_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_access_log_created ON access_log(created_at)")

    db.execute("""
        CREATE TABLE IF NOT EXISTS query_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            query_text TEXT NOT NULL,
            query_embedding BLOB NOT NULL,
            result_chunk_ids TEXT NOT NULL,
            result_scores TEXT NOT NULL,
            run_id TEXT,
            observation_json TEXT NOT NULL DEFAULT '{}',
            result_snapshot_json TEXT NOT NULL DEFAULT '[]',
            project_key TEXT,
            effective_scope_json TEXT NOT NULL DEFAULT '[]',
            legacy_unscoped INTEGER NOT NULL DEFAULT 0 CHECK (legacy_unscoped IN (0, 1)),
            created_at TEXT NOT NULL
        )
    """)
    # Additive Quality Lab observation fields. Older 0.3.x binaries safely
    # ignore these columns, so this does not require a schema-generation bump.
    existing_history_columns = {
        row[1] for row in db.execute("PRAGMA table_info(query_history)").fetchall()
    }
    observation_columns = {
        "run_id": "ALTER TABLE query_history ADD COLUMN run_id TEXT",
        "observation_json": (
            "ALTER TABLE query_history ADD COLUMN observation_json TEXT NOT NULL DEFAULT '{}'"
        ),
        "result_snapshot_json": (
            "ALTER TABLE query_history ADD COLUMN result_snapshot_json TEXT NOT NULL DEFAULT '[]'"
        ),
        # Existing rows pre-date project isolation. Preserve them for local
        # maintenance/retention, but mark them unavailable to public scoped
        # readers instead of guessing which project produced them.
        "project_key": "ALTER TABLE query_history ADD COLUMN project_key TEXT",
        "effective_scope_json": (
            "ALTER TABLE query_history ADD COLUMN effective_scope_json TEXT NOT NULL DEFAULT '[]'"
        ),
        "legacy_unscoped": (
            "ALTER TABLE query_history ADD COLUMN legacy_unscoped INTEGER NOT NULL DEFAULT 1 "
            "CHECK (legacy_unscoped IN (0, 1))"
        ),
    }
    for column_name, col_sql in observation_columns.items():
        if column_name not in existing_history_columns:
            db.execute(col_sql)
    db.execute("CREATE INDEX IF NOT EXISTS idx_query_history_created ON query_history(created_at)")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_query_history_project_created "
        "ON query_history(project_key, legacy_unscoped, created_at)"
    )
    # The run_id unique index started life partial (WHERE run_id IS NOT NULL,
    # #1800). search_feedback references query_history(run_id), and SQLite
    # only accepts a non-partial unique index as an FK parent key, so rebuild
    # the partial variant in place. NULL run_ids (legacy rows) stay valid: a
    # non-partial unique index treats NULLs as distinct.
    run_id_index_sql = db.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_query_history_run_id'"
    ).fetchone()
    if run_id_index_sql and run_id_index_sql[0] and "WHERE" in run_id_index_sql[0].upper():
        db.execute("DROP INDEX idx_query_history_run_id")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_query_history_run_id ON query_history(run_id)"
    )

    # Explicit relevance judgments attached to one observed run (#1801).
    # Rows hold only IDs, the judgment, and audit timestamps — never result
    # content, paths, or query text (observation privacy boundary). The
    # cascade keeps history pruning/reset from orphaning feedback.
    db.execute("""
        CREATE TABLE IF NOT EXISTS search_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES query_history(run_id) ON DELETE CASCADE,
            chunk_id TEXT NOT NULL,
            judgment TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_search_feedback_run_chunk "
        "ON search_feedback(run_id, chunk_id)"
    )

    # Durable evaluation cases promoted from labeled search runs (#1802, Quality
    # Lab). A case is a self-contained copy of a run's query + labels, decoupled
    # from query_history so it survives the 90-day history prune — hence
    # source_run_id is provenance only, NOT a foreign key. Fingerprints captured
    # at promotion time are display/drift context only; they never gate replay
    # (compare is replay-report-to-replay-report). Labels key on content_hash
    # (the durable chunk identity across re-indexing); chunk_id is a re-resolvable
    # cache and stays NULL after import.
    db.execute("""
        CREATE TABLE IF NOT EXISTS eval_cases (
            case_id TEXT PRIMARY KEY,
            name TEXT,
            query_text TEXT NOT NULL,
            top_k INTEGER NOT NULL,
            filters_json TEXT NOT NULL DEFAULT '{}',
            source_run_id TEXT,
            promoted_profile_fingerprint TEXT NOT NULL,
            promoted_corpus_fingerprint TEXT NOT NULL,
            promoted_index_fingerprint TEXT NOT NULL,
            promotion_snapshot_json TEXT NOT NULL DEFAULT '[]',
            version INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)
    # Partial unique index is safe here: nothing references eval_cases(name) as
    # an FK parent, so the non-partial-index requirement (see the run_id rebuild
    # above) does not apply.
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_eval_cases_name "
        "ON eval_cases(name) WHERE name IS NOT NULL"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS eval_case_labels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id TEXT NOT NULL REFERENCES eval_cases(case_id) ON DELETE CASCADE,
            chunk_id TEXT,
            content_hash TEXT NOT NULL,
            judgment TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_eval_case_labels_case_hash "
        "ON eval_case_labels(case_id, content_hash)"
    )

    db.execute("""
        CREATE TABLE IF NOT EXISTS namespace_metadata (
            namespace TEXT PRIMARY KEY,
            description TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    # --- Session / Episodic memory tables ---
    db.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL DEFAULT 'default',
            started_at TEXT NOT NULL,
            ended_at TEXT,
            summary TEXT,
            metadata TEXT NOT NULL DEFAULT '{}',
            namespace TEXT NOT NULL DEFAULT 'default'
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_agent ON sessions(agent_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_sessions_started ON sessions(started_at)")

    db.execute("""
        CREATE TABLE IF NOT EXISTS session_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            content TEXT NOT NULL,
            chunk_ids TEXT DEFAULT '[]',
            created_at TEXT NOT NULL
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_events_session ON session_events(session_id)"
    )

    # Idempotent migration: metadata column for session_events
    try:
        db.execute("ALTER TABLE session_events ADD COLUMN metadata TEXT DEFAULT '{}'")
    except sqlite3.OperationalError:
        pass  # column already exists

    # --- Working memory ---
    db.execute("""
        CREATE TABLE IF NOT EXISTS working_memory (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            session_id TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            promoted BOOLEAN DEFAULT 0
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_working_session_created "
        "ON working_memory(session_id, created_at)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_working_expires "
        "ON working_memory(expires_at) WHERE expires_at IS NOT NULL"
    )

    # --- Idempotency ledger (issue #1573) ---
    # (tool, key) -> the result string of a keyed memory write. A replayed call
    # with a seen key returns the stored result and performs no write.
    # ``result`` is NULL for a *pending* claim (write in flight) and filled in
    # on completion — the pending row is the pre-write test-and-set that stops
    # two concurrent same-key calls (even to different files) from both writing.
    # Rows expire after IdempotencyMixin.IDEMPOTENCY_TTL_S; purge is lazy
    # (idempotency_claim deletes expired rows), mirroring working_memory.
    db.execute("""
        CREATE TABLE IF NOT EXISTS idempotency_ledger (
            tool TEXT NOT NULL,
            key TEXT NOT NULL,
            result TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            PRIMARY KEY (tool, key)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_idempotency_expires ON idempotency_ledger(expires_at)"
    )

    db.execute("""
        CREATE TABLE IF NOT EXISTS chunk_relations (
            source_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            relation_type TEXT NOT NULL DEFAULT 'related',
            created_at TEXT NOT NULL,
            PRIMARY KEY (source_id, target_id),
            FOREIGN KEY (source_id) REFERENCES chunks(id) ON DELETE CASCADE,
            FOREIGN KEY (target_id) REFERENCES chunks(id) ON DELETE CASCADE
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_relations_source ON chunk_relations(source_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_relations_target ON chunk_relations(target_id)")

    # --- Cross-namespace share lineage ---
    # Storage-layer FK + cascade replacement for the ``shared-from=<uuid>``
    # audit tag previously written by ``mem_agent_share``. The tag survived
    # in markdown, but tag-only provenance does not benefit from an index
    # and breaks on UUID churn (reindex re-issues chunk ids). See
    # ``planning/mem-agent-share-chunk-links-rfc.md``.
    #
    # ``ON DELETE SET NULL`` on ``source_id`` keeps the destination chunk
    # alive when the source is deleted (matches existing copy-on-share
    # durability). ``ON DELETE CASCADE`` on ``target_id`` drops the row
    # when the destination chunk goes away.
    db.execute("""
        CREATE TABLE IF NOT EXISTS chunk_links (
            source_id TEXT,
            target_id TEXT NOT NULL,
            link_type TEXT NOT NULL DEFAULT 'shared',
            namespace_target TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (target_id, link_type),
            FOREIGN KEY (source_id) REFERENCES chunks(id) ON DELETE SET NULL,
            FOREIGN KEY (target_id) REFERENCES chunks(id) ON DELETE CASCADE
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_chunk_links_source ON chunk_links(source_id, link_type)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_chunk_links_namespace ON chunk_links(namespace_target)"
    )

    _backfill_chunk_links(db, meta)
    _repair_unicode_escaped_tags(db, meta)
    _repair_non_utc_chunk_timestamps(db, meta)
    _rewrite_fts_source_text(db, meta)
    _rewrite_fts_subtokens(db, meta)

    # --- Entity extraction table ---
    db.execute("""
        CREATE TABLE IF NOT EXISTS chunk_entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk_id TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_value TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 1.0,
            position INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (chunk_id) REFERENCES chunks(id) ON DELETE CASCADE
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_entities_chunk ON chunk_entities(chunk_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_entities_type ON chunk_entities(entity_type)")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_entities_type_value ON chunk_entities(entity_type, entity_value)"
    )
    _migrate_entity_uniqueness(db)

    # --- Review-first automatic memory formation ---
    db.execute("""
        CREATE TABLE IF NOT EXISTS memory_candidates (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            operation TEXT NOT NULL,
            destination TEXT NOT NULL,
            content TEXT NOT NULL,
            evidence TEXT NOT NULL DEFAULT '[]',
            matched_existing_ids TEXT NOT NULL DEFAULT '[]',
            confidence REAL NOT NULL,
            sensitivity TEXT NOT NULL DEFAULT 'normal',
            proposed_diff TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            extractor_version TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            reviewer TEXT,
            decision_reason TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            decided_at TEXT,
            claim_started_at TEXT,
            UNIQUE(session_id, fingerprint)
        )
    """)
    try:
        db.execute("ALTER TABLE memory_candidates ADD COLUMN claim_started_at TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise
    # Existing ``writing`` rows predate claim timestamps. Stamp them at
    # upgrade time rather than treating them as immediately stale: a still
    # running old process gets the full recovery grace period, while a truly
    # stranded row becomes recoverable after the documented threshold. This
    # is idempotent because only NULL timestamps are touched.
    db.execute(
        "UPDATE memory_candidates SET claim_started_at=? "
        "WHERE status='writing' AND claim_started_at IS NULL",
        (datetime.now(timezone.utc).isoformat(timespec="seconds"),),
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_candidates_status "
        "ON memory_candidates(status, created_at)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_candidates_stale_claim "
        "ON memory_candidates(status, claim_started_at)"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS memory_candidate_transitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            candidate_id TEXT NOT NULL REFERENCES memory_candidates(id) ON DELETE CASCADE,
            from_status TEXT NOT NULL,
            to_status TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_candidate_transitions_candidate "
        "ON memory_candidate_transitions(candidate_id, created_at)"
    )

    # --- Provenance-bearing temporal assertions (derived, rebuildable index) ---
    db.execute("""
        CREATE TABLE IF NOT EXISTS canonical_entities (
            id TEXT PRIMARY KEY,
            canonical_name TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            aliases TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            UNIQUE(canonical_name, entity_type)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS memory_assertions (
            id TEXT PRIMARY KEY,
            subject_entity_id TEXT NOT NULL REFERENCES canonical_entities(id) ON DELETE CASCADE,
            predicate TEXT NOT NULL,
            object_value TEXT NOT NULL,
            source_chunk_id TEXT REFERENCES chunks(id) ON DELETE SET NULL,
            recorded_at TEXT NOT NULL,
            valid_from TEXT,
            valid_to TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            confidence REAL NOT NULL DEFAULT 1.0,
            extractor_version TEXT NOT NULL
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_assertions_lookup "
        "ON memory_assertions(subject_entity_id, predicate, status)"
    )
    # Provenance lookup by chunk. The read paths query by subject (index
    # above), but anything that rewrites or removes a chunk has to find the
    # assertions pointing at it — the namespace-merge remap does so once per
    # duplicate, which without this index is a full scan of a table that grows
    # with automatic fact extraction.
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_assertions_source_chunk "
        "ON memory_assertions(source_chunk_id)"
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS assertion_edges (
            source_assertion_id TEXT NOT NULL REFERENCES memory_assertions(id) ON DELETE CASCADE,
            target_assertion_id TEXT NOT NULL REFERENCES memory_assertions(id) ON DELETE CASCADE,
            edge_type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (source_assertion_id, target_assertion_id, edge_type)
        )
    """)

    # --- Memory policies table ---
    db.execute("""
        CREATE TABLE IF NOT EXISTS memory_policies (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            policy_type TEXT NOT NULL,
            config TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            namespace_filter TEXT,
            last_run_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
    """)

    # Runs here, not with the other back-fills above: it reads
    # ``memory_policies`` to recover the namespace each consolidation policy
    # was configured to write summaries under.
    _backfill_summary_origin(db, meta)

    # --- Maintenance run log (#2132) ---
    # One row per *applied* (non-dry-run) maintenance run: policy runs keyed by
    # ``policy_name`` plus the agent-path ``consolidate_apply``. ``summary_json``
    # carries the per-kind outcome, including the chunk ids acted on by the
    # destructive kinds (``auto_expire`` deletes rows outright).
    #
    # Deliberately no FK to ``chunks``: the recorded ids are provenance, and for
    # ``auto_expire`` the referenced rows are gone by the time the row is
    # finalized. That also keeps the table out of namespace-merge remapping
    # (``sqlite_namespace._chunk_reference_columns`` discovers FK tables), so a
    # recorded namespace name is historical, not a live reference.
    db.execute("""
        CREATE TABLE IF NOT EXISTS maintenance_runs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            kind            TEXT NOT NULL,
            policy_name     TEXT,
            source          TEXT NOT NULL,
            status          TEXT NOT NULL,
            started_at      TEXT NOT NULL,
            completed_at    TEXT,
            affected_count  INTEGER NOT NULL DEFAULT 0,
            namespaces_json TEXT NOT NULL DEFAULT '[]',
            summary_json    TEXT NOT NULL DEFAULT '{}',
            error           TEXT
        )
    """)
    # ``id`` (AUTOINCREMENT) rather than ``started_at`` is the ordering key for
    # "latest run" — timestamps are second-precision and two runs can tie.
    db.execute("CREATE INDEX IF NOT EXISTS idx_maintenance_runs_kind ON maintenance_runs(kind, id)")
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_maintenance_runs_policy "
        "ON maintenance_runs(policy_name, id)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_maintenance_runs_started ON maintenance_runs(started_at)"
    )

    # --- Update review coverage (#2918) ---
    # The commits a ``harvest`` workflow run has reviewed, per project root. A
    # set keyed by SHA, not a cursor; ``UpdateCoverageMixin`` prunes rows older
    # than its retention window lazily. No FK anywhere: the SHAs are caller
    # provenance and ``project_root`` is the same path string ``chunks`` carries.
    db.execute("""
        CREATE TABLE IF NOT EXISTS update_review_coverage (
            project_root TEXT NOT NULL,
            sha          TEXT NOT NULL,
            run_id       TEXT NOT NULL,
            reviewed_at  TEXT NOT NULL,
            PRIMARY KEY (project_root, sha)
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_update_review_coverage_reviewed "
        "ON update_review_coverage(reviewed_at)"
    )

    # --- Health watchdog snapshots ---
    db.execute("""
        CREATE TABLE IF NOT EXISTS health_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tier TEXT NOT NULL,
            check_name TEXT NOT NULL,
            value_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ok',
            created_at REAL NOT NULL
        )
    """)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_health_snap_name "
        "ON health_snapshots(check_name, created_at)"
    )

    # --- Scheduled lifecycle jobs (P2 Phase A) ---
    # Phase A interprets ``cron_expr`` in UTC; ``last_run_at`` and
    # ``created_at`` are UTC ISO strings. ``list_due`` semantics are
    # at-most-once catch-up — see ``ScheduleMixin.schedule_list_due``.
    db.execute("""
        CREATE TABLE IF NOT EXISTS schedules (
            id              TEXT PRIMARY KEY,
            cron_expr       TEXT NOT NULL,
            job_kind        TEXT NOT NULL,
            params_json     TEXT NOT NULL DEFAULT '{}',
            enabled         INTEGER NOT NULL DEFAULT 1,
            created_at      TEXT NOT NULL,
            last_run_at     TEXT,
            last_run_status TEXT,
            last_run_error  TEXT,
            last_run_result TEXT,
            job_state       TEXT
        )
    """)
    # Idempotent migration: the runner's result summary (#2471), a JSON envelope
    # {"run_at", "result"}. No SCHEMA_VERSION bump: an older binary leaves the
    # column stale, and readers detect that (ScheduleMixin's _decode_result).
    try:
        db.execute("ALTER TABLE schedules ADD COLUMN last_run_result TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise
    # Idempotent migration: where a job that continues between runs left off
    # (#3432), a JSON object. No SCHEMA_VERSION bump: an older binary neither
    # reads nor writes the column, so its runs leave the position alone.
    try:
        db.execute("ALTER TABLE schedules ADD COLUMN job_state TEXT")
    except sqlite3.OperationalError as e:
        if "duplicate column" not in str(e).lower():
            raise
    db.execute("CREATE INDEX IF NOT EXISTS idx_schedules_enabled ON schedules(enabled)")

    # Hermes built-in memory mirror: one last-writer-wins element set per
    # (owner, target). Each row is one native entry keyed by the sha256 of its
    # exact text; a tombstone keeps only the key. The Markdown file under
    # ``hermes-mirror/`` is rendered from the live rows, so these tables are
    # the source of truth and the file is derived. Plain user-data tables:
    # no SCHEMA_VERSION bump.
    db.execute("""
        CREATE TABLE IF NOT EXISTS hermes_mirror_entries (
            owner      TEXT NOT NULL,
            target     TEXT NOT NULL,
            entry_key  TEXT NOT NULL,
            content    TEXT NOT NULL,
            ts         INTEGER NOT NULL,
            tombstone  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (owner, target, entry_key)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS hermes_mirror_targets (
            owner             TEXT NOT NULL,
            target            TEXT NOT NULL,
            revision          INTEGER NOT NULL DEFAULT 0,
            rendered_revision INTEGER NOT NULL DEFAULT 0,
            render_pending    INTEGER NOT NULL DEFAULT 0,
            purged_at         INTEGER,
            updated_at        TEXT NOT NULL,
            PRIMARY KEY (owner, target)
        )
    """)

    # ---- stamp schema version (monotonic, after migrations) ----
    # After, not before: a failed migration must not leave the DB claiming a
    # version it doesn't have. Atomic upsert — racing processes can never
    # lower a canonical newer value; an equal value writes 0 rows. The second
    # WHERE clause restamps any non-canonical-integer text (e.g. '2abc',
    # '1.9') that the fence treated as corruption — SQLite CAST alone would
    # read its numeric prefix and leave it in place, disagreeing with the
    # fence's int() rule.
    #
    # The prior value is read under the write lock so the trace below cannot
    # record a value another migrator replaced in between (#2564). sqlite3
    # opens no implicit transaction before a SELECT, so take one if the
    # migrations above did not.
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    prior_row = db.execute(
        "SELECT value FROM _memtomem_meta WHERE key = ?", (_SCHEMA_VERSION_KEY,)
    ).fetchone()
    if (read_schema_version(db) or 0) < 4:
        _complete_code_search_columns(db)
    stamped = db.execute(
        """
        INSERT INTO _memtomem_meta(key, value) VALUES(?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        WHERE CAST(_memtomem_meta.value AS INTEGER) < CAST(excluded.value AS INTEGER)
           OR _memtomem_meta.value != CAST(CAST(_memtomem_meta.value AS INTEGER) AS TEXT)
        """,
        (_SCHEMA_VERSION_KEY, str(SCHEMA_VERSION)),
    )
    if stamped.rowcount == 1:
        _record_schema_migration(db, None if prior_row is None else str(prior_row[0]))

    db.commit()

    return dimension, dim_mismatch, model_mismatch


def _record_schema_migration(db: sqlite3.Connection, prior: str | None) -> None:
    """Record when, from what, and by which release the schema stamp last moved.

    Without it, a migration done by an unknown process cannot be traced
    afterwards (#2564). Older binaries ignore meta keys they do not know.
    """
    from memtomem import __version__

    db.executemany(
        "INSERT INTO _memtomem_meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        [
            (SCHEMA_MIGRATED_AT_KEY, utc_stamp(datetime.now(timezone.utc))),
            (SCHEMA_MIGRATED_FROM_KEY, "none" if prior is None else prior),
            (SCHEMA_MIGRATED_BY_KEY, __version__),
        ],
    )


def _backfill_chunk_links(db: sqlite3.Connection, meta: MetaManager) -> int:
    """Populate ``chunk_links`` from pre-RFC ``shared-from=<uuid>`` tags.

    ``mem_agent_share`` historically encoded provenance as a
    ``shared-from=<source-uuid>`` audit tag on the destination chunk's
    ``tags`` array. This one-shot pass walks those rows once per database
    and inserts the equivalent ``chunk_links`` row so structured
    provenance (FK + cascade + index) is available without waiting for
    a re-share. Idempotent: completion is recorded in ``_memtomem_meta``
    and re-runs are no-ops.

    Sources whose UUID no longer resolves (already deleted) are stored
    with ``source_id=NULL`` — same end-state as a post-RFC share whose
    source was later deleted (``ON DELETE SET NULL``).

    Returns the number of rows inserted on this call (0 once recorded).
    """
    if meta.get_meta(_CHUNK_LINKS_BACKFILL_KEY) == "done":
        return 0

    rows = db.execute(
        "SELECT id, namespace, tags FROM chunks WHERE tags LIKE ?",
        (f"%{_SHARED_FROM_TAG_PREFIX}%",),
    ).fetchall()

    inserted = 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for target_id, namespace, tags_json in rows:
        try:
            tags = json.loads(tags_json) if tags_json else []
        except (ValueError, TypeError):
            continue
        if not isinstance(tags, list):
            continue
        source_uuid: str | None = None
        for tag in tags:
            if not isinstance(tag, str) or not tag.startswith(_SHARED_FROM_TAG_PREFIX):
                continue
            value = tag[len(_SHARED_FROM_TAG_PREFIX) :].strip()
            if value:
                source_uuid = value
                break
        if source_uuid is None:
            continue

        src_exists = db.execute("SELECT 1 FROM chunks WHERE id = ?", (source_uuid,)).fetchone()
        source_id_to_store = source_uuid if src_exists else None

        cursor = db.execute(
            "INSERT OR IGNORE INTO chunk_links "
            "(source_id, target_id, link_type, namespace_target, created_at) "
            "VALUES (?, ?, 'shared', ?, ?)",
            (source_id_to_store, target_id, namespace, now),
        )
        if cursor.rowcount > 0:
            inserted += 1

    meta.set_meta(_CHUNK_LINKS_BACKFILL_KEY, "done")
    return inserted


def _configured_summary_namespaces(db: sqlite3.Connection) -> set[str]:
    """Namespaces a consolidation policy may have written summaries under.

    The built-in default plus whatever every ``auto_consolidate`` policy row
    configures, so the one-shot ``origin`` back-fill can apply the namespace
    conjunct the predicate it replaces used without a config object. Rows with
    unreadable config contribute nothing — this only ever narrows what the
    back-fill will adopt.
    """
    namespaces = {_DEFAULT_SUMMARY_NAMESPACE}
    try:
        rows = db.execute(
            "SELECT config FROM memory_policies WHERE policy_type = 'auto_consolidate'"
        ).fetchall()
    except sqlite3.OperationalError:
        # Table not created yet (a caller running an older setup order).
        return namespaces
    for (config_json,) in rows:
        try:
            config = json.loads(config_json) if config_json else {}
        except (ValueError, TypeError):
            continue
        if isinstance(config, dict):
            value = config.get("summary_namespace")
            if isinstance(value, str) and value:
                namespaces.add(value)
    return namespaces


def _backfill_summary_origin(db: sqlite3.Connection, meta: MetaManager) -> int:
    """Adopt pre-#2161 consolidation summaries into the ``origin`` column.

    Ownership over the virtual summary path used to be inferred from a
    namespace + tag combination, which a user's own chunk can reproduce — the
    hole #2161 closes by stamping ``origin`` at write time. Every summary
    written before the column existed lacks that stamp, and treating them all
    as foreign would fail the first regeneration closed in every existing
    store, so this one-shot pass adopts the rows that carry the full shape
    ``_make_summary_chunk`` has always written — the ``.consolidated.md`` path
    suffix, all three legacy tags, and the single heading entry
    ``Consolidated: <name>`` derived from the row's own path — *and* are the
    target of a ``consolidated_into`` edge.

    That last requirement is what keeps the adoption from being another
    inference. Every part of the shape is metadata a user can type; the edge is
    written by ``link_consolidation_relations`` from the ids of the chunks that
    were summarised. It is not unforgeable — ``mem_link`` takes an arbitrary
    ``relation_type`` — so it is one conjunct among several rather than the
    proof the ``origin`` column itself is; what it rules out is the ordinary
    lookalike, a note that merely reads like a summary.

    The namespace is required too, so this pass can never reach a row the old
    predicate would have spared. It is configurable, and ``create_tables`` has
    no config object — but the value is recorded where the policy that used it
    lives, so the accepted set is the built-in default plus whatever every
    ``auto_consolidate`` row in ``memory_policies`` names. A store whose policy
    row is gone keeps only the default; a summary written under some other
    namespace then stays foreign, which fails its next consolidation closed
    rather than deleting anything.

    The ``Source hash:`` line is not required: callers driving
    ``apply_consolidation`` directly may write summaries without one, and
    excluding those would strand their groups permanently.

    A summary whose edges never landed — the partial write #2158 fixed — is
    left foreign. That fails its source's next consolidation closed rather than
    deleting anything, and is recoverable by removing the orphaned summary.

    What remains, deliberately: a chunk that reproduces *all* of this — the
    path, the tags, the derived heading, an edge, and the summary namespace —
    is adopted, and no evidence available at migration time separates it from a
    real summary. That set is a strict subset of what the predicate being
    removed already deleted (namespace + tags, with no heading or edge asked
    for), so the transition never widens the exposure it inherits; it only
    ends it going forward, where ``origin`` is written by the one writer that
    can. Adopting nothing instead would fail the first regeneration closed in
    every existing store, and the receipts that would prove ownership
    (``maintenance_runs``) only exist since #2132.

    Idempotent: completion is recorded in ``_memtomem_meta`` and re-runs are
    no-ops. Returns the number of rows stamped on this call (0 once recorded).
    """
    if meta.get_meta(_ORIGIN_BACKFILL_KEY) == "done":
        return 0

    namespaces = _configured_summary_namespaces(db)
    rows = db.execute(
        "SELECT id, source_file, tags, heading_hierarchy, namespace FROM chunks "
        "WHERE origin IS NULL AND source_file LIKE ? "
        "AND EXISTS (SELECT 1 FROM chunk_relations r WHERE r.target_id = chunks.id "
        "AND r.relation_type = 'consolidated_into')",
        (f"%{_CONSOLIDATED_SUFFIX}",),
    ).fetchall()

    stamped = 0
    for chunk_id, source_file, tags_json, heading_json, namespace in rows:
        if namespace not in namespaces:
            continue
        if not isinstance(source_file, str) or not source_file.endswith(_CONSOLIDATED_SUFFIX):
            continue
        try:
            tags = json.loads(tags_json) if tags_json else []
            headings = json.loads(heading_json) if heading_json else []
        except (ValueError, TypeError):
            continue
        if not isinstance(tags, list) or not isinstance(headings, list):
            continue
        if not _LEGACY_SUMMARY_TAGS.issubset({t for t in tags if isinstance(t, str)}):
            continue
        # The stored path may use either separator (a store can travel between
        # platforms), so split on both rather than going through Path.
        base = source_file.replace("\\", "/").rsplit("/", 1)[-1]
        source_name = base[: -len(_CONSOLIDATED_SUFFIX)]
        if headings != [f"{_LEGACY_SUMMARY_HEADING_PREFIX}{source_name}"]:
            continue
        db.execute(
            "UPDATE chunks SET origin = ? WHERE id = ?",
            (ORIGIN_CONSOLIDATION_POLICY, chunk_id),
        )
        stamped += 1

    meta.set_meta(_ORIGIN_BACKFILL_KEY, "done")
    return stamped


def _decode_unicode_escaped(text: str) -> str:
    """Decode literal ``\\uXXXX`` escape text, composing surrogate pairs.

    Replacing each ``\\uXXXX`` token independently yields *lone* surrogate
    code points for non-BMP characters (an emoji is two escapes, e.g.
    ``\\ud83d\\ude00``). A UTF-16 ``surrogatepass`` round-trip recombines an
    adjacent high+low pair back into the real code point so the result is a
    str that SQLite can store. Strings with no escapes return unchanged.
    """
    decoded = _UNICODE_ESCAPE_RE.sub(lambda m: chr(int(m.group(0)[2:], 16)), text)
    if decoded == text:
        return text
    try:
        return decoded.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError:
        # Lone/un-pairable surrogate — hand back the per-escape decode; the
        # caller test-encodes before writing and skips anything un-encodable.
        return decoded


def _repair_unicode_escaped_tags(db: sqlite3.Connection, meta: MetaManager) -> int:
    """Decode literal ``\\uXXXX`` escapes left in chunk tags by older ingest.

    Tags written before the ``memory_writer`` ``ensure_ascii=False`` fix were
    serialized as their JSON escape *text* (e.g. ``\\ucee4\\ub9ac...``) and the
    markdown parser split the array by hand without JSON-decoding, so the
    literal escape survived into ``ChunkMetadata.tags`` and the DB. This pass
    walks the affected rows once, decodes the escapes to their characters,
    de-duplicates (preserving order), and rewrites the row. It is idempotent —
    completion is recorded in ``_memtomem_meta`` and clean tags (already
    Hangul) carry no escape text, so re-runs are no-ops.

    A row whose decoded tags cannot be UTF-8 encoded (un-pairable surrogate
    junk) is left untouched rather than crash startup.

    Returns the number of rows rewritten on this call (0 once recorded).
    """
    if meta.get_meta(_TAGS_UNICODE_REPAIR_KEY) == "done":
        return 0

    # ``ensure_ascii`` serialization means every non-ASCII tag's column text
    # contains ``\u`` — clean *and* broken alike — so the LIKE is only a cheap
    # pre-filter; the json.loads round-trip below is what tells them apart.
    rows = db.execute("SELECT id, tags FROM chunks WHERE tags LIKE '%\\u%'").fetchall()

    repaired = 0
    for chunk_id, tags_json in rows:
        if not tags_json:
            continue
        try:
            tags = json.loads(tags_json)
        except (ValueError, TypeError):
            continue
        if not isinstance(tags, list):
            continue
        # Tags are contractually strings; a non-str element (e.g. a dict) is
        # malformed and un-hashable for the dedup below — leave such a row
        # untouched rather than crash startup.
        if not all(isinstance(tag, str) for tag in tags):
            continue
        seen: set[str] = set()
        new_tags: list[str] = []
        for tag in tags:
            decoded = _decode_unicode_escaped(tag)
            if decoded not in seen:
                seen.add(decoded)
                new_tags.append(decoded)
        if new_tags == tags:
            continue
        payload = json.dumps(new_tags, ensure_ascii=False)
        try:
            payload.encode("utf-8")
        except UnicodeEncodeError:
            # Un-encodable (lone surrogate) — skip rather than fail the write.
            continue
        db.execute("UPDATE chunks SET tags=? WHERE id=?", (payload, chunk_id))
        repaired += 1

    meta.set_meta(_TAGS_UNICODE_REPAIR_KEY, "done")
    return repaired


def _repair_non_utc_chunk_timestamps(db: sqlite3.Connection, meta: MetaManager) -> int:
    """Rewrite chunk timestamps stored in a non-canonical form as UTC (#2203).

    ``created_at`` / ``updated_at`` are compared lexically, so a stored value
    must be UTC in the exact shape ``utc_stamp`` renders. Rows written before
    the write-boundary fix could carry an imported bundle's offset
    (``...+09:00``), no offset at all (a naive bundle value), or the
    space-separated seconds shape SQLite's ``CURRENT_TIMESTAMP`` produced in
    the old scope-move UPDATE — each of which sorts by its printed digits and
    lands on the wrong side of correct bounds.

    This pass walks every row once and re-renders both columns through
    ``utc_stamp``; only rows whose rendering differs are updated, so the
    canonical form cannot drift from what the writer emits. There is
    deliberately no SQL pre-filter: a suffix test like ``LIKE '%+00:00'``
    would prove the suffix but not the canonical shape, permanently skipping
    e.g. a space-separated ``+00:00`` row once the marker is set.

    A naive value is read as UTC (matching ``utc_stamp``); the instant of an
    offset-aware value is preserved, not restamped. The two columns are parsed
    independently, so one unparsable value does not deny its sibling the
    repair — the marker is set either way, and a row skipped here would never
    be revisited. Scope: the ``chunks`` timestamp columns only —
    ``last_accessed_at`` is always stamped internally in UTC, and bad pre-fix
    ``query_history`` rows are ephemeral and age out under retention.

    Rows are walked in rowid batches rather than materialized at once: this
    runs at startup with no pre-filter to narrow it, so a large store would
    otherwise pull every id and both timestamps into memory before the first
    write.

    **Concurrency**: the scan and its rewrites take ``BEGIN IMMEDIATE`` and
    re-check the marker under the lock, mirroring
    ``_migrate_entity_uniqueness``. Two repairs racing would converge — they
    compute the same canonical value — but the read-then-write window is also
    open to an ordinary writer on another process, whose fresh ``updated_at``
    would be overwritten by this pass's canonicalized *snapshot* of the old
    one. Every production path reaches this with no transaction open, so that
    is the path that serializes.

    The ``in_transaction`` branch exists only so a caller that wrapped
    ``create_tables`` itself does not get "cannot start a transaction within a
    transaction". It does **not** compose into that caller's transaction the
    way a storage mixin does: ``create_tables`` ends with an unconditional
    ``db.commit()``, so a wrapping transaction is committed on the way out
    whatever this pass does, and rows written here are not revertible by the
    caller's rollback. Borrowing also inherits the caller's isolation, so a
    caller opening a *deferred* transaction is not serialized against a
    concurrent startup by the under-lock re-check alone.

    **No SCHEMA_VERSION bump**: additive and idempotent. The residual is that
    an older binary can still write a non-canonical row after this ran, and
    the marker keeps a newer binary from re-scanning; that is the same
    envelope the ``chunks``-tags repair accepted, and the fence exists to stop
    an older binary corrupting a newer store — refusing to open the database
    outright is the heavier failure of the two (see
    ``_migrate_entity_uniqueness``).

    Returns the number of rows rewritten on this call (0 once recorded).
    """
    # Cheap fast-path so already-repaired DBs don't take the lock.
    if meta.get_meta(_CHUNK_TS_UTC_REPAIR_KEY) == "done":
        return 0

    owns_txn = not db.in_transaction
    if owns_txn:
        db.execute("BEGIN IMMEDIATE")
    try:
        # Re-check under the lock: another startup may have completed the
        # repair between the fast-path read and the lock acquisition.
        if meta.get_meta(_CHUNK_TS_UTC_REPAIR_KEY) == "done":
            if owns_txn:
                db.execute("COMMIT")
            return 0

        repaired = 0
        after = 0
        while True:
            rows = db.execute(
                "SELECT rowid, id, created_at, updated_at FROM chunks "
                "WHERE rowid > ? ORDER BY rowid LIMIT ?",
                (after, _TS_REPAIR_BATCH),
            ).fetchall()
            if not rows:
                break
            after = rows[-1][0]
            for _rowid, chunk_id, created_at, updated_at in rows:
                new_created = _canonical_utc_or_none(created_at)
                new_updated = _canonical_utc_or_none(updated_at)
                if new_created is None and new_updated is None:
                    continue
                db.execute(
                    "UPDATE chunks SET created_at=?, updated_at=? WHERE id=?",
                    (new_created or created_at, new_updated or updated_at, chunk_id),
                )
                repaired += 1

        # Written inline rather than through ``meta.set_meta``, which commits:
        # the marker has to land in the same transaction as the rewrites, or a
        # crash between them would record the repair as done with rows still
        # unrepaired and no second chance to reach them.
        db.execute(
            "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
            (_CHUNK_TS_UTC_REPAIR_KEY, "done"),
        )
        if owns_txn:
            db.execute("COMMIT")
        return repaired
    except Exception:
        if owns_txn:
            db.rollback()
        raise


def _rewrite_fts_source_text(db: sqlite3.Connection, meta: MetaManager) -> int:
    """Rewrite each ``chunks_fts.source_file`` as ``fts_source_text`` of its chunk (#3208).

    Before #3208 the column held the chunk's full path, so every word of a
    memory dir's path, and the extension, was a fallback term shared by every
    chunk under it. Writers now store the file's name without its suffix; this
    pass brings rows written before that to the same form, once.

    The value is derived from ``chunks.source_file`` through the join, never
    from the FTS value already there: ``fts_source_text`` is not idempotent on
    multi-dot names (``archive.tar.md`` → ``archive.tar`` → ``archive``), so a
    pass that fed on its own output would strip one suffix per run. Only the
    ``source_file`` column is written; content keeps its tokenization, so this
    is cheaper than ``rebuild_fts`` and does not depend on the tokenizer.

    **Concurrency**: ``BEGIN IMMEDIATE`` keeps a writer on another process
    from moving or reindexing a file between this pass's read and its write,
    and the marker is written in the same transaction as the rewrites, so a
    crash leaves either nothing or everything recorded. Unlike
    ``_repair_non_utc_chunk_timestamps`` there is no re-check of the marker
    under the lock: every value is recomputed from ``chunks``, so a second
    startup that passed the fast path while the first one ran repeats the
    scan and writes nothing. The ``in_transaction`` branch carries the caveats
    that function's docstring gives for a caller that wrapped
    ``create_tables``.

    **No SCHEMA_VERSION bump**, on the same reasoning as that repair. The
    residual: an older binary that writes or moves a file after this ran puts
    the full path back for that file's rows, which then behave as they did
    before #3208 until a forced reindex (``mm index --force``) or
    ``rebuild_fts`` writes them again. An ordinary reindex skips unchanged
    chunks, so it does not.

    Returns the number of FTS rows rewritten on this call (0 once recorded).
    """
    if meta.get_meta(_FTS_SOURCE_TEXT_KEY) == "done":
        return 0

    owns_txn = not db.in_transaction
    if owns_txn:
        db.execute("BEGIN IMMEDIATE")
    try:
        rewritten = 0
        after = 0
        while True:
            rows = db.execute(
                "SELECT f.rowid, c.source_file, f.source_file "
                "FROM chunks_fts f JOIN chunks c ON c.rowid = f.rowid "
                "WHERE f.rowid > ? ORDER BY f.rowid LIMIT ?",
                (after, _TS_REPAIR_BATCH),
            ).fetchall()
            if not rows:
                break
            after = rows[-1][0]
            changes = [
                (fts_source_text(source), rowid)
                for rowid, source, current in rows
                if fts_source_text(source) != current
            ]
            if changes:
                db.executemany("UPDATE chunks_fts SET source_file=? WHERE rowid=?", changes)
                rewritten += len(changes)

        # Inline rather than ``meta.set_meta``, which commits: see the
        # timestamp repair above for why the marker shares the transaction.
        db.execute(
            "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
            (_FTS_SOURCE_TEXT_KEY, "done"),
        )
        if owns_txn:
            db.execute("COMMIT")
        return rewritten
    except Exception:
        if owns_txn:
            db.rollback()
        raise


def _parse_fts_subtoken_cursor(raw: str | None) -> int:
    if raw and raw.startswith("cursor:"):
        try:
            return max(0, int(raw[len("cursor:") :]))
        except ValueError:
            return 0
    return 0


def _desired_fts_with_subtokens(
    current_fts: str | None,
    content: str | None,
    heading_json: str | None,
    retrieval_context: str | None,
    chunk_type: str | None,
) -> str:
    base_fts = current_fts or ""
    raw_body = content or ""
    if retrieval_context:
        raw_source = f"{retrieval_context}\n\n{raw_body}"
    elif heading_json:
        raw_source = raw_body
        try:
            headings = json.loads(heading_json)
            if (
                isinstance(headings, list)
                and headings
                and all(isinstance(h, str) for h in headings)
            ):
                raw_source = " > ".join(headings) + "\n\n" + raw_body
        except (ValueError, TypeError):
            pass
    else:
        raw_source = raw_body
    clean_raw_retrieval = (
        raw_source.replace("\ue000", " ").replace("\ue001", " ")
        if ("\ue000" in raw_source or "\ue001" in raw_source)
        else raw_source
    )
    # Computed for every chunk type: a note that an earlier build gave a tail
    # has to lose it, and only the tail it would have got identifies it.
    expected_tail = _SUBTOKEN_SEP.join(extract_camel_subtokens(clean_raw_retrieval))
    if expected_tail and _SUBTOKEN_SENTINEL in base_fts:
        candidate_head, candidate_tail = base_fts.rsplit(_SUBTOKEN_SENTINEL, 1)
        is_generated_tail = (
            candidate_tail == expected_tail
            and "\ue000" not in candidate_head
            and "\ue001" not in candidate_head
            and (
                _SUBTOKEN_SENTINEL not in raw_source
                or candidate_head == clean_raw_retrieval
                or len(candidate_head.split()) >= len(clean_raw_retrieval.split())
            )
        )
        raw_head = candidate_head if is_generated_tail else base_fts
    else:
        raw_head = base_fts
    head = raw_head.replace("\ue000", " ").replace("\ue001", " ")
    if not expected_tail or not indexes_name_parts(chunk_type):
        return head
    return f"{head}{_SUBTOKEN_SENTINEL}{expected_tail}"


def _rewrite_subtoken_batch(db: sqlite3.Connection, after: int) -> tuple[int, int, bool]:
    """Bring one batch of FTS rows past rowid *after* to the shared rule.

    Returns the last rowid read, the rows rewritten, and whether that was the end.
    """
    rows = db.execute(
        "SELECT f.rowid, f.content, c.content, c.heading_hierarchy, c.retrieval_context, "
        "c.chunk_type "
        "FROM chunks_fts f JOIN chunks c ON c.rowid = f.rowid "
        "WHERE f.rowid > ? ORDER BY f.rowid LIMIT ?",
        (after, _FTS_SUBTOKEN_BATCH),
    ).fetchall()
    changes = [
        (desired, rowid)
        for rowid, current_fts, c_content, c_heading, c_ctx, c_type in rows
        if (
            desired := _desired_fts_with_subtokens(current_fts, c_content, c_heading, c_ctx, c_type)
        )
        != current_fts
    ]
    if changes:
        db.executemany("UPDATE chunks_fts SET content = ? WHERE rowid = ?", changes)
    return (rows[-1][0] if rows else after), len(changes), len(rows) < _FTS_SUBTOKEN_BATCH


def _complete_code_search_columns(db: sqlite3.Connection) -> None:
    """Check every row once more, in the transaction that moves the stamp to 4.

    The passes before this one commit as they go. Until the stamp moves, a
    process of an earlier release can still write a row without a stem key or a
    tail behind them, also after ``done`` was recorded, and nothing looks for
    such a row afterwards. Under the write lock no writer can: this reads all
    rows and writes only the ones that differ, few after the earlier passes.
    """
    _backfill_source_stem_cf(db)
    after, done = 0, False
    while not done:
        after, _changed, done = _rewrite_subtoken_batch(db, after)


def _rewrite_fts_subtokens(db: sqlite3.Connection, meta: MetaManager) -> int:
    """Append camelCase/PascalCase/ACRONYMCase subtoken tails to the rows of code chunks.

    Which rows those are is ``fts_tokenizer.indexes_name_parts``, the rule the
    other writers of ``chunks_fts.content`` use.

    Tokenizer-independent: preserves each row's existing ``chunks_fts.content``
    prefix (``head``) verbatim — never calling ``tokenize_for_fts`` or
    ``kiwipiepy`` — so a Korean database built with ``kiwipiepy`` keeps 100% of
    its morphological tokens even when first opened by a process without the
    ``korean`` extra or configured with ``unicode61``. Subtokens are computed by
    pure regex from ``chunks.(content, heading_hierarchy, retrieval_context)``,
    so the tail is the one ``tokenize_for_fts`` appends when the row is next
    written or rebuilt. The prefix stays as its writer tokenized it, with only
    a literal U+E000 or U+E001 in it replaced by a space, which is why this
    pass does not touch the record of the tokenizers that wrote the index
    (``fts_tokenizer_record``).

    Runs in resumable ``_FTS_SUBTOKEN_BATCH``-row ``BEGIN IMMEDIATE`` batches
    recording ``cursor:<rowid>`` until ``done`` when called outside an existing
    transaction, keeping per-batch write-lock hold times well below SQLite's
    busy timeout on large stores.

    This pass does the bulk of the work in short transactions and is not the
    last word: ``_complete_code_search_columns`` checks every row again when the
    stamp moves to 4. After that a binary that would write such rows can no
    longer open the store.
    """
    state = meta.get_meta(_FTS_SUBTOKENS_KEY)
    if state == "done":
        return 0

    in_caller_txn = db.in_transaction
    rewritten = 0
    after = _parse_fts_subtoken_cursor(state)
    while True:
        if not in_caller_txn:
            db.execute("BEGIN IMMEDIATE")
        try:
            live_row = db.execute(
                "SELECT value FROM _memtomem_meta WHERE key = ?",
                (_FTS_SUBTOKENS_KEY,),
            ).fetchone()
            live_val = str(live_row[0]) if live_row and live_row[0] is not None else None
            if live_val == "done":
                if not in_caller_txn:
                    db.execute("COMMIT")
                return rewritten
            after = max(after, _parse_fts_subtoken_cursor(live_val))
            after, changed, done = _rewrite_subtoken_batch(db, after)
            rewritten += changed
            db.execute(
                "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
                (_FTS_SUBTOKENS_KEY, "done" if done else f"cursor:{after}"),
            )
            if not in_caller_txn:
                db.execute("COMMIT")
            if done:
                return rewritten
        except Exception:
            if not in_caller_txn:
                db.rollback()
            raise


def _backfill_source_stem_cf(db: sqlite3.Connection) -> int:
    """Populate ``chunks.source_stem_cf`` for any rows still holding ``NULL``.

    Queries ``WHERE source_stem_cf IS NULL`` after ``idx_chunks_source_stem_cf``
    exists, so already-populated stores finish in a single $O(\\log N)$ B-tree
    probe touching zero rows.
    """
    from memtomem.storage.sqlite_helpers import cited_source_stem_key

    missing_sources = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT source_file FROM chunks WHERE source_stem_cf IS NULL"
        ).fetchall()
        if row[0] is not None
    ]
    if not missing_sources:
        return 0
    in_caller_txn = db.in_transaction
    updated = 0
    for i in range(0, len(missing_sources), 500):
        batch = missing_sources[i : i + 500]
        if not in_caller_txn:
            db.execute("BEGIN IMMEDIATE")
        try:
            cur = db.executemany(
                "UPDATE chunks SET source_stem_cf = ? "
                "WHERE source_file = ? AND source_stem_cf IS NULL",
                [(cited_source_stem_key(sf), sf) for sf in batch],
            )
            updated += max(0, cur.rowcount)
            if not in_caller_txn:
                db.execute("COMMIT")
        except Exception:
            if not in_caller_txn:
                db.rollback()
            raise
    return updated


def _canonical_utc_or_none(value: str) -> str | None:
    """Return *value*'s canonical UTC rendering, or ``None`` to leave it be.

    ``None`` means "no rewrite": either the value is already canonical, or it
    cannot be rendered and must be left untouched rather than crash startup.

    ``OverflowError`` is one of those: a value at the very edge of the
    representable range parses fine and then overflows when shifted to UTC
    (``0001-01-01T00:00:00+01:00`` moves before ``datetime.min``). Uncaught,
    a single such row would fail every startup.
    """
    try:
        rendered = utc_stamp(datetime.fromisoformat(value))
    except (ValueError, TypeError, OverflowError):
        return None
    return None if rendered == value else rendered


def _migrate_chunks_uniqueness(db: sqlite3.Connection, *, has_vec_table: bool) -> None:
    """One-time cleanup + UNIQUE constraint for ``chunks`` (#691).

    Multi-process indexing (``mm web`` watcher + ``mm`` CLI / MCP) on a
    shared SQLite DB used to insert duplicate rows that shared
    ``(namespace, source_file, content_hash, start_line)`` but differed
    only in ``id``. Each process holds its own ``asyncio.Lock`` and there
    was no storage-layer guard, so both ``INSERT`` calls succeeded with
    fresh UUIDs. The differ then reused only one of the IDs per
    re-indexing round, leaving the others as silent ghosts.

    Migration steps, gated on ``idx_chunks_unique_content`` so subsequent
    startups are a no-op:

    1. Group rows by ``(namespace, source_file, content_hash, start_line)``.
    2. Within each group, keep the row with the most accumulated
       personalization (``access_count + use_count``) — tie-break by oldest
       ``created_at``, then by ``id`` — and mark the rest for deletion.
    3. Delete the loser rowids from ``chunks_fts`` and ``chunks_vec``
       (the latter only when present), then from ``chunks``.
    4. Create the UNIQUE INDEX. Once present, future
       ``INSERT OR IGNORE`` calls in ``upsert_chunks`` silently drop
       race-loser rows at the storage layer.

    **Concurrent-startup safety**: the same multi-process scenario that
    caused #691 in the first place applies to the migration too — two
    processes booting simultaneously could each see ``already_migrated=False``
    on the cheap fast-path. We therefore wrap the migration body in
    ``BEGIN IMMEDIATE`` / ``COMMIT`` (acquires SQLite's RESERVED lock so
    the second process blocks until the first commits) and re-check the
    index existence inside the transaction. The deletes themselves are
    idempotent against missing rowids, so even an interrupted run on a
    fresh process restart converges.

    **SQLite version requirement**: the keeper-selection query uses
    ``ROW_NUMBER()`` which needs SQLite ≥ 3.25 (2018-09). Python 3.12's
    bundled ``sqlite3`` is well past that floor on every supported OS.
    """
    # Cheap fast-path so already-migrated DBs don't take the lock.
    if (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_chunks_unique_content'"
        ).fetchone()
        is not None
    ):
        return

    owns_txn = not db.in_transaction
    if owns_txn:
        db.execute("BEGIN IMMEDIATE")
    try:
        # Re-check inside the transaction in case another startup beat us
        # to the index between our fast-path check and the lock acquisition.
        if (
            db.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='index' AND name='idx_chunks_unique_content'"
            ).fetchone()
            is not None
        ):
            if owns_txn:
                db.execute("COMMIT")
            return

        # Collect rowids of duplicate losers in one pass. ``ROW_NUMBER()``
        # over the partition picks the keeper (rn=1) by usage then age then
        # id; rn>1 are ghosts. Returns ``[]`` on a clean DB so the rest of
        # the migration is a single ``CREATE UNIQUE INDEX``.
        loser_rowids = [
            row[0]
            for row in db.execute(
                """
                SELECT rowid FROM (
                    SELECT rowid, ROW_NUMBER() OVER (
                        PARTITION BY namespace, source_file, content_hash, start_line
                        ORDER BY (access_count + use_count) DESC,
                                 created_at ASC,
                                 id ASC
                    ) AS rn
                    FROM chunks
                )
                WHERE rn > 1
                """
            ).fetchall()
        ]

        if loser_rowids:
            group_count = db.execute(
                "SELECT COUNT(*) FROM ("
                "SELECT 1 FROM chunks "
                "GROUP BY namespace, source_file, content_hash, start_line "
                "HAVING COUNT(*) > 1"
                ")"
            ).fetchone()[0]
            # Chunked deletes keep the parameter list under SQLite's 999-host
            # limit on older builds. Sidecars first so an interrupted run
            # never leaves an FTS/vec entry pointing at a non-existent
            # ``chunks.rowid``.
            chunk_size = 500
            for i in range(0, len(loser_rowids), chunk_size):
                batch = loser_rowids[i : i + chunk_size]
                placeholders = ",".join("?" * len(batch))
                db.execute(f"DELETE FROM chunks_fts WHERE rowid IN ({placeholders})", batch)
                if has_vec_table:
                    db.execute(f"DELETE FROM chunks_vec WHERE rowid IN ({placeholders})", batch)
                db.execute(f"DELETE FROM chunks WHERE rowid IN ({placeholders})", batch)
            logger.info(
                "Cleaned up %d duplicate chunk row(s) across %d group(s) before "
                "adding UNIQUE(namespace, source_file, content_hash, start_line) — see #691",
                len(loser_rowids),
                group_count,
            )

        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_chunks_unique_content "
            "ON chunks(namespace, source_file, content_hash, start_line)"
        )
        if owns_txn:
            db.execute("COMMIT")
    except Exception:
        if owns_txn:
            db.execute("ROLLBACK")
        raise


def _migrate_entity_uniqueness(db: sqlite3.Connection) -> None:
    """One-time dedup + UNIQUE constraint for ``chunk_entities`` (#2145).

    The table shipped with three non-unique indexes, so the same mention could
    be stored twice for one chunk. Two paths produced that: a namespace merge
    remapping ``chunk_id`` with ``UPDATE OR IGNORE`` (no constraint meant no
    collapse, see ``sqlite_namespace._remap_chunk_references``), and any writer
    inserting a value that differs only in case from one already stored — which
    the Stage-7b boost then matches ``COLLATE NOCASE`` anyway, and which
    ``get_entity_type_counts``' ``COUNT(*)`` reads one too many of. Automatic
    index-time extraction makes both more likely, not less.

    Steps, gated on ``idx_entities_unique`` so later startups are a no-op:

    1. Group rows by ``(chunk_id, entity_type, entity_value COLLATE NOCASE)``.
    2. Keep the highest-confidence row per group — tie-break by lowest ``id``,
       i.e. the earliest write — and delete the rest. ``chunk_entities`` has no
       sidecar tables, so the delete is a single statement per batch.
    3. Create the UNIQUE INDEX. ``upsert_entities`` writes with an
       ``ON CONFLICT`` clause naming it from here on, so a case-variant
       duplicate inside one extraction is dropped at the storage layer instead
       of raising.

    Matching ``get_matching_entities``, the index folds ``entity_value``
    ``COLLATE NOCASE`` (ASCII-only, as SQLite's built-in NOCASE is): "Python"
    and "python" on one chunk are one mention, which is what the boost already
    believed.

    **Concurrent-startup safety**: mirrors ``_migrate_chunks_uniqueness`` —
    ``BEGIN IMMEDIATE`` plus a re-check of the index inside the transaction, so
    two processes booting together cannot both run the dedup. Every production
    path reaches this with no transaction open, so that is the path that
    serializes. The ``in_transaction`` branch is defensive — a caller that
    wrapped ``create_tables`` itself would otherwise get "cannot start a
    transaction within a transaction" — and composes into whatever the caller
    began, the same rule the storage mixins follow; it inherits the caller's
    isolation, so a caller opening a *deferred* transaction would not be
    serialized against a concurrent migration by this re-check alone.

    **No SCHEMA_VERSION bump**: additive, on the same risk reasoning as #1801
    (an index rebuilt in place under the fence, no bump). #691 is the shape
    precedent — a UNIQUE index on ``chunks`` plus a conflict clause in
    ``upsert_chunks`` — but it landed before the fence existed, so it says
    nothing about bumping. The residual is
    real but narrow, and worth stating rather than overclaiming: an older binary
    can still open and use this DB, but its ``upsert_entities`` inserts without
    a conflict clause, so an *LLM* scan on that binary raises
    ``IntegrityError`` if the model emits the same value twice in one chunk
    (``_parse_entity_response`` does not dedupe; the regex extractor does). The
    fence exists to stop an older binary corrupting a newer store, and refusing
    to open the database outright is the heavier failure of the two.

    **SQLite version requirement**: ``ROW_NUMBER()`` needs SQLite ≥ 3.25
    (2018-09), well below Python 3.12's bundled floor.
    """
    if (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_entities_unique'"
        ).fetchone()
        is not None
    ):
        return

    owns_txn = not db.in_transaction
    if owns_txn:
        db.execute("BEGIN IMMEDIATE")
    try:
        # Re-check inside the transaction in case another startup beat us to
        # the index between the fast-path check and the lock acquisition.
        if (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_entities_unique'"
            ).fetchone()
            is not None
        ):
            if owns_txn:
                db.execute("COMMIT")
            return

        loser_rowids = [
            row[0]
            for row in db.execute(
                """
                SELECT rowid FROM (
                    SELECT rowid, ROW_NUMBER() OVER (
                        PARTITION BY chunk_id, entity_type, entity_value COLLATE NOCASE
                        ORDER BY confidence DESC, id ASC
                    ) AS rn
                    FROM chunk_entities
                )
                WHERE rn > 1
                """
            ).fetchall()
        ]

        if loser_rowids:
            # Chunked deletes keep the parameter list under SQLite's 999-host
            # limit on older builds.
            batch_size = 500
            for i in range(0, len(loser_rowids), batch_size):
                batch = loser_rowids[i : i + batch_size]
                placeholders = ",".join("?" * len(batch))
                db.execute(f"DELETE FROM chunk_entities WHERE rowid IN ({placeholders})", batch)
            logger.info(
                "Cleaned up %d duplicate entity row(s) before adding "
                "UNIQUE(chunk_id, entity_type, entity_value COLLATE NOCASE) — see #2145",
                len(loser_rowids),
            )

        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_entities_unique "
            "ON chunk_entities(chunk_id, entity_type, entity_value COLLATE NOCASE)"
        )
        if owns_txn:
            db.execute("COMMIT")
    except Exception:
        if owns_txn:
            db.execute("ROLLBACK")
        raise
