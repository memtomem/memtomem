"""A store opened for reading only, for commands that promise to write nothing.

``SqliteBackend.initialize`` creates the file and its directory, migrates the
schema and runs startup backfills. This opens an existing store with ``mode=ro``
and ``query_only`` and does none of that, so the backend's own read methods can
be reused by a report.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from memtomem.config import StorageConfig
from memtomem.errors import StorageError
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import (
    match_source_filter_value,
    source_namespaces_admit_sql,
    sqlite_file_uri,
)
from memtomem.storage.sqlite_schema import (
    CHUNK_COLUMNS_WITHOUT_BUMP,
    CHUNK_INDEXES_SEARCH_NAMES,
    SCHEMA_VERSION,
    read_schema_version,
)

_NOT_UPGRADED = (
    "The memory store was written by an older memtomem and has not been "
    "upgraded yet. Run 'mm status' once to upgrade it."
)


class _ReadOnlyBackend(SqliteBackend):
    async def initialize(self) -> None:
        path = Path(self._config.sqlite_path).expanduser().absolute()
        if not path.is_file():
            raise StorageError("There is no memory store yet. Run 'mm init' or 'mm index' first.")
        db = sqlite3.connect(sqlite_file_uri(path.resolve(), mode="ro"), uri=True, timeout=10)
        try:
            db.execute("PRAGMA query_only=ON")
            db.create_function(
                "memtomem_source_match", 2, match_source_filter_value, deterministic=True
            )
            db.create_function(
                "memtomem_list_admit", 3, source_namespaces_admit_sql, deterministic=True
            )
            # A newer stamp is refused by ``_get_db`` on the first read.
            stamp = read_schema_version(db) or 0
            if stamp < SCHEMA_VERSION:
                raise StorageError(_NOT_UPGRADED)
            self._chunk_column_positions = {
                column[1]: column[0] for column in db.execute("PRAGMA table_info(chunks)")
            }
            # The stamp does not move for these, so it cannot answer for them.
            # Only at this release's own stamp: what a newer one keeps is its
            # business, and ``_get_db`` refuses it.
            if stamp == SCHEMA_VERSION:
                indexes = {
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='chunks'"
                    )
                }
                if not (
                    self._chunk_column_positions.keys() >= set(CHUNK_COLUMNS_WITHOUT_BUMP)
                    and indexes >= set(CHUNK_INDEXES_SEARCH_NAMES)
                ):
                    raise StorageError(_NOT_UPGRADED)
        except BaseException:
            db.close()
            raise
        self._db = db
        self._opened_path = path

    async def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None


@asynccontextmanager
async def open_store_read_only(config: StorageConfig) -> AsyncIterator[SqliteBackend]:
    """The configured store, for reads. Raises ``StorageError`` if it cannot be read as it is."""
    backend = _ReadOnlyBackend(config)
    await backend.initialize()
    try:
        yield backend
    finally:
        await backend.close()
