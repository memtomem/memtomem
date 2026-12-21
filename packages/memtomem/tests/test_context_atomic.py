"""Tests for memtomem.context._atomic — crash safety + explicit mode."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import shutil
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

import portalocker
import pytest

from memtomem.context import _atomic as _atomic_mod
from memtomem.context._atomic import (
    StrictTreeError,
    _file_lock,
    async_file_lock,
    async_memory_file_lock,
    _fsync_fd,
    _lock_path_for,
    atomic_write_bytes,
    memory_lock_path,
    observe_lock_contention,
    atomic_write_text,
    copy_tree_strict,
    fsync_dir,
    hardlink_tree_strict,
    iter_installed_files,
    link_or_copy_file,
    rename_no_replace,
    rename_refused_by_occupant,
    validate_tree_strict,
    write_tree_payload,
)


def _list_tmp_siblings(path: Path) -> list[Path]:
    """Tempfiles created by atomic_write live in path.parent with a `.<name>.` prefix."""
    return sorted(p for p in path.parent.iterdir() if p.name.startswith(f".{path.name}."))


def test_atomic_write_text_writes_content(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    atomic_write_text(target, "hello world")
    assert target.read_text(encoding="utf-8") == "hello world"


def test_atomic_write_text_returns_placed_identity(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    dev, ino = atomic_write_text(target, "hello world")
    st = target.stat()
    assert (dev, ino) == (st.st_dev, st.st_ino)


def test_atomic_write_bytes_writes_content(tmp_path: Path) -> None:
    target = tmp_path / "out.bin"
    atomic_write_bytes(target, b"\x00\x01\x02raw")
    assert target.read_bytes() == b"\x00\x01\x02raw"


def test_atomic_write_creates_parent_dirs(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "deep" / "out.txt"
    atomic_write_text(target, "nested")
    assert target.read_text(encoding="utf-8") == "nested"


def test_atomic_write_replaces_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "out.txt"
    target.write_text("old", encoding="utf-8")
    atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "new"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX file mode (stat.S_IMODE) — Windows ignores POSIX permission bits",
)
def test_atomic_write_explicit_mode_0o600(tmp_path: Path) -> None:
    """Mode is applied via fchmod — independent of process umask."""
    target = tmp_path / "secret.json"
    old_umask = os.umask(0o077)
    try:
        atomic_write_text(target, "{}")
    finally:
        os.umask(old_umask)

    perms = stat.S_IMODE(target.stat().st_mode)
    assert perms == 0o600, f"expected 0o600, got {oct(perms)}"


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX file mode (stat.S_IMODE) — Windows ignores POSIX permission bits",
)
def test_atomic_write_respects_custom_mode(tmp_path: Path) -> None:
    target = tmp_path / "public.md"
    atomic_write_text(target, "readable", mode=0o644)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_crash_between_open_and_replace_preserves_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If os.replace raises, the pre-existing file is untouched and no .tmp sibling remains."""
    target = tmp_path / "settings.json"
    target.write_text('{"original": true}', encoding="utf-8")

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated crash mid-replace")

    monkeypatch.setattr("memtomem.context._atomic.os.replace", _boom)

    with pytest.raises(OSError, match="simulated crash"):
        atomic_write_text(target, '{"new": true}')

    assert target.read_text(encoding="utf-8") == '{"original": true}'
    assert _list_tmp_siblings(target) == []


def test_crash_mid_payload_preserves_old(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """If the tempfile write raises partway, target is unchanged and tempfile is cleaned."""
    target = tmp_path / "settings.json"
    target.write_text('{"original": true}', encoding="utf-8")

    real_fdopen = os.fdopen

    class _ExplodingFile:
        def __init__(self, real_file: object) -> None:
            self._real = real_file

        def __enter__(self) -> "_ExplodingFile":
            return self

        def __exit__(self, *_a: object) -> None:
            self._real.__exit__(None, None, None)  # type: ignore[attr-defined]

        def write(self, _data: bytes) -> int:
            raise OSError("simulated mid-write crash")

        def flush(self) -> None:
            pass

        def fileno(self) -> int:
            return self._real.fileno()  # type: ignore[attr-defined]

    def _fake_fdopen(fd: int, mode: str, **kwargs: object) -> _ExplodingFile:
        return _ExplodingFile(real_fdopen(fd, mode, **kwargs))

    monkeypatch.setattr("memtomem.context._atomic.os.fdopen", _fake_fdopen)

    with pytest.raises(OSError, match="simulated mid-write"):
        atomic_write_text(target, '{"new": true}')

    assert target.read_text(encoding="utf-8") == '{"original": true}'
    assert _list_tmp_siblings(target) == []


def test_crash_with_no_preexisting_target_cleans_tempfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When target does not exist yet, a crash mid-write still cleans up the tempfile."""
    target = tmp_path / "never-written.json"

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated")

    monkeypatch.setattr("memtomem.context._atomic.os.replace", _boom)

    with pytest.raises(OSError):
        atomic_write_text(target, "{}")

    assert not target.exists()
    assert _list_tmp_siblings(target) == []


class _LockWaitRecorder:
    """Counts what an acquisition *did* — lock attempts, and every trip
    through the backoff sleep with the duration it was handed.

    The lock wrapper delegates to the real call: a no-op stub would remove
    the layer these tests exist to exercise and leave them green on nothing.

    ``virtual_clock`` replaces ``_atomic``'s notion of time instead of
    observing it. ``monotonic`` then reads a counter that only ``sleep``
    advances, so the poll loop's arithmetic — how many attempts, how long
    each backoff was clamped to, when the deadline expired — becomes exact
    and a stalled CI runner cannot reach it. That is the point: a *real*
    ``timeout=0.2`` budget makes correct production code raise on its first
    attempt if the runner stalls 0.2s at the wrong moment, which is the very
    flake #2351 is about, one layer down.

    The lock itself stays real under a virtual clock — only the clock is
    simulated, so contention is still observed rather than assumed.
    """

    def __init__(self, real_lock, real_time, *, virtual_clock: bool = False) -> None:
        self._real_lock = real_lock
        self._real_time = real_time
        self._virtual = virtual_clock
        self._now = 0.0
        self.attempts = 0
        self.slept: list[float] = []

    def lock(self, *args, **kwargs):
        self.attempts += 1
        return self._real_lock(*args, **kwargs)

    def monotonic(self) -> float:
        if self._virtual:
            return self._now
        return self._real_time.monotonic()

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        if self._virtual:
            self._now += seconds
            return
        self._real_time.sleep(seconds)

    def __getattr__(self, name: str):
        # Stands in for the ``time`` module inside ``_atomic``; anything the
        # module reaches for beyond ``monotonic``/``sleep`` passes straight
        # through. Scoped to that module rather than patching ``time.sleep``
        # globally, where another thread's sleep would land in the count.
        return getattr(self._real_time, name)

    def reset(self) -> None:
        self.attempts = 0
        self.slept = []


class TestFileLockTimeout:
    """``_file_lock(timeout=...)`` bounds acquisition instead of blocking
    forever (#1145 review) — needed where the lock is taken from a context that
    must not hang (an async handler's worker thread).

    Whether an acquire *waited* is pinned by counting what it did — lock
    attempts and trips through the backoff sleep — never by timing it, and
    the contended case runs the poll loop against a simulated clock so its
    numbers are arithmetic rather than a race with the runner (#2351).
    """

    @pytest.fixture()
    def acquire(self, monkeypatch: pytest.MonkeyPatch) -> _LockWaitRecorder:
        recorder = _LockWaitRecorder(portalocker.lock, _atomic_mod.time)
        monkeypatch.setattr(_atomic_mod.portalocker, "lock", recorder.lock)
        monkeypatch.setattr(_atomic_mod, "time", recorder)
        return recorder

    @pytest.fixture()
    def acquire_on_a_simulated_clock(self, monkeypatch: pytest.MonkeyPatch) -> _LockWaitRecorder:
        recorder = _LockWaitRecorder(portalocker.lock, _atomic_mod.time, virtual_clock=True)
        monkeypatch.setattr(_atomic_mod.portalocker, "lock", recorder.lock)
        monkeypatch.setattr(_atomic_mod, "time", recorder)
        return recorder

    @pytest.mark.parametrize("timeout", [None, 5.0])
    def test_acquires_immediately_when_free(
        self, tmp_path: Path, acquire: _LockWaitRecorder, timeout: float | None
    ) -> None:
        """Both branches, because they wait differently and only one of them
        polls: the bounded path could return on a second attempt, and the
        unbounded ``LOCK_EX`` path could block inside portalocker. A sleep in
        either is a wait, and ``timeout=None`` is the branch the deleted
        cross-process latency ceiling used to cover (#2351)."""
        lock = _lock_path_for(tmp_path / "data.json")
        # A free lock acquires without raising.
        with _file_lock(lock, timeout=timeout):
            pass
        assert acquire.attempts == 1, "a free lock was not granted on the first attempt"
        assert acquire.slept == [], "a free lock was waited on"
        # And again, proving it released cleanly.
        acquire.reset()
        with _file_lock(lock, timeout=timeout):
            pass
        assert (acquire.attempts, acquire.slept) == (1, [])

    def test_timeout_polls_to_the_deadline_when_held(
        self, tmp_path: Path, acquire_on_a_simulated_clock: _LockWaitRecorder
    ) -> None:
        # portalocker locks are per-open-file-description, so a second
        # acquisition (separate fd) in the SAME process contends — mirroring the
        # cross-process case the bound protects. Holding the lock and then
        # requesting it with a short timeout must raise TimeoutError, not hang.
        acquire = acquire_on_a_simulated_clock
        lock = _lock_path_for(tmp_path / "data.json")
        with _file_lock(lock):
            acquire.reset()  # drop the holder's own acquire
            with pytest.raises(TimeoutError):
                with _file_lock(lock, timeout=0.2):
                    pass

        # Exact, because the clock is simulated: 0.05 doubling under a 0.2s
        # budget gives four attempts and three backoffs, the last one clamped
        # to what was left rather than overshooting.
        assert acquire.attempts == 4
        assert acquire.slept == pytest.approx([0.05, 0.1, 0.05])
        # The budget was spent, and only the budget. This is the half an
        # ``elapsed < 5.0`` ceiling used to carry: a production ``deadline``
        # computed from the wrong multiple of ``timeout`` moves this sum,
        # while ``attempts >= 2`` alone would not notice.
        assert sum(acquire.slept) == pytest.approx(0.2)

    def test_default_is_still_blocking(self, tmp_path: Path) -> None:
        # No timeout → unchanged behavior: a free lock acquires (the indefinite
        # block only matters under contention, which the held-lock test covers).
        lock = _lock_path_for(tmp_path / "data.json")
        with _file_lock(lock):
            pass


class _BodyFailure(BaseException):
    """Body exception outside the ``Exception`` hierarchy.

    ``except Exception`` around the ``yield`` would let an unlock failure
    replace this one, so using it (and ``CancelledError`` in the async twin)
    is what makes the ``except BaseException`` contract mutation-proof.
    """


def _lock_exc(cause: BaseException | None) -> portalocker.LockException:
    """A bare ``LockException`` chained to *cause*, the shape portalocker's
    backends raise for a lock call that failed for a non-contention reason."""
    exc = portalocker.LockException("lock failed")
    exc.__cause__ = cause
    return exc


class _FakePywinError(Exception):
    """``pywintypes.error`` stand-in: an ``Exception`` carrying ``winerror``.

    pywin32 is absent on POSIX, so the real type cannot be raised here; what
    matters is the *shape* portalocker 3.x re-raises raw — not an ``OSError``,
    so only the widened catch set sees it at all.
    """

    def __init__(self, winerror: int) -> None:
        super().__init__(winerror, "win32 lock failure")
        self.winerror = winerror


class _RaisingLock:
    """``portalocker.lock`` replacement raising a fixed exception each call."""

    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls = 0

    def __call__(self, *args: object, **kwargs: object) -> None:
        self.calls += 1
        raise self.exc


class _RecordingUnlock:
    """``portalocker.unlock`` replacement: counts calls, optionally raises."""

    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc = exc
        self.calls = 0

    def __call__(self, *args: object, **kwargs: object) -> None:
        self.calls += 1
        if self.exc is not None:
            raise self.exc


@contextmanager
def _raising_close_fdopen(exc: BaseException) -> Iterator[list[IO[bytes]]]:
    """Patch ``_atomic.os.fdopen`` so its files raise *exc* from ``close``, and
    end that stub's life with the test that installed it (#2330).

    ``_close_quietly`` swallows the failure by contract, so the file is left
    open with a ``close`` that still raises. Nothing in the test refers to it
    afterwards — but ``_close_quietly`` logs with ``exc_info``, and pytest's
    log capture holds that record, and through its traceback the lock's frames
    and this file, for the rest of the item. The file therefore becomes
    collectable only *after* teardown, and its finalizer calls the raising
    ``close`` a second time inside whatever test is running by then. Whether
    that is visible depends on the interpreter: 3.13 hands it to
    ``sys.unraisablehook`` and pytest reports it against a healthy test, while
    3.12 clears it without calling the hook at all.

    Restoring the type's own ``close`` and closing the file here is what
    confines that. The ``os.fdopen`` patch is undone here rather than left to
    ``monkeypatch`` for the same reason: until it is, this closure is itself a
    live reference to every file it handed out.

    Yields the list of files handed out so a test can assert on them.
    """
    opened: list[IO[bytes]] = []
    real_fdopen = os.fdopen

    def _fdopen(*args: object, **kwargs: object):  # noqa: ANN202
        fp = real_fdopen(*args, **kwargs)  # type: ignore[arg-type]
        fp.close = _RecordingUnlock(exc)  # type: ignore[method-assign]
        opened.append(fp)
        return fp

    _atomic_mod.os.fdopen = _fdopen  # type: ignore[assignment]
    try:
        yield opened
    finally:
        _atomic_mod.os.fdopen = real_fdopen  # type: ignore[assignment]
        for fp in opened:
            del fp.close  # type: ignore[attr-defined] # back to the type's own
            fp.close()


class TestFileLockFailureClassification:
    """A lock call can fail for two unrelated reasons and #2229 conflated them:
    every ``LockException`` was polled to the deadline and then reported as
    ``TimeoutError`` "held by another process". Contention is retryable;
    an ``EIO``/``ENOLCK``/NFS-``EOFError`` lock-call failure never is, and
    advertising it as busy sends a retrying client (and its operator) after a
    holder that does not exist."""

    def test_io_failure_raises_oserror_without_burning_the_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        cause = OSError(errno.EIO, "input/output error")
        lock_stub = _RaisingLock(_lock_exc(cause))
        unlock = _RecordingUnlock()
        monkeypatch.setattr(_atomic_mod.portalocker, "lock", lock_stub)
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", unlock)

        with pytest.raises(OSError) as excinfo:
            with _file_lock(lock, timeout=30.0):
                pytest.fail("body must not run when acquisition failed")

        assert not isinstance(excinfo.value, TimeoutError)
        assert excinfo.value.errno == errno.EIO
        assert excinfo.value.filename == str(lock)
        # One attempt: the failure was raised where it was seen, never
        # polled toward the 30s budget (#2229). The count says that
        # exactly; an absolute elapsed ceiling here only added a
        # dependency on the runner's speed (#2359).
        assert lock_stub.calls == 1
        # Nothing was acquired, so nothing may be released (#1145 contract).
        assert unlock.calls == 0

    def test_nfs_eoferror_becomes_a_pathful_oserror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The NFS shape carries no errno at all, so the message is the only
        # thing an operator can act on — it must name the lock.
        lock = _lock_path_for(tmp_path / "data.json")
        unlock = _RecordingUnlock()
        monkeypatch.setattr(_atomic_mod.portalocker, "lock", _RaisingLock(_lock_exc(EOFError())))
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", unlock)

        with pytest.raises(OSError) as excinfo:
            with _file_lock(lock, timeout=30.0):
                pytest.fail("body must not run when acquisition failed")

        assert not isinstance(excinfo.value, TimeoutError)
        assert str(lock) in str(excinfo.value)
        assert unlock.calls == 0

    def test_an_etimedout_backend_failure_is_not_dressed_as_contention(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ``OSError(ETIMEDOUT, ...)`` *constructs* a TimeoutError — Python
        # dispatches OSError on the errno — and TimeoutError is the one type
        # every caller here reads as "someone holds it, retry". A lock backend
        # that fails with ETIMEDOUT would otherwise come back wearing the
        # single label this classification exists to deny it.
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker,
            "lock",
            _RaisingLock(_lock_exc(OSError(errno.ETIMEDOUT, "timed out"))),
        )
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock())

        with pytest.raises(OSError) as excinfo:
            with _file_lock(lock, timeout=30.0):
                pytest.fail("body must not run when acquisition failed")

        assert not isinstance(excinfo.value, TimeoutError)
        assert excinfo.value.errno == errno.ETIMEDOUT
        assert excinfo.value.filename == str(lock)

    def test_a_raw_timeouterror_from_the_backend_is_demoted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Same hazard one level up: a backend raising TimeoutError directly
        # must not be forwarded as-is just because it is already an OSError.
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker,
            "lock",
            _RaisingLock(TimeoutError(errno.ETIMEDOUT, "timed out")),
        )
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock())

        with pytest.raises(OSError) as excinfo:
            with _file_lock(lock, timeout=30.0):
                pytest.fail("body must not run when acquisition failed")

        assert not isinstance(excinfo.value, TimeoutError)
        assert excinfo.value.errno == errno.ETIMEDOUT

    @pytest.mark.parametrize(
        "exc",
        [
            pytest.param(portalocker.AlreadyLocked("held"), id="already-locked"),
            pytest.param(BlockingIOError(errno.EAGAIN, "would block"), id="raw-blockingioerror"),
            pytest.param(OSError(errno.EACCES, "permission denied"), id="raw-eacces"),
            pytest.param(_lock_exc(OSError(errno.EAGAIN, "would block")), id="bare-with-cause"),
        ],
    )
    def test_contention_shapes_still_time_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: BaseException
    ) -> None:
        # Contention reaches the poll loop as more than one type across the
        # supported portalocker range (the floor is >=3.0): the classifier, not
        # the exception class, decides — so none of these may be reclassified
        # into the retry-proof bucket.
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(_atomic_mod.portalocker, "lock", _RaisingLock(exc))
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock())

        with pytest.raises(TimeoutError, match="held by another process"):
            with _file_lock(lock, timeout=0.2):
                pytest.fail("body must not run when acquisition failed")


class TestFileLockReleaseDoesNotMaskBody:
    """``finally: unlock(fp)`` let a release failure replace the body's
    exception (#2229): the caller's classified ``except`` arms then saw a raw
    ``OSError`` from the unlock instead of the error they were written for."""

    @pytest.mark.parametrize(
        "unlock_exc",
        [
            pytest.param(OSError(errno.EIO, "unlock failed"), id="posix-oserror"),
            pytest.param(portalocker.LockException("unlock denied"), id="windows-lockexception"),
        ],
    )
    def test_body_exception_survives_a_failing_unlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unlock_exc: BaseException
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock(unlock_exc))

        with pytest.raises(_BodyFailure):
            with _file_lock(lock, timeout=5.0):
                raise _BodyFailure("what the caller actually needs to see")

    def test_the_suppressed_unlock_error_is_logged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Suppressing is not ignoring: the release failure still has to be
        # findable in the log.
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker, "unlock", _RecordingUnlock(OSError(errno.EIO, "unlock failed"))
        )

        with caplog.at_level(logging.WARNING, logger=_atomic_mod.logger.name):
            with pytest.raises(_BodyFailure):
                with _file_lock(lock, timeout=5.0):
                    raise _BodyFailure("boom")

        assert any(str(lock) in record.getMessage() for record in caplog.records)

    def test_body_exception_survives_a_failing_close(self, tmp_path: Path) -> None:
        # Closing the descriptor is what actually drops the lock, so it always
        # runs — but on the way out of a failed body it must not become the
        # exception the caller sees any more than the unlock may.
        lock = _lock_path_for(tmp_path / "data.json")

        with _raising_close_fdopen(OSError(errno.EIO, "close failed")) as opened:
            with pytest.raises(_BodyFailure):
                with _file_lock(lock, timeout=5.0):
                    raise _BodyFailure("what the caller actually needs to see")

            # The swallow is what leaves the descriptor open, so state the
            # precondition the cleanup below exists for rather than tidying a
            # file that some other change already closed.
            assert len(opened) == 1
            assert opened[0].close.calls == 1  # type: ignore[attr-defined]
            assert not opened[0].closed

        # Confined (#2330): nothing that raises from ``close`` is left for the
        # collector to trip over inside an unrelated test.
        assert "close" not in vars(opened[0])
        assert opened[0].closed

    def test_a_raising_close_stub_does_not_outlive_this_test(self, tmp_path: Path) -> None:
        # #2330: the suite exited non-zero with zero failures because this
        # stub used to outlive its own test — see ``_raising_close_fdopen`` for
        # the reference that carried it past teardown.
        #
        # Pinned by running the finalizer here, on the stub's own call count.
        # Watching ``sys.unraisablehook`` instead would pass vacuously on half
        # the interpreters this suite runs under (3.12 clears a finalizer's
        # ``close`` error without ever calling the hook; 3.13 reports it), and
        # ``gc.collect()`` cannot stand in either: the captured log record
        # keeps the file reachable until teardown, which is precisely why the
        # second ``close`` used to land somewhere else.
        lock = _lock_path_for(tmp_path / "data.json")

        with _raising_close_fdopen(OSError(errno.EIO, "close failed")) as opened:
            with pytest.raises(_BodyFailure):
                with _file_lock(lock, timeout=5.0):
                    raise _BodyFailure("boom")
            fp = opened[0]
            stub = fp.close

        assert stub.calls == 1  # fired once, inside _close_quietly

        # State the confinement before driving the finalizer, or this test
        # repairs the very condition it is here to detect: ``__del__`` on a
        # still-open file closes it, so a helper that dropped the stub but
        # never closed would slip past the call count alone.
        assert "close" not in vars(fp)
        assert fp.closed

        # The call the collector would have made downstream, made here where a
        # test can see it: a confined file is closed, so this is a no-op.
        fp.__del__()  # type: ignore[attr-defined]

        assert stub.calls == 1

    def test_the_lock_is_actually_released_after_a_failing_unlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Suppressing the unlock error is only safe because closing the
        # descriptor drops the lock anyway. Pin that rather than the claim:
        # after a failed body *and* a failed unlock, the very next acquisition
        # must succeed — if it did not, the swallow would have stranded the
        # lock for the life of the process.
        lock = _lock_path_for(tmp_path / "data.json")
        unlock = _RecordingUnlock(OSError(errno.EIO, "unlock failed"))
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", unlock)

        with pytest.raises(_BodyFailure):
            with _file_lock(lock, timeout=5.0):
                raise _BodyFailure("boom")

        assert unlock.calls == 1
        monkeypatch.undo()
        with _file_lock(lock, timeout=1.0):
            pass

    def test_unlock_failure_on_the_success_path_still_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Deliberately unchanged: the guarded work already succeeded, so there
        # is no exception to protect and nothing to relabel — the release
        # failure is the only thing that went wrong and must stay visible.
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker, "unlock", _RecordingUnlock(OSError(errno.EIO, "unlock failed"))
        )

        with pytest.raises(OSError, match="unlock failed"):
            with _file_lock(lock, timeout=5.0):
                pass


class TestAsyncFileLockClassification:
    """``async_file_lock`` carried both defects character-for-character; its
    contract is the sync one plus cancellation."""

    @pytest.mark.asyncio
    async def test_io_failure_raises_oserror_immediately(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        lock_stub = _RaisingLock(_lock_exc(OSError(errno.ENOLCK, "no locks available")))
        unlock = _RecordingUnlock()
        monkeypatch.setattr(_atomic_mod.portalocker, "lock", lock_stub)
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", unlock)

        with pytest.raises(OSError) as excinfo:
            async with async_file_lock(lock, timeout=30.0):
                pytest.fail("body must not run when acquisition failed")

        assert not isinstance(excinfo.value, TimeoutError)
        assert excinfo.value.errno == errno.ENOLCK
        assert excinfo.value.filename == str(lock)
        # One attempt: the failure was raised where it was seen, never
        # polled toward the 30s budget (#2229). The count says that
        # exactly; an absolute elapsed ceiling here only added a
        # dependency on the runner's speed (#2359).
        assert lock_stub.calls == 1
        assert unlock.calls == 0

    @pytest.mark.asyncio
    async def test_contention_still_times_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker, "lock", _RaisingLock(portalocker.AlreadyLocked("held"))
        )
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock())

        with pytest.raises(TimeoutError, match="held by another process"):
            async with async_file_lock(lock, timeout=0.2):
                pytest.fail("body must not run when acquisition failed")

    @pytest.mark.asyncio
    async def test_a_spent_budget_still_takes_a_free_lock(self, tmp_path: Path) -> None:
        """The budget bounds the wait; a lock nobody holds needs none (#3849)."""
        lock = _lock_path_for(tmp_path / "data.json")
        entered = False

        async with async_file_lock(lock, timeout=0.0):
            entered = True

        assert entered

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "unlock_exc",
        [
            pytest.param(OSError(errno.EIO, "unlock failed"), id="posix-oserror"),
            pytest.param(portalocker.LockException("unlock denied"), id="windows-lockexception"),
        ],
    )
    async def test_body_exception_survives_a_failing_unlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unlock_exc: BaseException
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock(unlock_exc))

        with pytest.raises(_BodyFailure):
            async with async_file_lock(lock, timeout=5.0):
                raise _BodyFailure("what the caller actually needs to see")

    @pytest.mark.asyncio
    async def test_cancellation_survives_a_failing_unlock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ``CancelledError`` is a ``BaseException``: an ``except Exception``
        # around the ``yield`` would let the unlock error replace it, and the
        # awaiting caller would see an I/O error instead of its own cancel.
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker, "unlock", _RecordingUnlock(OSError(errno.EIO, "unlock failed"))
        )
        started = asyncio.Event()

        async def holder() -> None:
            async with async_file_lock(lock, timeout=5.0):
                started.set()
                await asyncio.sleep(60)

        task = asyncio.create_task(holder())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_body_exception_survives_a_failing_close(self, tmp_path: Path) -> None:
        lock = _lock_path_for(tmp_path / "data.json")

        with _raising_close_fdopen(OSError(errno.EIO, "close failed")) as opened:
            with pytest.raises(_BodyFailure):
                async with async_file_lock(lock, timeout=5.0):
                    raise _BodyFailure("what the caller actually needs to see")

            assert len(opened) == 1
            assert opened[0].close.calls == 1  # type: ignore[attr-defined]
            assert not opened[0].closed

        # Same confinement as the sync twin (#2330).
        assert "close" not in vars(opened[0])
        assert opened[0].closed

    @pytest.mark.asyncio
    async def test_unlock_failure_on_the_success_path_still_propagates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker, "unlock", _RecordingUnlock(OSError(errno.EIO, "unlock failed"))
        )

        with pytest.raises(OSError, match="unlock failed"):
            async with async_file_lock(lock, timeout=5.0):
                pass


class TestFileLockBlockingBranchClassification:
    """``timeout=None`` (the default, used by ``context/projects.py`` and the
    memory-index doctor) hands the acquire to portalocker's own blocking mode.
    It has no poll loop to protect, but the failure contract is the same one:
    a lock-call I/O failure must still arrive as ``OSError``, not as the raw
    ``LockException`` that no caller in the tree can catch."""

    def test_io_failure_is_normalized_without_a_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        unlock = _RecordingUnlock()
        monkeypatch.setattr(
            _atomic_mod.portalocker,
            "lock",
            _RaisingLock(_lock_exc(OSError(errno.EIO, "input/output error"))),
        )
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", unlock)

        with pytest.raises(OSError) as excinfo:
            with _file_lock(lock):
                pytest.fail("body must not run when acquisition failed")

        assert not isinstance(excinfo.value, portalocker.LockException)
        assert excinfo.value.errno == errno.EIO
        assert excinfo.value.filename == str(lock)
        assert unlock.calls == 0

    def test_contention_keeps_its_own_type_without_a_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows' msvcrt backend can report a held lock instead of waiting
        # (#759). There is no budget here to turn that into a TimeoutError, and
        # callers that must not fail on contention pass a bound — so it must
        # pass through unchanged rather than be relabelled an I/O failure.
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker, "lock", _RaisingLock(portalocker.AlreadyLocked("held"))
        )
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock())

        with pytest.raises(portalocker.AlreadyLocked):
            with _file_lock(lock):
                pytest.fail("body must not run when acquisition failed")


class TestFileLockRawWin32Shape:
    """portalocker 3.x — still inside the supported floor (``>=3.0``) —
    re-raises a non-lock-violation ``pywintypes.error`` **raw**, and that type
    is not an ``OSError``. The narrow catch set would let it escape
    unclassified, which is the very outcome #2229 is about."""

    def test_non_lock_violation_becomes_an_oserror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod,
            "LOCK_CALL_ERRORS_WIDE",
            (*_atomic_mod.LOCK_CALL_ERRORS_WIDE, _FakePywinError),
        )
        monkeypatch.setattr(_atomic_mod.portalocker, "lock", _RaisingLock(_FakePywinError(5)))
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock())

        with pytest.raises(OSError) as excinfo:
            with _file_lock(lock, timeout=30.0):
                pytest.fail("body must not run when acquisition failed")

        assert not isinstance(excinfo.value, TimeoutError)
        assert str(lock) in str(excinfo.value)

    def test_lock_violation_is_still_contention(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ERROR_LOCK_VIOLATION leaked raw still means "held": polled, then
        # reported as contention, never as a path to repair.
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod,
            "LOCK_CALL_ERRORS_WIDE",
            (*_atomic_mod.LOCK_CALL_ERRORS_WIDE, _FakePywinError),
        )
        monkeypatch.setattr(_atomic_mod.portalocker, "lock", _RaisingLock(_FakePywinError(33)))
        monkeypatch.setattr(_atomic_mod.portalocker, "unlock", _RecordingUnlock())

        with pytest.raises(TimeoutError, match="held by another process"):
            with _file_lock(lock, timeout=0.2):
                pytest.fail("body must not run when acquisition failed")


class TestIsCopySkippedRel:
    """``is_copy_skipped_rel`` is the single enumerator behind the pinned-path
    scan/copy parity (#1247) — its verdict must match the walkers' skip rules.

    The predicate ships with the privacy-gate fix, so it is imported inside
    each test: pre-fix that errors per-test without breaking file collection."""

    @pytest.mark.parametrize(
        "rel",
        [
            "foo.md.bak",  # DIRTY_SKIP_SUFFIXES at the top level
            "nested/dir/foo.md.bak",  # …and at depth
            "__pycache__/x.py",  # COPY_SKIP_NAMES as a leading dir part
            "a/.git/b",  # …as an interior dir part
            ".DS_Store",  # …as the filename itself
        ],
    )
    def test_true_for_skipped_rels(self, rel: str) -> None:
        from memtomem.context._atomic import is_copy_skipped_rel

        assert is_copy_skipped_rel(rel) is True

    @pytest.mark.parametrize(
        "rel",
        [
            "notes.md",
            "nested/dir/file.md",
            "bak",  # bare filename, not a .bak suffix
            "foo.bak.md",  # final suffix is .md — an interior .bak doesn't count
        ],
    )
    def test_false_for_kept_rels(self, rel: str) -> None:
        from memtomem.context._atomic import is_copy_skipped_rel

        assert is_copy_skipped_rel(rel) is False

    def test_agrees_with_installed_file_walker(self, tmp_path: Path) -> None:
        """Both directions on a real tree: predicate-skipped ⇔ walker-skipped,
        so the pinned-path enumerator cannot drift from the HEAD-path walker."""
        from memtomem.context._atomic import is_copy_skipped_rel

        verdicts = {
            "SKILL.md": False,
            "scripts/run.sh": False,
            "foo.md.bak": True,
            "nested/old.md.bak": True,
            "__pycache__/junk.pyc": True,
            ".DS_Store": True,
        }
        root = tmp_path / "asset"
        for rel in verdicts:
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"x")

        walked = {p.relative_to(root).as_posix() for p in iter_installed_files(root)}
        for rel, skipped in verdicts.items():
            assert is_copy_skipped_rel(rel) is skipped
            assert (rel in walked) is (not skipped)


class TestIterInstalledFilesFailClosed:
    """``iter_installed_files`` is FAIL-CLOSED: an unreadable directory or
    entry raises rather than silently shrinking the result. The privacy-gate
    source scan (``install._gate_a_scan_src_tree``) walks it to decide what to
    copy, so a silently-dropped file would be copied UNSCANNED. Callers that
    must survive an unreadable subtree (the read-only ``is_asset_dirty`` status
    walk) wrap the iteration themselves and degrade to dirty — they do not push
    a skip policy down into the walker (see test_dirty_digest)."""

    def test_raises_on_unreadable_subdir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        root = tmp_path / "asset"
        (root / "scripts").mkdir(parents=True)
        (root / "SKILL.md").write_bytes(b"a")
        (root / "scripts" / "run.sh").write_bytes(b"b")

        orig_iterdir = Path.iterdir

        def failing_iterdir(self: Path):
            if self.name == "scripts":
                raise PermissionError(13, "Permission denied", str(self))
            return orig_iterdir(self)

        monkeypatch.setattr(Path, "iterdir", failing_iterdir)
        with pytest.raises(OSError):
            list(iter_installed_files(root))


class TestFsyncDir:
    """``fsync_dir`` is the rename-durability barrier and must NEVER raise: the
    rename has already succeeded, so aborting a completed, correct operation
    because we could not *prove* durability would trade a real failure for a
    hypothetical one (ADR-0030 §10)."""

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot fsync a directory")
    def test_flushes_a_real_directory(self, tmp_path: Path) -> None:
        assert fsync_dir(tmp_path) is True

    def test_missing_path_returns_false(self, tmp_path: Path) -> None:
        assert fsync_dir(tmp_path / "nope") is False

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX open() semantics")
    def test_regular_file_returns_false(self, tmp_path: Path) -> None:
        target = tmp_path / "f.txt"
        target.write_text("x")
        # A file fd fsyncs fine on POSIX, so this must not be read as a
        # contract violation — either outcome is acceptable, but it must not
        # raise, which is the property that matters.
        assert fsync_dir(target) in (True, False)

    @pytest.mark.parametrize("err", [errno.EINVAL, errno.EPERM, errno.EACCES, errno.EBADF])
    def test_rejected_fsync_degrades_to_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, err: int
    ) -> None:
        """Network / tmpfs mounts reject directory fsync — degrade to
        process-crash consistency instead of failing the caller."""
        real_fsync = os.fsync

        def _fake(fd: int) -> None:
            raise OSError(err, os.strerror(err))

        monkeypatch.setattr(os, "fsync", _fake)
        assert fsync_dir(tmp_path) is False
        monkeypatch.setattr(os, "fsync", real_fsync)

    def test_open_failure_degrades_to_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fake(*_args: object, **_kw: object) -> int:
            raise OSError(errno.EACCES, "denied")

        monkeypatch.setattr(os, "open", _fake)
        assert fsync_dir(tmp_path) is False

    def test_windows_returns_false_without_opening(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        opened: list[object] = []
        monkeypatch.setattr(_atomic_mod.sys, "platform", "win32")
        monkeypatch.setattr(os, "open", lambda *a, **k: opened.append(a))
        assert fsync_dir(tmp_path) is False
        assert not opened


class TestFullFsync:
    def test_full_fsync_writes_correct_bytes(self, tmp_path: Path) -> None:
        target = tmp_path / "v1.md"
        atomic_write_bytes(target, b"snapshot", full_fsync=True)
        assert target.read_bytes() == b"snapshot"

    @pytest.mark.skipif(sys.platform != "darwin", reason="F_FULLFSYNC is Darwin-only")
    def test_darwin_uses_f_fullfsync(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import fcntl

        calls: list[int] = []
        real = fcntl.fcntl

        def _spy(fd: int, op: int, *args: object) -> object:
            calls.append(op)
            return real(fd, op, *args)

        monkeypatch.setattr(fcntl, "fcntl", _spy)
        fd = os.open(os.devnull, os.O_RDONLY)
        try:
            _fsync_fd(fd, full=True)
        except OSError:
            pass  # /dev/null may reject the barrier — the CALL is the assertion
        finally:
            os.close(fd)
        assert getattr(fcntl, "F_FULLFSYNC", 51) in calls

    @pytest.mark.skipif(sys.platform != "darwin", reason="F_FULLFSYNC is Darwin-only")
    def test_falls_back_to_fsync_when_unsupported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Some network mounts ENOTSUP the barrier; a rejection must degrade to
        the plain fsync we would have done anyway, not fail the write."""
        import fcntl

        monkeypatch.setattr(
            fcntl, "fcntl", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.ENOTSUP, "nope"))
        )
        fsynced: list[int] = []
        real_fsync = os.fsync
        monkeypatch.setattr(os, "fsync", lambda fd: (fsynced.append(fd), real_fsync(fd))[1])

        target = tmp_path / "v1.md"
        atomic_write_bytes(target, b"x", full_fsync=True)
        assert target.read_bytes() == b"x"
        assert fsynced


class TestWriteTreePayload:
    def test_materializes_nested_payload(self, tmp_path: Path) -> None:
        dst = tmp_path / "v1"
        write_tree_payload(dst, [("SKILL.md", b"top\n"), ("a/b/c.md", b"deep\n")], durable=True)
        assert (dst / "SKILL.md").read_bytes() == b"top\n"
        assert (dst / "a" / "b" / "c.md").read_bytes() == b"deep\n"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
    def test_default_mode_is_0o644(self, tmp_path: Path) -> None:
        dst = tmp_path / "v1"
        write_tree_payload(dst, [("f.md", b"x")])
        assert stat.S_IMODE((dst / "f.md").stat().st_mode) == 0o644

    @pytest.mark.parametrize(
        "rel",
        [
            "../escape",
            "/abs",
            "a//b",
            "",
            ".",
            "..",
            "a/./b",
            "a/../b",
            "a\\b",
            "C:/x",
            "a/",
            # Windows DRIVE-RELATIVE: no separator, no ``..``, yet
            # ``PureWindowsPath('/base').joinpath('C:escape.txt')`` discards the
            # base entirely — the write lands outside the destination.
            "C:escape.txt",
            "safe/C:escape.txt",
            # NTFS alternate data stream, not a filename.
            "file:stream",
            # No OS accepts NUL in a filename, so without a preflight check it
            # raises from inside the write loop — after earlier entries landed.
            "bad\0.md",
            "dir\0/f.md",
        ],
    )
    def test_rejects_unsafe_relpath_writing_nothing(self, tmp_path: Path, rel: str) -> None:
        """Containment lives at the write primitive so no caller can forget it —
        and a rejection must leave the destination untouched, not half-built."""
        dst = tmp_path / "v1"
        with pytest.raises(ValueError):
            write_tree_payload(dst, [("ok.md", b"x"), (rel, b"bad")])
        assert not dst.exists()

    def test_rejects_duplicate_relpath(self, tmp_path: Path) -> None:
        dst = tmp_path / "v1"
        with pytest.raises(ValueError, match="duplicate"):
            write_tree_payload(dst, [("a.md", b"1"), ("a.md", b"2")])
        assert not dst.exists()

    def test_durable_fsyncs_created_dirs_deepest_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[Path] = []
        monkeypatch.setattr(_atomic_mod, "fsync_dir", lambda p: seen.append(p) or True)

        dst = tmp_path / "v1"
        write_tree_payload(dst, [("a/b/c.md", b"x")], durable=True)

        assert seen[-1] == dst  # parent last
        assert seen[0] == dst / "a" / "b"  # deepest first
        # EVERY intermediate ancestor, not just the file's immediate parent:
        # syncing only ``a/b`` leaves ``a``'s entry for ``b`` unflushed, so a
        # power cut can lose ``b`` from a tree already reported complete.
        assert set(seen) == {dst / "a" / "b", dst / "a", dst}
        assert [len(p.parts) for p in seen] == sorted((len(p.parts) for p in seen), reverse=True)

    def test_non_durable_skips_dir_fsync(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: list[Path] = []
        monkeypatch.setattr(_atomic_mod, "fsync_dir", lambda p: seen.append(p) or True)
        write_tree_payload(tmp_path / "v1", [("a/b.md", b"x")])
        assert seen == []


class TestRenameNoReplace:
    def test_moved_not_copied(self) -> None:
        """``skills._rename_no_replace`` must be the SAME object, not a copy —
        a second copy is how one call site silently loses the #1839 exclusivity
        contract."""
        from memtomem.context import skills

        assert skills._rename_no_replace is rename_no_replace

    def test_refuses_existing_destination(self, tmp_path: Path) -> None:
        src = tmp_path / "staging"
        src.mkdir()
        (src / "f.md").write_text("new")
        dst = tmp_path / "target"
        dst.mkdir()  # empty dir — plain os.rename WOULD replace this on POSIX
        (dst / "keep.md").write_text("old")

        with pytest.raises(OSError):
            rename_no_replace(src, dst)
        assert (dst / "keep.md").read_text() == "old"
        assert src.is_dir()

    def test_refuses_empty_existing_destination(self, tmp_path: Path) -> None:
        """The exact case plain ``os.rename`` would silently clobber."""
        src = tmp_path / "staging"
        src.mkdir()
        (src / "f.md").write_text("new")
        dst = tmp_path / "target"
        dst.mkdir()

        with pytest.raises(OSError):
            rename_no_replace(src, dst)
        assert list(dst.iterdir()) == []

    def test_cross_parent_refused(self, tmp_path: Path) -> None:
        src = tmp_path / "a" / "staging"
        src.mkdir(parents=True)
        dst = tmp_path / "b" / "target"
        dst.parent.mkdir(parents=True)
        with pytest.raises(OSError) as exc:
            rename_no_replace(src, dst)
        assert exc.value.errno == errno.EXDEV

    def test_promotes_into_absent_destination(self, tmp_path: Path) -> None:
        src = tmp_path / "staging"
        src.mkdir()
        (src / "f.md").write_text("new")
        dst = tmp_path / "target"

        rename_no_replace(src, dst)
        assert (dst / "f.md").read_text() == "new"
        assert not src.exists()

    def test_cross_parent_allowed_when_asked(self, tmp_path: Path) -> None:
        """The shared-parent rule is a promote-shape invariant, not a kernel
        limit — the transfer stage-in opts out of it (#2309)."""
        src = tmp_path / "a" / "artifact"
        src.mkdir(parents=True)
        (src / "f.md").write_text("new")
        dst = tmp_path / "b" / ".migrate-artifact-1-aaaaaaaa.tmp"
        dst.parent.mkdir(parents=True)

        rename_no_replace(src, dst, allow_cross_parent=True)

        assert (dst / "f.md").read_text() == "new"
        assert not src.exists()

    @pytest.mark.parametrize("shape", ["file", "empty_dir"])
    def test_cross_parent_allowed_still_refuses_an_occupied_destination(
        self, tmp_path: Path, shape: str
    ) -> None:
        """Opting out of the parent check must not opt out of exclusivity.

        Both shapes are ones plain ``os.rename`` would take: it replaces a file
        and it replaces an EMPTY directory.
        """
        src = tmp_path / "a" / "artifact"
        src.mkdir(parents=True)
        (src / "f.md").write_text("new")
        dst = tmp_path / "b" / "occupied"
        dst.parent.mkdir(parents=True)
        if shape == "file":
            dst.write_text("theirs")
        else:
            dst.mkdir()

        with pytest.raises(OSError) as exc:
            rename_no_replace(src, dst, allow_cross_parent=True)

        assert exc.value.errno != errno.EXDEV
        assert (src / "f.md").read_text() == "new"
        if shape == "file":
            assert dst.read_text() == "theirs"
        else:
            assert dst.is_dir() and list(dst.iterdir()) == []

    @pytest.mark.requires_symlinks
    def test_cross_parent_allowed_still_refuses_a_dangling_symlink(self, tmp_path: Path) -> None:
        """The destination shape an ``exists()`` guard cannot see at all —
        ``Path.exists()`` is False for a dangling link, and plain ``os.rename``
        unlinks it."""
        src = tmp_path / "a" / "artifact"
        src.mkdir(parents=True)
        (src / "f.md").write_text("new")
        dst = tmp_path / "b" / "occupied"
        dst.parent.mkdir(parents=True)
        dst.symlink_to(tmp_path / "nowhere")
        assert not dst.exists()

        with pytest.raises(OSError) as exc:
            rename_no_replace(src, dst, allow_cross_parent=True)

        assert exc.value.errno != errno.EXDEV
        assert dst.is_symlink()
        assert (src / "f.md").read_text() == "new"


class TestRenameRefusedByOccupant:
    """#2319 — one predicate for "did this rename refuse because dst is taken".

    Five call sites were answering this in four spellings: the transfer
    promote, both bundle promotes, the swap recovery rename-in, and the skills
    promote race. The narrow copies missed ``EISDIR``; the wide ones took
    ``ENOTDIR`` as proof of occupancy when it is not.
    """

    @pytest.mark.parametrize("code", ["EEXIST", "ENOTEMPTY", "EISDIR"])
    def test_unambiguous_codes_need_no_probe(self, tmp_path: Path, code: str) -> None:
        """These mean "occupied" whatever is or is not at the path.

        Deliberately probed against an ABSENT dst: a no-replace rename answers
        ``EEXIST`` for an occupied target, so if the path reads as empty by the
        time we look, the rename still refused and the caller still must not
        treat it as success.
        """
        absent = tmp_path / "nothing-here"
        exc = OSError(getattr(errno, code), "refused")

        assert rename_refused_by_occupant(exc, absent) is True

    def test_enotdir_with_nothing_there_is_not_occupancy(self, tmp_path: Path) -> None:
        """The conjunction. ``ENOTDIR`` also means "a path component is broken"."""
        assert (
            rename_refused_by_occupant(OSError(errno.ENOTDIR, "broken"), tmp_path / "gone") is False
        )

    @pytest.mark.parametrize("shape", ["file", "empty_dir", "full_dir"])
    def test_enotdir_with_an_occupant_is_occupancy(self, tmp_path: Path, shape: str) -> None:
        dst = tmp_path / "taken"
        if shape == "file":
            dst.write_text("occupant", encoding="utf-8")
        else:
            dst.mkdir()
            if shape == "full_dir":
                (dst / "child.md").write_text("x", encoding="utf-8")

        assert rename_refused_by_occupant(OSError(errno.ENOTDIR, "shape"), dst) is True

    @pytest.mark.requires_symlinks
    def test_a_dangling_symlink_occupies_the_name(self, tmp_path: Path) -> None:
        """``lexists``, not ``exists`` — the shape a check cannot see."""
        dst = tmp_path / "link"
        dst.symlink_to(tmp_path / "no-such-target")
        assert not dst.exists()

        assert rename_refused_by_occupant(OSError(errno.ENOTDIR, "shape"), dst) is True

    @pytest.mark.parametrize("code", ["ENOENT", "EXDEV", "EIO", "EACCES", "ENOSPC"])
    def test_unrelated_codes_are_never_occupancy(self, tmp_path: Path, code: str) -> None:
        """Even with the destination occupied.

        This is the half that a rule of "occupied, OR something is at dst"
        would get wrong, and it is the expensive direction: ``ENOENT`` means
        the staging tree is gone, and for a move staging is the only copy.
        A deliberate cross-parent ``EXDEV`` would likewise be downgraded to a
        routine collision.
        """
        occupied = tmp_path / "taken"
        occupied.write_text("occupant", encoding="utf-8")

        exc = OSError(getattr(errno, code), "unrelated")

        assert rename_refused_by_occupant(exc, occupied) is False

    def test_it_answers_and_does_not_act(self, tmp_path: Path) -> None:
        """Pure predicate: nothing is created, removed, or renamed."""
        dst = tmp_path / "taken"
        dst.mkdir()
        (dst / "keep.md").write_text("intact", encoding="utf-8")

        rename_refused_by_occupant(OSError(errno.EEXIST, "refused"), dst)
        rename_refused_by_occupant(OSError(errno.ENOTDIR, "refused"), dst)
        rename_refused_by_occupant(OSError(errno.ENOENT, "refused"), dst)

        assert (dst / "keep.md").read_text(encoding="utf-8") == "intact"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["taken"]


class TestFileLockOnANonDirectoryParent:
    """#2319 — the lock reports an unusable store path as what it is.

    ``_file_lock`` creates the lock's parent before anything else, so this
    fires ahead of any guard in the caller's body — which is why translating
    it at the call site was not enough. Left as ``FileExistsError`` it arrives
    wearing the costume of a routine collision: several callers use that exact
    type as their "the destination is taken" signal, and one web route mapped
    it straight to a 409 naming a conflict that does not exist.
    """

    @pytest.mark.parametrize(
        "shape", ["file", pytest.param("dangling_symlink", marks=pytest.mark.requires_symlinks)]
    )
    def test_translated_to_enotdir_and_body_never_runs(self, tmp_path: Path, shape: str) -> None:
        store = tmp_path / "agents"
        if shape == "file":
            store.write_text("not a directory", encoding="utf-8")
        else:
            store.symlink_to(tmp_path / "no-such-target")

        entered = False

        with pytest.raises(NotADirectoryError) as exc_info:
            with _file_lock(store / ".foo.lock"):
                entered = True  # pragma: no cover - the point is that it does not run

        assert entered is False, "the lock body ran on an unusable store path"
        assert exc_info.value.errno == errno.ENOTDIR
        # NOT the collision signal several callers key on.
        assert not isinstance(exc_info.value, FileExistsError)
        # The original is chained so the cause is still recoverable.
        assert isinstance(exc_info.value.__cause__, FileExistsError)
        assert str(store) in str(exc_info.value)

    def test_a_real_directory_still_locks(self, tmp_path: Path) -> None:
        """The guard is narrow: an ordinary store is untouched by it."""
        store = tmp_path / "agents"
        store.mkdir()
        entered = False

        with _file_lock(store / ".foo.lock"):
            entered = True

        assert entered is True

    def test_a_missing_parent_is_still_created(self, tmp_path: Path) -> None:
        """``exist_ok=True`` semantics survive — this only refuses non-directories."""
        store = tmp_path / "deep" / "agents"
        entered = False

        with _file_lock(store / ".foo.lock"):
            entered = True

        assert entered is True
        assert store.is_dir()


class TestAsyncMemoryFileLock:
    """#2346 — the memory-file L2 entry point that will not recreate a
    directory the user removed.

    Every memory-CRUD span reaches this for a *delete* as well as an edit, and
    a chunk outlives its source. Locking a delete used to ``mkdir`` the deleted
    parent back and leave a ``.note.md.lock`` inside it, and wherever the
    directory was simply absent — an unmounted store — it failed a delete that
    needs no file at all. A parent that exists but is unwritable still fails,
    and ``test_an_unwritable_parent_still_raises`` pins that it should.
    """

    async def test_a_live_parent_takes_the_real_sidecar(self, tmp_path: Path) -> None:
        """The full branch, asserted positively.

        Without this every other test here passes for a helper hard-wired to
        degrade — which would silently drop cross-process exclusion from all
        three CRUD spans while looking perfectly green.
        """
        src = tmp_path / "live" / "n.md"
        src.parent.mkdir()
        src.write_text("body\n", encoding="utf-8")

        async with async_memory_file_lock(src, timeout=5.0):
            # Observed inside the span: the sidecar is never unlinked, so its
            # presence is the acquire's own footprint rather than a leftover.
            assert memory_lock_path(src).exists()

    async def test_a_vanished_parent_is_not_recreated(self, tmp_path: Path) -> None:
        source_root = tmp_path / "sources"
        source_root.mkdir()
        gone = source_root / "gone" / "orphan.md"
        entered = False

        async with async_memory_file_lock(gone, timeout=5.0):
            entered = True

        # Both halves matter: a helper that raised before acquiring would leave
        # no directory either, and would pass on the second assertion alone.
        assert entered is True, "the degraded span never ran"
        assert not gone.parent.exists()
        assert list(source_root.iterdir()) == []

    @pytest.mark.parametrize("parent", ["live", "gone"])
    async def test_it_never_creates_a_directory_outside_the_runtime(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent: str
    ) -> None:
        """Race-freedom, stated as the property that produces it.

        The rejected design probed ``parent.is_dir()`` and then handed a
        present parent to an acquire that ``mkdir``s — leaving a window in
        which the directory is removed after the check and recreated by the
        acquire itself, which is the original bug at a lower rate. The
        implemented design has no probe AND no ``mkdir``: absence is read off
        ``os.open``'s errno, so there is no interval between the question and
        the answer for anything to happen in.

        Asserting "no directory was created *this time*" would pass for a
        probing version whenever the race did not fire. Asserting that the
        creation primitive is never reached at all is the same claim without
        the timing, and it holds for both branches — the live one is included
        because that is the branch a probe would have let through.
        """
        src = tmp_path / parent / "n.md"
        if parent == "live":
            src.parent.mkdir()

        from memtomem._runtime_paths import runtime_dir

        mkdir = os.mkdir
        allowed = {runtime_dir(), runtime_dir() / "source-locks"}

        def runtime_mkdir(path, *args, **kwargs):
            assert Path(path) in allowed, f"memory lock tried to create {path}"
            return mkdir(path, *args, **kwargs)

        monkeypatch.setattr(os, "mkdir", runtime_mkdir)
        entered = False

        async with async_memory_file_lock(src, timeout=5.0):
            entered = True

        assert entered is True

    async def test_a_parent_removed_at_the_last_instant_degrades(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The narrowest window there is: removed just before the sidecar open.

        Injected inside ``os.open`` because that is the only remaining point
        between deciding and acting — which is the design's whole claim. The
        span must complete on the degraded path with the directory still gone.
        """
        src = tmp_path / "racy" / "n.md"
        src.parent.mkdir()
        sidecar = memory_lock_path(src)
        real_open = os.open

        def racing_open(path, flags, mode=0o777, **kwargs):  # type: ignore[no-untyped-def]
            if Path(path) == sidecar:
                shutil.rmtree(src.parent, ignore_errors=True)
            return real_open(path, flags, mode, **kwargs)

        monkeypatch.setattr(os, "open", racing_open)
        entered = False

        async with async_memory_file_lock(src, timeout=5.0):
            entered = True

        assert entered is True, "the span did not survive the removal"
        assert not src.parent.exists(), "the acquire recreated the removed parent"

    async def test_a_degraded_span_excludes_a_full_holder(self, tmp_path: Path) -> None:
        """The claim the design rests on, in the direction that is hardest.

        The degraded cell keeps L2's layer 1 — the *same* per-path lock object
        the full acquire takes first — so it is not a no-op standing in for a
        lock. Without this, "we still serialize" is an assertion about the
        implementation rather than about behaviour.
        """
        src = tmp_path / "sub" / "n.md"
        src.parent.mkdir()
        src.write_text("body\n", encoding="utf-8")
        shutil.rmtree(src.parent)

        async with async_memory_file_lock(src, timeout=5.0):
            with pytest.raises(TimeoutError, match="in-process contention"):
                async with async_file_lock(memory_lock_path(src), timeout=0.2):
                    pass  # pragma: no cover - the point is that it does not run

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="POSIX unlink-while-open: Windows cannot remove a directory holding an open fd",
    )
    async def test_a_full_holder_excludes_a_degraded_span(self, tmp_path: Path) -> None:
        """And the reverse, which is the live shape.

        POSIX lets the directory go while a holder still has the sidecar's fd,
        so a real removal lands mid-span: the holder keeps an ``flock`` on the
        now-unlinked inode and the next caller degrades. One direction alone
        would leave the other free to regress.
        """
        src = tmp_path / "sub" / "n.md"
        src.parent.mkdir()
        src.write_text("body\n", encoding="utf-8")

        async with async_file_lock(memory_lock_path(src), timeout=5.0):
            shutil.rmtree(src.parent)
            with pytest.raises(TimeoutError, match="in-process contention"):
                async with async_memory_file_lock(src, timeout=0.2):
                    pass  # pragma: no cover - the point is that it does not run

    async def test_two_degraded_spans_serialize(self, tmp_path: Path) -> None:
        """Two callers on the same vanished path do not overlap."""
        gone = tmp_path / "gone" / "orphan.md"
        order: list[str] = []

        async def span(tag: str) -> None:
            async with async_memory_file_lock(gone, timeout=5.0):
                order.append(f"enter-{tag}")
                await asyncio.sleep(0)
                order.append(f"exit-{tag}")

        await asyncio.gather(span("a"), span("b"))

        # Ordering, not membership: the ``sleep(0)`` yields the loop, so an
        # unlocked pair interleaves and a locked one cannot.
        assert order in (
            ["enter-a", "exit-a", "enter-b", "exit-b"],
            ["enter-b", "exit-b", "enter-a", "exit-a"],
        ), order

    async def test_the_key_is_the_sidecar_of_the_resolved_data_path(self, tmp_path: Path) -> None:
        """The helper builds its own key, and builds it the #2130 way.

        It is handed the DATA path, so a caller cannot key an alias's sidecar
        against its target's. Pinned at runtime as well as by the AST rule:
        the rule only sees provenance inside one function.
        """
        real = tmp_path / "real"
        real.mkdir()
        src = real / "n.md"
        src.write_text("body\n", encoding="utf-8")

        async with async_memory_file_lock(src, timeout=5.0):
            assert memory_lock_path(src).exists()
            assert not (real / "..n.md.lock.lock").exists()
            assert not (real / ".n.md.lock.lock").exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")
    async def test_an_unwritable_parent_still_raises(self, tmp_path: Path) -> None:
        """Absence is the only thing this helper answers.

        A present-but-unwritable parent is a permissions failure, not a removed
        directory, and it must keep failing loudly — widening the degrade to
        every ``OSError`` would swallow the class of failure #2229 split out.
        """
        # After the platform gate, not before it: ``os.geteuid`` does not exist
        # on Windows at all, so reading it to decide whether to skip raises
        # ``AttributeError`` on the shard the skip was meant to spare.
        if os.geteuid() == 0:  # pragma: no cover - CI does not run as root
            pytest.skip("root ignores the mode bits this test relies on")
        parent = tmp_path / "ro"
        parent.mkdir()
        parent.chmod(0o555)
        try:
            with pytest.raises(PermissionError):
                async with async_memory_file_lock(parent / "n.md", timeout=5.0):
                    pass  # pragma: no cover - the point is that it does not run
        finally:
            parent.chmod(0o755)

    async def test_the_degraded_timeout_names_in_process_contention(self, tmp_path: Path) -> None:
        """Callers string-match this shape, so it must not drift.

        ``locked_source_chunk`` maps the ``TimeoutError`` to ``"locked"`` and
        the MCP span to "locked by another process"; a degraded acquire that
        raised something else would escape both.
        """
        gone = tmp_path / "gone" / "orphan.md"

        async with async_memory_file_lock(gone, timeout=5.0):
            with pytest.raises(TimeoutError) as exc_info:
                async with async_memory_file_lock(gone, timeout=0.2):
                    pass  # pragma: no cover - the point is that it does not run

        assert str(exc_info.value) == (
            f"could not acquire {_atomic_mod._detached_lock_path(gone)} within 0.2s (in-process contention)"
        )

    @pytest.mark.requires_symlinks
    async def test_a_dangling_sidecar_symlink_fails_closed(self, tmp_path: Path) -> None:
        """A link at the sidecar's name is refused before any degrade decision.

        A link pointing nowhere sits in a live directory beside a live memory
        file. Following it would create the link's target and lock it (#4037),
        and dropping the flock on a file that still exists would be no better.
        Neither happens: the lock refuses the link with ``ELOOP``, the caller
        sees a lock failure instead of running unlocked, and the link's target
        is not created.
        """
        src = tmp_path / "live" / "n.md"
        src.parent.mkdir()
        src.write_text("real content\n", encoding="utf-8")
        target = tmp_path / "elsewhere" / "target.lock"
        target.parent.mkdir()
        memory_lock_path(src).symlink_to(target)
        entered = False

        with pytest.raises(OSError) as refused:
            async with async_memory_file_lock(src, timeout=5.0):
                entered = True  # pragma: no cover - the point is that it does not run

        assert refused.value.errno == errno.ELOOP
        assert entered is False
        assert src.read_text(encoding="utf-8") == "real content\n"
        assert not target.exists()

    async def test_a_parent_that_returns_before_the_open_completes_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``ENOENT`` from the open is only acted on while the parent is still gone.

        If the directory is recreated between the failed open and the check,
        the ``ENOENT`` we are holding no longer describes the world. Raising is
        right for the same reason: the caller retries and gets the full
        sidecar, where degrading would give it a lock that excludes nobody in
        the directory that just came back.
        """
        src = tmp_path / "returns" / "n.md"
        real_open = os.open

        def recreating_open(path, flags, mode=0o777, **kwargs):  # type: ignore[no-untyped-def]
            if Path(path) == memory_lock_path(src):
                try:
                    return real_open(path, flags, mode, **kwargs)
                finally:
                    src.parent.mkdir(parents=True, exist_ok=True)
            return real_open(path, flags, mode, **kwargs)

        monkeypatch.setattr(os, "open", recreating_open)

        with pytest.raises(FileNotFoundError):
            async with async_memory_file_lock(src, timeout=5.0):
                pass  # pragma: no cover - the point is that it does not run

    async def test_it_reports_whether_the_cross_process_half_was_taken(
        self, tmp_path: Path
    ) -> None:
        """The bit callers need, on both branches.

        A degraded span cannot exclude a writer that arrives after it
        degraded, so a caller that is about to touch the source has to know
        which lock it is holding. Asserting both values keeps a helper that
        hard-codes either one from passing.
        """
        live = tmp_path / "live" / "n.md"
        live.parent.mkdir()
        live.write_text("body\n", encoding="utf-8")
        async with async_memory_file_lock(live, timeout=5.0) as cross_process_held:
            assert cross_process_held is True

        gone = tmp_path / "gone" / "orphan.md"
        async with async_memory_file_lock(gone, timeout=5.0) as cross_process_held:
            assert cross_process_held is False


class TestAsyncNoncreatingFileLock:
    """#4037 — the coordinators' writable acquire, which may create a sidecar but never its parent.

    Takes the sidecar path, like ``async_file_lock``. Both values of the bit are
    asserted, so a helper hard-wired to either answer fails here.
    """

    async def test_a_live_parent_takes_the_flock_and_creates_the_sidecar(
        self, tmp_path: Path
    ) -> None:
        lock_path = memory_lock_path(tmp_path / "live" / "n.md")
        lock_path.parent.mkdir()

        async with _atomic_mod.async_noncreating_file_lock(lock_path, timeout=5.0) as held:
            assert held is True
            assert lock_path.is_file()

    async def test_a_missing_parent_is_not_created(self, tmp_path: Path) -> None:
        lock_path = memory_lock_path(tmp_path / "gone" / "n.md")

        async with _atomic_mod.async_noncreating_file_lock(lock_path, timeout=5.0) as held:
            assert held is False

        assert list(tmp_path.iterdir()) == []

    async def test_a_spent_budget_still_takes_a_free_lock(self, tmp_path: Path) -> None:
        """#3849: the budget bounds waiting, not taking."""
        lock_path = memory_lock_path(tmp_path / "live" / "n.md")
        lock_path.parent.mkdir()

        async with _atomic_mod.async_noncreating_file_lock(lock_path, timeout=0.0) as held:
            assert held is True

    @pytest.mark.requires_symlinks
    async def test_a_link_at_the_sidecar_name_is_refused(self, tmp_path: Path) -> None:
        lock_path = memory_lock_path(tmp_path / "live" / "n.md")
        lock_path.parent.mkdir()
        lock_path.symlink_to(tmp_path / "nowhere")

        with pytest.raises(OSError) as refused:
            async with _atomic_mod.async_noncreating_file_lock(lock_path, timeout=5.0):
                pass  # pragma: no cover - the point is that it does not run

        assert refused.value.errno == errno.ELOOP
        assert not (tmp_path / "nowhere").exists()


class TestStrictTreeWalkers:
    """The carry-then-delete strict walkers — REFUSE symlinks/special files
    (unlike copy_tree_atomic's skip-and-warn), guard their root, and keep the
    hardlink copy fallback durable (ADR-0030 PR-G4b + Codex gate)."""

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink semantics")
    def test_validate_refuses_a_nested_symlink(self, tmp_path: Path) -> None:
        root = tmp_path / "tree"
        (root / "sub").mkdir(parents=True)
        (root / "ok.md").write_text("x")
        (root / "sub" / "link.md").symlink_to(tmp_path / "outside.md")
        with pytest.raises(StrictTreeError) as exc:
            validate_tree_strict(root)
        assert exc.value.path == root / "sub" / "link.md"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX FIFO")
    def test_validate_refuses_a_fifo(self, tmp_path: Path) -> None:
        root = tmp_path / "tree"
        root.mkdir()
        os.mkfifo(root / "pipe")
        with pytest.raises(StrictTreeError):
            validate_tree_strict(root)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink semantics")
    def test_walkers_refuse_a_symlinked_root(self, tmp_path: Path) -> None:
        """Codex Major 1: a symlinked ROOT must be refused, not followed — the
        recursive walkers only lstat CHILDREN, so without a depth-zero guard the
        link's target would be walked, escaping the named tree."""
        real = tmp_path / "real"
        (real).mkdir()
        (real / "f.md").write_text("x")
        link = tmp_path / "link"
        link.symlink_to(real)
        for fn in (
            lambda: validate_tree_strict(link),
            lambda: copy_tree_strict(link, tmp_path / "cp"),
            lambda: hardlink_tree_strict(link, tmp_path / "hl"),
        ):
            with pytest.raises(StrictTreeError):
                fn()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink semantics")
    def test_copy_strict_refuses_symlink_instead_of_skipping(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        src.mkdir()
        (src / "real.md").write_text("x")
        (src / "link.md").symlink_to(tmp_path / "outside.md")
        with pytest.raises(StrictTreeError):
            copy_tree_strict(src, tmp_path / "dst")

    def test_copy_strict_mirrors_a_clean_tree(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        (src / "sub").mkdir(parents=True)
        (src / "a.md").write_text("A")
        (src / "sub" / "b.md").write_text("B")
        copy_tree_strict(src, tmp_path / "dst", durable=True)
        assert (tmp_path / "dst" / "a.md").read_text() == "A"
        assert (tmp_path / "dst" / "sub" / "b.md").read_text() == "B"
        # New inodes, not hardlinks.
        assert (tmp_path / "dst" / "a.md").stat().st_ino != (src / "a.md").stat().st_ino

    def test_hardlink_tree_links_files(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        (src / "v1").mkdir(parents=True)
        (src / "v1" / "s.md").write_text("hist")
        hardlink_tree_strict(src, tmp_path / "dst", durable=True)
        # Same inode (hardlink), dirs recreated.
        assert (tmp_path / "dst" / "v1" / "s.md").stat().st_ino == (
            src / "v1" / "s.md"
        ).stat().st_ino

    def test_link_or_copy_fallback_is_fsynced_when_durable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Codex Blocker 2: when os.link fails cross-device, the copy2 fallback
        must be fsynced under durable=True — else the swap deletes the original
        and a power loss loses the copied version history."""
        src = tmp_path / "src.md"
        src.write_text("history")
        dst = tmp_path / "dst.md"

        def _boom(*_a: object, **_k: object) -> None:
            raise OSError(errno.EXDEV, "cross-device")

        monkeypatch.setattr(os, "link", _boom)
        fsynced: list[str] = []
        real_fsync = _atomic_mod._fsync_fd

        def _spy(fd: int, *, full: bool) -> None:
            fsynced.append("full" if full else "plain")
            real_fsync(fd, full=full)

        monkeypatch.setattr(_atomic_mod, "_fsync_fd", _spy)
        link_or_copy_file(src, dst, durable=True)
        assert dst.read_text() == "history"
        assert "full" in fsynced  # the fallback copy was full_fsync'd


class TestObserveLockContention:
    """``observe_lock_contention`` fires only after genuine ``LOCK_EX | LOCK_NB`` contention."""

    @pytest.mark.asyncio
    async def test_async_lock_fires_after_failed_attempt_even_at_zero_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker, "lock", _RaisingLock(portalocker.AlreadyLocked("held"))
        )
        seen: list[Path] = []
        with observe_lock_contention(seen.append):
            with pytest.raises(TimeoutError, match="held by another process"):
                async with async_file_lock(lock, timeout=0.0):
                    pytest.fail("body must not run when acquisition failed")
        assert seen == [lock]
        assert _atomic_mod._lock_contention_hook is None

    def test_sync_lock_fires_after_failed_attempt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        monkeypatch.setattr(
            _atomic_mod.portalocker, "lock", _RaisingLock(portalocker.AlreadyLocked("held"))
        )
        seen: list[Path] = []
        with observe_lock_contention(seen.append):
            with pytest.raises(TimeoutError, match="held by another process"):
                with _file_lock(lock, timeout=0.0):
                    pytest.fail("body must not run when acquisition failed")
        assert seen == [lock]
        assert _atomic_mod._lock_contention_hook is None

    @pytest.mark.asyncio
    async def test_io_error_and_uncontended_acquire_do_not_fire(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lock = _lock_path_for(tmp_path / "data.json")
        seen: list[Path] = []
        with observe_lock_contention(seen.append):
            async with async_file_lock(lock, timeout=1.0):
                pass
            monkeypatch.setattr(
                _atomic_mod.portalocker,
                "lock",
                _RaisingLock(_lock_exc(OSError(errno.ENOLCK, "no locks"))),
            )
            with pytest.raises(OSError) as excinfo:
                async with async_file_lock(lock, timeout=1.0):
                    pytest.fail("body must not run when acquisition failed")
        assert excinfo.value.errno == errno.ENOLCK
        assert seen == []

    def test_nested_observer_refused_and_hook_cleared_on_error(self) -> None:
        with pytest.raises(RuntimeError, match="boom"):
            with observe_lock_contention(lambda _p: None):
                with pytest.raises(RuntimeError, match="already installed"):
                    with observe_lock_contention(lambda _p: None):
                        pass
                raise RuntimeError("boom")
        assert _atomic_mod._lock_contention_hook is None
