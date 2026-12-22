"""Polling snapshots skip lock sidecars and never-indexed files (#3833)."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from watchdog.events import FileSystemEventHandler

from memtomem.chunking.code_languages import NEVER_INDEX_EXTENSIONS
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


def _snapshot_paths(observer, root: Path) -> set[Path]:
    """Paths in the snapshot the observer's own scheduled emitter takes."""
    observer.schedule(FileSystemEventHandler(), str(root), recursive=True)
    (emitter,) = observer.emitters
    return {Path(p) for p in emitter._take_snapshot().paths}


def _kept(name: str) -> bool:
    # Evaluated by the running interpreter: Path.suffix semantics differ across
    # Python versions (``..md`` on 3.14), and the handler uses Path.suffix.
    return Path(name).suffix.lower() not in NEVER_INDEX_EXTENSIONS


def test_polling_observer_snapshot_skips_lock_sidecars_and_never_indexed_files(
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
            "plain.lock",
            "raw.jsonl",
            "note.md.tmp",
            "note.md.bak",
            "OTHER.MD.BAK",
            "image.png",
            "noext",
            ".md",
        )
    ] + [
        sub / "nested.md",
        sub / ".nested.md.lock",
        sub / "other.log",
        lock_named_dir / "inside.md",
    ]
    if sys.platform != "win32":
        # Windows strips a trailing period when it creates the file.
        files.append(root / "trailing.")
    for path in files:
        path.write_text("x", encoding="utf-8")
    expected_files = {path for path in files if _kept(path.name)}
    skipped_files = set(files) - expected_files
    # Files no current config supports stay in the snapshot: the filter does not
    # follow supported_extensions.
    assert {root / "note.md", root / "image.png", root / "raw.jsonl", sub / "other.log"} <= (
        expected_files
    )
    assert {
        root / ".note.md.lock",
        root / "plain.lock",
        root / "note.md.tmp",
        root / "OTHER.MD.BAK",
        sub / ".nested.md.lock",
    } <= skipped_files

    # A looping symlink with a skipped suffix must reach and survive the
    # filter's own OSError handler without aborting the walk.
    loop_link = root / "loop.lock"
    loop_created = False
    try:
        loop_link.symlink_to(loop_link)
        loop_created = True
    except (OSError, NotImplementedError):
        pass

    stat_calls: list[Path] = []
    real_stat = os.stat

    def recording_stat(path, *args, **kwargs):
        stat_calls.append(Path(path))
        return real_stat(path, *args, **kwargs)

    is_dir_calls: list[Path] = []
    real_scandir = os.scandir

    class _RecordingEntry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self._entry = entry
            self.name = entry.name
            self.path = entry.path

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            is_dir_calls.append(Path(self._entry.path))
            return self._entry.is_dir(follow_symlinks=follow_symlinks)

        def __getattr__(self, attr: str):
            return getattr(self._entry, attr)

    class _RecordingScandir:
        def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
            self._cm = real_scandir(path)

        def __enter__(self):
            it = self._cm.__enter__()
            return (_RecordingEntry(entry) for entry in it)

        def __exit__(self, exc_type, exc, tb):
            return self._cm.__exit__(exc_type, exc, tb)

    config = IndexingConfig(watcher_backend="polling", supported_extensions=frozenset({".md"}))
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", recording_stat)
        patch.setattr(os, "scandir", _RecordingScandir)
        observer = watcher_mod._create_observer(config)
        paths = _snapshot_paths(observer, root)

    assert paths == {root, sub, lock_named_dir, *expected_files}
    # The recording stat is the one the snapshot used, so its silence about the
    # skipped files below is evidence and not a recorder that never ran.
    assert {root, sub, lock_named_dir, root / "note.md", root / "image.png"} <= set(stat_calls)
    # Skipped files are never stat'ed, which is the point of filtering in listdir.
    assert not (set(stat_calls) & skipped_files)
    # is_dir() is queried only for entries whose suffix is never indexed.
    expected_is_dir = {lock_named_dir, *skipped_files}
    if loop_created:
        expected_is_dir.add(loop_link)
    assert set(is_dir_calls) == expected_is_dir
    assert not (set(is_dir_calls) & {sub, *expected_files})


def test_polling_snapshot_filter_ignores_configured_extensions(tmp_path: Path) -> None:
    root = tmp_path / "memories"
    root.mkdir()
    kept = {root / "note.md", root / "notes.txt"}
    for path in (*kept, root / ".note.md.lock", root / "plain.lock", root / "draft.tmp"):
        path.write_text("x", encoding="utf-8")

    for extensions in ({".md"}, {".md", ".txt", ".lock", ".tmp"}):
        config = IndexingConfig.model_construct(
            watcher_backend="polling",
            watcher_poll_interval_ms=100,
            supported_extensions=frozenset(extensions),
        )
        observer = watcher_mod._create_observer(config)
        assert _snapshot_paths(observer, root) == {root, *kept}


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


async def test_polling_watcher_added_extension_indexes_untouched_file_only_once_edited(
    bm25_only_components,
) -> None:
    comp, root = bm25_only_components
    config = comp.config.indexing
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 100
    config.startup_backfill = False
    config.supported_extensions = frozenset({".md"})

    txt = root / "notes.txt"
    txt.write_text("# Plain\n\nReconfiguredtxt body.\n", encoding="utf-8")
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)
    await watcher.start()
    try:
        config.supported_extensions = frozenset({".md", ".txt"})
        await watcher.reconfigure(config)
        # Two edits made after the reconfigure, each indexed in turn, prove the
        # polls that followed it ran and their events were processed. Admitting
        # .txt must not have indexed the untouched file in them.
        for n in (1, 2):
            sentinel = root / f"sentinel{n}.md"
            sentinel.write_text(f"# Sentinel\n\nSentinelpoll{n} body.\n", encoding="utf-8")
            assert await _wait_for_chunks(comp, sentinel, f"Sentinelpoll{n} body.")
        assert await comp.storage.list_chunks_by_source(txt) == []

        txt.write_text("# Plain\n\nReconfiguredtxt updated body.\n", encoding="utf-8")
        assert await _wait_for_chunks(comp, txt, "Reconfiguredtxt updated body.")
    finally:
        await watcher.stop()
