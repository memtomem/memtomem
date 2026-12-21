"""The indexer's writable acquire never recreates a removed source directory (#4037).

``IndexEngine._locked_index`` checks the directory, judges whether it may create a
sidecar there, then acquires. A directory removed between the check and the acquire
used to be recreated by the acquire's ``mkdir``, holding only the sidecar. These
remove it inside the policy check, which is exactly that window.

The namespace service's half of #4037 is in ``test_namespace_management.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from pathlib import Path

import pytest

from memtomem.context import _atomic as atomic_mod


async def _indexed_note(comp, mem_dir: Path) -> tuple[Path, Path]:
    directory = mem_dir / "sub"
    directory.mkdir()
    note = directory / "note.md"
    note.write_text("## Note\n\nbody.\n", encoding="utf-8")
    assert (await comp.index_engine.index_file(note)).indexed_chunks >= 1
    return directory, note


def _remove_during_policy_check(engine, monkeypatch, directory: Path) -> None:
    """Remove ``directory`` right after the engine has judged it, before it acquires."""
    real = engine.can_create_source_sidecar
    target = directory.resolve()

    def judge_then_remove(checked: Path, index_roots=None):
        answer = real(checked, index_roots)
        if checked == target and directory.exists():
            shutil.rmtree(directory)
        return answer

    monkeypatch.setattr(engine, "can_create_source_sidecar", judge_then_remove)


def _record_runs(engine, monkeypatch) -> list[bool]:
    """Record, per ``_index_file`` run, whether the engine-wide lock was held."""
    held: list[bool] = []
    real = engine._index_file

    async def recording(*args, **kwargs):
        held.append(engine._index_lock.locked())
        return await real(*args, **kwargs)

    monkeypatch.setattr(engine, "_index_file", recording)
    return held


def _hold_reasons(comp, name: str) -> set[str]:
    rows = comp.storage._get_db().execute("SELECT source_file, reason FROM held_sources")
    return {reason for source, reason in rows.fetchall() if Path(source).name == name}


async def test_index_file_does_not_recreate_a_directory_removed_before_its_acquire(
    bm25_only_components, monkeypatch
):
    comp, mem_dir = bm25_only_components
    engine = comp.index_engine
    directory, note = await _indexed_note(comp, mem_dir)
    _remove_during_policy_check(engine, monkeypatch, directory)
    runs = _record_runs(engine, monkeypatch)

    stats = await engine.index_file(note)

    assert not directory.exists(), "the acquire recreated the removed directory"
    assert not stats.errors
    # The vanished-file pass ran once, under L3, as the missing-parent fast path runs it.
    assert runs == [True]
    assert _hold_reasons(comp, "note.md") == {"source_missing"}


async def test_bulk_indexing_does_not_recreate_a_directory_removed_before_its_acquire(
    bm25_only_components, monkeypatch
):
    """``index_path`` holds no L3 per file (``engine_serialized=False``); the degraded one does."""
    comp, mem_dir = bm25_only_components
    engine = comp.index_engine
    directory, note = await _indexed_note(comp, mem_dir)
    monkeypatch.setattr(engine, "discover_indexable_files", lambda *a, **kw: [note])
    _remove_during_policy_check(engine, monkeypatch, directory)
    runs = _record_runs(engine, monkeypatch)

    stats = await engine.index_path(mem_dir, recursive=True)

    assert not directory.exists(), "the acquire recreated the removed directory"
    assert not stats.errors
    assert runs == [True]
    assert _hold_reasons(comp, "note.md") == {"source_missing"}


async def test_a_directory_back_by_the_l3_recheck_fails_closed(bm25_only_components, monkeypatch):
    """Recreated while the degraded indexer waits for L3: refuse, never run without the flock.

    The directory comes back only once the indexer is queued on ``_index_lock``, so
    a recheck made before taking it (still missing) would run the pass unlocked.
    """
    comp, mem_dir = bm25_only_components
    engine = comp.index_engine
    directory, note = await _indexed_note(comp, mem_dir)
    _remove_during_policy_check(engine, monkeypatch, directory)
    runs = _record_runs(engine, monkeypatch)
    acquires: list[Path] = []
    real_acquire = atomic_mod.async_noncreating_file_lock

    @contextlib.asynccontextmanager
    async def counting(lock_path, *, timeout):
        acquires.append(Path(lock_path))
        async with real_acquire(lock_path, timeout=timeout) as held:
            yield held

    monkeypatch.setattr(atomic_mod, "async_noncreating_file_lock", counting)
    queued = asyncio.Event()
    acquire = engine._index_lock.acquire

    async def signal_wait():
        queued.set()
        return await acquire()

    async with engine._index_lock:
        monkeypatch.setattr(engine._index_lock, "acquire", signal_wait)
        task = asyncio.create_task(engine.index_file(note))
        await asyncio.wait_for(queued.wait(), 5)
        directory.mkdir()

    with pytest.raises(TimeoutError, match="removed and recreated"):
        await asyncio.wait_for(task, 5)
    assert runs == []
    assert len(acquires) == 1, "the engine must not retry the acquire"
    assert not atomic_mod.memory_lock_path(note).exists(), "no sidecar may be created"


async def test_bulk_indexing_reports_the_recreated_directory_as_retryable(
    bm25_only_components, monkeypatch
):
    comp, mem_dir = bm25_only_components
    engine = comp.index_engine
    directory, note = await _indexed_note(comp, mem_dir)
    monkeypatch.setattr(engine, "discover_indexable_files", lambda *a, **kw: [note])
    _remove_during_policy_check(engine, monkeypatch, directory)
    real_acquire = atomic_mod.async_noncreating_file_lock

    @contextlib.asynccontextmanager
    async def recreate_after_refusal(lock_path, *, timeout):
        async with real_acquire(lock_path, timeout=timeout) as held:
            if not held:
                directory.mkdir()
            yield held

    monkeypatch.setattr(atomic_mod, "async_noncreating_file_lock", recreate_after_refusal)

    stats = await engine.index_path(mem_dir, recursive=True)

    assert len(stats.errors) == 1
    assert "removed and recreated" in stats.errors[0]
    assert list(stats.retryable_errors) == list(stats.errors)


async def test_the_degraded_pass_refuses_a_file_recreated_during_the_hold_snapshot(
    bm25_only_components, monkeypatch
):
    """Like the fast path (#4296), the pass run after a degraded acquire is missing-only.

    The directory is still gone at the L3 recheck; a writer then recreates it, takes
    the sidecar and writes the file while the pass awaits ``source_hold_snapshot``.
    """
    comp, mem_dir = bm25_only_components
    engine = comp.index_engine
    directory, note = await _indexed_note(comp, mem_dir)
    _remove_during_policy_check(engine, monkeypatch, directory)
    entered_snapshot = asyncio.Event()
    release_snapshot = asyncio.Event()
    real_snapshot = comp.storage.source_hold_snapshot

    async def blocking_snapshot(source_file, *, as_stored=False):
        entered_snapshot.set()
        await asyncio.wait_for(release_snapshot.wait(), 5)
        return await real_snapshot(source_file, as_stored=as_stored)

    monkeypatch.setattr(comp.storage, "source_hold_snapshot", blocking_snapshot)
    task = asyncio.create_task(engine.index_file(note))
    await asyncio.wait_for(entered_snapshot.wait(), 5)

    async with contextlib.AsyncExitStack() as writer:
        directory.mkdir()
        await writer.enter_async_context(
            atomic_mod.async_file_lock(atomic_mod.memory_lock_path(note), timeout=5)
        )
        note.write_text("## Note\n\nrewritten under the writer's lock.\n", encoding="utf-8")
        release_snapshot.set()
        # The match tells the engine's refusal from ``wait_for``'s own timeout.
        with pytest.raises(TimeoutError, match="became present while indexing without"):
            await asyncio.wait_for(task, 5)
