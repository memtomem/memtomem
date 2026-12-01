"""A ``FileWatcher`` stopped on one event loop and started on another (#3552).

The held recheck's wakeup event and the lifecycle lock used to be created once,
in ``__init__``, and an asyncio primitive binds to the first loop that waits on
it. On the next loop the held recheck died on its first wait, and a contended
lifecycle call raised. Each test here drives the public ``start`` / ``stop`` /
``reconfigure`` over a stub storage and a real observer on ``tmp_path``, each
loop its own ``asyncio.run``. The start-time relink check, whose thread can
outlive the loop that started it, must wake the recheck running now.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from memtomem.config import IndexingConfig
from memtomem.indexing import watcher as watcher_mod
from memtomem.indexing.watcher import FileWatcher
from memtomem.storage import orphan_detect

_FAILED = "Held-source recheck failed"


class _Store:
    """The calls the held recheck and the pending replay make, without real storage."""

    def __init__(self) -> None:
        self.held: list[Path] = []
        self.fetches = 0
        self.fail_next = False
        # Set per loop by a test that keeps ``stop`` inside the lifecycle lock.
        self.gate: asyncio.Event | None = None
        self.parked = False

    async def get_held_sources(self) -> list[Path]:
        self.fetches += 1
        if self.fail_next:
            self.fail_next = False
            raise OSError("transient read failure")
        gate = self.gate
        if gate is not None:
            self.parked = True
            try:
                await gate.wait()
            except asyncio.CancelledError:
                # Hold ``stop`` in its gather of the cancelled tasks until the
                # test lets it go.
                await gate.wait()
                raise
        return list(self.held)

    async def get_pending_source_checks(self) -> list[Path]:
        return []

    async def is_source_held(self, path: Path) -> bool:
        return True


def _watcher(tmp_path: Path) -> tuple[FileWatcher, _Store]:
    store = _Store()
    engine = SimpleNamespace(_storage=store)
    return FileWatcher(engine, IndexingConfig(memory_dirs=[tmp_path])), store


async def _until(condition, timeout: float = 5.0) -> bool:
    """Poll ``condition``; the timeout only guards against a hang."""
    for _ in range(int(timeout / 0.01)):
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


async def _parked_on_wakeup(watcher: FileWatcher) -> None:
    """Wait until the held recheck waits on the wakeup event, or fail with why it ended.

    ``_waiters`` is read only as a synchronisation witness: a waiter there means
    the recheck has bound the event to this loop.
    """
    task = watcher._held_recheck_task
    assert task is not None
    assert await _until(lambda: task.done() or bool(watcher._recheck_wakeup._waiters))
    if task.done():
        raise AssertionError(f"held recheck ended: {task.exception()!r}")


def test_the_held_recheck_survives_a_second_event_loop(tmp_path, caplog):
    watcher, store = _watcher(tmp_path)

    async def loop_a() -> None:
        await watcher.start()
        try:
            await _parked_on_wakeup(watcher)
        finally:
            await watcher.stop()

    async def loop_b() -> None:
        await watcher.start()
        try:
            await _parked_on_wakeup(watcher)
            before = store.fetches
            store.held = [tmp_path / "gone.md"]
            await watcher.reconfigure(watcher._config)
            # Woken, not left to the five-minute interval.
            assert await _until(lambda: store.fetches > before)
            assert watcher._held_recheck_task is not None
            assert not watcher._held_recheck_task.done()
        finally:
            await watcher.stop()

    asyncio.run(loop_a())
    asyncio.run(loop_b())
    assert _FAILED not in caplog.text


def test_a_wake_made_while_stopped_survives_into_a_start_on_another_loop(tmp_path):
    """A stopped-time ``reconfigure`` still cuts short the retry after a failed first
    fetch, though the next start gives its loop a new event."""
    watcher, store = _watcher(tmp_path)
    before: list[int] = []

    async def loop_a() -> None:
        await watcher.start()
        try:
            await _parked_on_wakeup(watcher)
        finally:
            await watcher.stop()
        await watcher.reconfigure(watcher._config)  # No observer: only signals.

    async def loop_b() -> None:
        store.fail_next = True
        before.append(store.fetches)
        await watcher.start()
        try:
            # The failed fetch, then a retry at once rather than after the interval.
            assert await _until(lambda: store.fetches >= before[0] + 2)
        finally:
            await watcher.stop()

    asyncio.run(loop_a())
    asyncio.run(loop_b())


def test_a_wake_queued_across_a_same_loop_restart_reaches_the_new_recheck(tmp_path):
    """A wake a relink thread queued before ``stop`` runs only after the next ``start``:
    on the same loop it must still reach the recheck that ``start`` began."""
    watcher, store = _watcher(tmp_path)

    async def main() -> None:
        await watcher.start()
        try:
            await _parked_on_wakeup(watcher)
        finally:
            await watcher.stop()
        # What the relink thread's ``call_soon_threadsafe`` does: queued now, run
        # once ``start`` has yielded.
        asyncio.get_running_loop().call_soon(watcher._recheck_wakeup.set)
        store.fail_next = True
        before = store.fetches
        await watcher.start()
        try:
            assert await _until(lambda: store.fetches >= before + 2)
        finally:
            await watcher.stop()

    asyncio.run(main())


def test_the_lifecycle_lock_can_be_contended_on_two_event_loops(tmp_path):
    watcher, store = _watcher(tmp_path)

    async def contend() -> None:
        gate = store.gate = asyncio.Event()
        store.parked = False
        tasks: list[asyncio.Task[None]] = []
        await watcher.start()
        try:
            assert await _until(lambda: store.parked)
            tasks.append(asyncio.create_task(watcher.stop()))
            await asyncio.sleep(0.05)
            assert not tasks[0].done()
            tasks.append(asyncio.create_task(watcher.reconfigure(watcher._config)))
            await asyncio.sleep(0.05)
            # Queued on the lock that ``stop`` holds.
            assert not tasks[1].done()
        finally:
            gate.set()
            # Drained whatever happened above, so no task is cancelled midway by
            # the loop's shutdown and no exception goes unretrieved; then
            # stopped, in case the stop task was never created.
            outcomes = await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout=10
            )
            store.gate = None
            await watcher.stop()
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome

    asyncio.run(contend())
    asyncio.run(contend())


def test_a_lifecycle_call_on_another_loop_is_refused_while_the_first_is_open(tmp_path):
    watcher, _ = _watcher(tmp_path)

    async def cycle() -> None:
        await watcher.start()
        await watcher.stop()

    first = asyncio.new_event_loop()
    try:
        first.run_until_complete(cycle())

        async def elsewhere() -> None:
            await asyncio.wait_for(watcher.reconfigure(watcher._config), timeout=5)

        with pytest.raises(RuntimeError, match="close the event loop it last ran on"):
            asyncio.run(elsewhere())
    finally:
        first.close()
    # Once the first loop is closed the watcher moves over.
    asyncio.run(cycle())


class _RelinkStore:
    """The two calls the start-time relink check makes; the journal write waits on ``gate``."""

    def __init__(self, key: Path) -> None:
        self.keys = {key}
        self.journaled: list[Path] = []
        self.gate = threading.Event()

    async def get_orphan_candidate_source_files(self) -> set[Path]:
        return self.keys

    def queue_source_check_sync(self, key: Path) -> bool:
        self.gate.wait(10)
        self.journaled.append(key)
        return True


@pytest.fixture
def stalled_check(tmp_path, monkeypatch):
    """A watcher whose first relink check journals one key once ``store.gate`` opens and
    then blocks until ``release``; later checks find nothing. Teardown joins the check."""
    monkeypatch.setattr(watcher_mod, "_RELINK_WAIT_POLL_S", 0.02)
    key = tmp_path / "a.md"
    release = threading.Event()
    scans: list[int] = []

    def scan(keys):
        scans.append(len(scans))
        if len(scans) == 1:
            yield key
            release.wait(10)

    monkeypatch.setattr(orphan_detect, "iter_relinked_leaf_keys", scan)
    store = _RelinkStore(key)
    watcher = FileWatcher(SimpleNamespace(_storage=store), IndexingConfig(memory_dirs=[tmp_path]))
    threads: list[threading.Thread] = []
    try:
        yield watcher, store, key, release, threads
    finally:
        store.gate.set()
        release.set()
        for thread in threads:
            thread.join(10)
        assert not [thread for thread in threads if thread.is_alive()]


async def _first_check_started(watcher: FileWatcher, threads: list[threading.Thread]) -> None:
    assert await _until(lambda: watcher._relink_scan_thread is not None)
    threads.append(watcher._relink_scan_thread)


def test_a_stalled_check_wakes_the_recheck_of_a_same_loop_restart(stalled_check):
    """A check that journals a key after a same-loop restart, and then stalls, wakes the
    recheck now running at once, not only once the check ends."""
    watcher, store, key, release, threads = stalled_check

    async def main() -> None:
        await watcher.start()
        try:
            await _first_check_started(watcher, threads)
        finally:
            await watcher.stop()
        await watcher.start()
        try:
            wakeup = watcher._recheck_wakeup
            wakeup.clear()
            store.gate.set()  # The stalled check journals its key now, then blocks.
            assert await _until(lambda: store.journaled == [key])
            assert await _until(wakeup.is_set)
            assert threads[0].is_alive()
        finally:
            release.set()
            await watcher.stop()

    asyncio.run(main())


def test_a_check_outliving_its_event_loop_wakes_the_recheck_on_the_next(stalled_check):
    """A check started on a loop that has since closed delivers its wake to the recheck
    now running, on that recheck's loop."""
    watcher, store, key, release, threads = stalled_check

    async def first_loop() -> None:
        await watcher.start()
        try:
            await _first_check_started(watcher, threads)
        finally:
            await watcher.stop()

    async def second_loop() -> None:
        await watcher.start()
        try:
            wakeup = watcher._recheck_wakeup
            wakeup.clear()
            store.gate.set()
            assert await _until(lambda: store.journaled == [key])
            assert await _until(wakeup.is_set)
        finally:
            release.set()
            await watcher.stop()

    asyncio.run(first_loop())
    asyncio.run(second_loop())
