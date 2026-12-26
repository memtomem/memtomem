"""The watcher retries an edit whose pass reports ``retryable_errors`` (#4218).

``index_file`` does not raise on a retryable embedding failure: it returns it
in ``stats.retryable_errors`` with nothing written. The watcher used to log
such a pass as ``Auto-reindexed`` and drop it, so the edit stayed out of the
index, and out of the ``deferred_reindexes`` rows (#4047), until the file
changed again. The pass is now retried, up to ``_BACKFILL_MAX_ATTEMPTS``
passes per path, and a path still failing keeps its row for the next start.

The store and engine are real; only the embedder (or the summary refresh) is
replaced, and the observer is a fake so no native event can do the recovery.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest
from watchdog.events import FileModifiedEvent

from memtomem.errors import RetryableEmbeddingError, RetryableError
from memtomem.indexing import summarizer as summarizer_module
from memtomem.indexing import watcher as watcher_module
from memtomem.indexing.watcher import _BACKFILL_MAX_ATTEMPTS, FileWatcher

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
    """A real store and engine whose watchers see only the events a test fires.

    The retry backoff's jitter factor is shrunk so a live watcher retries in
    milliseconds; the backoff schedule itself is the production one.
    """
    monkeypatch.setattr(watcher_module, "_create_observer", lambda _config: _QuietObserver())
    monkeypatch.setattr(watcher_module, "random", SimpleNamespace(uniform=lambda a, b: 0.01))
    comp, mem_dir = bm25_only_components
    assert comp.config.indexing.startup_backfill is False
    return comp, mem_dir.resolve()


class _Embedder:
    """Stands in for the engine's embedder; fails the first ``failures`` calls.

    The fixture's own embedder has dimension 0, which skips embedding, so the
    stand-in has the store's dimension and returns vectors once it recovers.
    """

    dimension = 1024
    model_name = "m"

    def __init__(self, failures: int, exc: Exception) -> None:
        self.failures = failures
        self._exc = exc
        self.calls = 0

    async def embed_texts(self, texts, **_kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self._exc
        return [[0.1] * self.dimension for _ in texts]


def _failing_embedder(comp, monkeypatch, failures: int = 10**6, exc: Exception | None = None):
    embedder = _Embedder(failures, exc or RetryableEmbeddingError("embedding service unavailable"))
    monkeypatch.setattr(comp.index_engine, "_embedder", embedder)
    return embedder


def _watcher(comp) -> FileWatcher:
    return FileWatcher(comp.index_engine, comp.config.indexing, debounce_ms=20)


def _write(path: Path, marker: str) -> None:
    path.write_text(f"# Note\n\n{marker} body\n", encoding="utf-8")


def _edit(watcher: FileWatcher, path: Path, marker: str) -> None:
    """Write *path* and deliver the event a live observer would."""
    _write(path, marker)
    assert watcher._handler is not None
    watcher._handler.on_modified(FileModifiedEvent(str(path)))


async def _until(predicate, timeout: float = _WAIT_S) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.01)
    return False


async def _has(comp, path: Path, marker: str) -> bool:
    chunks = await comp.storage.list_chunks_by_source(path)
    return any(marker in c.content for c in chunks)


async def _rows(comp) -> list[Path]:
    return [path for path, _ in await comp.storage.get_deferred_reindexes()]


async def test_reindex_returns_the_path_after_a_retryable_embedding_failure(stack, monkeypatch):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    _write(note, "new-marker")
    embedder = _failing_embedder(comp, monkeypatch)
    watcher = _watcher(comp)
    current: set[str] = set()

    assert await watcher._reindex(note, current) == note
    assert embedder.calls == 1
    assert current == set()
    assert await comp.storage.list_chunks_by_source(note) == []


async def test_a_non_retryable_embedding_failure_is_not_retried(stack, monkeypatch):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    _write(note, "new-marker")
    embedder = _failing_embedder(comp, monkeypatch, exc=ValueError("bad input"))

    assert await _watcher(comp)._reindex(note, set()) is None
    assert embedder.calls == 1


async def test_an_edit_whose_embedding_failed_is_indexed_after_a_restart(stack, monkeypatch):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    watcher = _watcher(comp)
    embedder = _failing_embedder(comp, monkeypatch)
    await watcher.start()
    try:
        _edit(watcher, note, "new-marker")

        async def recorded() -> bool:
            return await _rows(comp) == [note]

        assert await _until(recorded), "never recorded for a retry"
    finally:
        await watcher.stop()
    assert embedder.calls >= 1
    assert not await _has(comp, note, "new-marker")

    embedder.failures = 0

    restarted = _watcher(comp)
    await restarted.start()
    try:
        assert await _until(lambda: _has(comp, note, "new-marker"))
        assert await _until(lambda: _rows_empty(comp))
    finally:
        await restarted.stop()


async def _rows_empty(comp) -> bool:
    return await _rows(comp) == []


async def test_the_live_watcher_retries_without_a_new_event(stack, monkeypatch):
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    embedder = _failing_embedder(comp, monkeypatch, failures=1)
    watcher = _watcher(comp)
    await watcher.start()
    try:
        _edit(watcher, note, "new-marker")
        assert await _until(lambda: _has(comp, note, "new-marker"))
        assert await _until(lambda: _rows_empty(comp))
        assert embedder.calls == 2
    finally:
        await watcher.stop()


async def test_retries_stop_at_the_bound_and_the_row_is_kept(stack, monkeypatch, caplog):
    comp, mem_dir = stack
    note = mem_dir / "my note.md"
    watcher = _watcher(comp)
    embedder = _failing_embedder(comp, monkeypatch)
    await watcher.start()
    try:
        with caplog.at_level(logging.ERROR, logger=watcher_module.__name__):
            _edit(watcher, note, "new-marker")

            async def gave_up() -> bool:
                return str(note) not in watcher._pending and any(
                    "mm index" in r.getMessage() for r in caplog.records
                )

            assert await _until(gave_up)
            # Another pass would follow within ~0.08 s here; wait well past it.
            await asyncio.sleep(0.5)
            assert embedder.calls == _BACKFILL_MAX_ATTEMPTS
            assert await _rows(comp) == [note]
        hint = f"`mm index -- {shlex.quote(str(note))}`"
        assert any(hint in r.getMessage() for r in caplog.records)
    finally:
        await watcher.stop()
    assert await _rows(comp) == [note]

    embedder.failures = 0

    restarted = _watcher(comp)
    await restarted.start()
    try:
        assert await _until(lambda: _has(comp, note, "new-marker"))
    finally:
        await restarted.stop()


async def test_a_new_event_starts_the_count_again(stack, monkeypatch, caplog):
    """A count left by an earlier version of the file does not shorten a new edit's budget."""
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    embedder = _failing_embedder(comp, monkeypatch)
    watcher = _watcher(comp)
    await watcher.start()
    try:
        assert watcher._task is not None
        coro = watcher._task.get_coro()

        async def processing() -> bool:
            return inspect.getcoroutinestate(coro) != inspect.CORO_CREATED

        # The processor clears the counts before its first await; plant one after.
        assert await _until(processing)
        watcher._stats_retry_attempts[str(note)] = _BACKFILL_MAX_ATTEMPTS - 1
        with caplog.at_level(logging.ERROR, logger=watcher_module.__name__):
            _edit(watcher, note, "new-marker")

            async def gave_up() -> bool:
                return any("mm index" in r.getMessage() for r in caplog.records)

            assert await _until(gave_up)
        assert embedder.calls == _BACKFILL_MAX_ATTEMPTS
    finally:
        await watcher.stop()


async def test_a_failing_relink_hold_does_not_restart_the_count(stack, monkeypatch):
    """At the bound with the hold still failing, only the hold is retried."""
    comp, mem_dir = stack
    note = mem_dir / "note.md"
    _write(note, "new-marker")
    embedder = _failing_embedder(comp, monkeypatch)
    hold = {"settled": False, "calls": 0}

    async def hold_relinked_leaf(self, path):
        hold["calls"] += 1
        return hold["settled"]

    monkeypatch.setattr(FileWatcher, "_hold_relinked_leaf", hold_relinked_leaf)
    watcher = _watcher(comp)

    for _ in range(_BACKFILL_MAX_ATTEMPTS + 2):
        assert await watcher._flush_batch({str(note)}) == {str(note)}
    assert embedder.calls == _BACKFILL_MAX_ATTEMPTS
    assert hold["calls"] == _BACKFILL_MAX_ATTEMPTS + 2

    hold["settled"] = True
    assert await watcher._flush_batch({str(note)}) == set()
    assert embedder.calls == _BACKFILL_MAX_ATTEMPTS
    assert await _rows(comp) == [note]
    assert str(note) not in watcher._stats_retry_attempts


def _failing_summary(monkeypatch, failures: int) -> list[str]:
    calls: list[str] = []

    async def maybe_update_ai_summary(storage, llm, source_path, *args, **kwargs):
        calls.append(str(source_path))
        if len(calls) <= failures:
            raise RetryableError("summary cache busy")

    monkeypatch.setattr(summarizer_module, "maybe_update_ai_summary", maybe_update_ai_summary)
    return calls


async def test_a_summary_failure_after_the_write_is_retried_and_settles(stack, monkeypatch):
    """Injected: no production source of a retryable summary error is known."""
    comp, mem_dir = stack
    monkeypatch.setattr(comp.index_engine._config, "auto_summarize", True)
    calls = _failing_summary(monkeypatch, failures=1)
    note = mem_dir / "note.md"
    _write(note, "new-marker")
    watcher = _watcher(comp)

    assert await watcher._flush_batch({str(note)}) == {str(note)}
    assert len(calls) == 1
    assert await _has(comp, note, "new-marker")
    assert await _rows(comp) == [note]

    assert await watcher._flush_batch({str(note)}) == set()
    assert len(calls) == 2
    assert await _rows(comp) == []


async def test_a_summary_failure_at_the_bound_keeps_the_row(stack, monkeypatch):
    """A pass that committed its chunks but gave up must not settle the row."""
    comp, mem_dir = stack
    monkeypatch.setattr(comp.index_engine._config, "auto_summarize", True)
    calls = _failing_summary(monkeypatch, failures=10**6)
    note = mem_dir / "note.md"
    _write(note, "new-marker")
    watcher = _watcher(comp)

    for _ in range(_BACKFILL_MAX_ATTEMPTS - 1):
        assert await watcher._flush_batch({str(note)}) == {str(note)}
    assert await watcher._flush_batch({str(note)}) == set()
    assert len(calls) == _BACKFILL_MAX_ATTEMPTS
    assert await _rows(comp) == [note]
