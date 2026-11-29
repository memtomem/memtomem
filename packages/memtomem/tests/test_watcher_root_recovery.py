"""Recover automatic indexing after a configured directory reappears (#2857)."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest

from memtomem.indexing import watcher as watcher_module
from memtomem.indexing.watcher import FileWatcher


async def _wait_for_index(components, path: Path, text: str) -> bool:
    deadline = asyncio.get_running_loop().time() + 4.0
    while asyncio.get_running_loop().time() < deadline:
        chunks = await components.storage.list_chunks_by_source(path)
        if any(text in chunk.content for chunk in chunks):
            return True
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
        assert root not in watcher._watches
        assert root not in watcher._rescan_due
    finally:
        release.set()
        await watcher.stop()

    assert not await comp.storage.list_chunks_by_source(note)
