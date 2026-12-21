"""Polling snapshots skip lock sidecars and unsupported files (#3833)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.utils.dirsnapshot import DirectorySnapshot

from memtomem.config import IndexingConfig
from memtomem.indexing import watcher as watcher_mod
from memtomem.indexing.watcher import FileWatcher, _FilteredPollingObserver


async def _wait_for_chunks(components, path: Path, text: str, *, timeout: float = 4.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        chunks = await components.storage.list_chunks_by_source(path)
        if any(text in chunk.content for chunk in chunks):
            return True
        await asyncio.sleep(0.02)
    return False


async def _wait_for_search_empty(components, query: str, *, timeout: float = 4.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await components.storage.bm25_search(query) == []:
            return True
        await asyncio.sleep(0.02)
    return False


def test_polling_observer_snapshot_skips_lock_sidecars_and_unsupported_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memories"
    sub = root / "sub"
    lock_named_dir = root / "sub.lock"
    sub.mkdir(parents=True)
    lock_named_dir.mkdir()

    expected_files = {
        root / "note.md",
        root / "UPPER.MD",
        root / ".hidden.md",
        root / "..md",
        sub / "nested.md",
        lock_named_dir / "inside.md",
    }
    skipped_files = {
        root / ".note.md.lock",
        root / "raw.jsonl",
        root / "note.md.tmp",
        root / "note.md.bak",
        root / "image.png",
        root / "noext",
        root / ".md",
        sub / ".nested.md.lock",
        sub / "other.log",
    }
    for path in expected_files | skipped_files:
        path.write_text("x", encoding="utf-8")

    # A looping symlink inside a watched directory must not abort the walk.
    loop_link = root / "loop"
    try:
        loop_link.symlink_to(loop_link)
    except (OSError, NotImplementedError):
        pass

    config = IndexingConfig(watcher_backend="polling", supported_extensions=frozenset({".md"}))
    observer = watcher_mod._create_observer(config)
    assert isinstance(observer, _FilteredPollingObserver)

    stat_calls: list[Path] = []

    def recording_stat(path: str) -> os.stat_result:
        stat_calls.append(Path(path))
        return os.stat(path)

    snap = DirectorySnapshot(
        str(root),
        recursive=True,
        stat=recording_stat,
        listdir=observer._listdir,
    )

    expected_paths = {root, sub, lock_named_dir, *expected_files}
    assert {Path(p) for p in snap.paths} == expected_paths
    assert set(stat_calls) == expected_paths
    assert not (set(stat_calls) & skipped_files)

    # The scheduled PollingEmitter itself uses the filtered snapshot.
    observer.schedule(FileSystemEventHandler(), str(root), recursive=True)
    (emitter,) = observer.emitters
    emitter_snap = emitter._take_snapshot()
    assert {Path(p) for p in emitter_snap.paths} == expected_paths


def test_filtered_polling_observer_excludes_sidecars_even_if_extensions_broadened(
    tmp_path: Path,
) -> None:
    root = tmp_path / "memories"
    root.mkdir()
    kept = root / "note.md"
    sidecar = root / ".note.md.lock"
    plain_lock = root / "plain.lock"
    kept.write_text("keep", encoding="utf-8")
    sidecar.write_text("", encoding="utf-8")
    plain_lock.write_text("", encoding="utf-8")

    config = IndexingConfig.model_construct(
        watcher_backend="polling",
        watcher_poll_interval_ms=100,
        supported_extensions=frozenset({".md", ".lock"}),
    )
    observer = watcher_mod._create_observer(config)
    assert isinstance(observer, _FilteredPollingObserver)

    snap = DirectorySnapshot(str(root), recursive=True, listdir=observer._listdir)
    assert {Path(p) for p in snap.paths} == {root, kept}


async def test_polling_watcher_indexes_file_renamed_from_unsupported_to_supported(
    bm25_only_components,
) -> None:
    comp, root = bm25_only_components
    config = comp.config.indexing
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 100
    config.startup_backfill = False

    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)
    await watcher.start()
    try:
        draft = root / "draft.tmp"
        draft.write_text("# Draft\n\nRename promotion body.\n", encoding="utf-8")
        # Let at least one polling snapshot observe draft.tmp while unsupported.
        await asyncio.sleep(0.25)
        assert await comp.storage.list_chunks_by_source(draft) == []

        promoted = root / "promoted.md"
        draft.rename(promoted)
        assert await _wait_for_chunks(comp, promoted, "Rename promotion body.")
    finally:
        await watcher.stop()


async def test_polling_watcher_hides_file_renamed_from_supported_to_unsupported(
    bm25_only_components,
) -> None:
    comp, root = bm25_only_components
    config = comp.config.indexing
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 100
    config.startup_backfill = False

    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)
    await watcher.start()
    try:
        active = root / "active.md"
        active.write_text("# Active\n\nDemotionunique body.\n", encoding="utf-8")
        assert await _wait_for_chunks(comp, active, "Demotionunique body.")
        assert await comp.storage.bm25_search("Demotionunique")

        active.rename(root / "active.md.bak")
        assert await _wait_for_search_empty(comp, "Demotionunique")
    finally:
        await watcher.stop()


async def test_polling_watcher_reconfigure_updates_filtered_extensions(
    bm25_only_components,
) -> None:
    comp, root = bm25_only_components
    config = comp.config.indexing
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 100
    config.startup_backfill = False
    config.supported_extensions = frozenset({".md"})

    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)
    await watcher.start()
    try:
        txt = root / "notes.txt"
        txt.write_text("# Plain\n\nReconfiguredtxt body.\n", encoding="utf-8")
        await asyncio.sleep(0.25)
        assert await comp.storage.list_chunks_by_source(txt) == []

        config.supported_extensions = frozenset({".md", ".txt"})
        await watcher.reconfigure(config)
        txt.write_text("# Plain\n\nReconfiguredtxt updated body.\n", encoding="utf-8")
        assert await _wait_for_chunks(comp, txt, "Reconfiguredtxt updated body.")
    finally:
        await watcher.stop()
