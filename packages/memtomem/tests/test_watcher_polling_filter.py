"""Polling snapshots skip lock sidecars and unsupported files (#3833)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from watchdog.events import FileSystemEventHandler

from memtomem.config import IndexingConfig
from memtomem.indexing import watcher as watcher_mod
from memtomem.indexing.watcher import FileWatcher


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


def _scheduled_emitter(observer, root: Path):
    observer.schedule(FileSystemEventHandler(), str(root), recursive=True)
    (emitter,) = observer.emitters
    return emitter


def _snapshot_paths(observer, root: Path) -> set[Path]:
    """Paths in the snapshot the observer's own scheduled emitter takes."""
    emitter = _scheduled_emitter(observer, root)
    return {Path(p) for p in emitter._take_snapshot().paths}


def _admitted(name: str, supported: set[str]) -> bool:
    # The handler's rule, evaluated by the running interpreter: Path.suffix
    # semantics differ across Python versions (``..md`` on 3.14).
    is_sidecar = name.startswith(".") and name.endswith(".lock")
    return not is_sidecar and Path(name).suffix.lower() in supported


def test_polling_observer_snapshot_skips_lock_sidecars_and_unsupported_files(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "memories"
    sub = root / "sub"
    lock_named_dir = root / "sub.lock"
    sub.mkdir(parents=True)
    lock_named_dir.mkdir()

    files = [
        root / name
        for name in (
            "note.md",
            "UPPER.MD",
            ".hidden.md",
            "..md",
            "a..md",
            ".note.md.lock",
            "raw.jsonl",
            "note.md.tmp",
            "note.md.bak",
            "image.png",
            "noext",
            ".md",
            "trailing.",
        )
    ] + [
        sub / "nested.md",
        sub / ".nested.md.lock",
        sub / "other.log",
        lock_named_dir / "inside.md",
    ]
    for path in files:
        path.write_text("x", encoding="utf-8")
    expected_files = {path for path in files if _admitted(path.name, {".md"})}
    skipped_files = set(files) - expected_files
    assert {root / "note.md", sub / "nested.md", lock_named_dir / "inside.md"} <= expected_files
    assert {root / ".note.md.lock", root / "raw.jsonl", sub / "other.log"} <= skipped_files

    # A looping symlink inside a watched directory must not abort the walk.
    loop_link = root / "loop"
    try:
        loop_link.symlink_to(loop_link)
    except (OSError, NotImplementedError):
        pass

    stat_calls: list[Path] = []
    real_stat = os.stat

    def recording_stat(path, *args, **kwargs):
        stat_calls.append(Path(path))
        return real_stat(path, *args, **kwargs)

    config = IndexingConfig(watcher_backend="polling", supported_extensions=frozenset({".md"}))
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", recording_stat)
        observer = watcher_mod._create_observer(config)
        paths = _snapshot_paths(observer, root)

    expected_paths = {root, sub, lock_named_dir, *expected_files}
    assert paths == expected_paths
    # Skipped files are never stat'ed, which is the point of filtering in listdir.
    assert not (set(stat_calls) & skipped_files)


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
    assert _snapshot_paths(observer, root) == {root, kept}


def _bump_mtime(path: Path) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))


def _poll(emitter, observer) -> set[tuple[str, str]]:
    emitter.queue_events(0)
    events = set()
    while not observer.event_queue.empty():
        event, _watch = observer.event_queue.get_nowait()
        if not event.is_directory:
            events.add((event.event_type, Path(event.src_path).name))
    return events


def test_changing_extensions_rebases_snapshot_without_synthetic_events(tmp_path: Path) -> None:
    root = tmp_path / "memories"
    root.mkdir()
    edited = root / "edited.md"
    gone = root / "gone.md"
    untouched = root / "untouched.txt"
    for path in (edited, gone, untouched):
        path.write_text("x", encoding="utf-8")

    config = IndexingConfig(watcher_backend="polling", supported_extensions=frozenset({".md"}))
    observer = watcher_mod._create_observer(config)
    emitter = _scheduled_emitter(observer, root)
    emitter.on_thread_start()  # the baseline snapshot a started emitter takes

    # Changes the narrower filter already covers, made before the reconfigure,
    # must still be reported by the next poll.
    edited.write_text("edited", encoding="utf-8")
    _bump_mtime(edited)
    gone.unlink()
    (root / "fresh.md").write_text("x", encoding="utf-8")

    observer.set_supported_extensions(frozenset({".md", ".txt"}))
    assert _poll(emitter, observer) == {
        ("modified", "edited.md"),
        ("deleted", "gone.md"),
        ("created", "fresh.md"),
    }

    # A newly admitted file is reported once it changes, not before.
    assert _poll(emitter, observer) == set()
    untouched.write_text("now edited", encoding="utf-8")
    _bump_mtime(untouched)
    assert _poll(emitter, observer) == {("modified", "untouched.txt")}
    created_after = root / "created_after.txt"
    created_after.write_text("x", encoding="utf-8")
    assert _poll(emitter, observer) == {("created", "created_after.txt")}

    # Retiring the extension reports no deletions for the files it covered.
    observer.set_supported_extensions(frozenset({".md"}))
    assert _poll(emitter, observer) == set()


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
        # Admitting .txt must not index the untouched file on the next polls.
        await asyncio.sleep(0.35)
        assert await comp.storage.list_chunks_by_source(txt) == []

        txt.write_text("# Plain\n\nReconfiguredtxt updated body.\n", encoding="utf-8")
        assert await _wait_for_chunks(comp, txt, "Reconfiguredtxt updated body.")
    finally:
        await watcher.stop()
