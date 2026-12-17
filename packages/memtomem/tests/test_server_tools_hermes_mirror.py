"""mem_do(action="hermes_mirror_apply"): the Hermes built-in memory mirror.

Driven through the tool against a real BM25-only store. What is pinned: the
two refusal classes (refused before the commit, nothing stored; accepted but
not rendered, the operation durable and the target pending), the derived file
and its index following the table, the purge fence, and the reply shape the
provider's queue depends on.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.server.tools.hermes_mirror import (
    MIRROR_DIR,
    entry_key,
    mem_hermes_mirror_apply,
    render_mirror_markdown,
)
from memtomem.storage.mixins.hermes_mirror import MirrorEntry
from memtomem.tools import memory_writer
from test_pre_image_bounded_read import _put_fifo, _read_after

OWNER = "0123456789abcdef0123456789abcdef"


def _secret() -> str:
    # Assembled at runtime so the literal never appears in the source.
    return "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture
async def mirror(bm25_only_components):
    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    ctx = StubCtx(app)

    async def call(**params):
        params.setdefault("owner", OWNER)
        params.setdefault("target", "memory")
        out = await mem_hermes_mirror_apply(ctx=ctx, **params)  # type: ignore[arg-type]
        return out

    call.comp = comp  # type: ignore[attr-defined]
    call.app = app  # type: ignore[attr-defined]
    call.mem_dir = Path(mem_dir).resolve()  # type: ignore[attr-defined]
    return call


def _file(mirror, target: str = "memory") -> Path:
    return mirror.mem_dir / MIRROR_DIR / OWNER / f"{target}.md"


async def _indexed_text(mirror, target: str = "memory") -> str:
    chunks = await mirror.comp.storage.list_chunks_by_source(_file(mirror, target))
    return "\n".join(c.content for c in chunks)


async def test_add_renders_the_file_and_indexes_it(mirror):
    reply = json.loads(await mirror(op="add", content="User prefers tabs.", ts=10))
    assert reply == {
        "schema_version": 1,
        "op": "add",
        "applied": True,
        "changed": True,
        "accepted_revision": 1,
        "previous": None,
        "content_refused": False,
        "live_entries": 1,
        "rendered": True,
        "rendered_revision": 1,
        "render_error": None,
    }
    text = _file(mirror).read_text(encoding="utf-8")
    assert "User prefers tabs." in text
    assert f"## Entry {entry_key('User prefers tabs.')[:12]}" in text
    assert "User prefers tabs." in await _indexed_text(mirror)


async def test_replace_and_remove_follow_the_native_history(mirror):
    await mirror(op="add", content="Project uses uv.", ts=1)
    await mirror(op="add", content="Deploys on Fridays.", ts=2)
    replaced = json.loads(
        await mirror(
            op="replace",
            previous_content="Deploys on Fridays.",
            content="Deploys on Thursdays.",
            ts=3,
        )
    )
    assert replaced["previous"] == "matched"
    removed = json.loads(await mirror(op="remove", previous_content="Project uses uv.", ts=4))
    assert removed["previous"] == "matched" and removed["live_entries"] == 1
    indexed = await _indexed_text(mirror)
    assert "Deploys on Thursdays." in indexed
    assert "Fridays" not in indexed and "Project uses uv." not in indexed


async def test_an_unknown_previous_entry_is_reported_unmatched(mirror):
    await mirror(op="add", content="Keep A.", ts=1)
    reply = json.loads(await mirror(op="remove", previous_content="Never mirrored.", ts=2))
    assert reply["previous"] == "unmatched"
    assert reply["live_entries"] == 1


async def test_a_retried_operation_changes_nothing(mirror):
    first = json.loads(await mirror(op="add", content="Same entry.", ts=5))
    again = json.loads(await mirror(op="add", content="Same entry.", ts=5))
    assert again["changed"] is False
    assert again["accepted_revision"] == first["accepted_revision"]
    assert again["rendered"] is True


async def test_a_refused_add_stores_nothing(mirror):
    out = await mirror(op="add", content=f"token {_secret()}", ts=1)
    assert out.startswith("Error: content matches")
    assert await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory") is None
    assert not _file(mirror).exists()


async def test_a_refused_replacement_still_removes_the_old_entry(mirror):
    await mirror(op="add", content="Old fact.", ts=1)
    reply = json.loads(
        await mirror(op="replace", previous_content="Old fact.", content=f"new {_secret()}", ts=2)
    )
    assert reply["content_refused"] is True
    assert reply["live_entries"] == 0
    text = _file(mirror).read_text(encoding="utf-8")
    assert "Old fact." not in text and _secret() not in text
    assert "Old fact." not in await _indexed_text(mirror)


async def test_purge_empties_the_file_and_fences_older_operations(mirror):
    await mirror(op="add", content="Purge me.", ts=10)
    purged = json.loads(await mirror(op="purge", ts=20))
    assert purged["applied"] is True and purged["live_entries"] == 0
    assert "Purge me." not in _file(mirror).read_text(encoding="utf-8")
    assert "Purge me." not in await _indexed_text(mirror)
    late = await mirror(op="add", content="Purge me.", ts=10)
    assert late.startswith("Error: purged")
    newer = json.loads(await mirror(op="add", content="After purge.", ts=21))
    assert newer["live_entries"] == 1


async def test_purge_needs_a_ts_from_the_provider_clock(mirror):
    # The fence is compared with the provider's timestamps; a server clock (possibly
    # another host's) could let a queued older write through.
    await mirror(op="add", content="Old.", ts=1)
    out = await mirror(op="purge")
    assert out.startswith("Error: ts is required for op='purge'")
    assert (await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory"))[
        "purged_at"
    ] is None


async def test_reconcile_repairs_a_deleted_or_edited_file(mirror):
    await mirror(op="add", content="Keep me.", ts=1)
    _file(mirror).unlink()
    reply = json.loads(await mirror(op="reconcile"))
    assert reply["rendered"] is True
    assert "Keep me." in _file(mirror).read_text(encoding="utf-8")
    _file(mirror).write_text("# hand edit\n", encoding="utf-8")
    json.loads(await mirror(op="reconcile"))
    assert "Keep me." in _file(mirror).read_text(encoding="utf-8")


async def test_a_failure_after_the_commit_is_reported_as_not_rendered(mirror, monkeypatch):
    import memtomem.tools.memory_mutation as mutation

    async def unreadable(*args, **kwargs):
        raise PermissionError("cannot read the old file")

    monkeypatch.setattr(mutation, "preflight_refusal", unreadable)
    reply = json.loads(await mirror(op="add", content="Durable.", ts=1))
    assert reply["applied"] is True and reply["rendered"] is False
    assert "PermissionError" in reply["render_error"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")
async def test_a_pipe_at_the_mirror_file_leaves_the_operation_accepted(mirror, monkeypatch):
    """The refusal speaks of the file only: the operation is already stored (#3805)."""
    await mirror(op="add", content="First.", ts=1)
    file = _file(mirror)
    # The render's preflight reads through the append's reader (#2819).
    reads, rescues, read = _read_after(_put_fifo, memory_writer.read_for_append)
    monkeypatch.setattr(memory_writer, "read_for_append", read)

    reply = json.loads(await mirror(op="add", content="Second.", ts=2))

    monkeypatch.undo()
    assert reads == [file]
    assert rescues == []
    assert reply["changed"] is True and reply["accepted_revision"] == 2
    assert reply["rendered"] is False and reply["rendered_revision"] == 1
    assert "source_not_regular" in reply["render_error"]
    assert "othing was" not in reply["render_error"]
    state = await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory")
    assert state["render_pending"] is True

    # What the refusal tells the caller to do.
    file.unlink()
    assert json.loads(await mirror(op="reconcile"))["rendered"] is True
    assert "Second." in file.read_text(encoding="utf-8")


async def test_the_render_reads_the_destination_its_last_check_resolved(mirror, monkeypatch):
    """The preflight is bound to the resolution the under-lock check compared (#2819).

    Not to the lexical ``dest``: the two are equal as ``Path`` objects, which on
    Windows ignores case, while the bound read compares the open file's own
    path with case kept.
    """
    import memtomem.server.tools.hermes_mirror as hm

    await mirror(op="add", content="First.", ts=1)
    checked: list[Path] = []
    real_resolve = hm.resolve_scope_target

    def resolve(*args, **kwargs):
        checked.append(real_resolve(*args, **kwargs))
        return checked[-1]

    reads: list[Path] = []
    real_read = memory_writer.read_for_append

    def read(path):
        reads.append(path)
        return real_read(path)

    monkeypatch.setattr(hm, "resolve_scope_target", resolve)
    monkeypatch.setattr(memory_writer, "read_for_append", read)

    reply = json.loads(await mirror(op="add", content="Second.", ts=2))

    assert reply["rendered"] is True, reply
    assert len(checked) == 2 and len(reads) == 1
    assert reads[0] is checked[-1]


@pytest.mark.skipif(sys.platform != "win32", reason="a case-only rename needs Windows")
async def test_a_mirror_file_renamed_in_another_case_still_renders(mirror):
    await mirror(op="add", content="First.", ts=1)
    file = _file(mirror)
    file.rename(file.with_name(file.name.upper()))

    reply = json.loads(await mirror(op="add", content="Second.", ts=2))

    assert reply["rendered"] is True, reply


async def test_a_cancelled_write_holds_the_lock_until_its_thread_is_done(mirror, monkeypatch):
    import asyncio
    import threading

    import memtomem.context._atomic as atomic

    real_write = atomic.atomic_write_text
    entered = threading.Event()
    release = threading.Event()

    def slow_write(*args, **kwargs):
        entered.set()
        release.wait(10)
        return real_write(*args, **kwargs)

    monkeypatch.setattr(atomic, "atomic_write_text", slow_write)
    task = asyncio.create_task(mirror(op="add", content="Slow.", ts=1))
    await asyncio.get_running_loop().run_in_executor(None, entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0.1)
    assert not task.done(), "the cancel released the locks while the write still ran"
    assert mirror.app.get_memory_file_lock(_file(mirror)).locked()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not mirror.app.get_memory_file_lock(_file(mirror)).locked()


async def test_a_shutdown_cancel_still_waits_for_the_write_thread(mirror, monkeypatch):
    # asyncio.run cancels every task at shutdown, the drain's inner worker included.
    import asyncio
    import contextlib
    import contextvars
    import threading

    import memtomem.context._atomic as atomic

    real_write = atomic.atomic_write_text
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker", default="unset")
    seen: list[str] = []

    def slow_write(*args, **kwargs):
        seen.append(marker.get())  # the thread runs in the caller's context
        entered.set()
        release.wait(10)
        try:
            return real_write(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(atomic, "atomic_write_text", slow_write)
    marker.set("caller")
    task = asyncio.create_task(mirror(op="add", content="Slow.", ts=1))
    try:
        started = await asyncio.get_running_loop().run_in_executor(None, entered.wait, 5)
        assert started, "the write never started"
        me = asyncio.current_task()
        others = [t for t in asyncio.all_tasks() if t is not me]
        assert task in others
        for t in others:
            t.cancel()
        await asyncio.sleep(0.1)
        assert not task.done(), "the drain ended while the write thread was still running"
        assert mirror.app.get_memory_file_lock(_file(mirror)).locked()
    finally:
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert task.cancelled()
    assert finished.is_set()
    assert seen == ["caller"]
    assert not mirror.app.get_memory_file_lock(_file(mirror)).locked()


async def test_a_render_failure_keeps_the_operation_and_reconcile_recovers(mirror, monkeypatch):
    engine = mirror.app.index_engine
    real_index_file = engine.index_file

    async def broken(*args, **kwargs):
        raise OSError("disk went away")

    monkeypatch.setattr(engine, "index_file", broken)
    reply = json.loads(await mirror(op="add", content="Durable anyway.", ts=1))
    assert reply["applied"] is True
    assert reply["rendered"] is False and "OSError" in reply["render_error"]
    assert reply["accepted_revision"] == 1 and reply["rendered_revision"] == 0
    state = await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory")
    assert state["render_pending"] is True

    monkeypatch.setattr(engine, "index_file", real_index_file)
    fixed = json.loads(await mirror(op="reconcile"))
    assert fixed["applied"] is False and fixed["rendered"] is True
    assert fixed["rendered_revision"] == 1
    assert "Durable anyway." in await _indexed_text(mirror)


async def test_index_errors_returned_as_stats_count_as_a_failed_render(mirror, monkeypatch):
    engine = mirror.app.index_engine
    real_index_file = engine.index_file

    async def with_errors(*args, **kwargs):
        stats = await real_index_file(*args, **kwargs)
        from dataclasses import replace

        return replace(stats, errors=("embedding failed",))

    monkeypatch.setattr(engine, "index_file", with_errors)
    reply = json.loads(await mirror(op="add", content="Half indexed.", ts=1))
    assert reply["rendered"] is False and reply["render_error"] == "embedding failed"
    state = await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory")
    assert state["render_pending"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privileges")
async def test_a_link_on_the_mirror_path_is_refused_before_anything_is_stored(mirror, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (mirror.mem_dir / MIRROR_DIR).mkdir()
    os.symlink(elsewhere, mirror.mem_dir / MIRROR_DIR / OWNER)
    out = await mirror(op="add", content="Should not land.", ts=1)
    assert out.startswith("Error:") and "nothing was written" in out.lower()
    assert await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory") is None
    assert list(elsewhere.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privileges")
async def test_a_link_that_stays_inside_the_root_is_refused_too(mirror):
    # Contained, user tier, so the scope check passes; the path written would
    # still differ from the path locked, which is what the refusal is for.
    inside = mirror.mem_dir / "other"
    inside.mkdir()
    (mirror.mem_dir / MIRROR_DIR).mkdir()
    os.symlink(inside, mirror.mem_dir / MIRROR_DIR / OWNER)
    out = await mirror(op="add", content="Should not land.", ts=1)
    assert out.startswith("Error: mirror_target_link")
    assert await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory") is None
    assert list(inside.iterdir()) == []


async def test_a_read_only_root_is_refused_before_anything_is_stored(mirror):
    mirror.app.config.indexing.read_only_memory_dirs = [mirror.mem_dir / MIRROR_DIR]
    out = await mirror(op="add", content="Read only.", ts=1)
    assert out.startswith("Error: read_only_target")
    assert await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory") is None


@pytest.mark.parametrize(
    ("params", "needle"),
    [
        ({"owner": "XYZ"}, "owner must be"),
        ({"target": "Memory"}, "target must match"),
        ({"op": "upsert"}, "op must be one of"),
        ({"op": "add", "ts": 1}, "content must be"),
        ({"op": "remove", "ts": 1}, "previous_content must be"),
        ({"op": "add", "content": "x"}, "ts is required"),
        ({"op": "add", "content": "x", "ts": True}, "ts must be"),
        ({"op": "add", "content": "x", "ts": -1}, "ts must be"),
        ({"op": "add", "content": "x", "ts": 1, "deadline_ms": 0}, "deadline_ms must be"),
        ({"op": "add", "content": "x" * (64 * 1024 + 1), "ts": 1}, "longer than"),
    ],
)
async def test_invalid_parameters_are_refused(mirror, params, needle):
    params.setdefault("op", "add")
    out = await mirror(**params)
    assert out.startswith("Error:") and needle in out


async def test_an_expired_deadline_stores_nothing(mirror, monkeypatch):
    import memtomem.server.tools.hermes_mirror as mod

    clock = iter([100.0] + [200.0] * 50)
    monkeypatch.setattr(mod.time, "monotonic", lambda: next(clock))
    out = await mirror(op="add", content="Too late.", ts=1, deadline_ms=5)
    assert out.startswith("Error (retryable): deadline exceeded")
    assert await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory") is None


async def test_the_rendered_namespace_matches_a_rebuild(mirror):
    await mirror(op="add", content="Namespace check.", ts=1)
    before = {
        c.metadata.namespace for c in await mirror.comp.storage.list_chunks_by_source(_file(mirror))
    }
    await mirror.app.index_engine.index_file(_file(mirror), force=True)
    after = {
        c.metadata.namespace for c in await mirror.comp.storage.list_chunks_by_source(_file(mirror))
    }
    assert before == after


def test_render_is_deterministic_and_keeps_entries_in_their_own_sections():
    entries = [MirrorEntry("a" * 64, "First\r\nline", 1), MirrorEntry("b" * 64, "Second", 2)]
    once = render_mirror_markdown("memory", entries)
    assert once == render_mirror_markdown("memory", entries)
    assert once.count("\n## Entry ") == 2
    assert "\r" not in once


async def test_a_held_file_is_accepted_but_not_rendered(mirror, monkeypatch):
    import memtomem.tools.memory_mutation as mutation

    async def held(*args, **kwargs):
        return "Error: the file is held (redaction).", b""

    monkeypatch.setattr(mutation, "preflight_refusal", held)
    reply = json.loads(await mirror(op="add", content="Stored, not shown.", ts=1))
    assert reply["applied"] is True and reply["accepted_revision"] == 1
    assert reply["rendered"] is False and "held" in reply["render_error"]
    assert not _file(mirror).exists()


async def test_an_index_that_leaves_the_file_held_keeps_it_pending(mirror, monkeypatch):
    storage = mirror.comp.storage

    async def still_held(*args, **kwargs):
        return True

    monkeypatch.setattr(storage, "is_source_held", still_held)
    reply = json.loads(await mirror(op="add", content="Hidden for now.", ts=1))
    assert reply["applied"] is True and reply["rendered"] is False
    assert "still held" in reply["render_error"]
    state = await storage.hermes_mirror_target_state(OWNER, "memory")
    assert state["render_pending"] is True


async def test_another_process_holding_the_writer_is_retryable(mirror, monkeypatch):
    import sqlite3
    from contextlib import asynccontextmanager

    from memtomem.errors import StorageError

    @asynccontextmanager
    async def busy(*args, **kwargs):
        try:
            raise sqlite3.OperationalError("database is locked")
        except sqlite3.OperationalError as exc:
            raise StorageError(f"transaction() could not take the write lock: {exc}") from exc
        yield

    monkeypatch.setattr(mirror.comp.storage, "transaction", busy)
    out = await mirror(op="add", content="Later.", ts=1)
    assert out.startswith("Error (retryable): the store's writer is busy")


async def test_other_storage_errors_are_not_called_busy(mirror, monkeypatch):
    from contextlib import asynccontextmanager

    from memtomem.errors import StorageError

    @asynccontextmanager
    async def closing(*args, **kwargs):
        raise StorageError("Database is closing")
        yield

    monkeypatch.setattr(mirror.comp.storage, "transaction", closing)
    out = await mirror(op="add", content="Later.", ts=1)
    assert out.startswith("Error:") and "retryable" not in out


async def test_a_reconcile_whose_budget_runs_out_at_the_writer_changes_nothing(mirror, monkeypatch):
    from contextlib import asynccontextmanager

    import memtomem.server.tools.hermes_mirror as mod

    await mirror(op="add", content="Keep.", ts=1)
    _file(mirror).unlink()
    storage = mirror.comp.storage
    now = {"t": 100.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: now["t"])
    real_transaction = storage.transaction

    @asynccontextmanager
    async def slow_writer(*args, **kwargs):
        now["t"] = 200.0  # the budget runs out while waiting for the writer
        async with real_transaction(*args, **kwargs):
            yield

    marked: list[bool] = []
    real_mark = storage.hermes_mirror_mark_pending

    async def spy_mark(*args, **kwargs):
        marked.append(True)
        return await real_mark(*args, **kwargs)

    monkeypatch.setattr(storage, "transaction", slow_writer)
    monkeypatch.setattr(storage, "hermes_mirror_mark_pending", spy_mark)
    out = await mirror(op="reconcile", deadline_ms=5)
    assert out.startswith("Error (retryable): deadline exceeded")
    assert marked == []
    assert not _file(mirror).exists()


async def test_the_reply_revision_is_the_one_this_call_committed(mirror):
    first = json.loads(await mirror(op="add", content="One.", ts=1))
    second = json.loads(await mirror(op="add", content="Two.", ts=2))
    replay = json.loads(await mirror(op="add", content="One.", ts=1))
    assert (first["accepted_revision"], second["accepted_revision"]) == (1, 2)
    assert replay["accepted_revision"] == 2 and replay["changed"] is False


# A render past the size the indexer reads (#3986). The limit is the engine's constant,
# patched down here, so the render's check and the indexer move together.


def _candidate(*entries: tuple[str, int]) -> bytes:
    """The bytes a render writes for these ``(content, ts)`` entries, in snapshot order."""
    rows = sorted(
        (MirrorEntry(entry_key(content), content, ts) for content, ts in entries),
        key=lambda entry: (entry.ts, entry.entry_key),
    )
    return render_mirror_markdown("memory", rows).encode("utf-8")


def _limit(monkeypatch, value: int) -> None:
    import memtomem.indexing.engine as engine

    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", value)


def _spy_index(mirror, monkeypatch) -> list[object]:
    engine = mirror.app.index_engine
    real_index_file = engine.index_file
    calls: list[object] = []

    async def spy(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("file_path"))
        return await real_index_file(*args, **kwargs)

    monkeypatch.setattr(engine, "index_file", spy)
    return calls


async def _pending(mirror) -> bool:
    state = await mirror.comp.storage.hermes_mirror_target_state(OWNER, "memory")
    return bool(state["render_pending"])


async def test_a_render_past_the_index_limit_leaves_the_file_and_its_index(mirror, monkeypatch):
    await mirror(op="add", content="Kept fact.", ts=1)
    file = _file(mirror)
    saved = file.read_bytes()
    indexed = await _indexed_text(mirror)
    _limit(monkeypatch, len(saved) + 64)

    reply = json.loads(await mirror(op="add", content="x" * 200, ts=2))

    # The file first: the defect was the overwrite, whatever the reply said.
    assert file.read_bytes() == saved
    assert await _indexed_text(mirror) == indexed
    assert reply["applied"] is True and reply["accepted_revision"] == 2
    assert reply["rendered"] is False and reply["rendered_revision"] == 1
    assert reply["render_error"].startswith("source_too_large: the memory mirror ")
    assert "othing was" not in reply["render_error"]
    assert await _pending(mirror)

    # The remedy the refusal names: shorter entries. The new render differs from every
    # earlier one, so a recovery that skipped the index would leave "Short." unsearchable.
    fixed = json.loads(
        await mirror(op="replace", previous_content="x" * 200, content="Short.", ts=3)
    )
    assert fixed["rendered"] is True and fixed["rendered_revision"] == 3
    assert file.read_bytes() == _candidate(("Kept fact.", 1), ("Short.", 3))
    now_indexed = await _indexed_text(mirror)
    assert "Short." in now_indexed and "Kept fact." in now_indexed
    assert "x" * 200 not in now_indexed
    assert not await _pending(mirror)


# Hangul and an accent: more bytes than characters, so a guard counting characters
# would let the one-byte-over render through.
_MULTIBYTE = "한글 메모 é " * 40


async def _add_at_boundary(mirror, monkeypatch, slack: int):
    await mirror(op="add", content="First.", ts=1)
    saved = _file(mirror).read_bytes()
    candidate = _candidate(("First.", 1), (_MULTIBYTE, 2))
    assert len(candidate.decode("utf-8")) < len(candidate) - 1
    _limit(monkeypatch, len(candidate) + slack)
    calls = _spy_index(mirror, monkeypatch)
    reply = json.loads(await mirror(op="add", content=_MULTIBYTE, ts=2))
    return saved, candidate, calls, reply


async def test_a_render_exactly_at_the_index_limit_is_written(mirror, monkeypatch):
    _, candidate, calls, reply = await _add_at_boundary(mirror, monkeypatch, 0)
    assert _file(mirror).read_bytes() == candidate
    assert reply["rendered"] is True and reply["render_error"] is None
    assert len(calls) == 1
    assert "한글 메모" in await _indexed_text(mirror)


async def test_a_render_one_byte_past_the_index_limit_is_refused(mirror, monkeypatch):
    saved, _, calls, reply = await _add_at_boundary(mirror, monkeypatch, -1)
    assert _file(mirror).read_bytes() == saved
    assert reply["rendered"] is False
    assert reply["render_error"].startswith("source_too_large:")
    assert calls == []
    assert "한글 메모" not in await _indexed_text(mirror)


async def test_a_held_existing_file_answers_before_the_size_limit(mirror, monkeypatch):
    """The privacy preflight on the file as it is still decides first, and holds it."""
    from memtomem.storage.sqlite_helpers import norm_path

    await mirror(op="add", content="Visible.", ts=1)
    file = _file(mirror)
    flagged = file.read_bytes() + f"\nleaked {_secret()}\n".encode()
    file.write_bytes(flagged)
    _limit(monkeypatch, len(flagged) + 8)
    assert len(_candidate(("Visible.", 1), ("y" * 200, 2))) > len(flagged) + 8

    reply = json.loads(await mirror(op="add", content="y" * 200, ts=2))

    assert file.read_bytes() == flagged
    assert reply["rendered"] is False
    assert reply["render_error"].startswith(
        "Error: hermes_mirror_apply refused: memory.md holds content matching 1 privacy"
    )
    assert await mirror.comp.storage.is_source_held(Path(norm_path(file)))


async def test_a_purge_whose_survivors_pass_the_limit_leaves_the_file(mirror, monkeypatch):
    await mirror(op="add", content="Purged entry.", ts=1)
    await mirror(op="add", content="z" * 300, ts=3)
    file = _file(mirror)
    saved = file.read_bytes()
    indexed = await _indexed_text(mirror)
    _limit(monkeypatch, len(_candidate(("z" * 300, 3))) - 1)

    reply = json.loads(await mirror(op="purge", ts=2))

    assert file.read_bytes() == saved
    assert await _indexed_text(mirror) == indexed
    assert reply["applied"] is True and reply["live_entries"] == 1
    assert reply["rendered"] is False
    assert reply["render_error"].startswith("source_too_large:")
    assert await _pending(mirror)


async def test_a_target_the_old_render_overwrote_recovers_once_its_entries_fit(mirror, monkeypatch):
    await mirror(op="add", content="Older row.", ts=1)
    file = _file(mirror)
    indexed = await _indexed_text(mirror)
    assert "Older row." in indexed
    _limit(monkeypatch, len(file.read_bytes()) + 64)
    refused = json.loads(await mirror(op="add", content="w" * 300, ts=2))
    assert refused["rendered"] is False and await _pending(mirror)
    # What the render before #3986 left: the oversized file on disk beside older rows.
    oversized = _candidate(("Older row.", 1), ("w" * 300, 2))
    file.write_bytes(oversized)

    calls = _spy_index(mirror, monkeypatch)
    # A candidate other than the seeded bytes, so an overwrite would show in the file.
    grown = json.loads(await mirror(op="add", content="v" * 300, ts=3))
    assert file.read_bytes() == oversized
    again = json.loads(await mirror(op="reconcile"))
    for reply in (grown, again):
        assert reply["rendered"] is False
        assert reply["render_error"].startswith("source_too_large:")
    assert file.read_bytes() == oversized
    assert calls == []
    assert await _indexed_text(mirror) == indexed

    # Shrinking past entries still over the limit renders nothing; the first render that
    # fits replaces the oversized file, whose preflight read it as it is. It drops the
    # only entry the index held, so stale rows surviving the recovery would show.
    for ts, previous in ((4, "Older row."), (5, "v" * 300)):
        shrinking = json.loads(await mirror(op="remove", previous_content=previous, ts=ts))
        assert shrinking["rendered"] is False and file.read_bytes() == oversized
    fixed = json.loads(
        await mirror(op="replace", previous_content="w" * 300, content="Fits.", ts=6)
    )
    assert fixed["rendered"] is True
    assert file.read_bytes() == _candidate(("Fits.", 6))
    now_indexed = await _indexed_text(mirror)
    assert "Fits." in now_indexed and "Older row." not in now_indexed
    assert len(calls) == 1
    assert not await _pending(mirror)


def test_the_mirror_size_refusal_names_its_code_and_the_target():
    from memtomem.source_provenance import mirror_render_too_large_detail

    text = mirror_render_too_large_detail(10 * 1024 * 1024, "user")
    assert text.startswith("source_too_large: the user mirror ")
    assert "(max 10 MB)" in text
    assert "othing was" not in text


@pytest.mark.parametrize("stage", ["index_file", "_index_file_locked"])
async def test_an_exclusion_installed_before_the_reindex_keeps_the_target_pending(
    mirror, monkeypatch, stage
):
    """An exclude pattern that lands after the destination check skips the re-index (#4018).

    The wrapper installs the pattern on the running engine's config just before the engine
    reads it: a live policy change, as ``mem_config`` makes, not an edit of the config
    file on disk (which a running MCP server applies only after a restart).
    ``index_file`` reaches the public early return; ``_index_file_locked`` the guard
    under the file's locks.
    """
    await mirror(op="add", content="Old fact.", ts=1)
    engine = mirror.app.index_engine
    patterns = engine._config.exclude_patterns
    real = getattr(engine, stage)

    async def excluding(*args, **kwargs):
        if "hermes-mirror/" not in patterns:
            patterns.append("hermes-mirror/")
        return await real(*args, **kwargs)

    monkeypatch.setattr(engine, stage, excluding)
    reply = json.loads(
        await mirror(op="replace", previous_content="Old fact.", content="New fact.", ts=2)
    )

    assert reply["applied"] is True and reply["accepted_revision"] == 2
    assert reply["rendered"] is False and reply["rendered_revision"] == 1
    assert reply["render_error"].startswith("source_excluded: ")
    assert "othing was" not in reply["render_error"]
    assert await _pending(mirror)
    assert "New fact." in _file(mirror).read_text(encoding="utf-8")
    indexed = await _indexed_text(mirror)
    assert "Old fact." in indexed and "New fact." not in indexed

    # Once the running engine no longer excludes the file, a reconcile renders it.
    monkeypatch.setattr(engine, stage, real)
    patterns.remove("hermes-mirror/")
    fixed = json.loads(await mirror(op="reconcile"))
    assert fixed["rendered"] is True and fixed["rendered_revision"] == 2
    indexed = await _indexed_text(mirror)
    assert "New fact." in indexed and "Old fact." not in indexed
    assert not await _pending(mirror)


async def test_an_index_that_reports_no_current_file_is_a_failed_render(mirror, monkeypatch):
    engine = mirror.app.index_engine
    real_index_file = engine.index_file

    async def not_current(*args, **kwargs):
        stats = await real_index_file(*args, **kwargs)
        from dataclasses import replace

        return replace(stats, current_files=0)

    monkeypatch.setattr(engine, "index_file", not_current)
    reply = json.loads(await mirror(op="add", content="Written, not confirmed.", ts=1))
    assert reply["applied"] is True and reply["rendered"] is False
    assert reply["render_error"] == "the file was written but its index update did not complete"
    assert await _pending(mirror)


def test_the_mirror_exclusion_detail_names_its_code_and_the_target():
    from memtomem.source_provenance import mirror_render_excluded_detail

    text = mirror_render_excluded_detail("user")
    assert text.startswith("source_excluded: indexing started skipping the user mirror file")
    assert "othing was" not in text
    assert "purge" not in text


def test_the_mirror_relinked_detail_names_its_code_and_the_target():
    from memtomem.source_provenance import mirror_render_relinked_detail

    text = mirror_render_relinked_detail("user")
    assert text.startswith("source_relinked: the user mirror file was replaced at its path")
    assert "othing was" not in text
    assert "purge" not in text


@pytest.mark.parametrize("zero_inode", [False, True])
async def test_a_symlink_placed_after_the_write_is_not_indexed_and_keeps_the_target_pending(
    mirror, monkeypatch, zero_inode
):
    """A link placed at the mirror path between atomic_write_text and index_file (#4029)."""
    from memtomem.storage.sqlite_helpers import norm_path

    await mirror(op="add", content="Old fact.", ts=1)
    file = _file(mirror)
    stored_key = Path(norm_path(file))
    decoy = mirror.mem_dir / "decoy.md"
    decoy.write_text("# Decoy\n\nDecoy secret.\n", encoding="utf-8")

    if zero_inode:
        import memtomem.context._atomic as atomic

        real_write = atomic.atomic_write_text

        def write_without_inode(*args, **kwargs):
            dev, _ = real_write(*args, **kwargs)
            return (dev, 0)

        monkeypatch.setattr(atomic, "atomic_write_text", write_without_inode)

    engine = mirror.app.index_engine
    real_index_file = engine.index_file

    async def swap_before_index(*args, **kwargs):
        file.unlink()
        file.symlink_to(decoy)
        return await real_index_file(*args, **kwargs)

    monkeypatch.setattr(engine, "index_file", swap_before_index)
    reply = json.loads(
        await mirror(op="replace", previous_content="Old fact.", content="New fact.", ts=2)
    )

    assert reply["applied"] is True and reply["accepted_revision"] == 2
    assert reply["rendered"] is False and reply["rendered_revision"] == 1
    assert reply["render_error"].startswith("source_relinked: ")
    assert "othing was" not in reply["render_error"]
    assert await _pending(mirror)
    assert await mirror.comp.storage.is_source_held(stored_key)
    assert "Decoy secret." not in await _indexed_text(mirror)
    assert await mirror.comp.storage.list_chunks_by_source(decoy) == []

    # Removing the link and reconciling renders the pending revision and clears the hold.
    file.unlink()
    monkeypatch.setattr(engine, "index_file", real_index_file)
    fixed = json.loads(await mirror(op="reconcile"))
    assert fixed["rendered"] is True and fixed["rendered_revision"] == 2
    assert not await _pending(mirror)
    assert not await mirror.comp.storage.is_source_held(stored_key)
    indexed = await _indexed_text(mirror)
    assert "New fact." in indexed and "Old fact." not in indexed
