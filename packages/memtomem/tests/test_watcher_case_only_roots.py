"""Two roots that differ only by case keep separate watch registrations (#4042).

``WindowsPath`` equality and hashing ignore case, even on a directory with
per-directory case sensitivity enabled, so a ``Path``-keyed map holds ``Vault``
and ``vault`` as one entry. A real case-sensitive Windows directory cannot be
made on CI, and a case-insensitive macOS volume cannot hold both spellings, so
these tests resolve roots to a ``Path`` subclass whose equality folds case (what
``WindowsPath`` does) and stand in for the observer and the root identities.
"""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from memtomem.config import IndexingConfig
from memtomem.indexing import watcher as watcher_module
from memtomem.indexing.watcher import FileWatcher


class _Folded(type(Path())):  # type: ignore[misc]
    """A ``Path`` that compares and hashes case-insensitively, like ``WindowsPath``."""

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _Folded):
            return NotImplemented
        return str(self).casefold() == str(other).casefold()

    def __hash__(self) -> int:
        return hash(str(self).casefold())


class _Watch:
    """A hashable stand-in for watchdog's ``ObservedWatch``."""

    def __init__(self, path: str) -> None:
        self.path = path


class _FakeObserver:
    """Records ``schedule``/``unschedule``; ``emitters`` mirrors the live watches."""

    def __init__(self) -> None:
        self.scheduled: list[str] = []
        self.unscheduled: list[object] = []
        self.watches: dict[str, _Watch] = {}
        self.dead: set[str] = set()

    def schedule(self, handler, path, recursive=True):
        self.scheduled.append(path)
        watch = _Watch(path)
        self.watches[path] = watch
        return watch

    def unschedule(self, watch) -> None:
        self.unscheduled.append(watch)
        self.watches.pop(watch.path, None)

    @property
    def emitters(self):
        return [
            SimpleNamespace(watch=w, is_alive=lambda p=p: p not in self.dead)
            for p, w in self.watches.items()
        ]

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def join(self) -> None:
        pass

    def is_alive(self) -> bool:
        return True


class _RecordingDict(dict):
    """Records every ``setdefault`` key before any ``Path`` de-duplication."""

    def __init__(self) -> None:
        super().__init__()
        self.attempts: list[object] = []

    def setdefault(self, key, default=None):
        self.attempts.append(key)
        return super().setdefault(key, default)


@pytest.fixture
def spellings(tmp_path, monkeypatch):
    """Two spellings of one name, each with its own root identity."""
    upper, lower = tmp_path / "Vault", tmp_path / "vault"
    identities: dict[str, tuple[int, int] | None] = {
        str(upper): (7, 1),
        str(lower): (7, 2),
    }

    holds: dict[str, threading.Event] = {}

    def identify(path):
        assert isinstance(path, Path), f"identity asked for {type(path).__name__}"
        hold = holds.get(str(path))
        if hold is not None and threading.current_thread().name == "memtomem-watch-root-probe":
            hold.wait(timeout=10)
        return identities.get(str(path))

    monkeypatch.setattr(watcher_module, "resolve_path", lambda p: _Folded(os.fspath(p)))
    monkeypatch.setattr(watcher_module, "_watch_root_identity", identify)
    return SimpleNamespace(upper=upper, lower=lower, identities=identities, holds=holds)


def _config(*roots: Path, backend: str = "native") -> IndexingConfig:
    return IndexingConfig(memory_dirs=list(roots), watcher_backend=backend)


def _registered(roots: list[Path], observer: _FakeObserver) -> FileWatcher:
    """A watcher whose registration was made the way ``start`` makes it."""
    watcher = FileWatcher(MagicMock(), _config(*roots))
    watcher._watch_root_ids = watcher_module._watch_root_identities(
        watcher_module.resolve_path(r) for r in roots
    )
    watcher._handler = MagicMock()
    with patch.object(watcher_module, "_create_observer", return_value=observer):
        watcher._start_observer(
            watcher._handler,
            "native",
            [watcher_module.resolve_path(r) for r in roots],
        )
    return watcher


def test_identities_keep_both_spellings(spellings):
    found = watcher_module._watch_root_identities(
        [_Folded(spellings.upper), _Folded(spellings.lower)]
    )

    assert sorted(found.values()) == [(7, 1), (7, 2)]


def test_registration_keeps_a_handle_for_each_spelling(spellings):
    observer = _FakeObserver()
    watcher = _registered([spellings.upper, spellings.lower], observer)

    assert sorted(observer.scheduled) == sorted([str(spellings.upper), str(spellings.lower)])
    assert len(watcher._watches) == 2


async def test_reconfigure_schedules_an_added_spelling(spellings):
    observer = _FakeObserver()
    watcher = _registered([spellings.upper], observer)
    watcher._observer, watcher._observer_backend = observer, "native"

    await watcher.reconfigure(_config(spellings.upper, spellings.lower))

    assert observer.scheduled == [str(spellings.upper), str(spellings.lower)]
    assert observer.unscheduled == []
    assert len(watcher._watches) == 2
    # A newly added sibling is registered, not caught up.
    assert watcher._rescan_due == {}


async def test_reconfigure_unschedules_only_the_removed_spelling(spellings):
    observer = _FakeObserver()
    watcher = _registered([spellings.upper, spellings.lower], observer)
    watcher._observer, watcher._observer_backend = observer, "native"
    removed = observer.watches[str(spellings.lower)]

    await watcher.reconfigure(_config(spellings.upper))

    assert observer.unscheduled == [removed]
    assert list(observer.watches) == [str(spellings.upper)]
    assert len(watcher._watches) == 1


@pytest.mark.parametrize("stale", ["upper", "lower"])
@pytest.mark.parametrize("how", ["emitter-died", "identity-changed"])
async def test_a_backend_change_recovers_only_the_stale_spelling(spellings, stale, how):
    old = _FakeObserver()
    watcher = _registered([spellings.upper, spellings.lower], old)
    watcher._observer, watcher._observer_backend = old, "native"
    stale_path = getattr(spellings, stale)
    assert set(old.watches) == {str(spellings.upper), str(spellings.lower)}
    if how == "emitter-died":
        old.dead.add(str(stale_path))
    else:
        spellings.identities[str(stale_path)] = (9, 9)
    watcher._rescan_due = _RecordingDict()  # type: ignore[assignment]
    replacement = _FakeObserver()

    with patch.object(watcher_module, "_create_observer", return_value=replacement):
        await watcher.reconfigure(_config(spellings.upper, spellings.lower, backend="polling"))

    assert [str(k) for k in watcher._rescan_due.attempts] == [str(stale_path)]  # type: ignore[attr-defined]
    assert all(isinstance(k, Path) for k in watcher._rescan_due.attempts)  # type: ignore[attr-defined]
    assert sorted(replacement.scheduled) == sorted([str(spellings.upper), str(spellings.lower)])


async def test_start_registers_both_present_spellings(bm25_only_components, spellings):
    comp, _ = bm25_only_components
    config = comp.config.indexing
    config.memory_dirs = [spellings.upper, spellings.lower]
    config.watcher_backend = "polling"
    observer = _FakeObserver()
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)

    with patch.object(watcher_module, "_create_observer", return_value=observer):
        await watcher.start()
    try:
        assert sorted(observer.scheduled) == sorted([str(spellings.upper), str(spellings.lower)])
        assert len(watcher._watches) == 2
    finally:
        await watcher.stop()


async def test_recovery_restores_each_spelling_independently(
    bm25_only_components, spellings, monkeypatch
):
    comp, _ = bm25_only_components
    config = comp.config.indexing
    config.memory_dirs = [spellings.upper, spellings.lower]
    config.watcher_backend = "polling"
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_RECHECK_INTERVAL_S", 0.02)
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_PROBE_TIMEOUT_S", 0.1)
    present = dict(spellings.identities)
    spellings.identities.update({str(spellings.upper): None, str(spellings.lower): None})
    held = threading.Event()
    spellings.holds[str(spellings.upper)] = held
    observer = _FakeObserver()
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)
    caught_up: list[object] = []

    async def record_catch_up(root, drops, replayed):
        caught_up.append(root)

    monkeypatch.setattr(watcher, "_rescan_root", record_catch_up)

    with patch.object(watcher_module, "_create_observer", return_value=observer):
        await watcher.start()
    try:
        assert observer.scheduled == []
        spellings.identities.update(present)
        # The first spelling's probe is stuck past its timeout; the second must
        # still be restored, not skipped because a "same" path is being probed.
        async with asyncio.timeout(4.0):
            while str(spellings.lower) not in observer.scheduled:
                await asyncio.sleep(0.02)
        assert str(spellings.upper) not in observer.scheduled
        held.set()
        async with asyncio.timeout(4.0):
            while len(observer.scheduled) < 2 or not caught_up:
                await asyncio.sleep(0.02)
        assert sorted(observer.scheduled) == sorted([str(spellings.upper), str(spellings.lower)])
        assert len(watcher._watches) == 2
        assert all(isinstance(root, Path) for root in caught_up)
    finally:
        held.set()
        await watcher.stop()
