"""Paths that ended a session with ``write-v1`` intact while a write was missing.

A marked session's provenance is complete unless ``provenance_incomplete``
says otherwise, and a reader trusts that for an ended session. Each test here
reads the row *as it was when ``ended_at`` was first set*: a temporary trigger
on the writer connection copies ``NEW.metadata`` at the NULL-to-value
transition, so a flag that lands only after the end does not count.
"""

from __future__ import annotations

import ast
import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest

from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.errors import StorageError, TransactionOwnedError
from memtomem.server.tools._provenance import PROVENANCE_KIND

# ── observation ──────────────────────────────────────────────────────────


def _watch_ends(storage) -> None:
    """Copy each session's metadata at the moment its ``ended_at`` is set."""
    db = storage._get_db()
    db.execute("CREATE TEMP TABLE IF NOT EXISTS ended_copy (id TEXT, metadata TEXT)")
    db.execute(
        "CREATE TEMP TRIGGER IF NOT EXISTS copy_at_end AFTER UPDATE OF ended_at ON main.sessions"
        " WHEN OLD.ended_at IS NULL AND NEW.ended_at IS NOT NULL"
        " BEGIN INSERT INTO ended_copy VALUES (NEW.id, NEW.metadata); END"
    )
    db.commit()


def _at_end(storage, session_id: str) -> dict:
    """The row's metadata as the ending ``UPDATE`` wrote it."""
    rows = (
        storage._get_db()
        .execute("SELECT metadata FROM ended_copy WHERE id = ?", (session_id,))
        .fetchall()
    )
    assert len(rows) == 1, f"session {session_id} ended {len(rows)} times"
    return json.loads(rows[0][0])


async def _marked(storage, session_id: str, *, started_at: str | None = None) -> None:
    await storage.create_session(session_id, "planner", "default", {"provenance": PROVENANCE_KIND})
    if started_at is not None:
        db = storage._get_db()
        db.execute("UPDATE sessions SET started_at = ? WHERE id = ?", (started_at, session_id))
        db.commit()


async def _unmarked(storage, session_id: str, *, started_at: str | None = None) -> None:
    await storage.create_session(session_id, "planner", "default", {})
    if started_at is not None:
        db = storage._get_db()
        db.execute("UPDATE sessions SET started_at = ? WHERE id = ?", (started_at, session_id))
        db.commit()


ANCIENT = "2020-01-01T00:00:00+00:00"


# ── path 1: an end that bypasses the owner's drain ───────────────────────


class TestEndThatBypassesTheDrain:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("marked", "bypasses", "flagged"),
        [(True, True, True), (False, True, False), (True, False, False)],
    )
    async def test_the_flag_is_in_the_ending_update(self, components, marked, bypasses, flagged):
        storage = components.storage
        _watch_ends(storage)
        await (_marked if marked else _unmarked)(storage, "s1")

        await storage.end_session("s1", None, {"auto_ended": True}, bypasses_drain=bypasses)

        assert bool(_at_end(storage, "s1").get("provenance_incomplete")) is flagged

    @pytest.mark.asyncio
    async def test_auto_end_stale_flags_a_marked_session_and_only_that(
        self, bm25_only_components, monkeypatch
    ):
        """A long-running MCP session has committed a chunk whose event it has
        not written yet; ``--auto-end-stale`` closes it from another process."""
        from datetime import timedelta

        from memtomem.cli import session_cmd

        comp, mem_dir = bm25_only_components
        storage = comp.storage
        _watch_ends(storage)
        await _marked(storage, "mcp-session", started_at=ANCIENT)
        await _unmarked(storage, "cli-session", started_at=ANCIENT)
        # The owner's write, committed with no event yet: what the end cannot see.
        note = Path(mem_dir) / "owner-write.md"
        note.write_text("# Owner\n\ncommitted before its event\n", encoding="utf-8")
        await comp.index_engine.index_file(note)
        assert await storage.list_chunks_by_source(note.resolve())
        assert await storage.get_session_events("mcp-session") == []
        _patch_cli(monkeypatch, comp, current=None)

        _, _, auto_ended = await session_cmd._start(
            "claude-code",
            None,
            None,
            stale_cutoff=timedelta(hours=24),
            stale_label="24h",
            as_json=True,
        )

        assert set(auto_ended) == {"mcp-session", "cli-session"}
        assert _at_end(storage, "mcp-session")["provenance_incomplete"] is True
        assert "provenance_incomplete" not in _at_end(storage, "cli-session")

    @pytest.mark.asyncio
    async def test_cross_agent_resume_flags_a_marked_session(self, components, monkeypatch):
        from memtomem.cli import session_cmd

        storage = components.storage
        _watch_ends(storage)
        await _marked(storage, "owned-elsewhere")
        _patch_cli(monkeypatch, components, current="owned-elsewhere")

        await session_cmd._start("codex", None, None, idempotent=True, as_json=True)

        assert _at_end(storage, "owned-elsewhere")["provenance_incomplete"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["stale", "cross_agent"])
    async def test_a_row_its_owner_closed_meanwhile_is_left_as_the_owner_ended_it(
        self, components, monkeypatch, path
    ):
        """The CLI picks an open row, then the owner drains and ends it before
        the CLI's own end lands. The owner's end is complete; re-ending would
        overwrite its summary and now also mark it incomplete."""
        from datetime import timedelta

        from memtomem.cli import session_cmd

        storage = components.storage
        _watch_ends(storage)
        await _marked(storage, "owner-ends-first", started_at=ANCIENT)

        async def owner_ends(rows):
            await storage.end_session("owner-ends-first", "owner summary", {"event_counts": {}})
            return rows

        if path == "stale":
            real_find = storage.find_stale_active_sessions

            async def find_then_owner_ends(*args, **kwargs):
                return await owner_ends(await real_find(*args, **kwargs))

            monkeypatch.setattr(storage, "find_stale_active_sessions", find_then_owner_ends)
            _patch_cli(monkeypatch, components, current=None)
            _, _, auto_ended = await session_cmd._start(
                "claude-code",
                None,
                None,
                stale_cutoff=timedelta(hours=24),
                stale_label="24h",
                as_json=True,
            )
        else:
            real_get = storage.get_session

            async def get_then_owner_ends(*args, **kwargs):
                return await owner_ends(await real_get(*args, **kwargs))

            monkeypatch.setattr(storage, "get_session", get_then_owner_ends)
            _patch_cli(monkeypatch, components, current="owner-ends-first")
            _, _, auto_ended = await session_cmd._start(
                "codex", None, None, idempotent=True, as_json=True
            )

        assert "owner-ends-first" not in auto_ended
        row = await storage.get_session("owner-ends-first")
        assert row["summary"] == "owner summary"
        assert "provenance_incomplete" not in row["metadata"]
        assert "auto_ended" not in row["metadata"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("command", ["end", "wrap"])
    async def test_a_cli_session_closed_as_stale_still_takes_its_own_end(
        self, components, monkeypatch, capsys, command
    ):
        """``mm session end`` and ``mm session wrap`` end the session the CLI
        itself created. When stale cleanup closed it first — a long-running
        wrapped command, say — their own end still lands: the summary they
        report, and the wrapper's exit code, are what the row keeps."""
        from memtomem.cli import session_cmd

        storage = components.storage
        await _unmarked(storage, "cli-owned")
        assert await storage.end_session(
            "cli-owned", "auto-ended after 24h inactivity", {}, bypasses_drain=True
        )
        _patch_cli(monkeypatch, components, current="cli-owned")
        monkeypatch.setattr(session_cmd, "_clear_current_session", lambda: None)

        if command == "end":
            await session_cmd._end("cli-owned", "my own summary", False, as_json=True)
            reported = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
            row = await storage.get_session("cli-owned")
            assert reported["ok"] is True
            assert row["summary"] == reported["summary"] == "my own summary"
        else:
            await session_cmd._wrap_end("cli-owned", "Command: sleep. Exit code: 3", 3)
            row = await storage.get_session("cli-owned")
            assert row["summary"] == "Command: sleep. Exit code: 3"
            assert row["metadata"]["exit_code"] == 3


def _patch_cli(monkeypatch, components, *, current: str | None) -> None:
    @asynccontextmanager
    async def fake():
        yield components

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake)
    monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: current)
    monkeypatch.setattr("memtomem.cli.session_cmd._write_current_session", lambda _id: None)


# ── path 2: untracked mutations ──────────────────────────────────────────


class _BlockedImport:
    """Stand-in for ``import_chunks`` that stops until released."""

    def __init__(self, imported: int = 1):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.imported = imported

    async def __call__(self, *args, **kwargs):
        from memtomem.tools.export_import import ImportStats

        self.entered.set()
        await self.release.wait()
        return ImportStats(
            total_chunks=self.imported,
            imported_chunks=self.imported,
            skipped_chunks=0,
            failed_chunks=0,
        )


@pytest.fixture
async def session_app(bm25_only_components, tmp_path):
    comp, _ = bm25_only_components
    app = AppContext.from_components(comp)
    _watch_ends(app.storage)
    bundle = tmp_path / "bundle.json"
    bundle.write_text("{}", encoding="utf-8")
    app._test_bundle = bundle  # type: ignore[attr-defined]
    return app


async def _start(app) -> str:
    from memtomem.server.tools.session import mem_session_start

    await mem_session_start(agent_id="planner", ctx=StubCtx(app))  # type: ignore[arg-type]
    return app.current_session_id


async def _end(app) -> str:
    from memtomem.server.tools.session import mem_session_end

    return await mem_session_end(ctx=StubCtx(app))  # type: ignore[arg-type]


async def _entered(event: asyncio.Event) -> None:
    """Wait for a stand-in to be reached, but not forever: a tool that returns
    early would otherwise hang the test instead of failing it."""
    await asyncio.wait_for(event.wait(), timeout=10)


async def _settle(task: asyncio.Task, release: asyncio.Event) -> None:
    """Release a stand-in and make sure its task is finished, whatever the test did."""
    release.set()
    if not task.done():
        await asyncio.wait({task}, timeout=10)
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _import_task(app, monkeypatch, fake) -> asyncio.Task:
    from memtomem.server.tools.export_import import mem_import

    monkeypatch.setattr("memtomem.tools.export_import.import_chunks", fake)
    return asyncio.create_task(
        mem_import(input_file=str(app._test_bundle), ctx=StubCtx(app))  # type: ignore[arg-type]
    )


class TestUntrackedMutationAcrossAnEnd:
    @pytest.mark.asyncio
    async def test_a_session_ended_during_an_import_is_flagged_when_it_ends(
        self, session_app, monkeypatch
    ):
        app = session_app
        session_id = await _start(app)
        fake = _BlockedImport()
        task = _import_task(app, monkeypatch, fake)
        try:
            await _entered(fake.entered)
            await _end(app)
        finally:
            await _settle(task, fake.release)
        assert not isinstance(task.exception(), BaseException)

        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_a_cancelled_import_flags_the_session_it_captured(self, session_app, monkeypatch):
        """The import's flag sits on its success path; a cancellation after
        a commit never reached it."""
        app = session_app
        session_id = await _start(app)
        fake = _BlockedImport()
        task = _import_task(app, monkeypatch, fake)
        try:
            await _entered(fake.entered)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            await _settle(task, fake.release)

        # Flagged by the span itself, and no longer registered: otherwise the
        # end below would flag it from a leaked registration and hide this.
        row = await app.storage.get_session(session_id)
        assert row["metadata"]["provenance_incomplete"] is True
        assert session_id not in app._untracked_in_flight

        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_a_successor_ends_clean_while_its_predecessors_import_runs(
        self, session_app, monkeypatch
    ):
        """The import belongs to the session it captured, not to whichever
        session is open when it finishes."""
        app = session_app
        first = await _start(app)
        fake = _BlockedImport()
        task = _import_task(app, monkeypatch, fake)
        try:
            await _entered(fake.entered)
            second = await _start(app)
            await _end(app)
        finally:
            await _settle(task, fake.release)

        assert _at_end(app.storage, first)["provenance_incomplete"] is True
        assert "provenance_incomplete" not in _at_end(app.storage, second)

    @pytest.mark.asyncio
    async def test_a_dry_run_merge_across_an_end_flags_nothing(self, session_app, monkeypatch):
        """A preview writes nothing, however long it runs."""
        from memtomem.server.tools.dedup_decay import mem_dedup_merge

        app = session_app
        session_id = await _start(app)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_preview(keep, delete, dry_run):
            assert dry_run is True
            entered.set()
            await release.wait()
            return 1

        monkeypatch.setattr(app.dedup_scanner, "merge", slow_preview)
        task = asyncio.create_task(
            mem_dedup_merge(
                keep_id="00000000-0000-0000-0000-000000000001",
                delete_ids=["00000000-0000-0000-0000-000000000002"],
                dry_run=True,
                ctx=StubCtx(app),  # type: ignore[arg-type]
            )
        )
        try:
            await _entered(entered)
            await asyncio.wait_for(_end(app), timeout=5)
        finally:
            await _settle(task, release)

        assert "provenance_incomplete" not in _at_end(app.storage, session_id)

    @pytest.mark.asyncio
    async def test_an_assignment_without_merge_across_an_end_flags_nothing(
        self, session_app, monkeypatch
    ):
        """Without ``merge`` an assignment keeps every chunk id, so a session
        that ends while it runs has lost nothing."""
        from memtomem.server.tools import namespace as namespace_tools
        from memtomem.storage.base import NamespaceAssignResult

        app = session_app
        session_id = await _start(app)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_assign(*args, merge, **kwargs):
            assert merge is False
            entered.set()
            await release.wait()
            return NamespaceAssignResult(chunks_moved=1)

        monkeypatch.setattr(namespace_tools.namespace_management, "assign_namespace", slow_assign)
        task = asyncio.create_task(
            namespace_tools.mem_ns_assign(
                namespace="target-ns",
                old_namespace="source-ns",
                ctx=StubCtx(app),  # type: ignore[arg-type]
            )
        )
        try:
            await _entered(entered)
            await _end(app)
        finally:
            await _settle(task, release)

        assert "provenance_incomplete" not in _at_end(app.storage, session_id)

    @pytest.mark.asyncio
    async def test_a_rename_without_merge_across_an_end_flags_nothing(
        self, session_app, monkeypatch
    ):
        """Without ``merge`` a rename keeps every chunk id, so a session
        that ends while it runs has lost nothing."""
        from memtomem.server.tools import namespace as namespace_tools
        from memtomem.storage.base import NamespaceRenameResult

        app = session_app
        session_id = await _start(app)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_rename(*args, merge, **kwargs):
            assert merge is False
            entered.set()
            await release.wait()
            return NamespaceRenameResult(chunks_moved=1)

        monkeypatch.setattr(namespace_tools.namespace_management, "rename_namespace", slow_rename)
        task = asyncio.create_task(
            namespace_tools.mem_ns_rename(
                old="source-ns",
                new="target-ns",
                ctx=StubCtx(app),  # type: ignore[arg-type]
            )
        )
        try:
            await _entered(entered)
            await _end(app)
        finally:
            await _settle(task, release)

        assert "provenance_incomplete" not in _at_end(app.storage, session_id)

    @pytest.mark.asyncio
    async def test_a_merging_rename_across_an_end_flags_the_ending_row(
        self, session_app, monkeypatch
    ):
        """With ``merge=True`` a rename that spans a session end flags the ending
        row because duplicates may already be dropped before the flag lands."""
        from memtomem.server.tools import namespace as namespace_tools
        from memtomem.storage.base import NamespaceRenameResult

        app = session_app
        session_id = await _start(app)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_rename(*args, merge, **kwargs):
            assert merge is True
            entered.set()
            await release.wait()
            return NamespaceRenameResult(chunks_moved=0, duplicates_dropped=1, merged=True)

        monkeypatch.setattr(namespace_tools.namespace_management, "rename_namespace", slow_rename)
        task = asyncio.create_task(
            namespace_tools.mem_ns_rename(
                old="source-ns",
                new="target-ns",
                merge=True,
                ctx=StubCtx(app),  # type: ignore[arg-type]
            )
        )
        try:
            await _entered(entered)
            await _end(app)
        finally:
            await _settle(task, release)

        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True


class TestAFlagWriteThatFails:
    @staticmethod
    def _refuse_flag_writes(app, monkeypatch, times: int = 1) -> list[int]:
        real = app.storage.update_session_metadata
        refused = [0]

        async def refused_once(session_id, patch):
            if "provenance_incomplete" in patch and refused[0] < times:
                refused[0] += 1
                raise TransactionOwnedError("held by another task")
            return await real(session_id, patch)

        monkeypatch.setattr(app.storage, "update_session_metadata", refused_once)
        return refused

    @pytest.mark.asyncio
    async def test_a_refused_flag_still_reaches_the_ending_row(self, session_app, monkeypatch):
        app = session_app
        session_id = await _start(app)
        refused = self._refuse_flag_writes(app, monkeypatch)
        fake = _BlockedImport()
        fake.release.set()
        await _import_task(app, monkeypatch, fake)
        assert refused == [1]

        await _end(app)

        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_a_flag_that_fails_after_the_end_is_not_kept(self, session_app, monkeypatch):
        """The end already flagged the row for the import still running; once no
        end of that session can follow, a later refused flag has nowhere to go
        and must not stay pending for the life of the process."""
        app = session_app
        session_id = await _start(app)
        fake = _BlockedImport()
        task = _import_task(app, monkeypatch, fake)
        try:
            await _entered(fake.entered)
            await _end(app)
            refused = self._refuse_flag_writes(app, monkeypatch)
        finally:
            await _settle(task, fake.release)

        assert refused == [1]
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True
        assert session_id not in app._provenance_flag_pending

    @pytest.mark.asyncio
    async def test_a_failed_superseding_end_keeps_the_pending_flag(self, session_app, monkeypatch):
        from memtomem.server.tools.session import mem_session_start

        app = session_app
        session_id = await _start(app)
        self._refuse_flag_writes(app, monkeypatch)
        fake = _BlockedImport()
        fake.release.set()
        await _import_task(app, monkeypatch, fake)

        real_end = app.storage.end_session
        calls = [0]

        async def end_fails_once(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("disk full")
            return await real_end(*args, **kwargs)

        monkeypatch.setattr(app.storage, "end_session", end_fails_once)
        reply = await mem_session_start(agent_id="other", ctx=StubCtx(app))  # type: ignore[arg-type]
        assert "disk full" in reply
        assert app.current_session_id == session_id

        await _end(app)

        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True


class TestPostWriteFailuresTurnedIntoReplies:
    @pytest.mark.asyncio
    async def test_an_edit_rolled_back_after_its_write_flags_the_session(
        self, session_app, monkeypatch
    ):
        from memtomem.server.tools.memory_crud import mem_add, mem_edit

        app = session_app
        session_id = await _start(app)
        await mem_add(content="text to be edited", ctx=StubCtx(app))  # type: ignore[arg-type]
        events = await app.storage.get_session_events(session_id)
        chunk_id = events[0]["chunk_ids"][0]

        async def boom(*args, **kwargs):
            raise RuntimeError("indexer exploded")

        monkeypatch.setattr(app.index_engine, "index_file", boom)
        reply = await mem_edit(
            chunk_id=chunk_id,
            new_content="edited text",
            ctx=StubCtx(app),  # type: ignore[arg-type]
        )
        assert reply.startswith("Error"), reply

        row = await app.storage.get_session(session_id)
        assert row["metadata"]["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_a_mirror_render_that_fails_after_its_write_flags_the_session(
        self, session_app, monkeypatch
    ):
        from memtomem.server.tools.hermes_mirror import mem_hermes_mirror_apply

        app = session_app
        session_id = await _start(app)

        async def broken(*args, **kwargs):
            raise OSError("disk went away")

        monkeypatch.setattr(app.index_engine, "index_file", broken)
        reply = json.loads(
            await mem_hermes_mirror_apply(
                owner="0123456789abcdef0123456789abcdef",
                target="memory",
                op="add",
                content="Durable anyway.",
                ts=1,
                ctx=StubCtx(app),  # type: ignore[arg-type]
            )
        )
        assert reply["applied"] is True and reply["rendered"] is False

        row = await app.storage.get_session(session_id)
        assert row["metadata"]["provenance_incomplete"] is True


# ── path 3: a cancelled recursive mem_index ──────────────────────────────


class TestCancelledRecursiveIndex:
    @pytest.mark.asyncio
    async def test_a_cancel_between_files_flags_before_the_ticket_is_released(
        self, bm25_only_components, tmp_path, monkeypatch
    ):
        from memtomem.server.tools import _provenance, indexing
        from memtomem.server.tools.indexing import mem_index

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        _watch_ends(app.storage)
        session_id = await _start(app)

        tree = tmp_path / "tree"
        tree.mkdir()
        (tree / "a.md").write_text("# A\n\nfirst file body\n", encoding="utf-8")
        (tree / "b.md").write_text("# B\n\nsecond file body\n", encoding="utf-8")

        engine = app.index_engine
        real = engine._index_file_locked
        a_committed, b_entered = asyncio.Event(), asyncio.Event()

        async def per_file(fp, *args, **kwargs):
            if Path(fp).name == "b.md":
                b_entered.set()
                await asyncio.Event().wait()
            result = await real(fp, *args, **kwargs)
            a_committed.set()
            return result

        engine._index_file_locked = per_file  # type: ignore[method-assign]

        tickets_at_flag: list[int] = []
        real_mark = _provenance.mark_provenance_incomplete

        async def watching_mark(app_, sid):
            tickets_at_flag.append(len(app_._open_write_tickets))
            await real_mark(app_, sid)

        monkeypatch.setattr(indexing, "mark_provenance_incomplete", watching_mark, raising=False)
        task = asyncio.create_task(
            mem_index(path=str(tree), recursive=True, ctx=StubCtx(app))  # type: ignore[arg-type]
        )
        try:
            await asyncio.wait_for(asyncio.gather(a_committed.wait(), b_entered.wait()), 10)
            assert await app.storage.list_chunks_by_source((tree / "a.md").resolve())

            # Counted from here on: file a is committed, so only the cancelled
            # run's own handler can drop the cache now.
            invalidated: list[None] = []
            real_invalidate = app.search_pipeline.invalidate_cache

            def counting_invalidate(*args, **kwargs):
                invalidated.append(None)
                return real_invalidate(*args, **kwargs)

            monkeypatch.setattr(app.search_pipeline, "invalidate_cache", counting_invalidate)

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            # File b's stand-in waits on an event nobody sets: whatever failed
            # above, the run is cancelled and finished before the method goes back.
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            engine._index_file_locked = real  # type: ignore[method-assign]

        assert tickets_at_flag and tickets_at_flag[0] >= 1
        assert invalidated, "file a's chunks are durable; the cache must not outlive them"
        assert app._open_write_tickets == set()
        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("rewrite", [True, False], ids=["committed", "unchanged"])
async def test_recursive_index_hold_release_error_only_flags_a_committed_rewrite(
    bm25_only_components, monkeypatch, rewrite
):
    from memtomem.server.tools.indexing import mem_index

    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    held_note = mem_dir / "nested" / "held.md"
    held_note.parent.mkdir()
    held_note.write_text("# Held\n\nBefore the rewrite.\n", encoding="utf-8")
    assert (await app.index_engine.index_file(held_note)).indexed_chunks == 1
    assert await app.storage.hold_source(held_note, "source_missing")
    if rewrite:
        held_note.write_text("# Held\n\nAfter the rewrite.\n", encoding="utf-8")
    good_note = mem_dir / "good.md"
    good_note.write_text("# Good\n\nA second file to index.\n", encoding="utf-8")

    async def fail_hold_release(*args, **kwargs):
        raise StorageError("hold release failed")

    monkeypatch.setattr(app.storage, "release_source_hold", fail_hold_release)
    _watch_ends(app.storage)
    session_id = await _start(app)
    result = await mem_index(path=str(mem_dir), ctx=StubCtx(app))  # type: ignore[arg-type]
    assert "held.md: hold release failed" in result
    [good] = await app.storage.list_chunks_by_source(good_note)
    [held] = await app.storage.list_chunks_by_source(held_note)
    assert ("After the rewrite." if rewrite else "Before the rewrite.") in held.content
    events = await app.storage.get_session_events(session_id)
    assert [event["chunk_ids"] for event in events if event["event_type"] == "index"] == [
        [str(good.id)]
    ]

    await _end(app)
    assert _at_end(app.storage, session_id).get("provenance_incomplete", False) is rewrite
    _, reason = await app.storage.get_session_entities(session_id, project_context_root=None)
    assert reason == ("provenance_incomplete" if rewrite else None)


@pytest.mark.asyncio
async def test_recursive_index_rollback_does_not_flag_the_session(
    bm25_only_components, monkeypatch
):
    from memtomem.server.tools.indexing import mem_index

    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    failed = mem_dir / "failed.md"
    failed.write_text("# Failed\n\nA write to roll back.\n", encoding="utf-8")
    (mem_dir / "good.md").write_text("# Good\n\nA write to keep.\n", encoding="utf-8")

    async def fail_before_commit(path):
        if path == failed:
            raise StorageError("commit refused")

    monkeypatch.setattr(app.index_engine, "_record_source_commit", fail_before_commit)
    _watch_ends(app.storage)
    session_id = await _start(app)
    result = await mem_index(path=str(mem_dir), ctx=StubCtx(app))  # type: ignore[arg-type]
    assert "failed.md: commit refused" in result
    assert not await app.storage.list_chunks_by_source(failed)
    await _end(app)
    assert not _at_end(app.storage, session_id).get("provenance_incomplete")


@pytest.mark.asyncio
async def test_recursive_index_file_cancelled_after_commit_flags_and_invalidates(
    bm25_only_components, monkeypatch
):
    from memtomem.indexing import summarizer
    from memtomem.server.tools.indexing import mem_index

    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    note = mem_dir / "cancelled.md"
    note.write_text("# Cancelled\n\nA committed chunk.\n", encoding="utf-8")

    async def cancel_summary(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(summarizer, "maybe_update_ai_summary", cancel_summary)
    _watch_ends(app.storage)
    session_id = await _start(app)
    real_invalidate = app.search_pipeline.invalidate_cache
    invalidations = []

    def invalidate():
        invalidations.append(True)
        real_invalidate()

    monkeypatch.setattr(app.search_pipeline, "invalidate_cache", invalidate)
    result = await mem_index(path=str(mem_dir), ctx=StubCtx(app))  # type: ignore[arg-type]
    assert "cancelled.md: cancelled" in result
    assert await app.storage.list_chunks_by_source(note)
    await _end(app)
    assert _at_end(app.storage, session_id).get("provenance_incomplete") is True
    assert invalidations == [True]


# ── no untracked surface outside the registration ────────────────────────


def test_no_tool_calls_the_removed_capture_helper():
    """``capture_session_for_untracked_write`` read the session without
    registering it; ``untracked_write`` replaced it. This checks only that no
    tool module names the old helper again — a tool that read
    ``app.current_session_id`` by hand would pass it."""
    import memtomem.server.tools as tools_pkg

    tools_dir = Path(tools_pkg.__file__).parent
    offenders = []
    for path in sorted(tools_dir.glob("*.py")):
        if path.name == "_provenance.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Name) and node.id == "capture_session_for_untracked_write":
                offenders.append(f"{path.name}:{node.lineno}")
            if isinstance(node, ast.alias) and node.name == "capture_session_for_untracked_write":
                offenders.append(f"{path.name}:import")
    assert offenders == []


# ── a cancelled or failed write tool after its index commit (#3939) ──────


@pytest.fixture
async def write_app(bm25_only_components):
    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    _watch_ends(app.storage)
    return app, mem_dir


def _fake_fetch(monkeypatch, mem_dir: Path) -> Path:
    saved = mem_dir / "_fetched" / "page.md"

    async def fake_fetch(url, output_dir, **_kw):
        saved.parent.mkdir(parents=True, exist_ok=True)
        text = "# Page\n\nA fetched page body.\n"
        saved.write_text(text, encoding="utf-8")
        return saved, text

    monkeypatch.setattr("memtomem.indexing.url_fetcher.fetch_url_with_text", fake_fetch)
    return saved


def _tool_call(app, mem_dir: Path, tool: str, monkeypatch):
    """The tool's coroutine, and the file its chunks land in."""
    from memtomem.server.tools.memory_crud import mem_add, mem_batch_add
    from memtomem.server.tools.url_index import mem_fetch

    ctx = StubCtx(app)
    if tool == "mem_add":
        coro = mem_add(content="An added entry.", file="added.md", ctx=ctx)  # type: ignore[arg-type]
        return coro, mem_dir / "added.md"
    if tool == "mem_batch_add":
        coro = mem_batch_add(  # type: ignore[arg-type]
            entries=[{"key": "k", "value": "A batched entry."}], file="batch.md", ctx=ctx
        )
        return coro, mem_dir / "batch.md"
    saved = _fake_fetch(monkeypatch, mem_dir)
    return mem_fetch(url="https://example.com/page", ctx=ctx), saved  # type: ignore[arg-type]


def _spy_flag(monkeypatch, app) -> list[int]:
    """Open write tickets at each flag, from either tool module.

    ``raising=False``: ``url_index`` has no such name before #3939.
    """
    from memtomem.server.tools import _provenance, memory_crud, url_index

    tickets: list[int] = []
    real_mark = _provenance.mark_provenance_incomplete

    async def watching_mark(app_, sid):
        tickets.append(len(app_._open_write_tickets))
        await real_mark(app_, sid)

    monkeypatch.setattr(memory_crud, "mark_provenance_incomplete", watching_mark)
    monkeypatch.setattr(url_index, "mark_provenance_incomplete", watching_mark, raising=False)
    return tickets


def _count_invalidations(monkeypatch, app) -> list[None]:
    invalidated: list[None] = []
    real_invalidate = app.search_pipeline.invalidate_cache

    def counting_invalidate(*args, **kwargs):
        invalidated.append(None)
        return real_invalidate(*args, **kwargs)

    monkeypatch.setattr(app.search_pipeline, "invalidate_cache", counting_invalidate)
    return invalidated


def _block_after_index_returns(monkeypatch, tool: str, reached: asyncio.Event) -> None:
    """Park the tool on an await that comes after ``index_file`` returned to it."""
    from memtomem.server.tools import memory_crud, url_index

    async def parked(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    if tool == "mem_add":
        monkeypatch.setattr(memory_crud, "record_write_provenance", parked)
    elif tool == "mem_batch_add":
        monkeypatch.setattr(memory_crud, "_written_namespace_label", parked)
    else:
        monkeypatch.setattr(url_index, "record_write_provenance", parked)


def _block_inside_index_file(monkeypatch, app, reached: asyncio.Event) -> None:
    """Commit for real, then park before ``index_file`` returns to the tool."""
    real = app.index_engine.index_file

    async def committed_then_parked(*args, **kwargs):
        await real(*args, **kwargs)
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(app.index_engine, "index_file", committed_then_parked)


TOOLS = ["mem_add", "mem_batch_add", "mem_fetch"]


class TestCancelledWriteAfterCommit:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("seam", ["inside_index_file", "after_index_file"])
    @pytest.mark.parametrize("tool", TOOLS)
    async def test_a_cancel_after_the_commit_flags_before_the_ticket_is_released(
        self, write_app, monkeypatch, tool, seam
    ):
        app, mem_dir = write_app
        session_id = await _start(app)
        reached = asyncio.Event()
        if seam == "inside_index_file":
            _block_inside_index_file(monkeypatch, app, reached)
        else:
            _block_after_index_returns(monkeypatch, tool, reached)
        tickets = _spy_flag(monkeypatch, app)
        coro, written = _tool_call(app, mem_dir, tool, monkeypatch)
        task = asyncio.create_task(coro)
        try:
            await _entered(reached)
            assert await app.storage.list_chunks_by_source(written.resolve())
            # Counted from here on: the chunks are committed.
            invalidated = _count_invalidations(monkeypatch, app)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert tickets and tickets[0] >= 1
        assert invalidated, "the chunks are durable; the cache must not outlive them"
        assert app._open_write_tickets == set()
        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_a_mem_add_cancelled_before_its_append_flags_nothing(
        self, write_app, monkeypatch
    ):
        from memtomem.server.tools import memory_crud

        app, mem_dir = write_app
        session_id = await _start(app)
        reached = asyncio.Event()

        async def parked(*args, **kwargs):
            reached.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(memory_crud, "_preflight_refusal", parked)
        coro, written = _tool_call(app, mem_dir, "mem_add", monkeypatch)
        task = asyncio.create_task(coro)
        try:
            await _entered(reached)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        assert not written.exists()
        await _end(app)
        assert not _at_end(app.storage, session_id).get("provenance_incomplete")

    @pytest.mark.asyncio
    async def test_a_mem_fetch_whose_index_raises_after_the_commit_flags(
        self, write_app, monkeypatch
    ):
        app, mem_dir = write_app
        session_id = await _start(app)
        real = app.index_engine.index_file

        async def committed_then_raises(*args, **kwargs):
            await real(*args, **kwargs)
            raise RuntimeError("after the commit")

        monkeypatch.setattr(app.index_engine, "index_file", committed_then_raises)
        coro, saved = _tool_call(app, mem_dir, "mem_fetch", monkeypatch)
        reply = await coro
        assert reply.startswith("Error"), reply
        assert await app.storage.list_chunks_by_source(saved.resolve())

        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_a_batch_timeout_after_the_commit_flags(self, write_app, monkeypatch):
        from memtomem.server.tools import memory_crud

        app, mem_dir = write_app
        session_id = await _start(app)

        async def times_out(*args, **kwargs):
            raise TimeoutError

        monkeypatch.setattr(memory_crud, "_written_namespace_label", times_out)
        tickets = _spy_flag(monkeypatch, app)
        invalidated = _count_invalidations(monkeypatch, app)
        coro, written = _tool_call(app, mem_dir, "mem_batch_add", monkeypatch)
        reply = await coro
        assert "the write timed out after that" in reply, reply
        assert await app.storage.list_chunks_by_source(written.resolve())
        # The reply branch flags on its own, inside the gauge.
        assert tickets and tickets[0] >= 1
        assert invalidated
        assert app._open_write_tickets == set()

        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True


class TestAllEmptyBatchRewrite:
    """An all-empty batch appends nothing but still re-indexes its file."""

    @staticmethod
    async def _seed_and_edit(app, mem_dir: Path) -> Path:
        seed = mem_dir / "seed.md"
        seed.write_text("# Seed\n\nThe old body.\n", encoding="utf-8")
        # Under the session's namespace: a seed under another one would be
        # refused as a namespace mix before the batch reached the index.
        stats = await app.index_engine.index_file(seed, namespace="agent-runtime:planner")
        assert stats.indexed_chunks == 1
        seed.write_text("# Seed\n\nThe new body.\n", encoding="utf-8")
        return seed

    @staticmethod
    async def _rewritten(app, seed: Path) -> bool:
        chunks = await app.storage.list_chunks_by_source(seed.resolve())
        return any("The new body." in c.content for c in chunks)

    @staticmethod
    def _empty_batch(app):
        from memtomem.server.tools.memory_crud import mem_batch_add

        return mem_batch_add(  # type: ignore[arg-type]
            entries=[{"key": "k", "value": ""}], file="seed.md", ctx=StubCtx(app)
        )

    @pytest.mark.asyncio
    async def test_a_raise_after_the_rewrite_flags(self, write_app, monkeypatch):
        app, mem_dir = write_app
        session_id = await _start(app)
        seed = await self._seed_and_edit(app, mem_dir)
        real = app.index_engine.index_file
        rewritten: list[bool] = []

        async def rewrites_then_raises(*args, **kwargs):
            await real(*args, **kwargs)
            rewritten.append(await self._rewritten(app, seed))
            raise RuntimeError("after the rewrite")

        monkeypatch.setattr(app.index_engine, "index_file", rewrites_then_raises)
        reply = await self._empty_batch(app)
        assert reply.startswith("Error"), reply
        assert rewritten == [True]

        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_a_cancel_after_the_rewrite_flags(self, write_app, monkeypatch):
        app, mem_dir = write_app
        session_id = await _start(app)
        seed = await self._seed_and_edit(app, mem_dir)
        reached = asyncio.Event()
        _block_inside_index_file(monkeypatch, app, reached)
        task = asyncio.create_task(self._empty_batch(app))
        try:
            await _entered(reached)
            assert await self._rewritten(app, seed)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True


# ── a write tool cancelled while its append thread runs (#4066) ──────────


class _HeldAppend:
    """Holds the tool's append in its worker thread until ``release`` is set."""

    def __init__(self, monkeypatch, tool: str, *, refusal: Exception | None = None) -> None:
        from memtomem.tools import memory_writer

        self.entered = threading.Event()
        self.release = threading.Event()
        name = "append_entry" if tool == "mem_add" else "append_blocks"
        real = getattr(memory_writer, name)

        def held(*args, **kwargs):
            self.entered.set()
            assert self.release.wait(20), "the test never released the append"
            if refusal is not None:
                raise refusal
            return real(*args, **kwargs)

        monkeypatch.setattr(memory_writer, name, held)

    async def reached(self) -> None:
        assert await asyncio.to_thread(self.entered.wait, 10), "the append was never reached"


def _spy_index(monkeypatch, app) -> list[None]:
    """One item per ``index_file`` call."""
    entered: list[None] = []
    real = app.index_engine.index_file

    async def spying(*args, **kwargs):
        entered.append(None)
        return await real(*args, **kwargs)

    monkeypatch.setattr(app.index_engine, "index_file", spying)
    return entered


class _CancelledCall:
    """A tool call in a task, cancelled once or through an ``anyio`` scope.

    The MCP runtime cancels a request through a scope, which delivers the
    cancel again on every loop cycle until the task has ended.
    """

    def __init__(self, coro, via: str) -> None:
        self._scope = anyio.CancelScope() if via == "anyio_scope" else None
        self.task = asyncio.create_task(self._scoped(coro) if self._scope else coro)

    async def _scoped(self, coro) -> None:
        with self._scope:
            await coro
            return
        raise asyncio.CancelledError

    def cancel(self) -> None:
        (self._scope or self.task).cancel()


class TestCancelledWhileTheAppendRuns:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("via", ["task_cancel", "anyio_scope"])
    @pytest.mark.parametrize("tool", ["mem_add", "mem_batch_add"])
    async def test_the_cancel_waits_for_the_append_and_flags(
        self, write_app, monkeypatch, tool, via
    ):
        app, mem_dir = write_app
        session_id = await _start(app)
        append = _HeldAppend(monkeypatch, tool)
        tickets = _spy_flag(monkeypatch, app)
        invalidated = _count_invalidations(monkeypatch, app)
        indexed = _spy_index(monkeypatch, app)
        coro, written = _tool_call(app, mem_dir, tool, monkeypatch)
        call = _CancelledCall(coro, via)
        try:
            await append.reached()
            call.cancel()
            await asyncio.wait({call.task}, timeout=0.2)
            # Another writer of this file must not get in before the append lands.
            assert not call.task.done()
            assert app.get_memory_file_lock(written).locked()
            assert not written.exists()
            append.release.set()
            with pytest.raises(asyncio.CancelledError):
                await call.task
        finally:
            append.release.set()
            await asyncio.gather(call.task, return_exceptions=True)

        assert written.read_text(encoding="utf-8").count("entry.") == 1
        assert indexed == []
        assert tickets and tickets[0] >= 1
        assert invalidated
        assert app._open_write_tickets == set()
        assert not app.get_memory_file_lock(written).locked()
        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_a_redelivered_cancel_does_not_spin_the_wait(self, write_app, monkeypatch):
        """The scope repeats its cancel on every loop cycle while the append is held.

        A wait that each one wakes starts over each time, and keeps a core busy
        for as long as the append takes.
        """
        app, mem_dir = write_app
        append = _HeldAppend(monkeypatch, "mem_add")
        coro, _written = _tool_call(app, mem_dir, "mem_add", monkeypatch)
        call = _CancelledCall(coro, "anyio_scope")
        waits: list[None] = []
        real_shield = asyncio.shield

        def counting_shield(*args, **kwargs):
            waits.append(None)
            return real_shield(*args, **kwargs)

        try:
            await append.reached()
            monkeypatch.setattr(asyncio, "shield", counting_shield)
            call.cancel()
            await asyncio.wait({call.task}, timeout=0.2)
            assert not call.task.done()
            assert len(waits) == 1
            append.release.set()
            with pytest.raises(asyncio.CancelledError):
                await call.task
        finally:
            append.release.set()
            await asyncio.gather(call.task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_the_first_of_two_cancels_propagates(self, write_app, monkeypatch):
        app, mem_dir = write_app
        append = _HeldAppend(monkeypatch, "mem_add")
        coro, _written = _tool_call(app, mem_dir, "mem_add", monkeypatch)
        task = asyncio.create_task(coro)
        try:
            await append.reached()
            # ``cancel`` answers ``False`` for a task that has already ended.
            assert task.cancel("first")
            await asyncio.wait({task}, timeout=0.05)
            assert task.cancel("second")
            await asyncio.wait({task}, timeout=0.05)
            assert not task.done()
            append.release.set()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
        finally:
            append.release.set()
            await asyncio.gather(task, return_exceptions=True)
        # Through ``await task`` the args are the original exception's.
        assert caught.value.args == ("first",)

    @pytest.mark.asyncio
    async def test_a_refused_append_flags_nothing(self, write_app, monkeypatch, caplog):
        from memtomem.tools.memory_writer import SourceChangedError

        app, mem_dir = write_app
        session_id = await _start(app)
        append = _HeldAppend(monkeypatch, "mem_add", refusal=SourceChangedError("changed"))
        coro, written = _tool_call(app, mem_dir, "mem_add", monkeypatch)
        task = asyncio.create_task(coro)
        try:
            await append.reached()
            task.cancel()
            await asyncio.wait({task}, timeout=0.05)
            append.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            append.release.set()
            await asyncio.gather(task, return_exceptions=True)

        # The cancel is what propagates, so the log is the only trace of the failure.
        logged = [r for r in caplog.records if r.name == "memtomem._settlement"]
        assert [r.exc_info[0] for r in logged if r.exc_info] == [SourceChangedError]
        assert not written.exists()
        await _end(app)
        assert not _at_end(app.storage, session_id).get("provenance_incomplete")

    @pytest.mark.asyncio
    async def test_a_batch_of_only_empty_entries_flags_nothing(self, write_app, monkeypatch):
        app, mem_dir = write_app
        session_id = await _start(app)
        seed = await TestAllEmptyBatchRewrite._seed_and_edit(app, mem_dir)
        before = seed.read_bytes()
        append = _HeldAppend(monkeypatch, "mem_batch_add")
        indexed = _spy_index(monkeypatch, app)
        task = asyncio.create_task(TestAllEmptyBatchRewrite._empty_batch(app))
        try:
            await append.reached()
            task.cancel()
            await asyncio.wait({task}, timeout=0.05)
            append.release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            append.release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert seed.read_bytes() == before
        assert indexed == []
        await _end(app)
        assert not _at_end(app.storage, session_id).get("provenance_incomplete")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["mem_add", "mem_batch_add"])
    async def test_an_append_still_queued_is_dropped(self, write_app, monkeypatch, tool):
        from memtomem.server.tools import memory_crud

        app, mem_dir = write_app
        session_id = await _start(app)
        submitted: list[None] = []

        class CountingExecutor(ThreadPoolExecutor):
            def submit(self, *args, **kwargs):
                submitted.append(None)
                return super().submit(*args, **kwargs)

        loop = asyncio.get_running_loop()
        loop.set_default_executor(CountingExecutor(max_workers=1))
        release = threading.Event()
        occupied = asyncio.Event()
        real_refusal = memory_crud.append_size_refusal

        def occupy_the_worker(*args, **kwargs):
            # After the preflight, which uses the same executor, and before the
            # append is submitted: no await separates the two.
            loop.run_in_executor(None, release.wait, 20)
            submitted.clear()
            occupied.set()
            return real_refusal(*args, **kwargs)

        monkeypatch.setattr(memory_crud, "append_size_refusal", occupy_the_worker)
        coro, written = _tool_call(app, mem_dir, tool, monkeypatch)
        task = asyncio.create_task(coro)
        try:
            await _entered(occupied)
            assert submitted == [None], "the append was not queued behind the busy worker"
            task.cancel()
            # The call has seen the cancel before the worker is free to start.
            await asyncio.wait({task}, timeout=0.05)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await loop.run_in_executor(None, lambda: None)  # the queue has drained
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert not written.exists()
        await _end(app)
        assert not _at_end(app.storage, session_id).get("provenance_incomplete")


class TestFetchRefusalAfterAHold:
    """A refused re-fetch holds the page's older chunks before it raises."""

    @pytest.mark.asyncio
    async def test_a_refusal_that_held_older_chunks_flags_the_session(self, write_app, monkeypatch):
        from memtomem.server.tools.url_index import mem_fetch

        app, mem_dir = write_app
        session_id = await _start(app)
        saved = mem_dir / "_fetched" / "page.md"

        async def fake_fetch(url, output_dir, **_kw):
            saved.parent.mkdir(parents=True, exist_ok=True)
            text = "# Page\n\nA clean fetched version.\n"
            saved.write_text(text, encoding="utf-8")
            return saved, text

        monkeypatch.setattr("memtomem.indexing.url_fetcher.fetch_url_with_text", fake_fetch)
        ctx = StubCtx(app)
        first = await mem_fetch(url="https://example.com/page", ctx=ctx)  # type: ignore[arg-type]
        assert first.startswith("Fetched and indexed"), first

        # The race: the fetch guarded clean text, and another writer changed the
        # file before the indexer read it. The secret is assembled at runtime.
        real = app.index_engine.index_file

        async def changed_before_the_read(path, *args, **kwargs):
            Path(path).write_text("# Page\n\naws " + "AKIA" + "IOSFODNN7EXAMPLE\n", "utf-8")
            return await real(path, *args, **kwargs)

        monkeypatch.setattr(app.index_engine, "index_file", changed_before_the_read)
        tickets = _spy_flag(monkeypatch, app)
        second = await mem_fetch(url="https://example.com/page", ctx=ctx)  # type: ignore[arg-type]
        assert "NOT indexed" in second, second
        # The older chunks are held now: a visible change no event names.
        from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD

        rows = app.storage._get_db().execute("SELECT reason FROM held_sources").fetchall()
        assert [row[0] for row in rows] == [REDACTION_BLOCKED_HOLD]

        assert tickets and tickets[0] >= 1
        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True


class TestMutationPreflightHoldProvenance:
    """Preflight refusals in ``_mutate_file_and_reindex`` that hold chunks flag the session."""

    @staticmethod
    async def _seed_session_chunk(app, *, file: str = "note.md") -> str:
        from memtomem.server.tools.memory_crud import mem_add

        reply = await mem_add(content="Clean text.", file=file, ctx=StubCtx(app))  # type: ignore[arg-type]
        assert reply.startswith("Memory added"), reply
        events = await app.storage.get_session_events(app.current_session_id)
        return events[0]["chunk_ids"][0]

    @staticmethod
    async def _mutate(app, chunk_id: str, op: str) -> str:
        from memtomem.server.tools.memory_crud import mem_delete, mem_edit

        ctx = StubCtx(app)
        if op == "edit":
            return await mem_edit(chunk_id=chunk_id, new_content="Edited text.", ctx=ctx)  # type: ignore[arg-type]
        return await mem_delete(chunk_id=chunk_id, ctx=ctx)  # type: ignore[arg-type]

    @staticmethod
    def _spy_untracked_flag(monkeypatch) -> list[int]:
        from memtomem.server.tools import memory_crud

        in_flight: list[int] = []
        real_flag = memory_crud.flag_untracked_write

        async def watching_flag(app_, sid):
            in_flight.append(app_._untracked_in_flight.get(sid, 0))
            await real_flag(app_, sid)

        monkeypatch.setattr(memory_crud, "flag_untracked_write", watching_flag)
        return in_flight

    @pytest.mark.asyncio
    @pytest.mark.parametrize("op", ["edit", "delete"])
    async def test_preflight_refuse_mutation_hold_flags_session(self, write_app, monkeypatch, op):
        from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD

        app, mem_dir = write_app
        session_id = await _start(app)
        chunk_id = await self._seed_session_chunk(app)

        note = mem_dir / "note.md"
        note.write_text(
            note.read_text(encoding="utf-8") + "\naws " + "AKIA" + "IOSFODNN7EXAMPLE\n",
            encoding="utf-8",
        )
        in_flight = self._spy_untracked_flag(monkeypatch)

        reply = await self._mutate(app, chunk_id, op)

        assert reply.startswith("Error"), reply
        rows = app.storage._get_db().execute("SELECT reason FROM held_sources").fetchall()
        assert [row[0] for row in rows] == [REDACTION_BLOCKED_HOLD]
        assert in_flight == [1]
        assert session_id not in app._untracked_in_flight

        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("op", ["edit", "delete"])
    async def test_preflight_refuse_mutation_unheld_flags_nothing(self, write_app, monkeypatch, op):
        app, mem_dir = write_app
        session_id = await _start(app)
        chunk_id = await self._seed_session_chunk(app)

        note = mem_dir / "note.md"
        note.write_text(
            note.read_text(encoding="utf-8") + "\naws " + "AKIA" + "IOSFODNN7EXAMPLE\n",
            encoding="utf-8",
        )

        async def fail_hold(*args, **kwargs):
            raise StorageError("hold write failed")

        monkeypatch.setattr(app.storage, "hold_source", fail_hold)

        reply = await self._mutate(app, chunk_id, op)

        assert reply.startswith("Error"), reply
        assert app.storage._get_db().execute("SELECT reason FROM held_sources").fetchall() == []
        await _end(app)
        assert not _at_end(app.storage, session_id).get("provenance_incomplete")

    @staticmethod
    def _relink_on_preflight(app, note: Path, target: Path, monkeypatch) -> None:
        real_preflight = app.index_engine.preflight_mutation

        def swap_to_symlink(file_path, pre_image, *, source_path):
            note.unlink()
            try:
                note.symlink_to(target)
            except OSError as exc:  # Windows without symlink privilege
                pytest.skip(f"cannot create symlink: {exc}")
            return real_preflight(file_path, pre_image, source_path=source_path)

        monkeypatch.setattr(app.index_engine, "preflight_mutation", swap_to_symlink)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("op", ["edit", "delete"])
    async def test_preflight_relinked_hold_flags_session(
        self, write_app, tmp_path, monkeypatch, op
    ):
        from memtomem.storage.source_holds import RELINKED_HOLD

        app, mem_dir = write_app
        session_id = await _start(app)
        chunk_id = await self._seed_session_chunk(app)

        note = mem_dir / "note.md"
        other = tmp_path / "other.md"
        other.write_text("# Other\n\nTarget.\n", encoding="utf-8")

        self._relink_on_preflight(app, note, other, monkeypatch)
        in_flight = self._spy_untracked_flag(monkeypatch)

        reply = await self._mutate(app, chunk_id, op)

        assert reply.startswith("Error"), reply
        rows = app.storage._get_db().execute("SELECT reason FROM held_sources").fetchall()
        assert [row[0] for row in rows] == [RELINKED_HOLD]
        assert in_flight == [1]
        assert session_id not in app._untracked_in_flight

        await _end(app)
        assert _at_end(app.storage, session_id)["provenance_incomplete"] is True

    @pytest.mark.asyncio
    async def test_preflight_relinked_without_hold_flags_nothing(
        self, write_app, tmp_path, monkeypatch
    ):
        app, mem_dir = write_app
        session_id = await _start(app)
        chunk_id = await self._seed_session_chunk(app)

        note = mem_dir / "note.md"
        other = tmp_path / "other.md"
        other.write_text("# Other\n\nTarget.\n", encoding="utf-8")

        async def hold_nothing(*args, **kwargs):
            return False

        self._relink_on_preflight(app, note, other, monkeypatch)
        monkeypatch.setattr(app.storage, "hold_source", hold_nothing)

        reply = await self._mutate(app, chunk_id, "edit")

        assert reply.startswith("Error"), reply
        await _end(app)
        assert not _at_end(app.storage, session_id).get("provenance_incomplete")
