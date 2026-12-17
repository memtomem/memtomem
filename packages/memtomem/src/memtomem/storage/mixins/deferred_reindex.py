"""Edits the file watcher could not index yet, kept across a restart (#4047)."""

from __future__ import annotations

import secrets
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path


class DeferredReindexMixin:
    """Mixin providing the watcher's deferred edits. Requires self._get_db()
    and self._lease_read_db().

    ``path`` is the path the file event named, not a stored source key: a retry
    has to see the same leaf the event did, link or not. A row says nothing
    about visibility; the source stays searchable as it was last indexed.
    """

    async def defer_reindexes(self, paths: Iterable[Path]) -> str:
        """Record *paths* for a retry after a restart; return this call's token.

        Recording a path again replaces its token, so a clear prepared before
        this call no longer matches the row. A path SQLite cannot store as text
        (undecodable bytes in its name) is left out.
        """
        token = secrets.token_hex(16)
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        rows = [(text, token, now) for path in paths if _is_encodable(text := str(path))]
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            db.executemany(
                "INSERT INTO deferred_reindexes (path, token, deferred_at) VALUES (?, ?, ?) "
                "ON CONFLICT(path) DO UPDATE SET "
                "token=excluded.token, deferred_at=excluded.deferred_at",
                rows,
            )
            self._commit_if_standalone(db)
        return token

    async def get_deferred_reindexes(self) -> list[tuple[Path, str]]:
        """The recorded paths with their tokens, oldest first.

        Read from the pool, like the pending source checks: a watcher reads this
        once per start, and must not lose its turn to a busy writer.
        """
        async with self._lease_read_db() as db:
            return [
                (Path(path), token)
                for path, token in db.execute(
                    "SELECT path, token FROM deferred_reindexes ORDER BY deferred_at, path"
                )
            ]

    async def clear_deferred_reindexes(self, settled: Iterable[tuple[Path, str]]) -> None:
        """Delete each path's row if it still carries the given token.

        Another watcher on this store, or a later edit, may have recorded the
        path again since the token was read; that row stays.
        """
        rows = [(text, token) for path, token in settled if _is_encodable(text := str(path))]
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            db.executemany("DELETE FROM deferred_reindexes WHERE path=? AND token=?", rows)
            self._commit_if_standalone(db)


def _is_encodable(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
