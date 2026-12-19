"""Tests for working memory (scratchpad)."""

import pytest
from datetime import datetime, timedelta, timezone


class TestScratch:
    @pytest.mark.asyncio
    async def test_set_and_get(self, storage):
        await storage.scratch_set("key1", "value1")
        entry = await storage.scratch_get("key1")
        assert entry is not None
        assert entry["value"] == "value1"

    @pytest.mark.asyncio
    async def test_get_nonexistent(self, storage):
        entry = await storage.scratch_get("nope")
        assert entry is None

    @pytest.mark.asyncio
    async def test_list(self, storage):
        await storage.scratch_set("a", "1")
        await storage.scratch_set("b", "2")
        items = await storage.scratch_list()
        assert len(items) == 2

    @pytest.mark.asyncio
    async def test_delete(self, storage):
        await storage.scratch_set("del_me", "gone")
        removed = await storage.scratch_delete("del_me")
        assert removed is True
        assert await storage.scratch_get("del_me") is None

    @pytest.mark.asyncio
    async def test_delete_expected_value_takes_only_the_value_read(self, storage):
        await storage.scratch_set("k", "read")
        await storage.scratch_set("k", "newer")  # replaced after it was read

        assert await storage.scratch_delete("k", expected_value="read") is False
        assert (await storage.scratch_get("k"))["value"] == "newer"
        assert await storage.scratch_delete("k", expected_value="newer") is True
        assert await storage.scratch_get("k") is None
        assert await storage.scratch_delete("k", expected_value="newer") is False

    @pytest.mark.asyncio
    async def test_ttl_cleanup(self, storage):
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
        await storage.scratch_set("expired", "old", expires_at=past)
        await storage.scratch_set("fresh", "new")
        cleaned = await storage.scratch_cleanup()
        assert cleaned == 1
        assert await storage.scratch_get("expired") is None
        assert await storage.scratch_get("fresh") is not None

    @pytest.mark.asyncio
    async def test_session_cleanup(self, storage):
        await storage.scratch_set("session_bound", "data", session_id="sess-1")
        await storage.scratch_set("global", "data")
        cleaned = await storage.scratch_cleanup(session_id="sess-1")
        assert cleaned == 1
        assert await storage.scratch_get("session_bound") is None
        assert await storage.scratch_get("global") is not None

    @pytest.mark.asyncio
    async def test_promoted_survives_cleanup(self, storage):
        await storage.scratch_set("important", "keep me", session_id="sess-2")
        db = storage._get_db()
        db.execute("UPDATE working_memory SET promoted = 1 WHERE key = 'important'")
        db.commit()
        await storage.scratch_cleanup(session_id="sess-2")
        entry = await storage.scratch_get("important")
        assert entry is not None

    @pytest.mark.asyncio
    async def test_overwrite(self, storage):
        await storage.scratch_set("key", "v1")
        await storage.scratch_set("key", "v2")
        entry = await storage.scratch_get("key")
        assert entry["value"] == "v2"

    @pytest.mark.asyncio
    async def test_claim_release_and_promote(self, storage):
        await storage.scratch_set("claim_k", "v1")
        assert (await storage.scratch_get("claim_k"))["claimed"] is False

        assert await storage.scratch_claim("claim_k", expected_value="wrong") is None
        token = await storage.scratch_claim("claim_k", expected_value="v1")
        assert token is not None
        assert (await storage.scratch_get("claim_k"))["claimed"] is True
        assert await storage.scratch_claim("claim_k", expected_value="v1") is None

        assert await storage.scratch_release("claim_k", token="wrong-token") is False
        assert (await storage.scratch_get("claim_k"))["claimed"] is True
        assert await storage.scratch_release("claim_k", token=token) is True
        assert (await storage.scratch_get("claim_k"))["claimed"] is False

        token2 = await storage.scratch_claim("claim_k", expected_value="v1")
        assert token2 is not None
        assert await storage.scratch_promote("claim_k", expected_value="v1") is True
        entry = await storage.scratch_get("claim_k")
        assert entry["promoted"] is True and entry["claimed"] is False
        assert await storage.scratch_claim("claim_k", expected_value="v1") is None

    @pytest.mark.asyncio
    async def test_claimed_entry_survives_cleanup(self, storage):
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
        await storage.scratch_set("in_flight", "val", session_id="sess-claim", expires_at=past)
        token = await storage.scratch_claim("in_flight", expected_value="val")
        assert token is not None
        cleaned = await storage.scratch_cleanup(session_id="sess-claim")
        assert cleaned == 0
        assert await storage.scratch_get("in_flight") is not None


class TestWorkingMemoryIndexes:
    """Verify schema declares indexes that back scratch_list (session_id +
    created_at) and scratch_cleanup (expires_at IS NOT NULL)."""

    @pytest.mark.asyncio
    async def test_indexes_present(self, storage):
        db = storage._get_db()
        rows = db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'working_memory'"
        ).fetchall()
        names = {r[0] for r in rows}
        assert "idx_working_session_created" in names
        assert "idx_working_expires" in names

    @pytest.mark.asyncio
    async def test_session_query_uses_index(self, storage):
        db = storage._get_db()
        plan = db.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT key FROM working_memory WHERE session_id = ? ORDER BY created_at",
            ("sess-x",),
        ).fetchall()
        text = " ".join(str(row) for row in plan)
        assert "idx_working_session_created" in text, plan

    @pytest.mark.asyncio
    async def test_expires_query_uses_index(self, storage):
        db = storage._get_db()
        plan = db.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT key FROM working_memory "
            "WHERE expires_at IS NOT NULL AND expires_at < ? AND promoted = 0",
            ("2030-01-01T00:00:00",),
        ).fetchall()
        text = " ".join(str(row) for row in plan)
        assert "idx_working_expires" in text, plan
