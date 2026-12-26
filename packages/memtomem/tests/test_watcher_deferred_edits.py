"""An edit the watcher could not index yet survives a restart (#4047).

The watcher retries an edit that failed transiently, but the retry set used to
live only in memory. An edit still deferred when the watcher stopped stayed out
of the index until the file changed again, because ``startup_backfill`` is off
by default.

The first half holds the behaviour: stop, repair, start again, and the edit is
indexed although no new file event arrives. The second half holds the contract
of the ``deferred_reindexes`` rows behind it. The observer is a fake, so no
native event can do the recovery instead.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import sys
import unicodedata
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from watchdog.events import FileModifiedEvent

from memtomem.errors import NamespaceResolutionError, ProjectDirUnavailable
from memtomem.indexing import engine as engine_module
from memtomem.indexing import watcher as watcher_module
from memtomem.indexing.engine import IndexingStats, SourceRelinkedError
from memtomem.indexing.watcher import FileWatcher
from memtomem.storage import sqlite_helpers

_WAIT_S = 5.0


class _QuietObserver:
    """An observer that never reports anything by itself."""

    def schedule(self, handler, path, recursive=False):
        return object()

    def unschedule(self, watch) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def is_alive(self) -> bool:
        return False

    def join(self) -> None:
        pass


@pytest.fixture
def stack(bm25_only_components, monkeypatch):
    """A real store and engine whose watchers see only the events a test fires."""
    monkeypatch.setattr(watcher_module, "_create_observer", lambda _config: _QuietObserver())
    comp, mem_dir = bm25_only_components
    assert comp.config.indexing.startup_backfill is False
    return comp, mem_dir.resolve()


def _watcher(comp, *, debounce_ms: int = 20) -> FileWatcher:
    return FileWatcher(comp.index_engine, comp.config.indexing, debounce_ms=debounce_ms)


def _edit(watcher: FileWatcher, path: Path, marker: str) -> None:
    """Write *path* and deliver the event a live observer would."""
    path.write_text(f"# Note\n\n{marker} body\n", encoding="utf-8")
    assert watcher._handler is not None
    watcher._handler.on_modified(FileModifiedEvent(str(path)))


async def _until(predicate, timeout: float = _WAIT_S) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


async def _indexed(comp, path: Path, marker: str, timeout: float = _WAIT_S) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        chunks = await comp.storage.list_chunks_by_source(path)
        if any(marker in c.content for c in chunks):
            return True
        await asyncio.sleep(0.02)
    return False


async def _deferred(watcher: FileWatcher, path: Path) -> None:
    """Wait until the live watcher holds *path* for a later retry."""
    assert await _until(lambda: watcher._retry_after.get(str(path), 0) > 0), "never deferred"


async def _restarted_index_has(comp, path: Path, marker: str) -> bool:
    """Start a fresh watcher, fire nothing, and see whether *marker* gets indexed."""
    watcher = _watcher(comp)
    await watcher.start()
    try:
        return await _indexed(comp, path, marker)
    finally:
        await watcher.stop()


async def _restarted_index_settles(comp, path: Path, marker: str) -> bool:
    """Like :func:`_restarted_index_has`, and wait for the deferred rows to go.

    The flush deletes a row after the index is committed. ``stop`` in between
    keeps the row on purpose, so the rows are read while the watcher runs.
    """
    watcher = _watcher(comp)
    await watcher.start()
    try:
        if not await _indexed(comp, path, marker):
            return False
        deadline = asyncio.get_running_loop().time() + _WAIT_S
        while await _rows(comp):
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.02)
        return True
    finally:
        await watcher.stop()


async def _kill(watcher: FileWatcher) -> None:
    """End the watcher's tasks the way a killed process does: without ``stop``."""
    tasks = [t for t in vars(watcher).values() if isinstance(t, asyncio.Task)]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ---------------------------------------------------------------- restart


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("sidecar held"),
        NamespaceResolutionError("store unreadable"),
        SourceRelinkedError("relinked"),
        ProjectDirUnavailable(),
    ],
    ids=lambda exc: type(exc).__name__,
)
async def test_an_edit_deferred_at_stop_is_indexed_after_a_restart(stack, failure):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    note.write_text("# Note\n\nold-marker body\n", encoding="utf-8")
    await comp.index_engine.index_file(note)

    watcher = _watcher(comp)
    with mock.patch.object(comp.index_engine, "index_file", side_effect=failure):
        await watcher.start()
        _edit(watcher, note, "new-marker")
        await _deferred(watcher, note)
        await watcher.stop()
    assert not await _indexed(comp, note, "new-marker", timeout=0.1)

    assert await _restarted_index_has(comp, note, "new-marker")


async def test_a_file_never_indexed_before_is_indexed_after_a_restart(stack):
    comp, mem_dir = stack
    note = mem_dir / "new.md"
    watcher = _watcher(comp)
    with mock.patch.object(comp.index_engine, "index_file", side_effect=TimeoutError):
        await watcher.start()
        _edit(watcher, note, "new-marker")
        await _deferred(watcher, note)
        await watcher.stop()

    assert await _restarted_index_has(comp, note, "new-marker")


@pytest.mark.skipif(sys.platform == "win32", reason="symlink loops are POSIX behaviour")
async def test_a_looping_project_link_repaired_while_down(stack, tmp_path):
    """The case #4032 left open, with a real link and the store reopened."""
    from memtomem.server.component_factory import close_components, create_components

    comp, _ = stack
    healthy = tmp_path / "projects" / "C" / ".memtomem" / "memories"
    healthy.mkdir(parents=True)
    looping = tmp_path / "projects" / "A" / ".memtomem" / "memories"
    looping.parent.mkdir(parents=True)
    looping.symlink_to(looping, target_is_directory=True)
    comp.config.indexing.project_memory_dirs = [looping, healthy]
    note = healthy.resolve() / "note.md"

    watcher = _watcher(comp)
    await watcher.start()
    _edit(watcher, note, "new-marker")
    await _deferred(watcher, note)
    await watcher.stop()

    looping.unlink()
    looping.mkdir()
    await close_components(comp)  # The fixture closes it again, which is a no-op.
    reopened = await create_components(comp.config, load_ambient_config=False)
    try:
        assert await _restarted_index_has(reopened, note, "new-marker")
    finally:
        await close_components(reopened)


async def test_a_final_flush_cut_off_by_the_stop_timeout(stack, monkeypatch):
    """``stop`` waits less than the sidecar budget, so a flush that waits on a
    held lock is cancelled before it can report the path for retry."""
    from memtomem.context._atomic import (
        _MEMORY_SIDECAR_LOCK_BUDGET_S,
        async_file_lock,
        memory_lock_path,
    )

    assert watcher_module._STOP_FLUSH_TIMEOUT_S < _MEMORY_SIDECAR_LOCK_BUDGET_S
    monkeypatch.setattr(watcher_module, "_STOP_FLUSH_TIMEOUT_S", 2.0)
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    real_index_file = comp.index_engine.index_file
    entered = asyncio.Event()

    async def seen_index_file(path, *args, **kwargs):
        entered.set()
        return await real_index_file(path, *args, **kwargs)

    # A long debounce, so only the final flush ever tries the file.
    watcher = _watcher(comp, debounce_ms=30_000)
    await watcher.start()
    async with async_file_lock(memory_lock_path(note), timeout=1):
        with mock.patch.object(comp.index_engine, "index_file", seen_index_file):
            _edit(watcher, note, "new-marker")
            await watcher.stop()
    assert entered.is_set(), "the flush must have been waiting, or this proves nothing"
    assert not await _indexed(comp, note, "new-marker", timeout=0.1)

    assert await _restarted_index_has(comp, note, "new-marker")


async def test_a_deferred_edit_survives_a_killed_process(stack):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    watcher = _watcher(comp)
    with mock.patch.object(comp.index_engine, "index_file", side_effect=TimeoutError):
        await watcher.start()
        _edit(watcher, note, "new-marker")
        await _deferred(watcher, note)
        await _kill(watcher)

    assert await _restarted_index_has(comp, note, "new-marker")


async def test_a_newer_edit_queued_behind_a_running_pass_survives(stack):
    """The pass that was running at ``stop`` indexed the older text. Its success
    must not settle the newer edit, whose own flush is cut off."""
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    real_index_file = comp.index_engine.index_file
    first_done, release, second_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def index_file(path, *args, **kwargs):
        if first_done.is_set():
            second_entered.set()
            await asyncio.Event().wait()
        stats = await real_index_file(path, *args, **kwargs)
        first_done.set()
        await release.wait()
        return stats

    watcher = _watcher(comp)
    with mock.patch.object(comp.index_engine, "index_file", index_file):
        await watcher.start()
        _edit(watcher, note, "first-marker")
        await asyncio.wait_for(first_done.wait(), _WAIT_S)
        _edit(watcher, note, "second-marker")
        assert await _until(lambda: watcher._queue.qsize() == 1)
        stopping = asyncio.create_task(watcher.stop())
        # The sentinel behind the edit: ``stop`` has done what it does first.
        assert await _until(lambda: watcher._queue.qsize() == 2)
        release.set()
        await asyncio.wait_for(second_entered.wait(), _WAIT_S)
        # What the stop timeout does to a flush, without waiting for it.
        assert watcher._task is not None
        watcher._task.cancel()
        await stopping
    assert await _indexed(comp, note, "first-marker", timeout=0.1)

    assert await _restarted_index_has(comp, note, "second-marker")


async def test_an_edit_still_queued_behind_a_hung_pass_survives(stack, monkeypatch):
    """The final flush never starts, so the second file is known only to the queue."""
    monkeypatch.setattr(watcher_module, "_STOP_FLUSH_TIMEOUT_S", 0.2)
    comp, mem_dir = stack
    hung, waiting = mem_dir / "hung.md", mem_dir / "waiting.md"
    entered = asyncio.Event()

    async def hang(path, *args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    watcher = _watcher(comp)
    with mock.patch.object(comp.index_engine, "index_file", hang):
        await watcher.start()
        _edit(watcher, hung, "hung-marker")
        await asyncio.wait_for(entered.wait(), _WAIT_S)
        _edit(watcher, waiting, "waiting-marker")
        await watcher.stop()

    restarted = _watcher(comp)
    await restarted.start()
    try:
        assert await _indexed(comp, waiting, "waiting-marker")
        assert await _indexed(comp, hung, "hung-marker")
    finally:
        await restarted.stop()


def _fail_unexpectedly(comp, monkeypatch, attempts: list[str]) -> None:
    async def index_file(path, *args, **kwargs):
        attempts.append(str(path))
        raise ValueError("unexpected")

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)


def _fail_outside_the_handlers(comp, monkeypatch, attempts: list[str]) -> None:
    async def hold(self, path):
        attempts.append(str(path))
        raise OSError(errno.EIO, "outside the handlers")

    monkeypatch.setattr(FileWatcher, "_hold_relinked_leaf", hold)


def _fail_to_read(comp, monkeypatch, attempts: list[str]) -> None:
    def read(path, **_kwargs):
        attempts.append(str(path))
        raise OSError(errno.EIO, "read failed")

    monkeypatch.setattr(engine_module, "_read_source_bytes", read)


def _fail_to_embed(comp, monkeypatch, attempts: list[str]) -> None:
    async def embed_texts(texts, **_):
        attempts.append("embed")
        raise ValueError("embedding failed")

    monkeypatch.setattr(
        comp.index_engine,
        "_embedder",
        SimpleNamespace(dimension=1024, model_name="m", embed_texts=embed_texts),
    )


@pytest.mark.parametrize(
    "break_replay",
    [_fail_unexpectedly, _fail_outside_the_handlers, _fail_to_read, _fail_to_embed],
)
async def test_a_failed_replay_is_tried_again_at_the_next_start(stack, monkeypatch, break_replay):
    comp, mem_dir = stack
    note = mem_dir / "never-indexed.md"
    watcher = _watcher(comp)
    with mock.patch.object(comp.index_engine, "index_file", side_effect=TimeoutError):
        await watcher.start()
        _edit(watcher, note, "new-marker")
        await _deferred(watcher, note)
        await watcher.stop()

    attempts: list[str] = []
    with monkeypatch.context() as broken:
        break_replay(comp, broken, attempts)
        second = _watcher(comp)
        await second.start()
        assert await _until(lambda: bool(attempts)), "never replayed"
        # Before ``stop``, which would record a path still in hand again.
        assert await _until(lambda: second._queue.empty() and not second._pending)
        assert await _rows(comp) == [note]
        await second.stop()
    assert not await _indexed(comp, note, "new-marker", timeout=0.1)
    assert await _rows(comp) == [note]

    assert await _restarted_index_has(comp, note, "new-marker")


# ---------------------------------------------------------------- the rows


async def _rows(comp) -> list[Path]:
    return [path for path, _ in await comp.storage.get_deferred_reindexes()]


async def _replay_done(watcher: FileWatcher) -> None:
    assert watcher._deferred_replay_task is not None
    await asyncio.wait_for(asyncio.shield(watcher._deferred_replay_task), _WAIT_S)


async def test_an_indexed_edit_leaves_no_row(stack):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    watcher = _watcher(comp)
    real_index_file = comp.index_engine.index_file
    calls = 0

    async def fails_once(path, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("sidecar held")
        return await real_index_file(path, *args, **kwargs)

    with mock.patch.object(comp.index_engine, "index_file", fails_once):
        await watcher.start()
        _edit(watcher, note, "new-marker")
        await _deferred(watcher, note)
        assert await _rows(comp) == [note]
        watcher._retry_after[str(note)] = 0.0
        watcher._queue.put_nowait(note)
        assert await _indexed(comp, note, "new-marker")
        assert await _until(lambda: not watcher._deferred_tokens)
        assert await _rows(comp) == []
        await watcher.stop()
    assert await _rows(comp) == []


async def test_a_final_flush_that_succeeds_leaves_no_row(stack):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    watcher = _watcher(comp, debounce_ms=30_000)
    await watcher.start()
    _edit(watcher, note, "new-marker")
    await watcher.stop()

    assert await _indexed(comp, note, "new-marker", timeout=0.1)
    assert await _rows(comp) == []


async def test_an_idle_stop_writes_nothing(stack):
    comp, _ = stack
    watcher = _watcher(comp)
    await watcher.start()
    await _replay_done(watcher)
    with mock.patch.object(comp.storage, "defer_reindexes") as defer:
        await watcher.stop()
    defer.assert_not_called()


async def test_settling_keeps_a_row_another_watcher_recorded_later(stack):
    """Two processes watch one store. One indexes the file after the other has
    deferred a later edit of it: only the later row may settle that edit."""
    from memtomem.server.component_factory import close_components, create_components

    comp, mem_dir = stack
    note = mem_dir / "note.md"
    note.write_text("# Note\n\nfirst body\n", encoding="utf-8")
    other = await create_components(comp.config, load_ambient_config=False)
    try:
        watcher = _watcher(comp)
        watcher._deferred_tokens[str(note)] = await comp.storage.defer_reindexes([note])
        newer = await other.storage.defer_reindexes([note])
        assert await watcher._flush_batch({str(note)}) == set()
        assert await _indexed(comp, note, "first", timeout=0.1)
        assert await other.storage.get_deferred_reindexes() == [(note, newer)]
    finally:
        await close_components(other)


async def test_rows_this_watcher_would_not_accept_are_left_alone(stack, tmp_path):
    comp, mem_dir = stack
    outside = tmp_path / "elsewhere" / "note.md"
    unsupported = mem_dir / "script.py"
    unsupported.write_text("x = 1\n", encoding="utf-8")
    comp.config.indexing.supported_extensions = frozenset({".md"})
    await comp.storage.defer_reindexes([outside, unsupported])

    watcher = _watcher(comp)
    with mock.patch.object(comp.index_engine, "index_file") as index_file:
        await watcher.start()
        await _replay_done(watcher)
        assert watcher._queue.empty() and not watcher._pending
        await watcher.stop()
    index_file.assert_not_called()
    assert sorted(await _rows(comp)) == sorted([outside, unsupported])


async def test_a_root_removed_between_replay_and_flush_keeps_the_row(stack, monkeypatch):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    note.write_text("# Note\n\nnew-marker body\n", encoding="utf-8")
    await comp.storage.defer_reindexes([note])
    real_reindex = FileWatcher._reindex
    flushed: list[Path] = []

    async def reindex_after_removal(self, path, *args):
        comp.config.indexing.memory_dirs = []
        result = await real_reindex(self, path, *args)
        flushed.append(path)
        return result

    monkeypatch.setattr(FileWatcher, "_reindex", reindex_after_removal)
    watcher = _watcher(comp)
    await watcher.start()
    assert await _until(lambda: bool(flushed) and not watcher._pending), "never replayed"
    await watcher.stop()

    assert flushed == [note]
    assert not await _indexed(comp, note, "new-marker", timeout=0.1)
    assert await _rows(comp) == [note]


async def test_a_cancelled_stop_records_the_edit_and_shuts_down(stack, monkeypatch):
    """Cancelled while the record waits for the writer, with a final flush that
    is then cut off: the record is the only thing left of the edit."""
    monkeypatch.setattr(watcher_module, "_STOP_FLUSH_TIMEOUT_S", 0.2)
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    watcher = _watcher(comp, debounce_ms=30_000)
    release = asyncio.Event()
    owned = asyncio.Event()

    async def own_the_writer() -> None:
        async with comp.storage.transaction():
            owned.set()
            await release.wait()

    async def hang(path, *args, **kwargs):
        await asyncio.Event().wait()

    with mock.patch.object(comp.index_engine, "index_file", hang):
        await watcher.start()
        processor = watcher._task
        assert processor is not None
        _edit(watcher, note, "new-marker")
        owner = asyncio.create_task(own_the_writer())
        await asyncio.wait_for(owned.wait(), _WAIT_S)
        stopping = asyncio.create_task(watcher.stop())
        assert await _until(lambda: bool(comp.storage._writer_lock._waiters))
        stopping.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await stopping
        await owner

    assert processor.done()
    assert watcher._task is None and watcher._observer is None
    assert await _restarted_index_has(comp, note, "new-marker")


async def test_a_stop_cancelled_before_its_cleanup_has_recorded_the_edit(stack):
    """The first thing ``stop`` waits for after the record is its background tasks."""
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    watcher = _watcher(comp, debounce_ms=30_000)
    await watcher.start()
    cancelled, release = asyncio.Event(), asyncio.Event()

    async def slow_to_end() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()

    assert watcher._held_recheck_task is not None
    watcher._held_recheck_task.cancel()
    slow = watcher._held_recheck_task = asyncio.create_task(slow_to_end())
    await asyncio.sleep(0)
    _edit(watcher, note, "new-marker")
    assert await _until(lambda: str(note) in watcher._pending)

    stopping = asyncio.create_task(watcher.stop())
    await asyncio.wait_for(cancelled.wait(), _WAIT_S)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    release.set()
    await asyncio.gather(slow, return_exceptions=True)
    await _kill(watcher)

    assert await _restarted_index_has(comp, note, "new-marker")


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege there")
@pytest.mark.parametrize("linked_parent", [False, True])
async def test_a_root_that_appeared_as_a_symlink_is_replayed(stack, tmp_path, linked_parent):
    """A root absent at the start is watched by what its path resolved to then.
    Once it appears as a symlink its events carry that spelling, which the next
    start, resolving the link, no longer computes."""
    comp, _ = stack
    base = tmp_path.resolve()
    data, parent = base / "data", base / "parent"
    data.mkdir()
    parent.mkdir()
    (data / "note.md").write_text("# Note\n\nnew-marker body\n", encoding="utf-8")
    configured = parent / "vault"
    if linked_parent:
        (base / "alias").symlink_to(parent, target_is_directory=True)
        configured = base / "alias" / "vault"
    comp.config.indexing.memory_dirs = [configured]
    (watched,) = _watcher(comp)._configured_roots()
    assert watched == parent / "vault"
    await comp.storage.defer_reindexes([watched / "note.md"])
    (parent / "vault").symlink_to(data, target_is_directory=True)

    assert await _restarted_index_has(comp, data / "note.md", "new-marker")


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege there")
@pytest.mark.parametrize("appeared_as_link", [False, True])
async def test_a_root_configured_through_a_link_and_dotdot_is_replayed(
    stack, tmp_path, appeared_as_link
):
    """``link/..`` is the parent of the link's target, not of the link. Dropping it
    as text names another directory than the one ``start`` watches."""
    comp, _ = stack
    base = tmp_path.resolve()
    (base / "a").mkdir()
    (base / "b" / "c").mkdir(parents=True)
    (base / "a" / "link").symlink_to(base / "b" / "c", target_is_directory=True)
    comp.config.indexing.memory_dirs = [base / "a" / "link" / ".." / "vault"]
    (watched,) = _watcher(comp)._configured_roots()
    assert watched == base / "b" / "vault"
    real = base / "data" if appeared_as_link else watched
    real.mkdir()
    (real / "note.md").write_text("# Note\n\nnew-marker body\n", encoding="utf-8")
    await comp.storage.defer_reindexes([watched / "note.md"])
    if appeared_as_link:
        watched.symlink_to(real, target_is_directory=True)

    assert await _restarted_index_has(comp, real / "note.md", "new-marker")


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege there")
async def test_a_root_that_is_a_symlink_is_replayed(stack, tmp_path):
    """The ordinary case: watched, and reported, by the path the link leads to."""
    comp, _ = stack
    data, vault = tmp_path.resolve() / "data", tmp_path.resolve() / "vault"
    data.mkdir()
    vault.symlink_to(data, target_is_directory=True)
    comp.config.indexing.memory_dirs = [vault]
    note = data / "note.md"
    watcher = _watcher(comp)
    with mock.patch.object(comp.index_engine, "index_file", side_effect=TimeoutError):
        await watcher.start()
        assert list(watcher._watches) == [str(data)]
        _edit(watcher, note, "new-marker")
        await _deferred(watcher, note)
        await watcher.stop()

    assert await _restarted_index_has(comp, note, "new-marker")


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege there")
async def test_a_root_whose_missing_parent_appeared_as_a_symlink_is_replayed(stack, tmp_path):
    comp, _ = stack
    base = tmp_path.resolve()
    configured = base / "parent" / "vault"
    comp.config.indexing.memory_dirs = [configured]
    assert _watcher(comp)._configured_roots() == [configured]
    await comp.storage.defer_reindexes([configured / "note.md"])
    real = base / "elsewhere" / "vault"
    real.mkdir(parents=True)
    (real / "note.md").write_text("# Note\n\nnew-marker body\n", encoding="utf-8")
    (base / "parent").symlink_to(base / "elsewhere", target_is_directory=True)

    assert await _restarted_index_has(comp, real / "note.md", "new-marker")


async def test_a_store_that_cannot_record_still_retries_in_memory(stack, caplog):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    watcher = _watcher(comp)
    with (
        mock.patch.object(comp.storage, "defer_reindexes", side_effect=RuntimeError("full")),
        caplog.at_level(logging.WARNING, logger="memtomem.indexing.watcher"),
    ):
        with mock.patch.object(comp.index_engine, "index_file", side_effect=TimeoutError):
            await watcher.start()
            _edit(watcher, note, "new-marker")
            await _deferred(watcher, note)
        watcher._retry_after[str(note)] = 0.0
        watcher._queue.put_nowait(note)
        assert await _indexed(comp, note, "new-marker")
        await watcher.stop()
    assert "Could not record 1 deferred edit(s)" in caplog.text


async def test_stat_error_timeout_is_not_logged_as_lock_contention(stack, caplog):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    err = engine_module._unverified_missing_without_file_lock(note)
    err.__cause__ = PermissionError(errno.EACCES, "denied", str(note))

    watcher = _watcher(comp)
    with (
        caplog.at_level(logging.WARNING, logger="memtomem.indexing.watcher"),
        mock.patch.object(comp.index_engine, "index_file", side_effect=err),
    ):
        await watcher.start()
        _edit(watcher, note, "new-marker")
        await _deferred(watcher, note)
        await watcher.stop()

    assert "file locked by another writer" not in caplog.text
    assert "Source could not be verified missing without file lock" in caplog.text
    assert "denied" in caplog.text


async def test_each_replay_runs_when_the_other_cannot(stack):
    comp, mem_dir = stack
    deferred, checked = mem_dir / "deferred.md", mem_dir / "checked.md"
    for path in (deferred, checked):
        path.write_text(f"# Note\n\n{path.stem}-marker body\n", encoding="utf-8")
    await comp.index_engine.index_file(checked)
    await comp.storage.defer_reindexes([deferred])
    assert comp.storage.queue_source_check_sync(checked)

    failing = mock.AsyncMock(side_effect=RuntimeError("unreadable"))
    with mock.patch.object(comp.storage, "get_pending_source_checks", failing):
        watcher = _watcher(comp)
        watcher._watch_root_ids = watcher_module._watch_root_identities([mem_dir])
        await watcher._replay_pending_checks()
        await watcher._replay_deferred_edits(watcher._present_root_prefixes())
        assert watcher._queue.get_nowait() == deferred
        assert watcher._queue.empty()
    with mock.patch.object(comp.storage, "get_deferred_reindexes", failing):
        watcher = _watcher(comp)
        await watcher._replay_deferred_edits(watcher._present_root_prefixes())
        await watcher._replay_pending_checks()
        assert watcher._queue.get_nowait() == checked
        assert watcher._queue.empty()


async def test_a_deferred_file_deleted_while_down_is_held(stack):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    note.write_text("# Note\n\nold-marker body\n", encoding="utf-8")
    await comp.index_engine.index_file(note)
    await comp.storage.defer_reindexes([note])
    note.unlink()

    watcher = _watcher(comp)
    await watcher.start()
    for _ in range(250):
        if await comp.storage.is_source_hidden(note):
            break
        await asyncio.sleep(0.02)
    await watcher.stop()
    assert await comp.storage.is_source_hidden(note)
    assert await _indexed(comp, note, "old-marker", timeout=0.1), "held, not deleted"


async def test_replay_asks_the_filesystem_nothing_about_a_path(stack, tmp_path, monkeypatch):
    """A row can name a path on a mount that no longer answers. Choosing the rows
    must not touch it, or a start would hang on the event loop."""
    comp, mem_dir = stack
    gone = tmp_path / "detached-mount" / "note.md"
    sibling = mem_dir.with_name(mem_dir.name + "-other") / "note.md"
    note = mem_dir / "sub" / "note.md"
    await comp.storage.defer_reindexes([gone, sibling, note])
    watcher = _watcher(comp)
    watcher._watch_root_ids = watcher_module._watch_root_identities([mem_dir])

    roots = watcher._present_root_prefixes()

    def refuse(*args, **kwargs):
        raise AssertionError("the replay looked at the filesystem")

    with monkeypatch.context() as blocked:
        for name in ("stat", "lstat", "readlink"):
            blocked.setattr(watcher_module.os, name, refuse)
        blocked.setattr(watcher_module, "is_under_any_root", refuse)
        await watcher._replay_deferred_edits(roots)
    assert watcher._queue.get_nowait() == note
    assert watcher._queue.empty()
    assert sorted(await _rows(comp)) == sorted([gone, sibling, note])


async def test_an_absent_root_keeps_its_rows(stack, tmp_path):
    comp, _ = stack
    absent = tmp_path.resolve() / "unmounted"
    comp.config.indexing.memory_dirs = [*comp.config.indexing.memory_dirs, absent]
    await comp.storage.defer_reindexes([absent / "note.md"])
    watcher = _watcher(comp)
    await watcher.start()
    await _replay_done(watcher)
    assert watcher._queue.empty() and not watcher._pending
    await watcher.stop()
    assert await _rows(comp) == [absent / "note.md"]


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege there")
async def test_dotdot_after_a_link_does_not_admit_the_directory_it_reads_like(stack, tmp_path):
    """``a/link/../vault`` is not ``a/vault``: a row there belongs to another watcher."""
    comp, _ = stack
    base = tmp_path.resolve()
    (base / "a").mkdir()
    (base / "b" / "c").mkdir(parents=True)
    (base / "b" / "vault").mkdir()
    (base / "a" / "link").symlink_to(base / "b" / "c", target_is_directory=True)
    comp.config.indexing.memory_dirs = [base / "a" / "link" / ".." / "vault"]
    other, own = base / "a" / "vault" / "note.md", base / "b" / "vault" / "note.md"
    await comp.storage.defer_reindexes([other, own])

    watcher = _watcher(comp)
    watcher._watch_root_ids = watcher_module._watch_root_identities(watcher._configured_roots())
    await watcher._replay_deferred_edits(watcher._present_root_prefixes())
    assert watcher._queue.get_nowait() == own
    assert watcher._queue.empty()


async def test_case_only_paths_settle_independently_after_restart(stack):
    """A successful replay must not clear the other spelling's retry token."""
    comp, mem_dir = stack
    upper, lower = mem_dir / "Vault" / "note.md", mem_dir / "vault" / "note.md"
    watcher = _watcher(comp)
    watcher._pending.add(str(upper))
    watcher._queue.put_nowait(lower)
    await watcher._record_unsettled()

    restarted = _watcher(comp)
    restarted._watch_root_ids = watcher_module._watch_root_identities([mem_dir])
    await restarted._replay_deferred_edits(restarted._present_root_prefixes())
    pending = {str(restarted._queue.get_nowait()) for _ in range(2)}
    assert pending == {str(upper), str(lower)}
    assert set(restarted._deferred_tokens) == pending
    original = restarted._deferred_tokens[str(lower)]
    success = IndexingStats(1, 1, 0, 1, 0, 0.0, current_files=1)

    async def index_file(path):
        if str(path) == str(lower):
            raise TimeoutError("sidecar held")
        return success

    with mock.patch.object(comp.index_engine, "index_file", side_effect=index_file):
        retry = await restarted._flush_batch(pending)
    assert retry == {str(lower)}
    [(path, token)] = await comp.storage.get_deferred_reindexes()
    assert str(path) == str(lower)
    assert token != original
    assert restarted._deferred_tokens == {str(lower): token}

    with mock.patch.object(comp.index_engine, "index_file", return_value=success):
        assert await restarted._flush_batch(retry) == set()
    assert await comp.storage.get_deferred_reindexes() == []
    assert restarted._deferred_tokens == {}


async def test_replay_does_not_wait_for_a_busy_writer(stack):
    """Nothing repeats a replay that gave up, so it must not depend on the writer."""
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    await comp.storage.defer_reindexes([note])
    watcher = _watcher(comp)
    watcher._watch_root_ids = watcher_module._watch_root_identities([mem_dir])
    owned, release = asyncio.Event(), asyncio.Event()

    async def own_the_writer() -> None:
        async with comp.storage.transaction():
            owned.set()
            await release.wait()

    owner = asyncio.create_task(own_the_writer())
    await asyncio.wait_for(owned.wait(), _WAIT_S)
    try:
        replay = watcher._replay_deferred_edits(watcher._present_root_prefixes())
        await asyncio.wait_for(replay, 2.0)
        assert watcher._queue.get_nowait() == note
    finally:
        release.set()
        await owner


async def test_a_name_sqlite_cannot_store_does_not_block_the_others(stack):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    undecodable = mem_dir / "bad-\udcff.md"
    token = await comp.storage.defer_reindexes([undecodable, note])
    assert await comp.storage.get_deferred_reindexes() == [(note, token)]
    await comp.storage.clear_deferred_reindexes([(undecodable, token), (note, token)])
    assert await comp.storage.get_deferred_reindexes() == []


async def test_replay_screens_uppercased_and_unicode_forms_without_stat(
    stack, tmp_path, monkeypatch
):
    """Offline candidate matching admits ``ı``/``I`` and NFC/NFD without touching disk (#4312)."""
    comp, _ = stack
    base = tmp_path.resolve()
    nfd_root = base / unicodedata.normalize("NFD", "café")
    upper_root = base / "I"
    md_root = base / "root.md"
    nfd_root.mkdir()
    upper_root.mkdir()
    md_root.mkdir()
    comp.config.indexing.memory_dirs = [nfd_root, upper_root, md_root]

    nfc_hit = base / unicodedata.normalize("NFC", "café") / "note.md"
    upper_hit = base / "ı" / "note.md"
    sibling = base / "I-other" / "note.md"
    exact_root_md = md_root
    token = await comp.storage.defer_reindexes([nfc_hit, upper_hit, sibling, exact_root_md])

    watcher = _watcher(comp)
    watcher._watch_root_ids = watcher_module._watch_root_identities(watcher._configured_roots())
    roots = watcher._present_root_prefixes()

    def refuse(*args, **kwargs):
        raise AssertionError("the replay looked at the filesystem")

    with monkeypatch.context() as blocked:
        blocked.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", False)
        for name in ("stat", "lstat", "readlink"):
            blocked.setattr(watcher_module.os, name, refuse)
        blocked.setattr(watcher_module, "is_under_any_root", refuse)
        await watcher._replay_deferred_edits(roots)

    queued: list[Path] = []
    while not watcher._queue.empty():
        queued.append(watcher._queue.get_nowait())
    assert len(queued) == 2
    assert {str(p) for p in queued} == {str(nfc_hit), str(upper_hit)}
    assert {str(k): v for k, v in watcher._deferred_tokens.items()} == {
        str(nfc_hit): token,
        str(upper_hit): token,
    }


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege there")
async def test_restart_replays_uppercased_root_spelling(stack, tmp_path):
    """A component pair related only by ``_uppercased`` (``I`` vs ``ı``) replays (#4312)."""
    comp, _ = stack
    base = tmp_path.resolve()
    root = base / "I"
    alias = base / "ı"
    root.mkdir()
    alias.symlink_to(root, target_is_directory=True)
    comp.config.indexing.memory_dirs = [root]

    real_note = root / "note.md"
    real_note.write_text("# Note\n\nupper-marker body\n", encoding="utf-8")
    deferred_path = alias / "note.md"
    token = await comp.storage.defer_reindexes([deferred_path])

    probe = _watcher(comp)
    probe._watch_root_ids = watcher_module._watch_root_identities(probe._configured_roots())
    await probe._replay_deferred_edits(probe._present_root_prefixes())
    assert {str(k): v for k, v in probe._deferred_tokens.items()} == {str(deferred_path): token}
    assert str(probe._queue.get_nowait()) == str(deferred_path)
    assert probe._queue.empty()

    assert await _restarted_index_settles(comp, real_note, "upper-marker")


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege there")
async def test_restart_replays_unicode_form_difference_when_folding_is_off(
    stack, tmp_path, monkeypatch
):
    """NFC vs NFD replays even when ``FOLDS_UNICODE_FORMS`` is False (#4312)."""
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", False)
    comp, _ = stack
    base = tmp_path.resolve()
    nfd = unicodedata.normalize("NFD", "café")
    nfc = unicodedata.normalize("NFC", "café")
    root = base / nfd
    alias = base / nfc
    root.mkdir()
    if not alias.exists():
        alias.symlink_to(root, target_is_directory=True)
    comp.config.indexing.memory_dirs = [root]

    note_on_disk = root / "note.md"
    note_on_disk.write_text("# Note\n\nunicode-marker body\n", encoding="utf-8")
    deferred_path = alias / "note.md"
    token = await comp.storage.defer_reindexes([deferred_path])

    probe = _watcher(comp)
    probe._watch_root_ids = watcher_module._watch_root_identities(probe._configured_roots())
    await probe._replay_deferred_edits(probe._present_root_prefixes())
    assert {str(k): v for k, v in probe._deferred_tokens.items()} == {str(deferred_path): token}
    assert str(probe._queue.get_nowait()) == str(deferred_path)
    assert probe._queue.empty()

    expected_source = Path(sqlite_helpers.norm_path(deferred_path))
    assert await _restarted_index_settles(comp, expected_source, "unicode-marker")
