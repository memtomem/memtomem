"""Tests for episodic memory (sessions)."""

import asyncio
from pathlib import Path

import pytest

from helpers import make_chunk
from memtomem.server.context import AppContext
from memtomem.server.tools._provenance import (
    PROVENANCE_KIND,
    SUMMARY_PROVENANCE_EXACT,
    SUMMARY_PROVENANCE_FALLBACK,
    SUMMARY_PROVENANCE_MANUAL,
)
from memtomem.server.tools.indexing import mem_index
from memtomem.server.tools.session import mem_session_end, mem_session_start


class _StubCtx:
    """Minimal stand-in for MCP ``Context`` so session tools can be invoked
    directly. Mirrors the helper in ``test_server_degraded_mode``.
    """

    def __init__(self, app: AppContext) -> None:
        class _RC:
            pass

        self.request_context = _RC()
        self.request_context.lifespan_context = app


class TestSessions:
    @pytest.mark.asyncio
    async def test_create_and_list(self, storage):
        await storage.create_session("s1", "agent-a", "default")
        sessions = await storage.list_sessions(agent_id="agent-a")
        assert len(sessions) == 1
        assert sessions[0]["id"] == "s1"
        assert sessions[0]["ended_at"] is None

    @pytest.mark.asyncio
    async def test_end_session(self, storage):
        await storage.create_session("s2", "agent-b", "default")
        await storage.end_session("s2", "Done", {"event_counts": {"query": 1}})
        sessions = await storage.list_sessions(agent_id="agent-b")
        assert sessions[0]["ended_at"] is not None
        assert sessions[0]["summary"] == "Done"

    @pytest.mark.asyncio
    async def test_session_events(self, storage):
        await storage.create_session("s3", "agent-c", "default")
        await storage.add_session_event("s3", "query", "search for X")
        await storage.add_session_event("s3", "add", "added Y", ["chunk-1"])
        events = await storage.get_session_events("s3")
        assert len(events) == 2
        assert events[0]["event_type"] == "query"
        assert events[1]["chunk_ids"] == ["chunk-1"]

    @pytest.mark.asyncio
    async def test_duplicate_session_ignored(self, storage):
        await storage.create_session("dup", "agent", "ns1")
        await storage.create_session("dup", "other", "ns2")  # ON CONFLICT DO NOTHING
        sessions = await storage.list_sessions()
        dup = [s for s in sessions if s["id"] == "dup"]
        assert len(dup) == 1
        assert dup[0]["agent_id"] == "agent"

    @pytest.mark.asyncio
    async def test_duplicate_session_leaves_no_open_transaction(self, storage):
        """The swallowed id collision must close its transaction — the old
        try/except path left the failed INSERT's transaction open on the
        shared writer connection, so the next writer hit "database is
        locked" (#1574 item 5, Codex review)."""
        await storage.create_session("dup-txn", "agent", "ns1")
        await storage.create_session("dup-txn", "other", "ns2")
        assert storage._get_db().in_transaction is False
        # And a follow-up write on the same connection succeeds cleanly.
        await storage.create_session("after-dup", "agent", "ns1")
        assert any(s["id"] == "after-dup" for s in await storage.list_sessions())

    @pytest.mark.asyncio
    async def test_non_integrity_error_mentioning_unique_propagates(self, storage, monkeypatch):
        """The swallow is scoped to ``sqlite3.IntegrityError`` — an unrelated
        exception whose message happens to contain "UNIQUE constraint" must
        propagate. The pre-fix ``except Exception`` + substring match silently
        discarded it, and the caller believed a fresh row was created
        (#1574 item 5)."""
        import sqlite3

        class _BoomDB:
            def execute(self, *args, **kwargs):
                raise sqlite3.OperationalError("UNIQUE constraint mentioned in unrelated error")

            def rollback(self):
                pass

        monkeypatch.setattr(storage, "_get_db", lambda: _BoomDB())
        with pytest.raises(sqlite3.OperationalError):
            await storage.create_session("s-op-err", "agent", "default")

    @pytest.mark.asyncio
    async def test_unique_violation_on_other_surface_propagates(self, storage, monkeypatch):
        """Only the ``sessions.id`` collision is the expected idempotent-retry
        case. A UNIQUE violation on any other (future) surface must surface,
        not masquerade as a successful create (#1574 item 5)."""
        import sqlite3

        class _BoomDB:
            def execute(self, *args, **kwargs):
                raise sqlite3.IntegrityError("UNIQUE constraint failed: sessions.agent_id")

            def rollback(self):
                pass

        monkeypatch.setattr(storage, "_get_db", lambda: _BoomDB())
        with pytest.raises(sqlite3.IntegrityError):
            await storage.create_session("s-other-unique", "agent", "default")

    @pytest.mark.asyncio
    async def test_list_with_since(self, storage):
        await storage.create_session("old", "agent", "default")
        sessions = await storage.list_sessions(since="2099-01-01")
        assert len(sessions) == 0

    @pytest.mark.asyncio
    async def test_find_stale_active_sessions(self, storage):
        """Backs ``mm session start --auto-end-stale``: only active rows
        with ``started_at < cutoff`` come back. Ended rows and recent
        active rows must be skipped so SessionStart hooks don't end
        in-flight work or double-end already-closed sessions.

        The cutoff and the backdated rows use the production format
        (``isoformat(timespec="seconds")`` on a tz-aware UTC datetime,
        which suffixes ``+00:00``) so this test covers the real
        comparison shape — naive timestamps would mask sort surprises if
        a legacy row ever lacked the suffix.
        """
        await storage.create_session("stale-old", "agent", "default")
        await storage.create_session("stale-recent", "agent", "default")
        await storage.create_session("stale-ended", "agent", "default")
        await storage.end_session("stale-ended", "manual", {})
        db = storage._get_db()
        db.execute(
            "UPDATE sessions SET started_at = ? WHERE id = ?",
            ("2020-01-01T00:00:00+00:00", "stale-old"),
        )
        db.commit()

        rows = await storage.find_stale_active_sessions("2025-01-01T00:00:00+00:00")
        ids = [r["id"] for r in rows]
        assert ids == ["stale-old"]

    @pytest.mark.asyncio
    async def test_find_stale_active_sessions_caps_at_limit(self, storage):
        """A backlog larger than ``limit`` returns exactly ``limit`` rows,
        oldest-first. Pinned because the SessionStart hook uses this cap
        to bound its blocking window — silently returning everything would
        make a 1000-orphan boot stall for tens of seconds inside Claude
        Code's hook timeout.
        """
        db = storage._get_db()
        for i in range(7):
            sid = f"backlog-{i:02d}"
            await storage.create_session(sid, "agent", "default")
            # Distinct backdated stamps so ORDER BY is deterministic.
            db.execute(
                "UPDATE sessions SET started_at = ? WHERE id = ?",
                (f"2020-01-{i + 1:02d}T00:00:00+00:00", sid),
            )
        db.commit()

        rows = await storage.find_stale_active_sessions("2025-01-01T00:00:00+00:00", limit=3)
        ids = [r["id"] for r in rows]
        assert ids == ["backlog-00", "backlog-01", "backlog-02"]


class TestSessionMetadataDurability:
    """``sessions.metadata`` is a durable document, not a scratch field.

    ``mem_session_start`` writes a ``title`` there and later work records
    a provenance marker; ending a session must not wipe either. It also
    has to survive rows whose stored JSON is unusable.
    """

    @pytest.mark.asyncio
    async def test_get_session_decodes_metadata_to_a_dict(self, storage):
        metadata = {
            "title": "Sprint",
            "provenance": "write-v1",
            "provenance_incomplete": True,
        }
        await storage.create_session("m1", "agent", "default", metadata=metadata)

        row = await storage.get_session("m1")
        listed = await storage.list_sessions(agent_id="agent")

        assert row["metadata"] == metadata
        assert listed[0]["metadata"] == metadata

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stored",
        ["", "not json", "[]", '"text"', "42", "null"],
        ids=["empty", "syntax-error", "array", "string", "number", "json-null"],
    )
    async def test_unusable_metadata_degrades_to_empty_dict(self, storage, stored):
        """Valid JSON of the wrong *shape* decodes fine but has no ``.get``.

        A caller reading a key off the result would raise on data it is
        supposed to tolerate, so everything non-object collapses to ``{}``.
        """
        await storage.create_session("m2", "agent", "default")
        db = storage._get_db()
        db.execute("UPDATE sessions SET metadata = ? WHERE id = ?", (stored, "m2"))
        db.commit()

        row = await storage.get_session("m2")
        listed = await storage.list_sessions(agent_id="agent")

        assert row["metadata"] == {}
        assert listed[0]["metadata"] == {}

    @pytest.mark.asyncio
    async def test_end_session_keeps_keys_it_was_not_given(self, storage):
        """Ending used to replace the whole document, silently discarding
        the ``title`` recorded at session start."""
        await storage.create_session("m3", "agent", "default", metadata={"title": "Sprint"})

        await storage.end_session("m3", "done", {"event_counts": {"add": 2}})

        row = await storage.get_session("m3")
        assert row["metadata"] == {"title": "Sprint", "event_counts": {"add": 2}}

    @pytest.mark.asyncio
    async def test_end_session_replaces_snapshot_keys_wholesale(self, storage):
        """``event_counts`` is a complete snapshot, so a re-end must drop
        event types the new snapshot no longer names.

        This is why the merge is shallow rather than SQLite's
        ``json_patch``: JSON Merge Patch recurses into nested objects and
        would resurrect the stale ``query`` count.
        """
        await storage.create_session("m4", "agent", "default")
        await storage.end_session("m4", None, {"event_counts": {"query": 2, "add": 4}})

        await storage.end_session("m4", None, {"event_counts": {"add": 1}})

        row = await storage.get_session("m4")
        assert row["metadata"]["event_counts"] == {"add": 1}

    @pytest.mark.asyncio
    async def test_end_session_survives_unusable_stored_metadata(self, storage):
        """``get_session`` tolerates a malformed row, so ending one must
        too — ``json_patch`` would have raised here instead."""
        await storage.create_session("m5", "agent", "default")
        db = storage._get_db()
        db.execute("UPDATE sessions SET metadata = ? WHERE id = ?", ("not json", "m5"))
        db.commit()

        await storage.end_session("m5", "done", {"event_counts": {"add": 1}})

        row = await storage.get_session("m5")
        assert row["metadata"] == {"event_counts": {"add": 1}}
        assert row["summary"] == "done"

    @pytest.mark.asyncio
    async def test_unusable_metadata_is_not_echoed_into_logs(self, storage, caplog):
        """Session metadata is arbitrary caller data and can hold
        secret-shaped strings, so a decode failure must report the shape
        of the value, never the value."""
        await storage.create_session("m6", "agent", "default")
        db = storage._get_db()
        db.execute(
            "UPDATE sessions SET metadata = ? WHERE id = ?",
            ("{broken sk-live-not-a-real-key-000", "m6"),
        )
        db.commit()

        with caplog.at_level("WARNING"):
            await storage.get_session("m6")

        assert "session_metadata_malformed" in caplog.text
        assert "sk-live-not-a-real-key-000" not in caplog.text

    @pytest.mark.asyncio
    async def test_end_session_inside_a_transaction_defers_its_commit(self, storage):
        """``end_session`` merges, so it reads before it writes — but it
        must not commit when a caller owns the transaction.

        Committing there would flush the caller's earlier work early and
        put it beyond the rollback this failure is supposed to trigger.
        """
        await storage.create_session("m7", "agent", "default", metadata={"title": "Sprint"})

        with pytest.raises(RuntimeError):
            async with storage.transaction():
                await storage.end_session("m7", "done", {"event_counts": {"add": 1}})
                raise RuntimeError("caller fails after ending the session")

        row = await storage.get_session("m7")
        assert row["ended_at"] is None
        assert row["summary"] is None
        assert row["metadata"] == {"title": "Sprint"}

    @pytest.mark.asyncio
    async def test_add_session_event_inside_a_transaction_defers_its_commit(self, storage):
        """``add_session_event`` was the one session write that committed
        unconditionally, so a caller's transaction was flushed here and
        put beyond the rollback its own failure should have triggered."""
        await storage.create_session("m8", "agent", "default")

        with pytest.raises(RuntimeError):
            async with storage.transaction():
                await storage.add_session_event("m8", "add", "write-v1 add chunks=1", ["c1"])
                raise RuntimeError("caller fails after logging the event")

        assert await storage.get_session_events("m8") == []


class TestUpdateSessionMetadata:
    """``update_session_metadata`` patches a session's metadata without
    closing it.

    ``end_session`` was the only writer of the column, and it also stamps
    ``ended_at`` and ``summary`` — unusable for bookkeeping that has to
    land while a session is still live, or after it closed without
    re-closing it.
    """

    @pytest.mark.asyncio
    async def test_patch_merges_shallowly_and_keeps_other_keys(self, storage):
        await storage.create_session("u1", "agent", "default", metadata={"title": "Sprint"})

        assert await storage.update_session_metadata("u1", {"provenance_incomplete": True}) is True

        row = await storage.get_session("u1")
        assert row["metadata"] == {"title": "Sprint", "provenance_incomplete": True}

    @pytest.mark.asyncio
    async def test_patch_never_touches_ended_at_or_summary(self, storage):
        """The whole reason this is not ``end_session``: it must be able
        to annotate a session without changing its lifecycle state."""
        await storage.create_session("u2", "agent", "default")
        await storage.end_session("u2", "the summary", {"event_counts": {"add": 1}})
        before = await storage.get_session("u2")

        await storage.update_session_metadata("u2", {"provenance_incomplete": True})

        after = await storage.get_session("u2")
        assert after["ended_at"] == before["ended_at"]
        assert after["summary"] == "the summary"
        assert after["metadata"]["event_counts"] == {"add": 1}

    @pytest.mark.asyncio
    async def test_patch_lands_on_an_already_ended_session(self, storage):
        """The flag this method exists to set records a write that
        outran session teardown — which by construction happens after
        ``ended_at`` was stamped. Refusing ended rows would drop the
        signal in exactly the case it is for.
        """
        await storage.create_session("u3", "agent", "default")
        await storage.end_session("u3", "done", {"event_counts": {"add": 1}})

        assert await storage.update_session_metadata("u3", {"provenance_incomplete": True}) is True

        row = await storage.get_session("u3")
        assert row["metadata"]["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_patch_on_a_missing_session_returns_false(self, storage):
        """Best-effort bookkeeping on the write path: a vanished session
        must not raise into a memory write that already landed."""
        assert await storage.update_session_metadata("no-such-id", {"x": 1}) is False
        assert await storage.get_session("no-such-id") is None

    @pytest.mark.asyncio
    async def test_empty_patch_is_a_noop(self, storage):
        await storage.create_session("u4", "agent", "default", metadata={"title": "Sprint"})

        assert await storage.update_session_metadata("u4", {}) is False

        row = await storage.get_session("u4")
        assert row["metadata"] == {"title": "Sprint"}

    @pytest.mark.asyncio
    async def test_patch_inside_a_transaction_defers_its_commit(self, storage):
        await storage.create_session("u5", "agent", "default", metadata={"title": "Sprint"})

        with pytest.raises(RuntimeError):
            async with storage.transaction():
                await storage.update_session_metadata("u5", {"provenance_incomplete": True})
                raise RuntimeError("caller fails after patching")

        row = await storage.get_session("u5")
        assert row["metadata"] == {"title": "Sprint"}

    @pytest.mark.asyncio
    async def test_patch_survives_unusable_stored_metadata(self, storage):
        """``get_session`` tolerates a malformed row, so patching one
        must too rather than raising on the write path."""
        await storage.create_session("u6", "agent", "default")
        db = storage._get_db()
        db.execute("UPDATE sessions SET metadata = ? WHERE id = ?", ("not json", "u6"))
        db.commit()

        assert await storage.update_session_metadata("u6", {"provenance_incomplete": True}) is True

        row = await storage.get_session("u6")
        assert row["metadata"] == {"provenance_incomplete": True}

    @pytest.mark.asyncio
    async def test_patch_does_not_echo_metadata_into_logs(self, storage, caplog):
        await storage.create_session("u7", "agent", "default")
        db = storage._get_db()
        db.execute(
            "UPDATE sessions SET metadata = ? WHERE id = ?",
            ("{broken sk-live-not-a-real-key-000", "u7"),
        )
        db.commit()

        with caplog.at_level("WARNING"):
            await storage.update_session_metadata("u7", {"provenance_incomplete": True})

        assert "sk-live-not-a-real-key-000" not in caplog.text


class TestFinalizeSessionSummary:
    """``finalize_session_summary`` commits an auto-generated summary and its
    provenance marker in one atomic write so the two never disagree.
    """

    @pytest.mark.asyncio
    async def test_writes_summary_and_patch_together(self, storage):
        await storage.create_session("f1", "agent", "default", metadata={"title": "Sprint"})
        await storage.end_session("f1", None, {"event_counts": {"add": 3}})

        assert (
            await storage.finalize_session_summary(
                "f1", "auto text", {"summary_provenance": "exact"}
            )
            is True
        )

        row = await storage.get_session("f1")
        assert row["summary"] == "auto text"
        assert row["metadata"]["summary_provenance"] == "exact"

    @pytest.mark.asyncio
    async def test_merges_metadata_shallowly_and_keeps_other_keys(self, storage):
        await storage.create_session("f2", "agent", "default", metadata={"title": "Sprint"})
        await storage.end_session("f2", None, {"event_counts": {"add": 1}})

        await storage.finalize_session_summary("f2", "text", {"summary_provenance": "fallback"})

        row = await storage.get_session("f2")
        assert row["metadata"] == {
            "title": "Sprint",
            "event_counts": {"add": 1},
            "summary_provenance": "fallback",
        }

    @pytest.mark.asyncio
    async def test_on_a_missing_session_returns_false(self, storage):
        assert (
            await storage.finalize_session_summary("nope", "text", {"summary_provenance": "exact"})
            is False
        )

    @pytest.mark.asyncio
    async def test_end_session_drops_a_stale_marker_when_it_rewrites_summary(self, storage):
        """``summary`` and ``summary_provenance`` are a pair. Re-ending a
        finalized session with ``summary=None`` must not keep the old
        ``exact`` marker over a now-NULL summary — the marker is dropped
        unless this write supplies one."""
        await storage.create_session("f5", "agent", "default")
        await storage.end_session("f5", None, {})
        await storage.finalize_session_summary("f5", "auto text", {"summary_provenance": "exact"})

        await storage.end_session("f5", None, {"event_counts": {"add": 1}})

        row = await storage.get_session("f5")
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]

    @pytest.mark.asyncio
    async def test_end_session_lets_this_writes_marker_win(self, storage):
        """A manual re-end supplies its own marker, which replaces the stale
        one rather than being dropped with it."""
        await storage.create_session("f6", "agent", "default")
        await storage.end_session("f6", None, {})
        await storage.finalize_session_summary("f6", "auto text", {"summary_provenance": "exact"})

        await storage.end_session("f6", "hand notes", {"summary_provenance": "manual"})

        row = await storage.get_session("f6")
        assert row["summary"] == "hand notes"
        assert row["metadata"]["summary_provenance"] == "manual"

    @pytest.mark.asyncio
    async def test_a_failed_finalize_leaves_no_partial_write(self, storage):
        """The write either lands both columns or neither: a failure after
        ``BEGIN`` rolls back rather than persisting the marker without the
        summary text. An unserializable patch value raises inside the try,
        exercising the rollback arm."""
        await storage.create_session("f3", "agent", "default")
        await storage.end_session("f3", None, {"event_counts": {"add": 2}})

        with pytest.raises(TypeError):
            await storage.finalize_session_summary("f3", "text", {"summary_provenance": object()})

        row = await storage.get_session("f3")
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]

    @pytest.mark.asyncio
    async def test_inside_a_transaction_defers_its_commit(self, storage):
        """Under a borrowed transaction the write must not commit on its own,
        or a caller's later failure could not roll the summary back."""
        await storage.create_session("f4", "agent", "default", metadata={"title": "Sprint"})
        await storage.end_session("f4", None, {})

        with pytest.raises(RuntimeError):
            async with storage.transaction():
                await storage.finalize_session_summary(
                    "f4", "text", {"summary_provenance": "exact"}
                )
                raise RuntimeError("caller fails after finalizing the summary")

        row = await storage.get_session("f4")
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]


class TestSessionAgentInheritance:
    """``mem_session_start`` records ``agent_id`` on the AppContext so
    ``mem_agent_search`` can resolve the active agent without the caller
    repeating the identity on every tool call. Pins the state transitions
    documented in the multi-agent plan:

    * fresh start → ``current_session_id`` + ``current_agent_id`` set
    * second start while active → previous session **auto-ended**, new
      session takes over, ``current_agent_id`` replaced
    * ``mem_session_end`` → both fields reset to ``None``
    * ``mem_session_end`` with no active session → no-op
    """

    @pytest.mark.asyncio
    async def test_start_sets_current_agent_id(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        out = await mem_session_start(agent_id="planner", title="Sprint", ctx=ctx)  # type: ignore[arg-type]

        assert app.current_session_id is not None
        assert app.current_agent_id == "planner"
        assert "Session started" in out
        assert "- Agent: planner" in out

    @pytest.mark.asyncio
    async def test_second_start_auto_ends_previous(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        first_session = app.current_session_id
        assert first_session is not None

        out = await mem_session_start(agent_id="coder", ctx=ctx)  # type: ignore[arg-type]

        # New session replaces the old one
        assert app.current_session_id is not None
        assert app.current_session_id != first_session
        assert app.current_agent_id == "coder"
        # Inline notice surfaces the auto-end so callers are not surprised
        assert "auto-ended previous session" in out
        # And the storage row for the old session is closed
        rows = await app.storage.list_sessions()
        old_row = next(r for r in rows if r["id"] == first_session)
        assert old_row["ended_at"] is not None
        assert "auto-ended" in (old_row.get("summary") or "")

    @pytest.mark.asyncio
    async def test_end_resets_both_fields(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        assert app.current_agent_id == "planner"

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert app.current_session_id is None
        assert app.current_agent_id is None
        assert "Session ended" in out

    @pytest.mark.asyncio
    async def test_end_with_no_active_session_is_noop(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        # Ensure no active session
        assert app.current_session_id is None
        assert app.current_agent_id is None

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert out == "No active session."
        # State unchanged
        assert app.current_session_id is None
        assert app.current_agent_id is None

    @pytest.mark.asyncio
    async def test_session_lock_is_distinct_from_config_lock(self, components):
        """Session state mutations must use ``_session_lock`` so a config
        write cannot block them, and vice versa. A simple identity check
        keeps the two locks from accidentally being aliased.
        """
        app = AppContext.from_components(components)
        assert app._session_lock is not app._config_lock


class TestSessionEndClaim:
    """``mem_session_end`` claims the active-session handle atomically at
    entry (issue #1571), so a retried or concurrent end runs the effectful
    phase (end_session UPDATE, billable auto-summary, archive-chunk write)
    **at most once**. Before the fix the guard/read of ``current_session_id``
    ran unlocked and only the final reset held ``_session_lock``, so a second
    caller entering before the first reached the reset re-ran the whole
    phase and double-wrote the summary.
    """

    @pytest.mark.asyncio
    async def test_concurrent_end_runs_effects_once(self, components):
        """Two overlapping ``mem_session_end`` calls: the winner runs the
        effectful phase, the loser returns "No active session." exactly
        once. Regression pin — MUST fail before the claim-then-work fix.

        The gate parks the first call inside ``get_session_events`` — the
        first suspension point after the old unlocked guard — so the second
        call provably reaches the entry check while the first is mid-phase.
        ``end_session`` is wrapped to count how many times the effectful
        phase actually ran.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        entered = asyncio.Event()
        release = asyncio.Event()
        real_events = app.storage.get_session_events
        first = True

        async def gated_events(session_id):
            nonlocal first
            if first:
                first = False
                entered.set()
                await release.wait()
            return await real_events(session_id)

        end_calls: list[str] = []
        real_end = app.storage.end_session

        async def counting_end(session_id, summary, metadata):
            end_calls.append(session_id)
            return await real_end(session_id, summary, metadata)

        # Instance attributes shadow the bound methods; ``components`` is
        # function-scoped so no teardown/restore is needed.
        app.storage.get_session_events = gated_events  # type: ignore[method-assign]
        app.storage.end_session = counting_end  # type: ignore[method-assign]

        t1 = asyncio.create_task(mem_session_end(summary="s", ctx=ctx))  # type: ignore[arg-type]
        await entered.wait()  # t1 is now parked inside the effectful phase
        out2 = await mem_session_end(summary="s", ctx=ctx)  # type: ignore[arg-type]
        release.set()
        out1 = await t1

        assert out2 == "No active session."
        assert "Session ended" in out1
        assert len(end_calls) == 1  # effectful phase ran exactly once
        assert app.current_session_id is None
        assert app.current_agent_id is None

    @pytest.mark.asyncio
    async def test_sequential_retry_second_is_noop(self, components):
        """Calling ``mem_session_end`` twice in a row: the second returns
        exactly "No active session." This already held before the fix (the
        old code reset the ids before returning) — it pins the retry
        contract, it is not the concurrency regression above.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        out1 = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        out2 = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "Session ended" in out1
        assert out2 == "No active session."

    @pytest.mark.asyncio
    async def test_handle_stays_live_during_teardown_for_agent_routing(self, components):
        """The claim must not deactivate the session for *other* concurrent
        tools: while ``mem_session_end``'s effectful phase runs, the public
        ``current_agent_id`` must stay set so a concurrent write still routes
        to ``agent-runtime:<id>`` instead of the default scope.
        Regression pin for the claim-vs-handle separation (#1571 review): a
        naive null-at-entry leaves this None for the whole multi-second phase.
        """
        from memtomem.server.tools.multi_agent import _resolve_agent_namespace

        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        entered = asyncio.Event()
        release = asyncio.Event()
        real_events = app.storage.get_session_events
        first = True

        async def gated(session_id):
            nonlocal first
            if first:
                first = False
                entered.set()
                await release.wait()
            return await real_events(session_id)

        app.storage.get_session_events = gated  # type: ignore[method-assign]

        t_end = asyncio.create_task(mem_session_end(ctx=ctx))  # type: ignore[arg-type]
        await entered.wait()  # end is parked mid-phase
        # A write racing the teardown must still resolve to the agent scope.
        assert app.current_agent_id == "planner"
        assert _resolve_agent_namespace(app, None) == "agent-runtime:planner"
        release.set()
        await t_end

        assert app.current_agent_id is None  # cleared only after the phase

    @pytest.mark.asyncio
    async def test_scratch_set_during_teardown_is_cleaned_not_leaked(self, components):
        """A ``mem_scratch_set`` racing the teardown must bind to the ending
        session so the same call's ``scratch_cleanup(session_id)`` reaps it.
        Regression pin: a null-at-entry claim would bind it to the global
        (``session_id=None``) scope, escaping cleanup and leaking past close.
        """
        from memtomem.server.tools.scratch import mem_scratch_set

        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        entered = asyncio.Event()
        release = asyncio.Event()
        real_events = app.storage.get_session_events
        first = True

        async def gated(session_id):
            nonlocal first
            if first:
                first = False
                entered.set()
                await release.wait()
            return await real_events(session_id)

        app.storage.get_session_events = gated  # type: ignore[method-assign]

        t_end = asyncio.create_task(mem_session_end(ctx=ctx))  # type: ignore[arg-type]
        await entered.wait()  # parked before the phase's scratch_cleanup
        await mem_scratch_set(key="leaky", value="v", ctx=ctx)  # type: ignore[arg-type]
        release.set()
        await t_end

        # Bound to the ending session → cleaned by scratch_cleanup, not leaked.
        assert await app.storage.scratch_get("leaky") is None

    @pytest.mark.asyncio
    async def test_midphase_failure_clears_handle_and_is_at_most_once(self, components):
        """If the effectful phase raises, the finally still releases the claim
        and clears the handle, so the dead session isn't left active and a
        retry returns "No active session." (at-most-once — the phase does not
        re-run). Pins the failure path of the claim/handle separation.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        async def boom(_session_id):
            raise RuntimeError("boom")

        app.storage.get_session_events = boom  # type: ignore[method-assign]

        out1 = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        assert "Error" in out1
        assert app.current_session_id is None
        assert app.current_agent_id is None
        assert not app._ending_session_ids  # claim released even on failure

        out2 = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        assert out2 == "No active session."


class TestSessionNamespaceDerivation:
    """``mem_session_start`` derives the session record's namespace from
    ``agent_id`` when the caller doesn't pass an explicit ``namespace=``.
    Mirrors the LangGraph adapter's ``MemtomemStore.start_agent_session``
    so MCP and Python entry points agree.

    Priority: explicit namespace > agent-runtime:<id> when agent_id is
    non-default > app.current_namespace > "default".
    """

    @pytest.mark.asyncio
    async def test_agent_id_auto_derives_namespace(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        out = await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        assert "- Namespace: agent-runtime:planner" in out
        rows = await app.storage.list_sessions()
        active = next(r for r in rows if r["id"] == app.current_session_id)
        assert active["namespace"] == "agent-runtime:planner"

    @pytest.mark.asyncio
    async def test_explicit_namespace_wins_over_agent_id(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        out = await mem_session_start(agent_id="planner", namespace="custom-ns", ctx=ctx)  # type: ignore[arg-type]

        assert "- Namespace: custom-ns" in out
        rows = await app.storage.list_sessions()
        active = next(r for r in rows if r["id"] == app.current_session_id)
        assert active["namespace"] == "custom-ns"

    @pytest.mark.asyncio
    async def test_default_agent_id_does_not_auto_derive(self, components):
        """Backward compat: callers that don't pass ``agent_id`` keep the
        legacy namespace behavior so pre-multi-agent workflows are
        unchanged.

        Also pins the deliberate row/runtime divergence from #1875: the
        session **row** still carries the literal ``"default"`` (the
        column is NOT NULL, ``mem_session_list`` renders it unguarded,
        and ``mm session start --idempotent`` compares it as a key)
        while the **runtime binding** is ``None`` so writes are not
        redirected into the hidden ``agent-runtime:default``.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        out = await mem_session_start(ctx=ctx)  # type: ignore[arg-type]

        assert "- Namespace: default" in out
        assert "- Agent: (none — no agent bound)" in out
        assert app.current_agent_id is None
        rows = await app.storage.list_sessions()
        active = next(r for r in rows if r["id"] == app.current_session_id)
        assert active["namespace"] == "default"
        assert active["agent_id"] == "default"

    @pytest.mark.asyncio
    async def test_explicit_default_agent_id_is_also_unbound(self, components):
        """``agent_id="default"`` is the reserved sentinel, not an agent.

        Callers that spell it out explicitly (the shipped instructions
        taught the vocabulary for several releases) get the same unbound
        session as callers that omit it — otherwise the fix would only
        cover half the surface.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        out = await mem_session_start(agent_id="default", ctx=ctx)  # type: ignore[arg-type]

        assert "- Namespace: default" in out
        assert app.current_agent_id is None
        rows = await app.storage.list_sessions()
        active = next(r for r in rows if r["id"] == app.current_session_id)
        assert active["namespace"] == "default"
        assert active["agent_id"] == "default"

    @pytest.mark.asyncio
    async def test_bare_start_clears_a_previous_agent_binding(self, components):
        """Replacing an agent-bound session with a bare one must unbind.

        This transition runs through the auto-end path, which does *not*
        reset ``current_*`` (the new start overwrites them instead) — so
        a regression that skipped the overwrite for the unbound case
        would leave the old agent bound and silently keep routing writes
        into its namespace. Agents do not stack, and neither do their
        bindings.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        assert app.current_agent_id == "planner"
        first_session = app.current_session_id

        out = await mem_session_start(ctx=ctx)  # type: ignore[arg-type]

        assert "auto-ended previous session" in out
        assert app.current_session_id != first_session
        assert app.current_agent_id is None

    @pytest.mark.asyncio
    async def test_capitalized_default_is_an_ordinary_agent(self, components):
        """The sentinel is exact-match: ``"Default"`` still binds."""
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        out = await mem_session_start(agent_id="Default", ctx=ctx)  # type: ignore[arg-type]

        assert "- Namespace: agent-runtime:Default" in out
        assert app.current_agent_id == "Default"

    @pytest.mark.asyncio
    async def test_agent_id_beats_current_namespace(self, components):
        """When both ``agent_id`` and ``app.current_namespace`` could
        supply a value, ``agent_id`` (priority 2) wins over
        ``current_namespace`` (priority 3).
        """
        app = AppContext.from_components(components)
        app.current_namespace = "legacy-ns"
        ctx = _StubCtx(app)

        out = await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        assert "- Namespace: agent-runtime:planner" in out
        rows = await app.storage.list_sessions()
        active = next(r for r in rows if r["id"] == app.current_session_id)
        assert active["namespace"] == "agent-runtime:planner"


class TestSessionSummaryPhaseA:
    """Phase A of the episodic-session-summary RFC: an explicit
    ``summary=`` argument to ``mem_session_end`` is promoted to a
    first-class chunk under ``archive:session:<session_id>``. The
    chunk is hidden from default ``mem_search`` via the ``archive:``
    system prefix; LLM auto-summarization is Phase B and not exercised
    here.
    """

    @pytest.mark.asyncio
    async def test_summary_persists_archive_chunk(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        out = await mem_session_end(  # type: ignore[arg-type]
            summary="explored the auth flow", ctx=ctx
        )

        assert f"archive:session:{session_id}" in out

        base = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        files = list((base / "sessions").rglob(f"{session_id}.md"))
        assert len(files) == 1
        body = files[0].read_text(encoding="utf-8")
        assert "explored the auth flow" in body
        assert "session-summary" in body
        assert session_id in body

    @pytest.mark.asyncio
    async def test_no_summary_skips_chunk(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        assert "archive:session:" not in out

        base = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        sessions_dir = base / "sessions"
        if sessions_dir.exists():
            files = list(sessions_dir.rglob(f"{session_id}.md"))
            assert not files

    @pytest.mark.asyncio
    async def test_summary_chunk_hidden_from_default_search(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        await mem_session_end(  # type: ignore[arg-type]
            summary="distinctive phrase for archive search filter test",
            ctx=ctx,
        )

        results, _ = await app.search_pipeline.search("distinctive phrase", top_k=10)
        assert all(not (r.chunk.namespace or "").startswith("archive:session:") for r in results), (
            "archive:session:* chunks must not appear in default mem_search"
        )


class _FakeLLM:
    """Minimal ``LLMProvider`` stand-in for Phase B tests.

    Records every ``generate`` call and returns a fixed response so the
    archive chunk content is predictable. ``close`` is a no-op because
    the real provider close runs over a network client that is not
    instantiated here.
    """

    def __init__(self, response: str = "AUTO-SUMMARY-OUTPUT") -> None:
        self.response = response
        self.calls: list[tuple[str, str, int]] = []

    async def generate(self, prompt: str, *, system: str = "", max_tokens: int = 1024) -> str:
        self.calls.append((prompt, system, max_tokens))
        return self.response

    async def close(self) -> None:
        return None


class TestSessionSummaryPhaseB:
    """Phase B of the episodic-session-summary RFC: when ``summary=`` is
    omitted on ``mem_session_end``, the server runs an LLM auto-summary
    over chunks added during the session and persists the result through
    Phase A's archive-chunk path. The auto path must also gate cleanly
    when prerequisites are missing (no LLM, below ``min_chunks``,
    oversize, ``auto=False``).
    """

    @staticmethod
    def _seed_chunks(memory_dir: Path, count: int, prefix: str = "auto") -> None:
        """Drop ``count`` markdown files into the configured memory dir.

        Uses one file per chunk so the chunker can't merge them into a
        single chunk and so each lands in storage with a fresh
        ``created_at`` after the session start.
        """
        for i in range(count):
            (memory_dir / f"{prefix}-{i:02d}.md").write_text(
                f"# Note {i}\n\nDistinct content body number {i}, words: alpha beta gamma {i}.\n",
                encoding="utf-8",
            )

    async def _index_dir(
        self,
        ctx: _StubCtx,
        memory_dir: Path,
        namespace: str | None,
    ) -> None:
        """Index through the production tool so write provenance is recorded."""
        out = await mem_index(path=str(memory_dir), namespace=namespace, ctx=ctx)  # type: ignore[arg-type]
        assert "Indexing complete" in out

    @staticmethod
    async def _record_write_event(app: AppContext, session_id: str, chunk_ids: list[str]) -> None:
        await app.storage.add_session_event(
            session_id,
            "add",
            f"{PROVENANCE_KIND} add chunks={len(chunk_ids)}",
            chunk_ids,
            {"provenance": PROVENANCE_KIND, "chunk_count": len(chunk_ids)},
        )

    @pytest.mark.asyncio
    async def test_auto_summary_runs_when_threshold_met(self, components, monkeypatch):
        components.llm = _FakeLLM(response="The session set up alpha beta gamma notes.")
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        self._seed_chunks(memory_dir, count=6)
        await self._index_dir(ctx, memory_dir, namespace="agent-runtime:planner")

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert f"archive:session:{session_id}" in out
        assert "Auto summary:" in out
        assert components.llm.calls, "LLM provider should have been invoked"

        files = list((memory_dir / "sessions").rglob(f"{session_id}.md"))
        assert len(files) == 1
        body = files[0].read_text(encoding="utf-8")
        assert "alpha beta gamma" in body

    @pytest.mark.asyncio
    async def test_auto_summary_skipped_below_min_chunks(self, components):
        components.llm = _FakeLLM()
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        self._seed_chunks(memory_dir, count=2)
        await self._index_dir(ctx, memory_dir, namespace="agent-runtime:planner")

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "archive:session:" not in out
        assert "below min_chunks" in out
        assert not components.llm.calls

    @pytest.mark.asyncio
    async def test_auto_summary_skipped_when_no_llm(self, components):
        components.llm = None
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        assert "archive:session:" not in out
        assert "no llm" in out

    @pytest.mark.asyncio
    async def test_auto_summary_disabled_via_config(self, components):
        components.llm = _FakeLLM()
        components.config.session_summary.auto = False
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        assert "archive:session:" not in out
        assert "disabled" in out
        assert not components.llm.calls

    @pytest.mark.asyncio
    async def test_auto_summary_skipped_when_oversize(self, components):
        components.llm = _FakeLLM()
        components.config.session_summary.max_input_chars = 10  # force overflow
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        assert "archive:session:" not in out
        assert "too large" in out
        assert not components.llm.calls, "assembled-body check must stop before generate()"

    @pytest.mark.asyncio
    async def test_raw_whitespace_does_not_false_reject_exact_summary(self, components):
        """The hard limit applies after ``chunk.content.strip()``.

        ``SUM(LENGTH(content))`` is not a lower bound on that body: enough
        edge whitespace can make the raw aggregate exceed the cap while the
        actual prompt remains small.
        """
        components.llm = _FakeLLM(response="trimmed exact summary")
        components.config.session_summary.min_chunks = 1
        components.config.session_summary.max_input_chars = 80
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        padded = make_chunk(
            content=(" " * 200) + ("\n\t" * 100) + "TRIMMED-CONTENT" + (" \n" * 200),
            source="trimmed.md",
        )
        await app.storage.upsert_chunks([padded])
        await self._record_write_event(app, session_id, [str(padded.id)])

        raw_count, raw_chars = await app.storage.sum_chunk_content_chars([padded.id])
        assert raw_count == 1
        assert raw_chars > components.config.session_summary.max_input_chars

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "Auto summary:" in out
        assert "too large" not in out
        assert len(components.llm.calls) == 1
        assert "TRIMMED-CONTENT" in components.llm.calls[0][0]

    @pytest.mark.asyncio
    async def test_auto_summary_reaches_unbound_session_writes(self, components):
        """#1876: provenance crosses a configured default-namespace redirect.

        The session row still says ``default`` while the indexing engine
        routes the real write into ``team-default``. Namespace/time recall
        therefore misses all six chunks; only the marked event ids can make
        the summary fire.
        """
        components.llm = _FakeLLM(response="The session set up alpha beta gamma notes.")
        components.config.namespace.default_namespace = "team-default"
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert app.current_agent_id is None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        index_out = await mem_index(path=str(memory_dir), ctx=ctx)  # type: ignore[arg-type]
        assert "agent-runtime:default" not in index_out
        written = await app.storage.recall_chunks(limit=20)
        assert {chunk.metadata.namespace for chunk in written} == {"team-default"}

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "below min_chunks" not in out
        assert f"archive:session:{session_id}" in out
        assert components.llm.calls, "LLM provider should have been invoked"

    @pytest.mark.asyncio
    async def test_namespace_rules_scatter_one_write_and_query_ids_stay_out(self, components):
        """One mem_index may scatter files, but only its marked ids belong in the prompt."""
        from memtomem.config import NamespaceConfig, NamespacePolicyRule
        from memtomem.indexing.engine import _build_exclude_spec

        components.llm = _FakeLLM(response="cross-namespace summary")
        components.config.session_summary.min_chunks = 2
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        alpha_dir = memory_dir / "alpha"
        beta_dir = memory_dir / "beta"
        alpha_dir.mkdir()
        beta_dir.mkdir()
        (alpha_dir / "a.md").write_text("# Alpha\n\nALPHA-WRITE", encoding="utf-8")
        (beta_dir / "b.md").write_text("# Beta\n\nBETA-WRITE", encoding="utf-8")

        rules = [
            NamespacePolicyRule(path_glob=f"{alpha_dir.as_posix()}/**", namespace="team-alpha"),
            NamespacePolicyRule(path_glob=f"{beta_dir.as_posix()}/**", namespace="team-beta"),
        ]
        app.index_engine._ns_config = NamespaceConfig(rules=rules)
        app.index_engine._ns_rule_specs = [
            (_build_exclude_spec([rule.path_glob]), rule) for rule in rules
        ]
        await mem_index(path=str(memory_dir), ctx=ctx)  # type: ignore[arg-type]

        scattered = await app.storage.recall_chunks(limit=20)
        assert {chunk.metadata.namespace for chunk in scattered} == {"team-alpha", "team-beta"}

        unrelated = make_chunk(content="UNRELATED-QUERY-RESULT", namespace="default")
        await app.storage.upsert_chunks([unrelated])
        await app.storage.add_session_event(
            session_id,
            "query",
            "query result",
            [str(unrelated.id)],
            {"kind": "query"},
        )

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "Auto summary:" in out
        prompt = components.llm.calls[0][0]
        assert "ALPHA-WRITE" in prompt
        assert "BETA-WRITE" in prompt
        assert "UNRELATED-QUERY-RESULT" not in prompt

    @pytest.mark.asyncio
    async def test_marked_zero_write_session_does_not_widen_to_namespace(self, components):
        """A complete marked session with no write events authoritatively wrote nothing."""
        components.llm = _FakeLLM()
        components.config.session_summary.min_chunks = 1
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        await app.storage.upsert_chunks(
            [make_chunk(content="CONCURRENT-UNRELATED", namespace="default")]
        )

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "below min_chunks" in out
        assert not components.llm.calls

    @pytest.mark.asyncio
    async def test_incomplete_provenance_uses_legacy_namespace_fallback(self, components):
        components.llm = _FakeLLM(response="fallback summary")
        components.config.session_summary.min_chunks = 1
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        legacy = make_chunk(content="LEGACY-NAMESPACE-INPUT", namespace="agent-runtime:planner")
        exact = make_chunk(content="SHORT-EXACT-INPUT", namespace="elsewhere")
        await app.storage.upsert_chunks([legacy, exact])
        await self._record_write_event(app, session_id, [str(exact.id)])
        await app.storage.update_session_metadata(session_id, {"provenance_incomplete": True})

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        prompt = components.llm.calls[0][0]
        assert "LEGACY-NAMESPACE-INPUT" in prompt
        assert "SHORT-EXACT-INPUT" not in prompt

    @pytest.mark.asyncio
    async def test_unmarked_legacy_session_keeps_namespace_fallback(self, components):
        """CLI/LangGraph-created rows have no marker and retain the old selection path."""
        components.llm = _FakeLLM(response="legacy summary")
        components.config.session_summary.min_chunks = 1
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await app.storage.create_session("legacy-session", "planner", "legacy-ns")
        app.current_session_id = "legacy-session"
        app.current_agent_id = "planner"
        await app.storage.upsert_chunks(
            [make_chunk(content="UNMARKED-LEGACY-INPUT", namespace="legacy-ns")]
        )

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "UNMARKED-LEGACY-INPUT" in components.llm.calls[0][0]

    @pytest.mark.asyncio
    async def test_drain_timeout_is_seen_by_auto_summary_consumer(self, components, monkeypatch):
        """The timeout flag is written during end_session, after the old row read point."""
        from memtomem.server.tools import session as session_mod

        monkeypatch.setattr(session_mod, "_WRITE_DRAIN_TIMEOUT_S", 0.01)
        components.llm = _FakeLLM(response="timeout fallback summary")
        components.config.session_summary.min_chunks = 1
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        legacy = make_chunk(content="TIMEOUT-LEGACY-INPUT", namespace="agent-runtime:planner")
        exact = make_chunk(content="TIMEOUT-EXACT-INPUT", namespace="elsewhere")
        await app.storage.upsert_chunks([legacy, exact])
        await self._record_write_event(app, session_id, [str(exact.id)])

        held = app.write_in_flight()
        await held.__aenter__()
        try:
            out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        finally:
            await held.__aexit__(None, None, None)

        assert "writes still in flight" in out
        prompt = components.llm.calls[0][0]
        assert "TIMEOUT-LEGACY-INPUT" in prompt
        assert "TIMEOUT-EXACT-INPUT" not in prompt

    @pytest.mark.asyncio
    async def test_write_started_during_llm_is_outside_the_sealed_session(self, components):
        """A post-snapshot write must not invalidate a persisted archive.

        The public handles stay live while the LLM runs so namespace routing
        remains stable. Provenance is already sealed, though: the late write
        lands in the same agent namespace without joining the closing
        session or racing a late ``provenance_incomplete`` flag against the
        archive write.
        """

        class _BlockingLLM(_FakeLLM):
            def __init__(self) -> None:
                super().__init__(response="sealed session summary")
                self.started = asyncio.Event()
                self.release = asyncio.Event()

            async def generate(
                self, prompt: str, *, system: str = "", max_tokens: int = 1024
            ) -> str:
                self.calls.append((prompt, system, max_tokens))
                self.started.set()
                await self.release.wait()
                return self.response

        llm = _BlockingLLM()
        components.llm = llm
        components.config.session_summary.min_chunks = 1
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        self._seed_chunks(memory_dir, count=1, prefix="before-seal")
        await self._index_dir(ctx, memory_dir, namespace=None)

        ender = asyncio.create_task(mem_session_end(ctx=ctx))  # type: ignore[arg-type]
        await asyncio.wait_for(llm.started.wait(), timeout=2.0)

        late_path = memory_dir / "late-after-snapshot.md"
        late_path.write_text("# Late\n\nLATE-AFTER-SNAPSHOT", encoding="utf-8")
        late_out = await mem_index(path=str(late_path), ctx=ctx)  # type: ignore[arg-type]
        assert "Indexing complete" in late_out
        assert "agent-runtime:planner" in {
            chunk.metadata.namespace
            for chunk in await app.storage.recall_chunks(limit=20)
            if "LATE-AFTER-SNAPSHOT" in chunk.content
        }

        provenance_events = [
            event
            for event in await app.storage.get_session_events(session_id)
            if (event.get("metadata") or {}).get("provenance") == PROVENANCE_KIND
        ]
        assert len(provenance_events) == 1
        row = await app.storage.get_session(session_id)
        assert "provenance_incomplete" not in row["metadata"]

        llm.release.set()
        out = await ender

        assert f"archive:session:{session_id}" in out
        assert "LATE-AFTER-SNAPSHOT" not in llm.calls[0][0]

    @pytest.mark.asyncio
    async def test_malformed_provenance_falls_back_without_logging_value(self, components, caplog):
        components.llm = _FakeLLM(response="safe fallback")
        components.config.session_summary.min_chunks = 1
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        legacy = make_chunk(content="MALFORMED-FALLBACK", namespace="agent-runtime:planner")
        await app.storage.upsert_chunks([legacy])
        secret_shaped_bad_id = "sk-secret-shaped-not-a-uuid"
        await self._record_write_event(app, session_id, [secret_shaped_bad_id])

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "MALFORMED-FALLBACK" in components.llm.calls[0][0]
        assert "reason=malformed_chunk_id" in caplog.text
        assert secret_shaped_bad_id not in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reindex", ["append", "watcher", "unchanged"])
    async def test_heading_change_under_recorded_id(self, bm25_only_components, reindex):
        from memtomem.server.tools.memory_crud import mem_add

        comp, directory = bm25_only_components
        comp.llm = _FakeLLM()
        comp.config.session_summary.min_chunks = 1
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)
        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        sid = app.current_session_id
        assert sid is not None
        body = " ".join(f"word{i}" for i in range(260))
        await mem_add(content="zqone " + body, title="Rejected", tags=["t"], file="a.md", ctx=ctx)  # type: ignore[arg-type]
        path = directory / "a.md"
        (original,) = await app.storage.list_chunks_by_source(path)
        if reindex != "unchanged":
            text = path.read_text(encoding="utf-8")
            path.write_text(text.replace("## Rejected", "## Approved"), encoding="utf-8")
        if reindex == "watcher":
            await app.index_engine.index_file(path, ingress_guarded=True)
        else:
            await mem_add(content="zqtwo " + body, title="Other", tags=["t"], file="a.md", ctx=ctx)  # type: ignore[arg-type]

        chunks = await app.storage.list_chunks_by_source(path)
        current = next(c for c in chunks if c.id == original.id)
        assert (current.metadata.heading_hierarchy == original.metadata.heading_hierarchy) == (
            reindex == "unchanged"
        )
        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        row = await app.storage.get_session(sid)
        if reindex == "unchanged":
            assert comp.llm.calls
            assert row["metadata"]["summary_provenance"] == SUMMARY_PROVENANCE_EXACT
        else:
            assert not comp.llm.calls
            assert row["metadata"]["provenance_incomplete"]
            assert "summary_provenance" not in row["metadata"]

    @pytest.mark.asyncio
    async def test_repeated_bulk_index_cannot_mask_earlier_heading(self, bm25_only_components):
        comp, directory = bm25_only_components
        comp.llm = _FakeLLM()
        comp.config.session_summary.min_chunks = 1
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)
        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        sid = app.current_session_id
        assert sid is not None
        self._seed_chunks(directory, count=2)
        await self._index_dir(ctx, directory, namespace=None)
        path = directory / "auto-00.md"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("# Note 0", "# Revised"), encoding="utf-8")
        await self._index_dir(ctx, directory, namespace=None)

        first, second = [
            e
            for e in await app.storage.get_session_events(sid)
            if e["metadata"].get("provenance") == PROVENANCE_KIND
        ]
        assert len(first["chunk_ids"]) == 2
        assert len(second["chunk_ids"]) == 1
        assert second["chunk_ids"][0] in first["chunk_ids"]
        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        assert not comp.llm.calls
        assert (await app.storage.get_session(sid))["metadata"]["provenance_incomplete"]

    @pytest.mark.asyncio
    async def test_deleted_provenance_id_shortfall_falls_back(self, components, caplog):
        components.llm = _FakeLLM(response="shortfall fallback")
        components.config.session_summary.min_chunks = 1
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        legacy = make_chunk(content="SHORTFALL-FALLBACK", namespace="agent-runtime:planner")
        deleted = make_chunk(content="DELETED-EXACT", namespace="elsewhere")
        await app.storage.upsert_chunks([legacy, deleted])
        await self._record_write_event(app, session_id, [str(deleted.id)])
        await app.storage.delete_chunks([deleted.id])

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "SHORTFALL-FALLBACK" in components.llm.calls[0][0]
        assert "reason=chunk_id_shortfall" in caplog.text

    @pytest.mark.asyncio
    async def test_provenance_hydrates_more_than_legacy_limit(self, components):
        components.llm = _FakeLLM(response="large exact set")
        components.config.session_summary.min_chunks = 201
        components.config.session_summary.max_input_chars = 200_000
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        chunks = [
            make_chunk(content=f"TINY-WRITE-{i:03d}", namespace=f"spread-{i % 3}")
            for i in range(205)
        ]
        await app.storage.upsert_chunks(chunks)
        await self._record_write_event(app, session_id, [str(chunk.id) for chunk in chunks])

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        prompt = components.llm.calls[0][0]
        assert "(205 total, newest first)" in prompt
        assert "TINY-WRITE-000" in prompt
        assert "TINY-WRITE-204" in prompt

    @pytest.mark.asyncio
    async def test_formatter_overhead_still_enforces_exact_size_limit(self, components):
        components.llm = _FakeLLM()
        components.config.session_summary.min_chunks = 1
        components.config.session_summary.max_input_chars = 2
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        chunk = make_chunk(content="x", source="a-very-long-source-path.md")
        await app.storage.upsert_chunks([chunk])
        await self._record_write_event(app, session_id, [str(chunk.id)])

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "too large" in out
        assert not components.llm.calls

    def test_provenance_id_collection_ignores_queries_and_deduplicates(self):
        from memtomem.session_provenance import collect_provenance_chunk_ids

        chunk_id = make_chunk().id
        events = [
            {
                "metadata": {"kind": "query"},
                "chunk_ids": [str(make_chunk().id)],
            },
            {
                "metadata": {"provenance": PROVENANCE_KIND, "chunk_count": 1},
                "chunk_ids": [str(chunk_id)],
            },
            {
                "metadata": {"provenance": PROVENANCE_KIND, "chunk_count": 1},
                "chunk_ids": [str(chunk_id)],
            },
        ]

        ids, reason = collect_provenance_chunk_ids(events)

        assert ids == [chunk_id]
        assert reason is None

    def test_provenance_id_collection_rejects_truncated_event(self):
        from memtomem.session_provenance import collect_provenance_chunk_ids

        event = {
            "metadata": {
                "provenance": PROVENANCE_KIND,
                "chunk_count": 2,
                "truncated": True,
            },
            "chunk_ids": [str(make_chunk().id)],
        }

        ids, reason = collect_provenance_chunk_ids([event])

        assert ids == []
        assert reason == "incomplete_event"

    @pytest.mark.asyncio
    async def test_unbound_session_summary_chunk_has_no_agent(self, components):
        """The archive chunk records ``agent_id: null`` and drops the
        ``agent=<id>`` tag rather than claiming a ``default`` owner."""
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        await mem_session_end(summary="unbound run notes", ctx=ctx)  # type: ignore[arg-type]

        base = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        files = list((base / "sessions").rglob(f"{session_id}.md"))
        assert len(files) == 1
        body = files[0].read_text(encoding="utf-8")
        assert "agent_id: null" in body
        assert "agent=default" not in body

    @pytest.mark.asyncio
    async def test_explicit_summary_skips_auto_path(self, components):
        components.llm = _FakeLLM(response="WOULD-NOT-SHOW")
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        out = await mem_session_end(  # type: ignore[arg-type]
            summary="manual override", ctx=ctx
        )
        assert "manual override" in out
        assert "WOULD-NOT-SHOW" not in out
        assert not components.llm.calls

    @pytest.mark.asyncio
    async def test_summary_links_written_for_auto_path(self, components):
        """Phase B-2: auto path writes ``link_type='summarizes'`` rows
        from the summary chunk back to each source chunk it summarized.
        """
        components.llm = _FakeLLM(response="auto-generated summary text")
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        source_chunks = await app.storage.recall_chunks(limit=100)
        source_ids = {
            c.id for c in source_chunks if c.metadata.namespace == "agent-runtime:planner"
        }
        assert len(source_ids) >= 5

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        # Each source chunk should have a (target_id, "summarizes") row
        # whose source_id points at a single common summary chunk.
        link_sources: set = set()
        linked_targets: set = set()
        for tid in source_ids:
            link = await app.storage.get_chunk_link(tid, link_type="summarizes")
            if link is not None:
                link_sources.add(link.source_id)
                linked_targets.add(tid)

        assert linked_targets == source_ids, "every source chunk should have a summarizes link"
        assert len(link_sources) == 1, "all links should share one summary chunk_id"

    @pytest.mark.asyncio
    async def test_summary_links_respect_cap(self, components):
        """Phase B-2: ``max_summary_links`` caps fanout — newest first,
        tail dropped. With 6 source chunks and cap=3, exactly 3 links
        land (and they correspond to the 3 newest chunks, since
        ``recall_chunks`` returns newest-first).
        """
        components.llm = _FakeLLM(response="cap test summary")
        components.config.session_summary.max_summary_links = 3
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        # Verify cap count AND that linked chunks are a subset of the
        # session's source chunks (catches a bug that would link
        # arbitrary chunks not in the recall_chunks output). Which 3
        # survive the cap is decided by ``recall_chunks``' total order:
        # ``ORDER BY created_at DESC, <scope priority>, id DESC`` (#516).
        # created_at now carries microsecond precision, so same-batch rows
        # normally differ on the first key already; ``id DESC`` still
        # settles exact-equal timestamps. The selection is reproducible
        # and asserted exactly below.
        planner_chunks = [
            c
            for c in await app.storage.recall_chunks(limit=100)
            if c.metadata.namespace == "agent-runtime:planner"
        ]
        planner_ids = {c.id for c in planner_chunks}
        linked_ids = {
            cid
            for cid in planner_ids
            if await app.storage.get_chunk_link(cid, link_type="summarizes") is not None
        }
        assert len(linked_ids) == 3, f"expected cap=3 links, got {len(linked_ids)}"
        assert linked_ids.issubset(planner_ids), (
            "linked targets must come from the session's source chunks"
        )
        # "Newest 3" per the same total order recall_chunks uses (equal
        # scope priority here): created_at DESC, then id DESC.
        expected = {
            c.id
            for c in sorted(planner_chunks, key=lambda c: (c.created_at, str(c.id)), reverse=True)[
                :3
            ]
        }
        assert linked_ids == expected, (
            "cap selection diverged from recall_chunks' created_at DESC, id DESC order"
        )

    @pytest.mark.asyncio
    async def test_summary_links_skipped_for_manual_summary(self, components):
        """Manual ``summary=`` does not collect source chunks, so the
        Phase B-2 link-writer must not run (no fake links pointing
        from the archive chunk to arbitrary unrelated chunks).
        """
        components.llm = _FakeLLM()
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        await mem_session_end(summary="manual", ctx=ctx)  # type: ignore[arg-type]

        source_chunks = await app.storage.recall_chunks(limit=100)
        for c in source_chunks:
            if c.metadata.namespace != "agent-runtime:planner":
                continue
            link = await app.storage.get_chunk_link(c.id, link_type="summarizes")
            assert link is None, "manual summary path must not write summarizes links"


class TestSessionSummaryProvenanceRecording:
    """``mem_session_end`` stamps how the persisted summary was chosen —
    ``summary_provenance`` in {manual, exact, fallback} — so a consumer can
    tell an exactly-recorded summary from an inferred one, or an unrecorded
    origin (absent) from either. The marker and the summary text land in one
    write, never in disagreeing halves (#1913).
    """

    @pytest.mark.asyncio
    async def test_manual_summary_records_manual(self, components):
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        await mem_session_end(summary="hand-written notes", ctx=ctx)  # type: ignore[arg-type]

        row = await app.storage.get_session(session_id)
        assert row["summary"] == "hand-written notes"
        assert row["metadata"]["summary_provenance"] == SUMMARY_PROVENANCE_MANUAL

    @pytest.mark.asyncio
    async def test_manual_summary_records_manual_with_no_memory_dir(self, components):
        """A project-only config has no memory dir, so the guard scans the raw
        summary and there is no archive — the row is the only surface. A clean
        summary still lands with its ``manual`` marker."""
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        app.config.indexing.memory_dirs = []

        await mem_session_end(summary="hand-written notes", ctx=ctx)  # type: ignore[arg-type]

        row = await app.storage.get_session(session_id)
        assert row["summary"] == "hand-written notes"
        assert row["metadata"]["summary_provenance"] == SUMMARY_PROVENANCE_MANUAL

    @pytest.mark.asyncio
    async def test_auto_exact_records_exact_and_writes_the_row_summary(self, components):
        """The write-provenance path stamps ``exact`` and makes the session
        row authoritative — the generated text lands on ``summary``, which
        the auto path historically left ``None``."""
        components.llm = _FakeLLM(response="The session set up alpha beta gamma notes.")
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        row = await app.storage.get_session(session_id)
        assert row["summary"] == "The session set up alpha beta gamma notes."
        assert row["metadata"]["summary_provenance"] == SUMMARY_PROVENANCE_EXACT

    @pytest.mark.asyncio
    async def test_auto_fallback_records_fallback(self, components):
        """An incomplete marker forces the namespace/time scan — recorded
        as ``fallback``, not ``exact``."""
        components.llm = _FakeLLM(response="fallback summary")
        components.config.session_summary.min_chunks = 1
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        legacy = make_chunk(content="LEGACY-NAMESPACE-INPUT", namespace="agent-runtime:planner")
        await app.storage.upsert_chunks([legacy])
        await app.storage.update_session_metadata(session_id, {"provenance_incomplete": True})

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        row = await app.storage.get_session(session_id)
        assert row["summary"] == "fallback summary"
        assert row["metadata"]["summary_provenance"] == SUMMARY_PROVENANCE_FALLBACK

    @pytest.mark.asyncio
    async def test_skipped_summary_records_no_provenance(self, components):
        """No summary produced → the origin key is absent (unknown), never
        a marker with nothing to describe."""
        components.llm = _FakeLLM()
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=2)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        assert "below min_chunks" in out

        row = await app.storage.get_session(session_id)
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]

    @pytest.mark.asyncio
    async def test_auto_ended_session_records_no_provenance(self, components):
        """A superseded session carries the ``[auto-ended: …]`` system line,
        not a content summary — its origin stays absent."""
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="first", ctx=ctx)  # type: ignore[arg-type]
        first_id = app.current_session_id
        assert first_id is not None

        await mem_session_start(agent_id="second", ctx=ctx)  # type: ignore[arg-type]

        row = await app.storage.get_session(first_id)
        assert row["summary"].startswith("[auto-ended:")
        assert "summary_provenance" not in row["metadata"]

    @pytest.mark.asyncio
    async def test_finalize_failure_leaves_no_contradictory_row(self, components, monkeypatch):
        """If the authoritative finalize write fails, the row keeps
        ``summary=None`` with no marker — absent reads as unknown, never a
        provenance claim without a summary."""
        components.llm = _FakeLLM(response="doomed auto summary")
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        async def boom(*args, **kwargs):
            raise RuntimeError("finalize write failed")

        monkeypatch.setattr(app.storage, "finalize_session_summary", boom)

        # Teardown must still complete despite the best-effort finalize failing.
        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        row = await app.storage.get_session(session_id)
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]

    @pytest.mark.asyncio
    async def test_finalize_on_a_vanished_row_is_logged_not_silent(
        self, components, monkeypatch, caplog
    ):
        """A finalize that reports no row (the session vanished mid-teardown —
        external tampering or a backend bug) drops the generated summary, so
        it is logged rather than swallowed. Teardown still completes."""
        components.llm = _FakeLLM(response="an auto summary with nowhere to land")
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        async def no_row(*args, **kwargs):
            return False

        monkeypatch.setattr(app.storage, "finalize_session_summary", no_row)

        with caplog.at_level("WARNING"):
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert components.llm.calls, "auto path must have fired"
        assert "session_summary_finalize_no_row" in caplog.text
        assert session_id in caplog.text


class TestSessionSummaryRedactionGate:
    """A blocked summary is rejected before it reaches any surface — the row,
    the archive file, or the response — by one fail-closed guard decision.
    """

    def test_guard_blocks_a_secret_shaped_summary(self, bm25_only_components):
        from memtomem.server.tools.session import _guard_and_prepare_summary

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        secret = "hf" + "_FAKEfake0123456789FAKEfake01234567"

        blocked, _prepared = _guard_and_prepare_summary(
            app,
            session_id="redactiontest",
            agent_id="tester",
            summary=f"api token: {secret}",
            event_counts={"note": 1},
            force_unsafe=False,
        )
        assert blocked is True

    def test_guard_scans_the_frontmatter_not_just_the_summary(self, bm25_only_components):
        """The archive payload embeds ``agent_id`` — a valid-but-possibly
        secret-shaped field. A clean summary must still block when the
        frontmatter carries a secret, or a project-shared archive would leak
        it."""
        from memtomem.server.tools.session import _guard_and_prepare_summary

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        secret = "hf" + "_FAKEfake0123456789FAKEfake01234567"

        blocked, _prepared = _guard_and_prepare_summary(
            app,
            session_id="agentidtest",
            agent_id=secret,
            summary="an ordinary summary with no secrets in it",
            event_counts={"note": 1},
            force_unsafe=False,
        )
        assert blocked is True

    def test_guard_passes_clean_text(self, bm25_only_components):
        from memtomem.server.tools.session import _guard_and_prepare_summary

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)

        blocked, prepared = _guard_and_prepare_summary(
            app,
            session_id="cleantest",
            agent_id="tester",
            summary="an ordinary summary with no secrets",
            event_counts={"note": 1},
            force_unsafe=False,
        )
        assert blocked is False
        assert prepared is not None  # memory dir configured → archive prepared

    def test_guard_fails_closed_when_evaluation_raises(self, bm25_only_components, monkeypatch):
        """A guard that cannot render a decision must block, not pass. Proving
        a summary safe is a precondition for persisting it; an error is not a
        pass."""
        from memtomem.server.tools.session import _guard_and_prepare_summary

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)

        def boom(*args, **kwargs):
            raise RuntimeError("scope resolution failed")

        # _guard_and_prepare_summary imports classify_scope from the source at
        # call time, so patch it there.
        monkeypatch.setattr("memtomem.config.classify_scope", boom)

        blocked, prepared = _guard_and_prepare_summary(
            app,
            session_id="errtest",
            agent_id="tester",
            summary="ordinary text that would otherwise pass",
            event_counts={"note": 1},
            force_unsafe=False,
        )
        assert blocked is True
        assert prepared is None

    @pytest.mark.asyncio
    async def test_blocked_manual_summary_leaves_the_row_absent(self, bm25_only_components):
        """A blocked manual summary must be withheld from the row too, not
        just the archive — the row column is exposed over the HTTP API. It is
        preflighted before the row write, so a block leaves the row absent."""
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)
        secret = "hf" + "_FAKEfake0123456789FAKEfake01234567"

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        out = await mem_session_end(  # type: ignore[arg-type]
            summary=f"api token: {secret}", ctx=ctx
        )

        row = await app.storage.get_session(session_id)
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]
        assert secret not in out
        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        assert not list((memory_dir / "sessions").rglob(f"{session_id}.md"))

    @pytest.mark.asyncio
    async def test_manual_summary_row_stays_absent_when_the_guard_raises(
        self, bm25_only_components, monkeypatch
    ):
        """A guard exception on the manual path is fail-closed too: the
        summary and marker are withheld from the row."""
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        def boom(*args, **kwargs):
            raise RuntimeError("scope resolution failed")

        monkeypatch.setattr("memtomem.config.classify_scope", boom)

        await mem_session_end(summary="ordinary manual notes", ctx=ctx)  # type: ignore[arg-type]

        row = await app.storage.get_session(session_id)
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]

    @pytest.mark.asyncio
    async def test_auto_summary_row_stays_absent_when_the_guard_raises(
        self, bm25_only_components, monkeypatch
    ):
        """End to end: a guard that raises must not let the auto summary reach
        the row. The fail-closed decision blocks the finalize."""
        comp, _ = bm25_only_components
        comp.llm = _FakeLLM(response="a perfectly ordinary auto summary")
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        def boom(*args, **kwargs):
            raise RuntimeError("scope resolution failed")

        monkeypatch.setattr("memtomem.config.classify_scope", boom)

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert comp.llm.calls, "auto path must have fired"
        row = await app.storage.get_session(session_id)
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]

    @pytest.mark.asyncio
    async def test_blocked_auto_summary_leaves_the_row_absent(self, bm25_only_components):
        """A secret-shaped LLM summary must not reach the session row: the
        row's ``summary`` is exposed over the HTTP API, so finalizing it
        before the redaction guard would leak past the block. Row stays
        absent — no summary text, no marker — and the text is not echoed."""
        comp, _ = bm25_only_components
        secret = "hf" + "_FAKEfake0123456789FAKEfake01234567"
        comp.llm = _FakeLLM(response=f"leaked token {secret}")
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert comp.llm.calls, "auto path must have fired for this test to mean anything"
        row = await app.storage.get_session(session_id)
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]
        assert secret not in out
        assert not list((memory_dir / "sessions").rglob(f"{session_id}.md"))

    @pytest.mark.asyncio
    async def test_blocked_auto_summary_with_no_memory_dir_still_guards_the_row(
        self, bm25_only_components
    ):
        """A project-only config has no memory dir, so the archive write
        returns before scanning — the row finalize must scan independently
        rather than becoming the one unguarded destination."""
        comp, _ = bm25_only_components
        secret = "hf" + "_FAKEfake0123456789FAKEfake01234567"
        comp.llm = _FakeLLM(response=f"leaked token {secret}")
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        session_id = app.current_session_id
        assert session_id is not None

        memory_dir = Path(app.config.indexing.memory_dirs[0]).expanduser().resolve()
        TestSessionSummaryPhaseB._seed_chunks(memory_dir, count=6)
        await TestSessionSummaryPhaseB()._index_dir(
            ctx, memory_dir, namespace="agent-runtime:planner"
        )

        # Drop the memory dir only now, after the source chunks are indexed,
        # so the auto path still fires but the archive write short-circuits.
        app.config.indexing.memory_dirs = []

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert comp.llm.calls, "auto path must have fired for this test to mean anything"
        row = await app.storage.get_session(session_id)
        assert row["summary"] is None
        assert "summary_provenance" not in row["metadata"]
        assert secret not in out


class TestSessionTransitionDrain:
    """A session transition waits for in-flight session-bound writes.

    Teardown builds its event counts (and, later, its summary inputs) from
    a snapshot of the session's events. A write admitted before the
    transition but still persisting would be missing from that snapshot,
    so start and end both drain first.
    """

    @pytest.mark.asyncio
    async def test_zero_write_session_ends_without_waiting(self, components):
        """The idle case must be instant.

        ``asyncio.Event()`` starts *cleared*, so a naively-constructed
        gauge would make every ordinary session block for the full drain
        timeout and then report a partial drain that never happened.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        started = asyncio.get_running_loop().time()
        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        elapsed = asyncio.get_running_loop().time() - started

        assert "Session ended" in out
        assert "writes still in flight" not in out
        assert elapsed < 1.0  # nowhere near _WRITE_DRAIN_TIMEOUT_S

    @pytest.mark.asyncio
    async def test_end_waits_for_an_in_flight_write(self, components):
        """The drain must cover the *whole* write, not just its indexing.

        A gauge released before the write's session bookkeeping lands
        would let teardown observe idle, snapshot the events, and miss a
        row written a moment later — so this parks inside the gauge and
        asserts teardown had not snapshotted yet.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        in_write = asyncio.Event()
        release = asyncio.Event()
        snapshot_taken = asyncio.Event()
        real_events = app.storage.get_session_events

        async def watched_events(session_id):
            snapshot_taken.set()
            return await real_events(session_id)

        app.storage.get_session_events = watched_events  # type: ignore[method-assign]

        async def slow_write():
            async with app.write_in_flight():
                in_write.set()
                await release.wait()

        writer = asyncio.create_task(slow_write())
        await in_write.wait()
        ender = asyncio.create_task(mem_session_end(ctx=ctx))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)

        assert not snapshot_taken.is_set(), "teardown snapshotted before the write landed"

        release.set()
        await writer
        out = await ender

        assert snapshot_taken.is_set()
        assert "Session ended" in out
        assert "writes still in flight" not in out

    @pytest.mark.asyncio
    async def test_drain_ignores_writes_admitted_after_it_started(self, components):
        """The drain waits for the writes already in flight, not for the
        stream to go quiet — otherwise a steady trickle of writes could
        stall a teardown indefinitely."""
        app = AppContext.from_components(components)

        before = app.write_in_flight()
        await before.__aenter__()
        waiter = asyncio.create_task(app.wait_writes_drained(2.0))
        await asyncio.sleep(0)  # park the waiter

        after = app.write_in_flight()
        await after.__aenter__()
        await before.__aexit__(None, None, None)

        assert await waiter is True
        await after.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_drain_holds_until_a_pre_existing_write_lands(self, components):
        """Other writers churning through must not release the waiter.

        A plain "nothing in flight" event cannot express this safely:
        ``Event.wait()`` returns as soon as it is woken and never
        re-checks, so a set/clear pair between two writers can hand the
        waiter a success it did not earn.
        """
        app = AppContext.from_components(components)

        held = app.write_in_flight()
        await held.__aenter__()
        waiter = asyncio.create_task(app.wait_writes_drained(2.0))
        await asyncio.sleep(0)

        for _ in range(3):
            churn = app.write_in_flight()
            await churn.__aenter__()
            await churn.__aexit__(None, None, None)
            await asyncio.sleep(0)

        assert not waiter.done(), "drain returned while a pre-existing write was open"

        await held.__aexit__(None, None, None)
        assert await waiter is True

    @pytest.mark.asyncio
    async def test_a_failed_write_still_releases_its_ticket(self, components):
        """A raising write must not wedge every later drain."""
        app = AppContext.from_components(components)

        with pytest.raises(RuntimeError):
            async with app.write_in_flight():
                raise RuntimeError("write blew up")

        assert app._open_write_tickets == set()
        assert await app.wait_writes_drained(0.05) is True

    @pytest.mark.asyncio
    async def test_drain_timeout_is_reported_not_swallowed(self, components, monkeypatch):
        """A write that outlasts the drain shortens the event counts, so
        the response has to say so rather than present them as complete."""
        from memtomem.server.tools import session as session_mod

        monkeypatch.setattr(session_mod, "_WRITE_DRAIN_TIMEOUT_S", 0.05)
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        release = asyncio.Event()
        in_write = asyncio.Event()

        async def stuck_write():
            async with app.write_in_flight():
                in_write.set()
                await release.wait()

        writer = asyncio.create_task(stuck_write())
        await in_write.wait()

        out = await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

        assert "writes still in flight" in out
        release.set()
        await writer

    @pytest.mark.asyncio
    async def test_a_parked_end_does_not_block_a_second_end(self, components):
        """The claim is taken before the transition lock, on purpose.

        Holding the transition lock across the entry check would turn the
        at-most-once early return into a wait on the in-flight teardown —
        and a deadlock whenever that teardown is parked.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        entered = asyncio.Event()
        release = asyncio.Event()
        real_events = app.storage.get_session_events
        first = True

        async def gated_events(session_id):
            nonlocal first
            if first:
                first = False
                entered.set()
                await release.wait()
            return await real_events(session_id)

        app.storage.get_session_events = gated_events  # type: ignore[method-assign]

        t1 = asyncio.create_task(mem_session_end(ctx=ctx))  # type: ignore[arg-type]
        await entered.wait()

        out2 = await asyncio.wait_for(mem_session_end(ctx=ctx), timeout=5)  # type: ignore[arg-type]

        assert out2 == "No active session."
        release.set()
        assert "Session ended" in await t1

    @pytest.mark.asyncio
    async def test_a_start_skips_a_session_an_end_already_claimed(self, components):
        """Start supersedes by ending the previous session — but not one a
        concurrent ``mem_session_end`` has already claimed, or the
        effectful phase would run twice for the same session.

        The claim is taken *outside* the transition lock, so a start can
        genuinely win the lock while an end holds only the claim. That
        window is reproduced directly by seeding ``_ending_session_ids``
        — racing the two calls does not reach this branch, because the
        end takes the transition lock before the start can look.
        """
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        claimed = app.current_session_id
        assert claimed is not None

        end_calls: list[str] = []
        real_end = app.storage.end_session

        async def counting_end(session_id, summary, metadata):
            end_calls.append(session_id)
            return await real_end(session_id, summary, metadata)

        app.storage.end_session = counting_end  # type: ignore[method-assign]
        app._ending_session_ids.add(claimed)  # an end owns this session

        out = await mem_session_start(agent_id="coder", ctx=ctx)  # type: ignore[arg-type]

        assert end_calls == [], "start ended a session an end had already claimed"
        assert "auto-ended" not in out
        assert app.current_session_id != claimed
        # The claim belongs to the end; the start must leave it alone.
        assert claimed in app._ending_session_ids

    @pytest.mark.asyncio
    async def test_two_concurrent_starts_leave_one_active_session(self, components):
        """The transition lock's primary job. ``_ending_session_ids`` makes
        *ending* at-most-once but says nothing about which start wins, so
        without serialization one start could publish its handle over the
        other's and orphan a row that was never ended."""
        app = AppContext.from_components(components)
        ctx = _StubCtx(app)
        await mem_session_start(agent_id="first", ctx=ctx)  # type: ignore[arg-type]

        await asyncio.gather(
            mem_session_start(agent_id="second", ctx=ctx),  # type: ignore[arg-type]
            mem_session_start(agent_id="third", ctx=ctx),  # type: ignore[arg-type]
        )

        rows = await app.storage.list_sessions()
        active = [r for r in rows if r["ended_at"] is None]
        assert len(rows) == 3
        assert [r["id"] for r in active] == [app.current_session_id]


class TestSessionNamespaceBindsNewSourcesOnly:
    """#2104: a session binds writes, not a whole tree.

    ``mem_index`` used to hand the session's namespace to the engine as an
    *explicit* one, and an explicit namespace beats preservation — so a
    forced re-index inside a session restamped every file it re-embedded,
    including files another agent wrote. The session namespace now reaches
    only sources with no stored rows, which keeps the #2004 write-routing
    contract without letting it move existing content.
    """

    @staticmethod
    async def _namespaces_of(app: AppContext, path: Path) -> list[str]:
        return await app.storage.namespaces_for_source(path)

    @pytest.mark.asyncio
    async def test_force_reindex_keeps_pre_existing_files_where_they_are(
        self, bm25_only_components
    ):
        comp, memory_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)

        existing = memory_dir / "existing.md"
        existing.write_text("# Existing\n\nIndexed before any session started.\n")
        await mem_index(path=str(memory_dir), ctx=ctx)  # type: ignore[arg-type]
        assert await self._namespaces_of(app, existing) == ["default"]

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        fresh = memory_dir / "fresh.md"
        fresh.write_text("# Fresh\n\nWritten while the planner session is live.\n")

        out = await mem_index(path=str(memory_dir), force=True, ctx=ctx)  # type: ignore[arg-type]

        assert await self._namespaces_of(app, existing) == ["default"]
        assert await self._namespaces_of(app, fresh) == ["agent-runtime:planner"]
        # No rule spoke, so nothing was preserved *against* one.
        assert "Namespaces preserved" not in out

        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_the_legacy_current_namespace_binds_the_same_way(self, bm25_only_components):
        """``mem_ns_set``'s current namespace is the pre-multi-agent form of
        the same ambient binding, and inherits the same limit."""
        comp, memory_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)

        existing = memory_dir / "existing.md"
        existing.write_text("# Existing\n\nIndexed with no namespace set.\n")
        await mem_index(path=str(memory_dir), ctx=ctx)  # type: ignore[arg-type]

        app.current_namespace = "team"
        fresh = memory_dir / "fresh.md"
        fresh.write_text("# Fresh\n\nWritten after mem_ns_set.\n")

        await mem_index(path=str(memory_dir), force=True, ctx=ctx)  # type: ignore[arg-type]

        assert await self._namespaces_of(app, existing) == ["default"]
        assert await self._namespaces_of(app, fresh) == ["team"]

    @pytest.mark.asyncio
    async def test_an_explicit_namespace_argument_still_moves_everything(
        self, bm25_only_components
    ):
        """The caller naming a namespace is intent, not ambient context —
        that path is unchanged and is the documented way to move rows."""
        comp, memory_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)

        existing = memory_dir / "existing.md"
        existing.write_text("# Existing\n\nIndexed before the session.\n")
        await mem_index(path=str(memory_dir), ctx=ctx)  # type: ignore[arg-type]

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        await mem_index(  # type: ignore[arg-type]
            path=str(memory_dir), force=True, namespace="pinned", ctx=ctx
        )

        assert await self._namespaces_of(app, existing) == ["pinned"]
        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_an_empty_namespace_argument_is_absent_not_explicit(self, bm25_only_components):
        """``""`` has always meant "no namespace" on the way in. Passing it
        through as explicit would stamp rows with an empty namespace."""
        comp, memory_dir = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = _StubCtx(app)

        existing = memory_dir / "existing.md"
        existing.write_text("# Existing\n\nIndexed before the session.\n")
        await mem_index(path=str(memory_dir), ctx=ctx)  # type: ignore[arg-type]

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        fresh = memory_dir / "fresh.md"
        fresh.write_text("# Fresh\n\nWritten during the session.\n")

        await mem_index(  # type: ignore[arg-type]
            path=str(memory_dir), force=True, namespace="", ctx=ctx
        )

        assert await self._namespaces_of(app, existing) == ["default"]
        assert await self._namespaces_of(app, fresh) == ["agent-runtime:planner"]
        await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
