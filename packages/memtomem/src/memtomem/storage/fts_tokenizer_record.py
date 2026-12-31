"""Which tokenizers wrote the rows of the keyword index (#3404, #4602).

Every backend tokenizes with its own ``search.tokenizer``, so two processes
configured differently put two kinds of rows into one index, and keyword search
in each misses the other's. The store therefore records the tokenizers that have
written to the index since it was last empty or rebuilt.

It is a set, not the tokenizer of the last rebuild: after a rebuild another
process can add rows of its own kind, and only that process knows it did.

Each is named as :func:`~memtomem.storage.fts_tokenizer.tokenizer_identity` gives
it, so two minor versions of kiwipiepy are two tokenizers here.

The writers that tokenize ``chunks_fts.content`` keep the record, in the
transaction that writes the rows: ``SqliteBackend.upsert_chunks``,
``update_chunk_line_ranges`` for a chunk whose type changed, and
``rebuild_fts``. The one-time pass that appends the parts of ``camelCase`` names
(``sqlite_schema._rewrite_fts_subtokens``) keeps each row's tokenized text,
apart from the two reserved marker characters, and adds a tail no tokenizer
decides, so it leaves the record alone.
Statements that delete rows do not touch it. The next write into an empty index
starts it again instead, which is why :func:`read_fts_tokenizers` answers
"unknown" for an empty index whatever the row says.

A release from before the record does not maintain it, so the record can be wrong
after such a release wrote or rebuilt, until a rebuild on a current one.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Literal

_KEY = "fts_tokenizers"
_IDENTITY_RE = re.compile(r"unicode61|kiwipiepy(?: \d+\.\d+)?")


def fts_index_is_empty(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM chunks_fts LIMIT 1").fetchone() is None


def _parsed(value: object) -> frozenset[str] | None:
    """The set *value* holds, or ``None`` when it is not one we write."""
    names = frozenset(str(value).split(","))
    return names if all(_IDENTITY_RE.fullmatch(name) for name in names) else None


def _recorded(db: sqlite3.Connection) -> frozenset[str] | None:
    """The stored set, or ``None`` when there is none or it is not one we write."""
    row = db.execute("SELECT value FROM _memtomem_meta WHERE key = ?", (_KEY,)).fetchone()
    return None if row is None else _parsed(row[0])


def read_fts_tokenizers(db: sqlite3.Connection) -> frozenset[str] | None:
    """The tokenizers known to have written the index.

    The set is empty when the index has rows and there is no record, as in a store
    from before it. ``None`` stands for an empty index and for a value this
    release does not recognise: neither says anything.
    """
    # One statement, so that a rebuild by another process cannot fall between.
    has_rows, value = db.execute(
        "SELECT EXISTS(SELECT 1 FROM chunks_fts), (SELECT value FROM _memtomem_meta WHERE key = ?)",
        (_KEY,),
    ).fetchone()
    if not has_rows:
        return None
    return frozenset() if value is None else _parsed(value)


def compare_fts_tokenizers(
    recorded: frozenset[str] | None, identity: str
) -> Literal["quiet", "mismatch", "unrecorded"]:
    """What *recorded*, as read above, means for a process that tokenizes as *identity*.

    ``mismatch`` needs one recorded writer that surely differs. A kiwipiepy
    without a version, on either side, is no proof of that.
    """
    if recorded is None:
        return "quiet"
    if not recorded:
        return "unrecorded"
    name, _, version = identity.partition(" ")
    for writer in recorded:
        other, _, its_version = writer.partition(" ")
        if other != name or (version and its_version and its_version != version):
            return "mismatch"
    return "quiet"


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
