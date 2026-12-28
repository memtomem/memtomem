"""Which tokenizers wrote the rows of the keyword index (#3404).

Every backend tokenizes with its own ``search.tokenizer``, so two processes
configured differently put two kinds of rows into one index, and keyword search
in each misses the other's. The store therefore records the tokenizers that have
written to the index since it was last empty or rebuilt.

It is a set, not the tokenizer of the last rebuild: after a rebuild another
process can add rows of its own kind, and only that process knows it did.

The two writers of ``chunks_fts.content`` keep the record, in the transaction
that writes the rows: ``SqliteBackend.upsert_chunks`` and ``rebuild_fts``.
Statements that delete rows do not touch it. The next write into an empty index
starts it again instead, which is why :func:`read_fts_tokenizers` answers
"unknown" for an empty index whatever the row says.

A release from before the record does not maintain it, so the record can be wrong
after such a release wrote or rebuilt, until a rebuild on a current one.
"""

from __future__ import annotations

import sqlite3

from memtomem.storage.fts_tokenizer import TOKENIZERS

_KEY = "fts_tokenizers"


def fts_index_is_empty(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM chunks_fts LIMIT 1").fetchone() is None


def _recorded(db: sqlite3.Connection) -> frozenset[str] | None:
    """The stored set, or ``None`` when there is none or it is not one we write."""
    row = db.execute("SELECT value FROM _memtomem_meta WHERE key = ?", (_KEY,)).fetchone()
    if row is None:
        return None
    names = frozenset(str(row[0]).split(","))
    return names if names <= frozenset(TOKENIZERS) else None


def read_fts_tokenizers(db: sqlite3.Connection) -> frozenset[str] | None:
    """The tokenizers known to have written the index; ``None`` when unknown.

    Unknown covers an empty index, a store with rows from before the record, and
    a value this release does not recognise.
    """
    return None if fts_index_is_empty(db) else _recorded(db)


def replace_fts_tokenizers(db: sqlite3.Connection, tokenizer: str | None) -> None:
    """Record that the whole index is *tokenizer*'s; ``None`` for an index without rows."""
    if tokenizer is None:
        db.execute("DELETE FROM _memtomem_meta WHERE key = ?", (_KEY,))
    else:
        _store(db, frozenset({tokenizer}))


def note_fts_rows_written(db: sqlite3.Connection, tokenizer: str, *, index_was_empty: bool) -> None:
    """Record rows *tokenizer* wrote, in the caller's transaction; never commits.

    An unknown record of an index that already had rows stays unknown: this
    write says nothing about them.
    """
    recorded = _recorded(db)
    if index_was_empty:
        names = frozenset({tokenizer})
    elif recorded is None:
        return
    else:
        names = recorded | {tokenizer}
    if names != recorded:
        _store(db, names)


def _store(db: sqlite3.Connection, names: frozenset[str]) -> None:
    db.execute(
        "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
        (_KEY, ",".join(sorted(names))),
    )
