"""Working memory (scratchpad) storage methods."""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from memtomem.storage.base import WRITER_WAIT_S


class ScratchMixin:
    """Mixin providing scratchpad methods. Requires self._get_db()."""

    async def scratch_set(
        self,
        key: str,
        value: str,
        session_id: str | None = None,
        expires_at: str | None = None,
    ) -> None:
        db = self._get_db()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._rolls_back_if_standalone(db):
            db.execute(
                "INSERT OR REPLACE INTO working_memory (key, value, session_id, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                (key, value, session_id, now, expires_at),
            )
            self._commit_if_standalone(db)

    async def scratch_get(self, key: str) -> dict | None:
        # Writer reads in this mixin wait for another task's transaction
        # rather than being refused at once (#3182).
        db = await self._get_db_after_wait(wait=WRITER_WAIT_S)
        row = db.execute(
            "SELECT key, value, session_id, created_at, expires_at, promoted, claim_token "
            "FROM working_memory WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        return {
            "key": row[0],
            "value": row[1],
            "session_id": row[2],
            "created_at": row[3],
            "expires_at": row[4],
            "promoted": bool(row[5]),
            "claimed": row[6] is not None,
        }

    async def scratch_list(self, session_id: str | None = None) -> list[dict]:
        db = await self._get_db_after_wait(wait=WRITER_WAIT_S)
        if session_id:
            rows = db.execute(
                "SELECT key, value, session_id, created_at, expires_at, promoted FROM working_memory WHERE session_id = ? ORDER BY created_at",
                (session_id,),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT key, value, session_id, created_at, expires_at, promoted FROM working_memory ORDER BY created_at",
            ).fetchall()
        return [
            {
                "key": r[0],
                "value": r[1],
                "session_id": r[2],
                "created_at": r[3],
                "expires_at": r[4],
                "promoted": bool(r[5]),
            }
            for r in rows
        ]

    async def scratch_delete(self, key: str, *, expected_value: str | None = None) -> bool:
        """Delete a working memory entry; ``True`` when a row went.

        ``expected_value`` deletes it only while the entry still holds that
        value, in the same statement, as :meth:`scratch_promote` does: a caller
        done with the value it read must not delete one that replaced it.
        """
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            if expected_value is None:
                cursor = db.execute("DELETE FROM working_memory WHERE key = ?", (key,))
            else:
                cursor = db.execute(
                    "DELETE FROM working_memory WHERE key = ? AND value = ?",
                    (key, expected_value),
                )
            self._commit_if_standalone(db)
        return cursor.rowcount > 0

    async def scratch_cleanup(self, session_id: str | None = None) -> int:
        """Remove expired or session-bound entries (keep promoted ones)."""
        db = self._get_db()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        total = 0
        with self._rolls_back_if_standalone(db):
            c1 = db.execute(
                "DELETE FROM working_memory WHERE expires_at IS NOT NULL AND expires_at < ? "
                "AND promoted = 0 AND claim_token IS NULL",
                (now,),
            )
            total += c1.rowcount
            if session_id:
                c2 = db.execute(
                    "DELETE FROM working_memory WHERE session_id = ? "
                    "AND promoted = 0 AND claim_token IS NULL",
                    (session_id,),
                )
                total += c2.rowcount
            # Commit even at zero rows: a DELETE that matched nothing still
            # opens an implicit transaction on the shared writer connection,
            # and leaving it for the next unrelated commit to flush is the
            # #1572 hazard (same fix as cleanup_old_sessions).
            self._commit_if_standalone(db)
        return total

    async def scratch_claim(self, key: str, *, expected_value: str | None = None) -> str | None:
        """Atomically claim an unpromoted, unclaimed working-memory row before writing.

        Returns an opaque claim token when the row is claimed, or ``None`` if it
        is missing, already promoted, already claimed, or replaced with a
        different value (#4259).
        """
        token = uuid4().hex
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            if expected_value is None:
                cursor = db.execute(
                    "UPDATE working_memory SET claim_token = ? "
                    "WHERE key = ? AND promoted = 0 AND claim_token IS NULL",
                    (token, key),
                )
            else:
                cursor = db.execute(
                    "UPDATE working_memory SET claim_token = ? "
                    "WHERE key = ? AND value = ? AND promoted = 0 AND claim_token IS NULL",
                    (token, key, expected_value),
                )
            self._commit_if_standalone(db)
        return token if cursor.rowcount > 0 else None

    async def scratch_release(self, key: str, *, token: str) -> bool:
        """Release a working-memory claim held under ``token`` when no write landed."""
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            cursor = db.execute(
                "UPDATE working_memory SET claim_token = NULL WHERE key = ? AND claim_token = ?",
                (key, token),
            )
            self._commit_if_standalone(db)
        return cursor.rowcount > 0

    async def scratch_promote(self, key: str, *, expected_value: str | None = None) -> bool:
        """Mark a working memory entry as promoted.

        ``expected_value`` marks it only while the entry still holds that value,
        in the same statement: a promotion that wrote one value must not mark a
        value that replaced it meanwhile (``scratch_set`` replaces the row and
        clears ``promoted``), or the replacement could never be promoted.
        """
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            if expected_value is None:
                cursor = db.execute(
                    "UPDATE working_memory SET promoted = 1, claim_token = NULL WHERE key = ?",
                    (key,),
                )
            else:
                cursor = db.execute(
                    "UPDATE working_memory SET promoted = 1, claim_token = NULL "
                    "WHERE key = ? AND value = ?",
                    (key, expected_value),
                )
            self._commit_if_standalone(db)
        return cursor.rowcount > 0
