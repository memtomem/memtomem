"""Recover automatic indexing after a configured directory reappears (#2857)."""

from __future__ import annotations

import asyncio
import shutil
import threading
from pathlib import Path

import pytest
from watchdog.observers import Observer
from watchdog.observers.polling import PollingObserver

from memtomem.indexing import watcher as watcher_module
from memtomem.indexing.watcher import FileWatcher


async def _wait_for_index(
    components,
    path: Path,
    text: str,
    *,
    touch_until_indexed: bool = False,
    timeout: float = 4.0,
) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    next_touch = loop.time() + 0.25
    while loop.time() < deadline:
        chunks = await components.storage.list_chunks_by_source(path)
        if any(text in chunk.content for chunk in chunks):
            return True
        if touch_until_indexed and loop.time() >= next_touch:
            path.touch()
            next_touch = loop.time() + 0.25
        await asyncio.sleep(0.02)
    return False


async def _wait_for_emitter_to_stop(watcher: FileWatcher) -> None:
    assert watcher._observer is not None
    (emitter,) = watcher._observer.emitters
    async with asyncio.timeout(4.0):
        while emitter.is_alive():
            await asyncio.sleep(0.02)


@pytest.mark.parametrize("scenario", ["recreated", "missing-at-start", "reconfigured"])
async def test_automatically_recovers_and_scans_the_root(
    bm25_only_components, tmp_path, monkeypatch, scenario
):
    comp, root = bm25_only_components
    config = comp.config.indexing
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 100
    config.startup_backfill = False
    interval = 60 if scenario == "reconfigured" else 0.05
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_RECHECK_INTERVAL_S", interval, raising=False)
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)

    if scenario == "missing-at-start":
        root.rmdir()
    else:
        (root / "preexisting.md").write_text("# No startup backfill\n", encoding="utf-8")

    await watcher.start()
    try:
        if scenario != "missing-at-start":
            control = root / "control.md"
            control.write_text("# Control\n\nIndexed before the outage.\n", encoding="utf-8")
            assert await _wait_for_index(comp, control, "Indexed before the outage.")
            assert not await comp.storage.list_chunks_by_source(root / "preexisting.md")
            removed = tmp_path / "detached"
            assert root.resolve().parent == removed.resolve().parent == tmp_path.resolve()
            root.rename(removed)
            await _wait_for_emitter_to_stop(watcher)
            if scenario == "reconfigured":
                await watcher.reconfigure(config)

        # There is no await between recreation and the first write, so the
        # watcher cannot schedule the root before this file already exists.
        root.mkdir()
        offline = root / "offline.md"
        offline.write_text("# Offline\n\nCreated before watch recovery.\n", encoding="utf-8")
        if scenario == "reconfigured":
            await watcher.reconfigure(config)
        assert await _wait_for_index(comp, offline, "Created before watch recovery.")

        assert watcher._observer is not None
        (emitter,) = watcher._observer.emitters
        assert emitter.is_alive()
        live = root / "live.md"
        live.write_text("# Live\n\nCreated after watch recovery.\n", encoding="utf-8")
        assert await _wait_for_index(comp, live, "Created after watch recovery.")
    finally:
        await watcher.stop()


@pytest.mark.parametrize("backend", ["polling", "native"])
async def test_recovers_a_deleted_root_when_its_identity_is_reused(
    bm25_only_components, tmp_path, monkeypatch, backend
):
    if backend == "native" and Observer is PollingObserver:
        pytest.skip("watchdog has no native observer on this platform")

    native = backend == "native"
    native_wait = 20.0 if native else 4.0
    comp, root = bm25_only_components
    root = root.resolve()
    assert root.parent == tmp_path.resolve()
    config = comp.config.indexing
    config.watcher_backend = backend
    config.watcher_poll_interval_ms = 100
    config.startup_backfill = False
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_RECHECK_INTERVAL_S", 0.05)

    # Model a filesystem reusing the deleted directory's inode. Keep probing
    # the actual path, so the watcher still sees the root disappear.
    identify = watcher_module._watch_root_identity
    original_identity = identify(root)
    assert original_identity is not None

    def reuse_identity(path: Path) -> tuple[int, int] | None:
        identity = identify(path)
        return original_identity if path == root and identity is not None else identity

    monkeypatch.setattr(watcher_module, "_watch_root_identity", reuse_identity)
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)
    catch_up_finished = asyncio.Event()
    rescan = watcher._rescan_root

    async def record_catch_up(path: Path, drops: int, replayed: int) -> str | None:
        result = await rescan(path, drops, replayed)
        if path == root and drops == 0 and result is None:
            catch_up_finished.set()
        return result

    monkeypatch.setattr(watcher, "_rescan_root", record_catch_up)
    await watcher.start()
    try:
        observer = watcher._observer
        assert isinstance(observer, PollingObserver if backend == "polling" else Observer)
        (old_emitter,) = observer.emitters
        control = root / "control.md"
        control.write_text("# Control\n\nIndexed before deletion.\n", encoding="utf-8")
        # A native reader can report that its thread started before its OS
        # subscription is armed, and may never deliver changes made in the first
        # seconds after it starts (#3979). Retry real changes, for longer when native.
        assert await _wait_for_index(
            comp,
            control,
            "Indexed before deletion.",
            touch_until_indexed=native,
            timeout=native_wait,
        )

        shutil.rmtree(root)
        await _wait_for_emitter_to_stop(watcher)
        root.mkdir()
        offline = root / "offline.md"
        offline.write_text("# Offline\n\nCreated before watch recovery.\n", encoding="utf-8")

        # Some native backends replay earlier events, so also observe the
        # actual catch-up scan rather than inferring it from the index alone.
        async with asyncio.timeout(4.0):
            await catch_up_finished.wait()
        assert await _wait_for_index(comp, offline, "Created before watch recovery.")
        assert watcher._observer is observer
        (replacement,) = observer.emitters
        assert replacement is not old_emitter
        assert replacement.is_alive()

        live = root / "live.md"
        live.write_text("# Live\n\nCreated after watch recovery.\n", encoding="utf-8")
        assert await _wait_for_index(
            comp,
            live,
            "Created after watch recovery.",
            touch_until_indexed=native,
            timeout=native_wait,
        )
    finally:
        await watcher.stop()


async def test_replaces_a_live_emitter_for_a_recreated_root(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, root = bm25_only_components
    config = comp.config.indexing
    config.watcher_backend = "polling"
    # The existing emitter won't take another snapshot before recovery.
    config.watcher_poll_interval_ms = 15_000
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_RECHECK_INTERVAL_S", 0.05, raising=False)
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)

    await watcher.start()
    try:
        assert watcher._observer is not None
        (old_emitter,) = watcher._observer.emitters
        removed = tmp_path / "detached"
        assert root.resolve().parent == removed.resolve().parent == tmp_path.resolve()
        root.rename(removed)
        root.mkdir()
        offline = root / "offline.md"
        offline.write_text("# Replaced without a missing poll\n", encoding="utf-8")
        assert old_emitter.is_alive()
        assert await _wait_for_index(comp, offline, "Replaced without a missing poll")

        (emitter,) = watcher._observer.emitters
        assert emitter is not old_emitter
        assert emitter.is_alive()
        assert not old_emitter.is_alive()
        recovery_task = watcher._watch_root_task
        assert recovery_task is not None
    finally:
        await watcher.stop()

    assert recovery_task.done()
    assert watcher._watch_root_task is None


async def test_retries_when_unschedule_fails_after_removing_the_emitter(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, root = bm25_only_components
    config = comp.config.indexing
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 15_000
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_RECHECK_INTERVAL_S", 0.05)
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)

    await watcher.start()
    try:
        assert watcher._observer is not None
        (old_emitter,) = watcher._observer.emitters
        stop_attempted = False

        def fail_stop() -> None:
            nonlocal stop_attempted
            stop_attempted = True
            # watchdog has already removed the emitter from its registry.
            raise OSError("watch teardown failed after removal")

        monkeypatch.setattr(old_emitter, "on_thread_stop", fail_stop)
        removed = tmp_path / "detached"
        assert root.resolve().parent == removed.resolve().parent == tmp_path.resolve()
        root.rename(removed)
        root.mkdir()
        offline = root / "offline.md"
        offline.write_text("# Note after failed teardown\n", encoding="utf-8")
        assert await _wait_for_index(comp, offline, "Note after failed teardown")
        assert stop_attempted
        (current_emitter,) = watcher._observer.emitters
        assert current_emitter is not old_emitter
        assert current_emitter.is_alive()
    finally:
        await watcher.stop()


async def test_a_stalled_root_probe_does_not_block_another_roots_recovery(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, root = bm25_only_components
    blocked = tmp_path / "blocked"
    config = comp.config.indexing
    config.memory_dirs = [blocked, root]
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 100
    root.rmdir()
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_RECHECK_INTERVAL_S", 0.05)
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_PROBE_TIMEOUT_S", 0.1)
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)
    entered = threading.Event()
    release = threading.Event()
    stat = Path.stat

    def block_stat(path, *args, **kwargs):
        if path == blocked and threading.current_thread().name == "memtomem-watch-root-probe":
            entered.set()
            release.wait(timeout=10)
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", block_stat)

    await watcher.start()
    try:
        async with asyncio.timeout(4.0):
            while not entered.is_set():
                await asyncio.sleep(0.02)
        root.mkdir()
        offline = root / "offline.md"
        offline.write_text("# Independent root recovered\n", encoding="utf-8")
        assert await _wait_for_index(comp, offline, "Independent root recovered")
    finally:
        release.set()
        await watcher.stop()


async def test_reconfigure_during_probe_does_not_restore_a_removed_root(
    bm25_only_components, monkeypatch
):
    comp, root = bm25_only_components
    config = comp.config.indexing
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 100
    root.rmdir()
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_RECHECK_INTERVAL_S", 0.05)
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)
    entered = threading.Event()
    release = threading.Event()
    stat = Path.stat
    probe = watcher._probe_watch_root
    received = asyncio.Event()

    def hold_stat(path, *args, **kwargs):
        result = stat(path, *args, **kwargs)
        if path == root and threading.current_thread().name == "memtomem-watch-root-probe":
            entered.set()
            release.wait(timeout=10)
        return result

    async def record_probe(path):
        result = await probe(path)
        received.set()
        return result

    monkeypatch.setattr(Path, "stat", hold_stat)
    monkeypatch.setattr(watcher, "_probe_watch_root", record_probe)

    await watcher.start()
    try:
        root.mkdir()
        note = root / "removed.md"
        note.write_text("# No longer configured\n", encoding="utf-8")
        async with asyncio.timeout(4.0):
            while not entered.is_set():
                await asyncio.sleep(0.02)

        without_root = config.model_copy(update={"memory_dirs": []})
        await asyncio.wait_for(watcher.reconfigure(without_root), timeout=1.0)
        release.set()
        await asyncio.wait_for(received.wait(), timeout=1.0)
        assert str(root) not in watcher._watches
        assert str(root) not in watcher._rescan_due
    finally:
        release.set()
        await watcher.stop()

    assert not await comp.storage.list_chunks_by_source(note)
