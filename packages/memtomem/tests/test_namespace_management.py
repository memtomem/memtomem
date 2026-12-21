"""Source-lock and storage-CAS contracts for namespace mutations (#2016)."""

from __future__ import annotations

import ast
import dataclasses
import errno
import multiprocessing
import os
import shutil
import sys
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from helpers import BUDGET_TOLERANCE_S, make_chunk
from memtomem.context._atomic import _file_lock, _lock_path_for
from memtomem.errors import (
    NamespaceMutationBusyError,
    NamespaceMutationLockError,
    PermanentError,
)
from memtomem.services import namespace_management
from memtomem.storage.base import NamespaceChunkCandidate, NamespaceRenameResult


def _hold_sidecar_in_child(lock_path: str, ready, release) -> None:
    """Process target: prove the coordinator contends on the OS-level lock."""
    with _file_lock(Path(lock_path)):
        ready.send(True)
        release.recv()


def _managed(_source: Path) -> bool:
    """Every source in this file sits where memtomem keeps memory files.

    The other answer, and the locks it leads to, is
    ``test_unmanaged_source_lock_location.py``.
    """
    return True


def _candidate(source: Path, namespace: str = "old") -> NamespaceChunkCandidate:
    return NamespaceChunkCandidate(
        chunk_id=uuid4(),
        source_file=source,
        source_file_text=str(source),
        namespace=namespace,
    )


class _FakeClock:
    """Replaces the coordinator's own ``time`` binding, not ``time.monotonic``.

    ``_atomic`` and the event loop read the shared ``time`` module; patching
    the function there would move their clocks too.
    """

    def __init__(self, monkeypatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(namespace_management, "time", self)

    def monotonic(self) -> float:
        return self.now


class TestNamespaceCoordinator:
    async def test_retargets_new_sources_then_acquires_the_sorted_lock_set(
        self, tmp_path: Path, monkeypatch
    ):
        source_a = tmp_path / "a.md"
        source_b = tmp_path / "b.md"
        candidate_a = _candidate(source_a)
        candidate_b = _candidate(source_b)
        storage = AsyncMock()
        storage.transaction = MagicMock(side_effect=lambda **_: nullcontext())
        storage.list_namespace_chunk_candidates = AsyncMock(
            side_effect=[
                [candidate_b],
                [candidate_b, candidate_a],
                [candidate_b, candidate_a],
                [candidate_b, candidate_a],
            ]
        )
        expected = NamespaceRenameResult(2, False, False)
        storage.rename_namespace = AsyncMock(return_value=expected)
        events: list[tuple[str, Path]] = []
        timeouts: list[float] = []

        @asynccontextmanager
        async def fake_lock(lock_path: Path, *, timeout: float):
            events.append(("enter", lock_path))
            timeouts.append(timeout)
            try:
                yield True
            finally:
                events.append(("exit", lock_path))

        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", fake_lock)

        result = await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=_managed
        )

        assert result is expected
        lock_a = _lock_path_for(source_a.resolve())
        lock_b = _lock_path_for(source_b.resolve())
        assert events == [
            ("enter", lock_b),
            ("exit", lock_b),
            ("enter", lock_a),
            ("enter", lock_b),
            ("exit", lock_b),
            ("exit", lock_a),
        ]
        assert all(0 < timeout <= 30 + BUDGET_TOLERANCE_S for timeout in timeouts)
        storage.rename_namespace.assert_awaited_once_with(
            "old",
            "new",
            merge=False,
            candidates=[candidate_b, candidate_a],
        )
        assert storage.list_namespace_chunk_candidates.await_count == 3

    async def test_candidate_churn_stops_after_three_retarget_attempts(
        self, tmp_path: Path, monkeypatch
    ):
        candidates = [_candidate(tmp_path / f"{name}.md") for name in "abcd"]
        snapshots = [candidates[:1], candidates[:2], candidates[:3], candidates[:4]]
        storage = AsyncMock()
        storage.transaction = MagicMock(side_effect=lambda **_: nullcontext())
        storage.list_namespace_chunk_candidates = AsyncMock(side_effect=snapshots)
        storage.rename_namespace = AsyncMock()

        @asynccontextmanager
        async def fake_lock(_lock_path: Path, *, timeout: float):
            assert timeout > 0
            yield True

        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", fake_lock)

        with pytest.raises(NamespaceMutationBusyError, match="3 attempt"):
            await namespace_management.rename_namespace(
                storage, "old", "new", is_managed_source=_managed
            )

        storage.rename_namespace.assert_not_awaited()
        assert storage.list_namespace_chunk_candidates.await_count == 4

    async def test_a_free_sidecar_reached_after_the_budget_is_taken(
        self, tmp_path: Path, monkeypatch
    ):
        """The budget runs out holding the first lock; the free second one is still asked."""
        clock = _FakeClock(monkeypatch)
        candidates = [_candidate(tmp_path / "a.md"), _candidate(tmp_path / "b.md")]
        storage = AsyncMock()
        storage.list_namespace_chunk_candidates = AsyncMock(side_effect=[candidates, candidates])
        expected = NamespaceRenameResult(2, False, False)
        storage.rename_namespace = AsyncMock(return_value=expected)
        timeouts: list[float] = []

        @asynccontextmanager
        async def fake_lock(_lock_path: Path, *, timeout: float):
            timeouts.append(timeout)
            clock.now += namespace_management._NAMESPACE_MUTATION_BUDGET_S + 1
            yield True

        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", fake_lock)

        result = await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=_managed
        )

        assert result is expected
        assert timeouts == [namespace_management._NAMESPACE_MUTATION_BUDGET_S, 0.0]

    async def test_a_budget_spent_before_the_first_attempt_still_asks_every_lock(
        self, tmp_path: Path, monkeypatch
    ):
        """An unmanaged source: the detached lock and the existing sidecar each get 0.0."""
        clock = _FakeClock(monkeypatch)
        candidate = _candidate(tmp_path / "a.md")

        async def slow_load(**_kwargs):
            clock.now += namespace_management._NAMESPACE_MUTATION_BUDGET_S + 1
            return [candidate]

        storage = AsyncMock()
        storage.list_namespace_chunk_candidates = AsyncMock(side_effect=slow_load)
        expected = NamespaceRenameResult(1, False, False)
        storage.rename_namespace = AsyncMock(return_value=expected)
        detached_timeouts: list[float] = []
        existing_timeouts: list[float] = []

        def recording(into: list[float]):
            @asynccontextmanager
            async def fake_lock(_path: Path, *, timeout: float):
                into.append(timeout)
                yield

            return fake_lock

        monkeypatch.setattr(
            namespace_management, "async_detached_source_lock", recording(detached_timeouts)
        )
        monkeypatch.setattr(
            namespace_management, "async_existing_memory_file_lock", recording(existing_timeouts)
        )

        result = await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=lambda _p: False
        )

        assert result is expected
        assert detached_timeouts == [0.0]
        assert existing_timeouts == [0.0]

    async def test_a_retarget_is_not_started_once_the_budget_is_spent(
        self, tmp_path: Path, monkeypatch
    ):
        """Not the attempt cap: a new source seen after the deadline ends the mutation."""
        clock = _FakeClock(monkeypatch)
        candidate_a = _candidate(tmp_path / "a.md")
        candidate_b = _candidate(tmp_path / "b.md")
        loads = 0

        async def load(**_kwargs):
            nonlocal loads
            loads += 1
            if loads == 2:
                clock.now += namespace_management._NAMESPACE_MUTATION_BUDGET_S + 1
            return [candidate_a] if loads == 1 else [candidate_a, candidate_b]

        storage = AsyncMock()
        storage.list_namespace_chunk_candidates = AsyncMock(side_effect=load)
        storage.rename_namespace = AsyncMock(return_value=NamespaceRenameResult(2, False, False))
        entered: list[Path] = []

        @asynccontextmanager
        async def fake_lock(lock_path: Path, *, timeout: float):
            entered.append(lock_path)
            yield True

        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", fake_lock)

        with pytest.raises(NamespaceMutationBusyError):
            await namespace_management.rename_namespace(
                storage, "old", "new", is_managed_source=_managed
            )

        assert loads == 2
        assert entered == [_lock_path_for(candidate_a.source_file.resolve())]
        storage.rename_namespace.assert_not_awaited()

    async def test_missing_source_parent_is_not_recreated_for_a_sidecar(
        self, tmp_path: Path, monkeypatch
    ):
        source = tmp_path / "removed" / "source.md"
        candidate = _candidate(source)
        storage = AsyncMock()
        storage.transaction = MagicMock(side_effect=lambda **_: nullcontext())
        storage.list_namespace_chunk_candidates = AsyncMock(side_effect=[[candidate], [candidate]])
        expected = NamespaceRenameResult(1, False, False)
        storage.rename_namespace = AsyncMock(return_value=expected)
        lock = AsyncMock()
        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", lock)

        result = await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=_managed
        )

        assert result is expected
        assert not source.parent.exists()
        lock.assert_not_called()

    async def test_a_parent_removed_after_planning_is_not_recreated(
        self, tmp_path: Path, monkeypatch
    ):
        """#4037: removed between ``_lockable_sources`` and the acquire, with the real lock."""
        source = tmp_path / "notes" / "a.md"
        source.parent.mkdir()
        source.write_text("a", encoding="utf-8")
        candidate = _candidate(source)
        storage = AsyncMock()
        storage.transaction = MagicMock(side_effect=lambda **_: nullcontext())
        storage.list_namespace_chunk_candidates = AsyncMock(return_value=[candidate])
        expected = NamespaceRenameResult(1, False, False)
        storage.rename_namespace = AsyncMock(return_value=expected)

        def judge_then_remove(directory: Path) -> bool:
            if source.parent.exists():
                shutil.rmtree(source.parent)
            return True

        result = await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=judge_then_remove
        )

        assert result is expected
        assert not source.parent.exists(), "the acquire recreated the removed directory"
        # Rows of a vanished source are still renamed, as when it was gone before the first plan.
        storage.rename_namespace.assert_awaited_once()

    async def test_a_degraded_attempt_never_applies_and_replans_from_a_reload(
        self, tmp_path: Path, monkeypatch
    ):
        """The reload, not the next stat, is what re-plans: it returns another source here."""
        source_a = tmp_path / "a.md"
        source_b = tmp_path / "b.md"
        candidate_a = _candidate(source_a)
        candidate_b = _candidate(source_b)
        events: list[tuple[str, object]] = []
        loads = iter([[candidate_a], [candidate_b], [candidate_b]])

        async def load(**_kwargs):
            snapshot = next(loads)
            events.append(("load", tuple(c.source_file.name for c in snapshot)))
            return snapshot

        async def apply(*_args, **_kwargs):
            events.append(("apply", None))
            return expected

        storage = AsyncMock()
        storage.transaction = MagicMock(side_effect=lambda **_: nullcontext())
        storage.list_namespace_chunk_candidates = AsyncMock(side_effect=load)
        expected = NamespaceRenameResult(1, False, False)
        storage.rename_namespace = AsyncMock(side_effect=apply)
        lock_a = _lock_path_for(source_a.resolve())

        @asynccontextmanager
        async def fake_lock(lock_path: Path, *, timeout: float):
            events.append(("enter", Path(lock_path).name))
            try:
                yield Path(lock_path) != lock_a
            finally:
                events.append(("exit", Path(lock_path).name))

        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", fake_lock)

        result = await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=_managed
        )

        assert result is expected
        assert events == [
            ("load", ("a.md",)),
            ("enter", ".a.md.lock"),
            ("exit", ".a.md.lock"),
            ("load", ("b.md",)),
            ("enter", ".b.md.lock"),
            ("load", ("b.md",)),
            ("apply", None),
            ("exit", ".b.md.lock"),
        ]

    async def test_a_source_whose_directory_returns_takes_both_phases_again(
        self, tmp_path: Path, monkeypatch
    ):
        """Gone at the first acquire, back for the next attempt: locked in full before apply.

        The directory really goes away (inside the first adjacent acquire) and really
        comes back (during the unlocked reload), so ``_lockable_sources`` plans the
        same source again; both phases must be retaken for it before ``apply`` sees it.
        """
        source = tmp_path / "notes" / "a.md"
        source.parent.mkdir()
        source.write_text("a", encoding="utf-8")
        resolved = source.resolve()
        candidate = _candidate(source)
        events: list[tuple[str, object]] = []
        loads = 0

        async def load(**_kwargs):
            nonlocal loads
            loads += 1
            if loads == 2:
                source.parent.mkdir()
            events.append(("load", loads))
            return [candidate]

        async def apply(*_args, candidates, **_kwargs):
            events.append(("apply", tuple(c.source_file for c in candidates)))
            return expected

        storage = AsyncMock()
        storage.transaction = MagicMock(side_effect=lambda **_: nullcontext())
        storage.list_namespace_chunk_candidates = AsyncMock(side_effect=load)
        expected = NamespaceRenameResult(1, False, False)
        storage.rename_namespace = AsyncMock(side_effect=apply)
        real_adjacent = namespace_management.async_noncreating_file_lock

        @asynccontextmanager
        async def detached(locked: Path, *, timeout: float):
            events.append(("enter detached", locked))
            try:
                yield
            finally:
                events.append(("exit detached", locked))

        @asynccontextmanager
        async def adjacent(lock_path: Path, *, timeout: float):
            if loads == 1:
                shutil.rmtree(source.parent)
            async with real_adjacent(lock_path, timeout=timeout) as held:
                events.append(("enter adjacent", (Path(lock_path), held)))
                try:
                    yield held
                finally:
                    events.append(("exit adjacent", Path(lock_path)))

        monkeypatch.setattr(namespace_management, "async_detached_source_lock", detached)
        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", adjacent)

        result = await namespace_management.rename_namespace(
            storage, "old", "new", is_managed_source=_managed
        )

        sidecar = _lock_path_for(resolved)
        assert result is expected
        assert events == [
            ("load", 1),
            ("enter detached", resolved),
            ("enter adjacent", (sidecar, False)),
            ("exit adjacent", sidecar),
            ("exit detached", resolved),
            ("load", 2),
            ("enter detached", resolved),
            ("enter adjacent", (sidecar, True)),
            ("load", 3),
            ("apply", (source,)),
            ("exit adjacent", sidecar),
            ("exit detached", resolved),
        ]

    async def test_degraded_attempts_end_busy_without_a_reload_that_cannot_be_used(
        self, tmp_path: Path, monkeypatch
    ):
        candidate = _candidate(tmp_path / "a.md")
        storage = AsyncMock()
        storage.list_namespace_chunk_candidates = AsyncMock(return_value=[candidate])
        storage.rename_namespace = AsyncMock()

        @asynccontextmanager
        async def never_held(_lock_path: Path, *, timeout: float):
            yield False

        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", never_held)

        with pytest.raises(NamespaceMutationBusyError, match="3 attempt"):
            await namespace_management.rename_namespace(
                storage, "old", "new", is_managed_source=_managed
            )

        storage.rename_namespace.assert_not_awaited()
        # The first load, then one per attempt that could still start: none after the last.
        assert storage.list_namespace_chunk_candidates.await_count == 3

    async def test_a_degraded_attempt_past_the_deadline_ends_busy_without_reloading(
        self, tmp_path: Path, monkeypatch
    ):
        clock = _FakeClock(monkeypatch)
        candidate = _candidate(tmp_path / "a.md")
        storage = AsyncMock()
        storage.list_namespace_chunk_candidates = AsyncMock(return_value=[candidate])
        storage.rename_namespace = AsyncMock()

        @asynccontextmanager
        async def degrade_late(_lock_path: Path, *, timeout: float):
            clock.now += namespace_management._NAMESPACE_MUTATION_BUDGET_S + 1
            yield False

        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", degrade_late)

        with pytest.raises(NamespaceMutationBusyError):
            await namespace_management.rename_namespace(
                storage, "old", "new", is_managed_source=_managed
            )

        storage.rename_namespace.assert_not_awaited()
        assert storage.list_namespace_chunk_candidates.await_count == 1

    async def test_cross_process_source_lock_refuses_without_touching_rows(
        self, storage, tmp_path: Path, monkeypatch
    ):
        source = tmp_path / "source.md"
        source.write_text("source", encoding="utf-8")
        chunk = make_chunk(content="one", namespace="old")
        chunk = dataclasses.replace(
            chunk,
            metadata=dataclasses.replace(chunk.metadata, source_file=source),
        )
        await storage.upsert_chunks([chunk])

        mp = multiprocessing.get_context("spawn")
        ready_parent, ready_child = mp.Pipe(duplex=False)
        release_child, release_parent = mp.Pipe(duplex=False)
        process = mp.Process(
            target=_hold_sidecar_in_child,
            args=(str(_lock_path_for(source.resolve())), ready_child, release_child),
        )
        process.start()
        ready_child.close()
        release_child.close()
        try:
            assert ready_parent.poll(5), "child did not acquire the sidecar"
            assert ready_parent.recv() is True
            monkeypatch.setattr(
                namespace_management,
                "_NAMESPACE_MUTATION_BUDGET_S",
                0.15,
            )

            with pytest.raises(NamespaceMutationBusyError, match="nothing.*changed"):
                await namespace_management.rename_namespace(
                    storage, "old", "new", is_managed_source=_managed
                )

            remaining = await storage.get_chunk(chunk.id)
            assert remaining is not None
            assert remaining.metadata.namespace == "old"
        finally:
            if process.is_alive():
                release_parent.send(True)
            process.join(timeout=5)
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
            ready_parent.close()
            release_parent.close()
        assert process.exitcode == 0

    @pytest.mark.skipif(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="needs POSIX permission bits that bind the caller",
    )
    async def test_unwritable_source_dir_raises_permanent_lock_error_naming_sidecar(
        self, storage, tmp_path: Path
    ):
        """A chmod 0555 source dir fails permanently instead of advising retry (#4262)."""
        source_dir = tmp_path / "ro-dir"
        source_dir.mkdir()
        source = source_dir / "note.md"
        source.write_text("body", encoding="utf-8")
        chunk = make_chunk(content="one", namespace="old")
        chunk = dataclasses.replace(
            chunk,
            metadata=dataclasses.replace(chunk.metadata, source_file=source),
        )
        await storage.upsert_chunks([chunk])
        sidecar = _lock_path_for(source.resolve())

        os.chmod(source_dir, 0o555)
        try:
            with pytest.raises(NamespaceMutationLockError) as exc_info:
                await namespace_management.rename_namespace(
                    storage, "old", "new", is_managed_source=_managed
                )
        finally:
            os.chmod(source_dir, 0o755)

        exc = exc_info.value
        assert isinstance(exc, PermanentError)
        assert exc.path == str(sidecar)
        assert str(sidecar) in str(exc)
        assert "nothing was changed" in str(exc)
        assert "retry" not in str(exc).lower()
        assert (await storage.get_chunk(chunk.id)).metadata.namespace == "old"

    async def test_non_regular_sidecar_and_link_refusal_raise_permanent_lock_error(
        self, tmp_path: Path, monkeypatch
    ):
        """A directory or ELOOP refusal at the sidecar is permanent and names the path (#4262)."""
        source = tmp_path / "note.md"
        source.write_text("body", encoding="utf-8")
        sidecar = _lock_path_for(source.resolve())
        sidecar.mkdir()

        storage = AsyncMock()
        storage.list_namespace_chunk_candidates = AsyncMock(return_value=[_candidate(source)])
        storage.rename_namespace = AsyncMock()

        with pytest.raises(NamespaceMutationLockError) as dir_exc:
            await namespace_management.rename_namespace(
                storage, "old", "new", is_managed_source=_managed
            )
        assert dir_exc.value.path == str(sidecar)
        assert str(sidecar) in str(dir_exc.value)
        assert "retry" not in str(dir_exc.value).lower()
        storage.rename_namespace.assert_not_awaited()

        @asynccontextmanager
        async def raise_eloop(lock_path: Path, *, timeout: float):
            raise OSError(errno.ELOOP, "Too many levels of symbolic links", str(lock_path))
            yield  # pragma: no cover

        monkeypatch.setattr(namespace_management, "async_noncreating_file_lock", raise_eloop)
        with pytest.raises(NamespaceMutationLockError) as eloop_exc:
            await namespace_management.assign_namespace(
                storage, "new", is_managed_source=_managed, old_namespace="old"
            )
        assert eloop_exc.value.path == str(sidecar)
        assert str(sidecar) in str(eloop_exc.value)
        assert "nothing was changed" in str(eloop_exc.value)
        assert "retry" not in str(eloop_exc.value).lower()
        storage.assign_namespace.assert_not_awaited()

    async def test_parent_stat_oserror_raises_permanent_lock_error_naming_parent(
        self, tmp_path: Path, monkeypatch
    ):
        """An OSError (other than absence) stating the source parent is permanent (#4262)."""
        source = tmp_path / "locked-parent" / "note.md"
        resolved_parent = source.parent.resolve(strict=False)
        storage = AsyncMock()
        storage.list_namespace_chunk_candidates = AsyncMock(return_value=[_candidate(source)])
        storage.rename_namespace = AsyncMock()

        real_stat = Path.stat

        def deny_parent(self: Path, *args, **kwargs):
            if self == resolved_parent:
                raise PermissionError(errno.EACCES, "Permission denied", str(self))
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", deny_parent)

        with pytest.raises(NamespaceMutationLockError) as exc_info:
            await namespace_management.rename_namespace(
                storage, "old", "new", is_managed_source=_managed
            )

        assert exc_info.value.path == str(resolved_parent)
        assert str(resolved_parent) in str(exc_info.value)
        assert "nothing was changed" in str(exc_info.value)
        assert "retry" not in str(exc_info.value).lower()
        storage.rename_namespace.assert_not_awaited()

    async def test_unmanaged_existing_sidecar_oserror_raises_permanent_lock_error(
        self, tmp_path: Path, monkeypatch
    ):
        """An OSError from async_existing_memory_file_lock is permanent and names the sidecar."""
        source = tmp_path / "note.md"
        source.write_text("body", encoding="utf-8")
        sidecar = _lock_path_for(source.resolve())
        storage = AsyncMock()
        storage.list_namespace_chunk_candidates = AsyncMock(return_value=[_candidate(source)])
        storage.rename_namespace = AsyncMock()

        @asynccontextmanager
        async def fail_existing(_src: Path, *, timeout: float):
            raise PermissionError(errno.EACCES, "Permission denied", str(sidecar))
            yield  # pragma: no cover

        monkeypatch.setattr(namespace_management, "async_existing_memory_file_lock", fail_existing)

        with pytest.raises(NamespaceMutationLockError) as exc_info:
            await namespace_management.rename_namespace(
                storage, "old", "new", is_managed_source=lambda _p: False
            )

        assert exc_info.value.path == str(sidecar)
        assert str(sidecar) in str(exc_info.value)
        assert "retry" not in str(exc_info.value).lower()
        storage.rename_namespace.assert_not_awaited()


class TestNamespaceStorageCandidateCAS:
    async def test_rename_preserves_noncanonical_persisted_source_text(self, storage):
        chunk = make_chunk(content="first", namespace="old", source="first.md")
        await storage.upsert_chunks([chunk])
        db = storage._get_db()
        canonical = db.execute(
            "SELECT source_file FROM chunks WHERE id=?", (str(chunk.id),)
        ).fetchone()[0]
        path = Path(canonical)
        noncanonical = f"{path.parent}//{path.name}"
        assert str(Path(noncanonical)) != noncanonical
        db.execute(
            "UPDATE chunks SET source_file=? WHERE id=?",
            (noncanonical, str(chunk.id)),
        )
        db.commit()

        snapshot = await storage.list_namespace_chunk_candidates(namespace="old")

        assert snapshot[0].source_file_text == noncanonical
        result = await storage.rename_namespace("old", "new", candidates=snapshot)
        assert result.chunks_moved == 1
        assert (await storage.get_chunk(chunk.id)).metadata.namespace == "new"

    async def test_rename_rejects_an_extra_candidate_and_rolls_back_every_table(self, storage):
        first = make_chunk(content="first", namespace="old", source="first.md")
        await storage.upsert_chunks([first])
        await storage.set_namespace_meta("old", description="source metadata")
        await storage.create_session("session", "agent", "old", {})
        snapshot = await storage.list_namespace_chunk_candidates(namespace="old")
        late = make_chunk(content="late", namespace="old", source="late.md")
        await storage.upsert_chunks([late])

        with pytest.raises(NamespaceMutationBusyError, match="nothing was changed"):
            await storage.rename_namespace(
                "old",
                "new",
                candidates=snapshot,
            )

        assert (await storage.get_chunk(first.id)).metadata.namespace == "old"
        assert (await storage.get_chunk(late.id)).metadata.namespace == "old"
        assert await storage.get_namespace_meta("old") is not None
        assert await storage.get_namespace_meta("new") is None
        assert (await storage.get_session("session"))["namespace"] == "old"
        assert storage._get_db().in_transaction is False
        assert (
            storage._get_db()
            .execute(
                "SELECT 1 FROM sqlite_temp_master WHERE name=?",
                ("_ns_candidates",),
            )
            .fetchone()
            is None
        )

    async def test_assign_rejects_a_candidate_whose_namespace_changed(self, storage):
        chunk = make_chunk(content="first", namespace="old", source="first.md")
        await storage.upsert_chunks([chunk])
        snapshot = await storage.list_namespace_chunk_candidates(
            namespace="old",
            exclude_namespace="target",
        )
        db = storage._get_db()
        db.execute("UPDATE chunks SET namespace='other' WHERE id=?", (str(chunk.id),))
        db.commit()

        with pytest.raises(NamespaceMutationBusyError, match="nothing was changed"):
            await storage.assign_namespace(
                "target",
                old_namespace="old",
                candidates=snapshot,
            )

        assert (await storage.get_chunk(chunk.id)).metadata.namespace == "other"
        assert db.in_transaction is False


def test_public_surfaces_do_not_call_raw_namespace_storage_writers() -> None:
    """Architecture guard: raw writers belong to the coordinator and backend."""
    source_root = Path(__file__).parents[1] / "src" / "memtomem"
    allowed = {
        Path("services/namespace_management.py"),
        Path("storage/sqlite_backend.py"),
    }
    offenders: list[str] = []

    for path in source_root.rglob("*.py"):
        relative = path.relative_to(source_root)
        if relative in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in {"rename_namespace", "assign_namespace"}:
                continue
            value = node.func.value
            parts: list[str] = []
            while isinstance(value, ast.Attribute):
                parts.append(value.attr)
                value = value.value
            if isinstance(value, ast.Name):
                parts.append(value.id)
            if "storage" in parts:
                offenders.append(f"{relative}:{node.lineno}")

    assert offenders == []
