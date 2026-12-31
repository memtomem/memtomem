"""Cross-platform lock contention tests for the portalocker swap (#625).

Covers the three sites that switched from ``fcntl``/``msvcrt`` to
``portalocker``:

- ``context._atomic._file_lock`` (sidecar lockfile pattern, atomic writes)
- ``indexing.debounce._Lock`` (sidecar lockfile pattern, debounce queue)
- ``cli._liveness.probe_pid_file`` (probe holder of server PID lock)

No ``skipif(win32)`` — the whole point of #625 is that these now serialize
on every supported OS, replacing the prior msvcrt-branch / Windows-no-op /
conservative assume-alive fallbacks.

Most tests use ``multiprocessing`` because the production contract is
cross-process serialization. Independent handles in one process can also
contend, and the Web stop test uses that narrower shape to exercise the real
liveness probe while a fake signal releases the held lock.

Each worker gets its own ``mp.Queue`` (rather than sharing one). Python's
multiprocessing docs guarantee FIFO order *only within a single producer*;
items put by different processes can interleave in the receiver's view,
which on slower runners flips the order between p1's "released" and p2's
"acquired". Per-process queues keep the within-queue ordering meaningful;
cross-process ordering is verified separately via timestamps.
"""

from __future__ import annotations

import contextlib
import multiprocessing as mp
import os
import re
import time
from pathlib import Path

import pytest

# spawn: cross-platform consistency (Windows + macOS default since Py 3.8;
# Linux otherwise forks, which is fine but spawn keeps test semantics
# uniform across CI matrix rows).
_CTX = mp.get_context("spawn")


# ----------------------------------------------------------------- helpers


def _hold_atomic_lock(lock_path_str: str, hold_seconds: float, q) -> None:
    """Take ``_file_lock`` and hold it for ``hold_seconds``."""
    from memtomem.context._atomic import _file_lock

    with _file_lock(Path(lock_path_str)):
        q.put(("acquired", time.monotonic()))
        time.sleep(hold_seconds)
        q.put(("released", time.monotonic()))


def _probe_lock_free(lock_path: Path) -> bool:
    """Whether *lock_path* is unheld at this instant, via a separate fd.

    ``portalocker`` locks attach per open file description (POSIX) / per
    open handle (Windows), so a second descriptor on the same sidecar
    contends with a holder exactly as another process would — which is what
    lets this answer "free" or "held" without reading a clock. The probe
    releases immediately, so the ``_file_lock`` acquire that follows it is
    still the one under test.

    Contention is the only answer that may be reported as ``False``: a
    lock-call I/O failure (``EIO``, ``ENOLCK``, a non-lock-violation Win32
    error) is re-raised, because reporting it as "held" would invent a
    holder and quietly pass a pin whose whole job is to say who was there.
    """
    import portalocker

    from memtomem._lock_errors import LOCK_CALL_ERRORS_WIDE, is_lock_contention

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Same open shape as ``_file_lock`` — O_CREAT so probing a never-yet-used
    # sidecar is not itself the thing that fails.
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fp = os.fdopen(fd, "rb+")
    except BaseException:
        os.close(fd)
        raise
    try:
        try:
            portalocker.lock(fp, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except LOCK_CALL_ERRORS_WIDE as exc:
            if not is_lock_contention(exc):
                raise
            return False
        portalocker.unlock(fp)
        return True
    finally:
        fp.close()


def _take_atomic_lock(lock_path_str: str, q) -> None:
    """Try to take ``_file_lock``; record the request (with what the lock's
    state was at that moment) and the acquire."""
    from memtomem.context._atomic import _file_lock

    lock_path = Path(lock_path_str)
    requested = time.monotonic()
    q.put(("requested", requested, _probe_lock_free(lock_path)))
    with _file_lock(lock_path):
        q.put(("acquired", time.monotonic()))


def _hold_debounce_lock(queue_path_str: str, hold_seconds: float, q) -> None:
    from memtomem.indexing.debounce import _Lock

    with _Lock(Path(queue_path_str)):
        q.put(("acquired", time.monotonic()))
        time.sleep(hold_seconds)
        q.put(("released", time.monotonic()))


def _take_debounce_lock(queue_path_str: str, q) -> None:
    from memtomem.indexing.debounce import _Lock

    q.put(("requested", time.monotonic()))
    with _Lock(Path(queue_path_str)):
        q.put(("acquired", time.monotonic()))


def _hold_pid_lock_until_released(pid_file_str: str, release, q) -> None:
    """Hold an exclusive lock on the pid file until the parent sets *release*,
    so the parent's assertion cannot race a timed release."""
    import portalocker

    pid_file = Path(pid_file_str)
    pid_file.write_text("4242", encoding="utf-8")
    with open(pid_file, "rb+") as fp:
        portalocker.lock(fp, portalocker.LOCK_EX)
        q.put("locked")
        release.wait(30)
        portalocker.unlock(fp)


def _hold_pid_lock_via_portalocker(pid_file_str: str, hold_seconds: float, q) -> None:
    """Stand in for ``server/__init__.py:main`` — hold an exclusive
    portalocker lock on the pid file so ``probe_pid_file`` sees a writer."""
    import portalocker

    pid_file = Path(pid_file_str)
    pid_file.write_text("4242", encoding="utf-8")
    fp = open(pid_file, "rb+")
    try:
        portalocker.lock(fp, portalocker.LOCK_EX)
        q.put("locked")
        time.sleep(hold_seconds)
        portalocker.unlock(fp)
    finally:
        fp.close()
    q.put("released")


def _take_over_pid_file(pid_file_str: str, payload: str, go, published, release) -> None:
    """Stand in for a replacement owner (#3423): once *go* is set, take the lock
    through the real writer helper, then truncate and write as the writers do."""
    from memtomem._pid_lock import lock_pid_file

    if not go.wait(30):
        return
    fp = lock_pid_file(Path(pid_file_str), label="test pid", timeout_s=5)
    if fp is None:
        return
    try:
        fp.seek(0)
        fp.truncate()
        fp.write(payload)
        fp.flush()
        published.set()
        release.wait(30)
    finally:
        fp.close()


# --------------------------------------------------------- _file_lock


class TestAtomicLockContention:
    def test_second_process_blocks_until_first_releases(self, tmp_path: Path):
        """Positive pin: two processes contending on the same sidecar lock
        serialize — the second's acquisition is >= the first's release."""
        lock_path = tmp_path / ".guard.lock"
        q1 = _CTX.Queue()
        q2 = _CTX.Queue()
        hold_seconds = 0.5

        p1 = _CTX.Process(target=_hold_atomic_lock, args=(str(lock_path), hold_seconds, q1))
        p1.start()
        msg, p1_acquired = q1.get(timeout=10)
        assert msg == "acquired"

        p2 = _CTX.Process(target=_take_atomic_lock, args=(str(lock_path), q2))
        p2.start()
        # ``p2_saw_free`` is deliberately not asserted on here. The probe runs
        # after ``p2_requested`` is stamped, so a p2 that stalls past p1's hold
        # window probes a lock p1 has already released and reports "free" —
        # correct behavior, failed assertion. That is the shape #821 took out
        # of this test and #2351 took out of its twin; putting it back for a
        # stronger-sounding claim would undo both. The uncontended twin below
        # is where the probe is race-free, because nothing else ever holds
        # that sidecar.
        msg, p2_requested, _p2_saw_free = q2.get(timeout=10)
        assert msg == "requested"

        msg, p1_released = q1.get(timeout=10)
        assert msg == "released"
        msg, p2_acquired = q2.get(timeout=10)
        assert msg == "acquired"

        p1.join(timeout=5)
        p2.join(timeout=5)
        assert p1.exitcode == 0
        assert p2.exitcode == 0

        # Phase-ordering pin (jitter-immune): p2 made its request while p1
        # still held the lock, and only acquired once p1 had released. The
        # earlier ``(p2_acquired - p2_requested) >= hold_seconds * 0.5``
        # check measured wall-clock wait and flaked on macOS CI when
        # ``Process.start()`` jitter pushed p2_requested past p1's hold
        # midpoint — the lock was working, the duration just didn't make
        # the cutoff (#821).
        assert p2_requested < p1_released, (
            f"p2 requested {p2_requested} after p1 released {p1_released} — "
            "spawn jitter exceeded hold window; the lock can't be proven "
            "to have blocked p2 in this run"
        )
        # 50ms scheduler slack: p2 must not have entered before p1 left.
        assert p2_acquired >= p1_released - 0.05, (
            f"p2 acquired {p2_acquired} before p1 released {p1_released}"
        )

    def test_uncontended_acquire_meets_no_holder(self, tmp_path: Path):
        """Negative twin of the pin above: with nobody holding, the taker
        finds the sidecar free and its acquire completes — so the ordering
        the contention test observes is caused by the holder, not by
        ``_file_lock`` making every caller wait.

        This used to read ``(acquired - requested) < 1.0``, an absolute
        wall-clock ceiling on an operation whose duration is dominated by
        the runner: it failed at 1.578s on a Windows shard 23 minutes into
        a JS-lockfile-only dependabot run, where the stall — not the lock —
        was what the number saw (#2351). Same lesson as #821 one method
        above, which is where that flake's twin already lived.

        The claim is now stateful rather than timed, and the "does it wait
        even when free" half moved to an axis a stall cannot move at all:
        ``TestFileLockTimeout`` in ``test_context_atomic.py`` counts the
        acquire's attempts and its trips through the backoff sleep. The
        queue and join timeouts below remain the bound on a hang.
        """
        lock_path = tmp_path / ".guard.lock"
        q = _CTX.Queue()
        p = _CTX.Process(target=_take_atomic_lock, args=(str(lock_path), q))
        p.start()
        msg, _requested, saw_free = q.get(timeout=10)
        assert msg == "requested"
        assert saw_free is True, "nobody holds this sidecar, yet the probe found it held"
        msg, _acquired = q.get(timeout=10)
        assert msg == "acquired"
        p.join(timeout=5)
        assert p.exitcode == 0


# ----------------------------------------------------- _Lock (debounce)


class TestDebounceLockContention:
    def test_second_process_blocks_until_first_releases(self, tmp_path: Path):
        """Replaces the prior 'POSIX only; on Windows the lock is a no-op'
        contract — debounce queue mutators now serialize on every OS."""
        queue_path = tmp_path / "debounce_queue.json"
        q1 = _CTX.Queue()
        q2 = _CTX.Queue()
        hold_seconds = 0.5

        p1 = _CTX.Process(target=_hold_debounce_lock, args=(str(queue_path), hold_seconds, q1))
        p1.start()
        msg, p1_acquired = q1.get(timeout=10)
        assert msg == "acquired"

        p2 = _CTX.Process(target=_take_debounce_lock, args=(str(queue_path), q2))
        p2.start()
        msg, p2_requested = q2.get(timeout=10)
        assert msg == "requested"

        msg, p1_released = q1.get(timeout=10)
        assert msg == "released"
        msg, p2_acquired = q2.get(timeout=10)
        assert msg == "acquired"

        p1.join(timeout=5)
        p2.join(timeout=5)
        assert p1.exitcode == 0
        assert p2.exitcode == 0

        assert p2_acquired >= p1_released - 0.05


# ------------------------------------------------- probe_pid_file


class TestLivenessProbeContention:
    def test_probe_returns_alive_when_holder_exists(self, tmp_path: Path):
        """Cross-platform pin: ``probe_pid_file`` detects a live writer on
        every OS, replacing the prior conservative assume-alive Windows
        fallback (#448 → #625).

        The pid value is best-effort: POSIX flock is advisory and the
        probe can read the pid alongside the holder, but on Windows
        ``msvcrt.locking``'s mandatory exclusive lock blocks reads of the
        locked byte range (the first 64 KiB, which spans these small pid
        files). The production code degrades gracefully to
        ``pid=None`` in that case (the user-facing message just says
        "server alive" without a pid). The assertion here therefore
        accepts both — the contract is ``alive=True``, not a specific
        pid value.
        """
        from memtomem.cli._liveness import probe_pid_file

        pid_file = tmp_path / "server.pid"
        q = _CTX.Queue()
        p = _CTX.Process(target=_hold_pid_lock_via_portalocker, args=(str(pid_file), 1.0, q))
        p.start()
        try:
            assert q.get(timeout=10) == "locked"

            state = probe_pid_file(pid_file)
            assert state.alive is True
            # Windows mandatory lock blocks the read; pid may be None.
            assert state.pid in (4242, None)
            assert state.pid_file == pid_file

            assert q.get(timeout=10) == "released"
        finally:
            p.join(timeout=5)
            assert p.exitcode == 0

    def test_probe_returns_dead_when_no_holder(self, tmp_path: Path):
        """Negative pin: a stale pid file with no live writer probes as
        dead — the lock is acquirable, so the recorded PID is gone.

        Doubles as a regression pin for the Windows ``msvcrt.locking``
        access-mode trap: read-only file handles fail with ``EACCES``
        regardless of contention, which would make every probe return
        ``alive=True`` on Windows. ``probe_pid_file`` therefore opens
        the pid file ``"rb+"`` (R/W). If a future refactor weakens that
        to ``"rb"``, this test fails on Windows because lock acquire
        becomes unreachable on an uncontended file.
        """
        from memtomem.cli._liveness import probe_pid_file

        pid_file = tmp_path / "server.pid"
        pid_file.write_text("4242", encoding="utf-8")

        state = probe_pid_file(pid_file)
        assert state.alive is False
        assert state.pid == 4242

    def test_probe_parses_bounded_three_line_payload(self, tmp_path: Path):
        from memtomem.cli._liveness import probe_pid_file

        pid_file = tmp_path / "web.pid"
        pid_file.write_text("4242\n18080\n2026-08-05T10:00:00+00:00\n", encoding="utf-8")

        state = probe_pid_file(pid_file)

        assert state.alive is False
        assert state.pid == 4242
        assert state.port == 18080
        assert state.started == "2026-08-05T10:00:00+00:00"

    @pytest.mark.parametrize(
        ("payload_size", "expected_pid"),
        [(4096, 4242), (4097, None)],
    )
    def test_pid_payload_limit_exact_boundary(
        self, tmp_path: Path, payload_size: int, expected_pid: int | None
    ):
        from memtomem.cli._liveness import probe_pid_file

        prefix = b"4242\n"
        pid_file = tmp_path / "server.pid"
        pid_file.write_bytes(prefix + b"x" * (payload_size - len(prefix)))

        state = probe_pid_file(pid_file)

        assert state.alive is False
        assert state.pid == expected_pid

    @pytest.mark.requires_symlinks
    def test_probe_rejects_symlink_without_reading_target(self, tmp_path: Path):
        from memtomem.cli._liveness import probe_pid_file

        target = tmp_path / "unrelated.lock"
        target.write_text("987654\n", encoding="utf-8")
        link = tmp_path / "server.pid"
        link.symlink_to(target)

        state = probe_pid_file(link)

        assert state.alive is True
        assert state.pid is None, "a symlink target must never supply a signalable PID"
        assert state.pid_file == link
        assert state.probe_error is not None

    @pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO creation is POSIX-only")
    def test_probe_rejects_fifo_without_blocking(self, tmp_path: Path):
        from memtomem.cli._liveness import probe_pid_file

        fifo = tmp_path / "server.pid"
        os.mkfifo(fifo)

        started = time.monotonic()
        state = probe_pid_file(fifo)

        assert time.monotonic() - started < 1.0
        assert state.alive is True
        assert state.pid is None
        assert state.probe_error is not None

    @pytest.mark.skipif(os.name == "nt", reason="POSIX device-node coverage")
    def test_probe_rejects_device_node(self):
        from memtomem.cli._liveness import probe_pid_file

        state = probe_pid_file(Path("/dev/null"))

        assert state.alive is True
        assert state.pid is None
        assert state.probe_error is not None

    def test_oversized_live_payload_never_exposes_pid(self, tmp_path: Path, monkeypatch):
        import portalocker

        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_bytes(b"987654\n" + b"x" * _liveness._PID_PAYLOAD_MAX_BYTES)

        def _already_locked(*_args, **_kwargs):
            raise portalocker.AlreadyLocked("held")

        monkeypatch.setattr(_liveness.portalocker, "lock", _already_locked)
        state = _liveness.probe_pid_file(pid_file)

        assert state.alive is True
        assert state.pid is None, "an oversized valid-looking prefix must not be parsed"
        assert state.probe_error is None, "observed lock contention remains authoritative"

    def test_invalid_utf8_metadata_does_not_break_stale_probe(self, tmp_path: Path):
        from memtomem.cli._liveness import probe_pid_file

        pid_file = tmp_path / "server.pid"
        pid_file.write_bytes(b"4242\n\xff\n")

        state = probe_pid_file(pid_file)

        assert state.alive is False
        assert state.pid is None

    def test_post_lock_identity_failure_discards_pid(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_text("987654\n", encoding="utf-8")
        real_verify = _liveness._verify_opened_regular
        calls = 0

        def _verify(fd, path, path_stat, parent_stat):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise _liveness._UnsafeProbePathError("simulated inode replacement")
            return real_verify(fd, path, path_stat, parent_stat)

        monkeypatch.setattr(_liveness, "_verify_opened_regular", _verify)
        state = _liveness.probe_pid_file(pid_file)

        assert calls == 2
        assert state.alive is True
        assert state.pid is None
        assert state.probe_error is not None


# ---------------------- probe_pid_file: payload re-read after contention (#3423)

_STALE_PAYLOAD = "111\n18080\n2026-11-01T00:00:00+00:00\n"
_NEW_PAYLOAD = "222\n18081\n2026-11-21T00:00:00+00:00\n"


class TestContendedProbeRereadsPayload:
    """The payload is read before the lock attempt, so a contended probe reads
    it again and withholds the metadata when the two reads differ: a holder
    that locked and rewrote the file in between is not reported as its
    predecessor."""

    @staticmethod
    def _contend_after(monkeypatch: pytest.MonkeyPatch, action) -> None:
        """Run *action* where the probe's lock attempt is, then report contention."""
        import portalocker

        from memtomem.cli import _liveness

        def _lock(*_args, **_kwargs):
            action()
            raise portalocker.AlreadyLocked("held")

        monkeypatch.setattr(_liveness.portalocker, "lock", _lock)

    @staticmethod
    def _assert_withheld(state, pid_file: Path) -> None:
        assert state.alive is True
        assert state.pid is None
        assert state.port is None
        assert state.started is None
        assert state.payload_changed is True
        assert state.probe_error is None, "observed contention is evidence, not a failed probe"
        assert state.pid_file == pid_file

    def test_rewritten_payload_withholds_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_text(_STALE_PAYLOAD, encoding="utf-8")

        def _rewrite() -> None:
            with open(pid_file, "r+", encoding="utf-8") as other:
                other.truncate()
                other.write(_NEW_PAYLOAD)

        self._contend_after(monkeypatch, _rewrite)
        self._assert_withheld(_liveness.probe_pid_file(pid_file), pid_file)

    def test_truncated_payload_withholds_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The replacement has locked and truncated, but not written yet."""
        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_text(_STALE_PAYLOAD, encoding="utf-8")

        def _truncate() -> None:
            with open(pid_file, "r+b") as other:
                other.truncate()

        self._contend_after(monkeypatch, _truncate)
        self._assert_withheld(_liveness.probe_pid_file(pid_file), pid_file)

    def test_failed_reread_withholds_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A second read that fails (Windows: the replacement's mandatory range
        lock) cannot confirm the first one."""
        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_text(_STALE_PAYLOAD, encoding="utf-8")
        real_read = _liveness._read_bounded_fd
        calls = 0

        def _read(fd, *args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise PermissionError(13, "simulated locked range")
            return real_read(fd, *args)

        monkeypatch.setattr(_liveness, "_read_bounded_fd", _read)
        self._contend_after(monkeypatch, lambda: None)
        state = _liveness.probe_pid_file(pid_file)

        assert calls == 2
        self._assert_withheld(state, pid_file)

    def test_unchanged_payload_keeps_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_text(_STALE_PAYLOAD, encoding="utf-8")

        self._contend_after(monkeypatch, lambda: None)
        state = _liveness.probe_pid_file(pid_file)

        assert state.alive is True
        assert (state.pid, state.port, state.started) == (
            111,
            18080,
            "2026-11-01T00:00:00+00:00",
        )
        assert state.payload_changed is False
        assert state.probe_error is None

    def test_cross_process_takeover_between_read_and_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Production ordering with a real holder: the probe reads the stale
        payload, a replacement takes the lock through ``lock_pid_file`` and
        publishes, then the probe's real lock attempt meets it. POSIX: the
        second read sees the new bytes. Windows: the mandatory range lock fails
        it. Either way the predecessor's pid is not reported."""
        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_text(_STALE_PAYLOAD, encoding="utf-8")
        go, published, release = _CTX.Event(), _CTX.Event(), _CTX.Event()
        p = _CTX.Process(
            target=_take_over_pid_file,
            args=(str(pid_file), _NEW_PAYLOAD, go, published, release),
        )
        p.start()
        real_lock = _liveness.portalocker.lock
        attempts = 0

        def _lock_after_takeover(fp, flags):
            nonlocal attempts
            attempts += 1
            go.set()
            assert published.wait(30), "the replacement never published"
            return real_lock(fp, flags)

        monkeypatch.setattr(_liveness.portalocker, "lock", _lock_after_takeover)
        try:
            state = _liveness.probe_pid_file(pid_file)
        finally:
            monkeypatch.undo()
            go.set()
            release.set()
            p.join(timeout=30)

        assert p.exitcode == 0
        assert attempts == 1
        self._assert_withheld(state, pid_file)


# ------------------------------------------- check_server_liveness (#1990)


class TestCheckServerLivenessStoreScope:
    """The liveness aggregate is store-scoped: with a ``db_path`` it must
    see this store's ``server-<digest>.pid`` and the transitional/legacy
    names, and must NOT report a *foreign* store's live server (#1990).

    In-process ``portalocker`` holders are sufficient here: ``flock`` /
    ``msvcrt.locking`` contention is per open handle, and the uninstall
    suite already relies on the same pattern (``_hold_pid_lock``).
    """

    @pytest.fixture()
    def rt(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Isolated runtime dir + HOME so probes never touch real state."""
        import os
        import tempfile

        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        xdg = tmp_path / "xdg"
        xdg.mkdir()
        if os.name != "nt":
            os.chmod(xdg, 0o700)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg))
        tmp_tmp = tmp_path / "tmp"
        tmp_tmp.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_tmp))

        from memtomem._runtime_paths import ensure_runtime_dir

        return ensure_runtime_dir()

    @contextlib.contextmanager
    def _hold(self, pid_file: Path):
        import portalocker

        pid_file.parent.mkdir(parents=True, exist_ok=True)
        if not pid_file.exists():
            pid_file.write_text("4242", encoding="utf-8")
        fp = open(pid_file, "rb+")
        try:
            portalocker.lock(fp, portalocker.LOCK_EX | portalocker.LOCK_NB)
            yield
        finally:
            try:
                portalocker.unlock(fp)
            except Exception:
                pass
            fp.close()

    @contextlib.contextmanager
    def _hold_shared(self, pid_file: Path):
        import portalocker

        pid_file.parent.mkdir(parents=True, exist_ok=True)
        if not pid_file.exists():
            pid_file.write_text("4242", encoding="utf-8")
        fp = open(pid_file, "rb+")
        try:
            portalocker.lock(fp, portalocker.LOCK_SH | portalocker.LOCK_NB)
            yield
        finally:
            try:
                portalocker.unlock(fp)
            except Exception:
                pass
            fp.close()

    def test_scoped_probe_sees_own_store_holder(self, rt: Path, tmp_path: Path):
        from memtomem._runtime_paths import server_pid_path
        from memtomem.cli._liveness import check_server_liveness

        db = tmp_path / "store" / "memtomem.db"
        with self._hold(rt / server_pid_path(db).name):
            state = check_server_liveness(db)

        assert state.alive is True
        assert state.pid_file is not None and state.pid_file.name == server_pid_path(db).name

    def test_scoped_probe_derives_its_pid_name_once(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """The branch and the file name come from one digest (#3421).

        Two derivations could disagree, for example when a link is replaced
        between them: the probe would then take the scoped branch, look at
        ``server.pid`` twice and report dead while this store's file is held.
        """
        import memtomem._runtime_paths as runtime_paths
        import memtomem.cli._liveness as liveness
        from memtomem._runtime_paths import server_pid_path

        db = tmp_path / "store" / "memtomem.db"
        expected = server_pid_path(db).name
        real = runtime_paths.store_pid_digest
        calls: list[object] = []

        def first_then_none(db_path):
            calls.append(db_path)
            return real(db_path) if len(calls) == 1 else None

        monkeypatch.setattr(runtime_paths, "store_pid_digest", first_then_none)
        monkeypatch.setattr(liveness, "store_pid_digest", first_then_none, raising=False)
        with self._hold(rt / expected):
            state = liveness.check_server_liveness(db)

        assert state.alive is True
        assert state.pid_file is not None and state.pid_file.name == expected
        assert len(calls) == 1

    def test_scoped_probe_fails_closed_when_the_runtime_dir_is_unresolvable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Naming the scoped file must not look up the runtime dir outside the
        probe's fail-closed handling (#3421)."""
        import memtomem._runtime_paths as runtime_paths
        import memtomem.cli._liveness as liveness

        def _boom():
            raise OSError("no runtime dir")

        monkeypatch.setattr(runtime_paths, "runtime_dir", _boom)
        monkeypatch.setattr(liveness, "runtime_dir", _boom)

        state = liveness.check_server_liveness(tmp_path / "store" / "memtomem.db")

        assert state.alive is True
        assert state.probe_error is not None

    def test_a_store_without_a_digest_still_sees_scoped_holders(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A supplied path whose digest is ``None`` scans every ``server-*.pid``,
        so a server that named its file before the path became unstat-able is
        still seen."""
        import memtomem._runtime_paths as runtime_paths
        import memtomem.cli._liveness as liveness

        monkeypatch.setattr(runtime_paths, "store_pid_digest", lambda db_path: None)
        monkeypatch.setattr(liveness, "store_pid_digest", lambda db_path: None, raising=False)
        held = rt / "server-aaaaaaaaaaaaaaaa.pid"
        with self._hold(held):
            state = liveness.check_server_liveness(tmp_path / "store" / "memtomem.db")

        assert state.alive is True
        assert state.pid_file is not None and state.pid_file.name == held.name

    def test_scoped_probe_ignores_foreign_store_holder(self, rt: Path, tmp_path: Path):
        from memtomem._runtime_paths import server_pid_path
        from memtomem.cli._liveness import check_server_liveness

        mine = tmp_path / "store" / "memtomem.db"
        other = tmp_path / "other" / "memtomem.db"
        with self._hold(rt / server_pid_path(other).name):
            state = check_server_liveness(mine)

        assert state.alive is False, (
            "a live server on a different store must not gate work on this one"
        )

    def test_scoped_probe_still_sees_transitional_bare_holder(self, rt: Path, tmp_path: Path):
        from memtomem.cli._liveness import check_server_liveness

        db = tmp_path / "store" / "memtomem.db"
        with self._hold(rt / "server.pid"):
            state = check_server_liveness(db)

        assert state.alive is True, (
            "a pre-#1990 server's bare server.pid cannot be attributed to a "
            "store and must keep refusing fail-closed"
        )

    def test_store_agnostic_probe_globs_scoped_files(self, rt: Path, tmp_path: Path):
        from memtomem._runtime_paths import server_pid_path
        from memtomem.cli._liveness import check_server_liveness

        db = tmp_path / "store" / "memtomem.db"
        with self._hold(rt / server_pid_path(db).name):
            state = check_server_liveness()

        assert state.alive is True, (
            "the no-db_path arm (mm upgrade) must find per-store pid files via glob"
        )

    def test_store_agnostic_compat_probe_still_short_circuits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        first = tmp_path / "server-aaaaaaaaaaaaaaaa.pid"
        second = tmp_path / "server-bbbbbbbbbbbbbbbb.pid"
        seen: list[Path] = []
        monkeypatch.setattr(liveness, "_glob_server_pid_files", lambda: ([first, second], "rt"))

        def probe(path: Path):
            seen.append(path)
            return liveness.ServerState(alive=True, pid=111, pid_file=path)

        monkeypatch.setattr(liveness, "probe_pid_file", probe)

        state = liveness.check_server_liveness()

        assert state.pid_file == first
        assert seen == [first]

    def test_store_agnostic_enumerator_returns_every_live_holder(self, rt: Path, tmp_path: Path):
        from memtomem._runtime_paths import server_pid_path
        from memtomem.cli._liveness import (
            check_server_liveness,
            enumerate_server_liveness_inventory,
        )

        store_a = tmp_path / "a" / "memtomem.db"
        store_b = tmp_path / "b" / "memtomem.db"
        pid_a = rt / server_pid_path(store_a).name
        pid_b = rt / server_pid_path(store_b).name
        stale = rt / "server-ffffffffffffffff.pid"
        pid_a.write_text("111", encoding="utf-8")
        pid_b.write_text("222", encoding="utf-8")
        stale.write_text("333", encoding="utf-8")

        with self._hold(pid_b), self._hold(pid_a):
            states, warning = enumerate_server_liveness_inventory()
            aggregate = check_server_liveness()

        expected = sorted((pid_a, pid_b))
        assert [state.pid_file for state in states] == expected
        if os.name != "nt":
            assert {state.pid for state in states} == {111, 222}
        else:
            assert all(state.pid in {111, 222, None} for state in states)
        assert aggregate.pid_file == expected[0]
        assert stale not in [state.pid_file for state in states]
        assert warning is None

    @pytest.mark.skipif(os.name == "nt", reason="legacy shared flock is POSIX-only")
    def test_legacy_probe_distinguishes_shared_alias_from_exclusive_holder(self, tmp_path: Path):
        from memtomem.cli._liveness import probe_legacy_pid_file

        legacy = tmp_path / ".server.pid"
        with self._hold_shared(legacy):
            shared = probe_legacy_pid_file(legacy)
        with self._hold(legacy):
            exclusive = probe_legacy_pid_file(legacy)

        assert shared.alive is True
        assert shared.legacy_lock_mode == "shared"
        assert exclusive.alive is True
        assert exclusive.legacy_lock_mode == "exclusive"

    @pytest.mark.skipif(os.name == "nt", reason="legacy shared flock is POSIX-only")
    def test_legacy_contended_probe_discards_pid_after_identity_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import portalocker

        from memtomem.cli import _liveness

        legacy = tmp_path / ".server.pid"
        legacy.write_text("987654\n", encoding="utf-8")
        monkeypatch.setattr(
            _liveness,
            "probe_pid_file",
            lambda _path: _liveness.ServerState(
                alive=True,
                pid=987654,
                pid_file=legacy,
            ),
        )

        real_verify = _liveness._verify_opened_regular
        calls = 0

        def _verify(fd, path, path_stat, parent_stat):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise _liveness._UnsafeProbePathError("simulated inode replacement")
            return real_verify(fd, path, path_stat, parent_stat)

        def _already_locked(*_args, **_kwargs):
            raise portalocker.AlreadyLocked("held")

        monkeypatch.setattr(_liveness, "_verify_opened_regular", _verify)
        monkeypatch.setattr(_liveness.portalocker, "lock", _already_locked)

        state = _liveness.probe_legacy_pid_file(legacy)

        assert calls == 2
        assert state.alive is True
        assert state.pid is None
        assert state.legacy_lock_mode is None
        assert state.probe_error is not None

    @pytest.mark.skipif(os.name == "nt", reason="legacy shared flock is POSIX-only")
    def test_shared_legacy_holder_does_not_gate(self, rt: Path, tmp_path: Path):
        """#2003: a shared legacy holder is a modern server's compatibility
        alias — that server is gated by its own runtime pid file, so the
        alias must not block work on an unrelated store sharing the HOME."""
        from memtomem._runtime_paths import legacy_server_pid_path
        from memtomem.cli._liveness import check_server_liveness

        db = tmp_path / "store" / "memtomem.db"
        with self._hold_shared(legacy_server_pid_path()):
            scoped = check_server_liveness(db)
            agnostic = check_server_liveness()

        assert scoped.alive is False, (
            "a shared legacy alias must not gate the store-scoped probe (#2003)"
        )
        assert agnostic.alive is False, (
            "a shared legacy alias must not gate the store-agnostic probe (#2003)"
        )

    @pytest.mark.skipif(os.name == "nt", reason="legacy shared flock is POSIX-only")
    def test_exclusive_legacy_holder_still_gates(self, rt: Path, tmp_path: Path):
        from memtomem._runtime_paths import legacy_server_pid_path
        from memtomem.cli._liveness import check_server_liveness

        db = tmp_path / "store" / "memtomem.db"
        with self._hold(legacy_server_pid_path()):
            scoped = check_server_liveness(db)
            agnostic = check_server_liveness()

        assert scoped.alive is True and scoped.pid_file == legacy_server_pid_path(), (
            "an exclusive legacy holder (pre-0.1.25 server) must still refuse"
        )
        assert agnostic.alive is True and agnostic.pid_file == legacy_server_pid_path()

    @pytest.mark.skipif(os.name == "nt", reason="legacy shared flock is POSIX-only")
    def test_unclassifiable_legacy_probe_fails_closed(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Pins the fail-closed guard against simplifying the shared-skip
        in ``_probe_legacy_gate`` to ``mode != "exclusive"`` — a probe that
        could not classify the lock has no evidence and must gate."""
        import memtomem.cli._liveness as liveness
        from memtomem._runtime_paths import legacy_server_pid_path

        broken = liveness.ServerState(
            alive=True,
            pid=None,
            pid_file=legacy_server_pid_path(),
            probe_error="legacy lock classification failed: boom",
        )
        monkeypatch.setattr(liveness, "probe_legacy_pid_file", lambda: broken)

        db = tmp_path / "store" / "memtomem.db"
        scoped = liveness.check_server_liveness(db)
        agnostic = liveness.check_server_liveness()

        assert scoped.alive is True and scoped.probe_error is not None
        assert agnostic.alive is True and agnostic.probe_error is not None

    def test_sees_server_in_a_transition_runtime_dir(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """A pre-#2037 server at a safe derivable root remains visible."""

        from memtomem._runtime_paths import server_pid_path
        from memtomem.cli._liveness import check_server_liveness

        sibling = tmp_path / "legacy-runtime"
        sibling.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            sibling.chmod(0o700)
        assert sibling != rt

        import memtomem.cli._liveness as liveness

        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [rt, sibling])

        db = tmp_path / "store" / "memtomem.db"
        with self._hold(sibling / server_pid_path(db).name):
            scoped = check_server_liveness(db)
            agnostic = check_server_liveness()

        assert scoped.alive is True, (
            "a live server in a transition runtime dir must gate this store"
        )
        assert agnostic.alive is True

    def test_runtime_candidates_cover_stable_and_transition_roots(self, tmp_path, monkeypatch):
        """Pins the stable-first transition set against a silent narrowing."""
        import tempfile

        from memtomem._runtime_paths import _is_safe_dir, candidate_runtime_dirs, runtime_dir

        monkeypatch.delenv("_MEMTOMEM_TEST_RUNTIME_DIR")
        if os.name == "nt":
            monkeypatch.setattr(
                "memtomem._runtime_paths._windows_local_app_data", lambda: tmp_path / "LocalAppData"
            )
        uid = os.geteuid() if hasattr(os, "geteuid") else 0
        dirs = candidate_runtime_dirs()

        assert dirs[0] == runtime_dir(), "the stable anchor must be probed first"
        assert Path(tempfile.gettempdir()) / f"memtomem-{uid}" in dirs
        if os.name != "nt":
            # Gated on the same safety check ``runtime_dir`` applies to
            # ``$XDG_RUNTIME_DIR``: a base that fails it is one no server
            # could have resolved to, and probing an unsearchable one would
            # fail closed and refuse every destructive command (#2003 review).
            systemd = Path(f"/run/user/{uid}")
            if _is_safe_dir(systemd):
                assert systemd / "memtomem" in dirs, (
                    "the systemd location must be probed for a server whose "
                    "XDG_RUNTIME_DIR this process cannot read"
                )
            else:
                assert systemd / "memtomem" not in dirs, (
                    "an unusable systemd base must not be probed — it fails "
                    "closed and blocks uninstall with no user remedy"
                )
        assert len(dirs) == len(set(dirs)), "candidates must be de-duplicated"

    def test_web_probe_sees_transition_runtime_root(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        legacy = tmp_path / "legacy-runtime"
        legacy.mkdir(mode=0o700)
        if os.name != "nt":
            legacy.chmod(0o700)
        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [rt, legacy])

        with self._hold(legacy / "web.pid"):
            state = liveness.check_web_liveness()

        assert state.alive is True
        assert state.pid_file == legacy / "web.pid"

    def test_unresolvable_pid_candidates_fail_closed(self, monkeypatch: pytest.MonkeyPatch):
        """A probe that cannot enumerate *where* a server might be has no
        evidence that none exists, so it must refuse rather than narrow the
        candidate set to the caller's own path (#2003 review)."""
        import memtomem.cli._liveness as liveness

        def _boom():
            raise OSError("no temp dir")

        monkeypatch.setattr(liveness, "candidate_runtime_dirs", _boom)

        scoped = liveness.check_server_liveness(Path("/tmp/store/memtomem.db"))
        agnostic = liveness.check_server_liveness()
        states, _warning = liveness.enumerate_server_liveness_inventory()

        assert scoped.alive is True and scoped.probe_error is not None
        assert agnostic.alive is True and agnostic.probe_error is not None
        assert any(s.probe_error is not None for s in states)

    @pytest.mark.requires_symlinks
    def test_symlinked_current_runtime_candidate_fails_closed(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        target = tmp_path / "redirect-target"
        target.mkdir(mode=0o700)
        target.chmod(0o700)
        (target / "server.pid").write_text("987654\n", encoding="utf-8")
        redirected = tmp_path / "runtime-link"
        redirected.symlink_to(target, target_is_directory=True)
        monkeypatch.setattr(liveness, "runtime_dir", lambda: redirected)
        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [redirected])

        state = liveness.check_server_liveness(Path("/tmp/store/memtomem.db"))

        assert state.alive is True
        assert state.pid is None
        assert state.probe_error is not None
        assert "symlink" in state.probe_error

    @pytest.mark.requires_symlinks
    def test_symlinked_speculative_runtime_candidate_is_skipped(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        target = tmp_path / "redirect-target"
        target.mkdir(mode=0o700)
        target.chmod(0o700)
        redirected = tmp_path / "runtime-link"
        redirected.symlink_to(target, target_is_directory=True)
        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [rt, redirected])

        state = liveness.check_server_liveness(Path("/tmp/store/memtomem.db"))

        assert state.alive is False
        assert state.probe_error is None
        assert state.probe_warning == f"skipped: {redirected} (symlink)"

    @pytest.mark.skipif(os.name == "nt", reason="POSIX runtime permission policy")
    def test_loose_speculative_runtime_candidate_is_skipped(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        loose = tmp_path / "loose-\x1b-runtime"
        loose.mkdir(mode=0o755)
        loose.chmod(0o755)
        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [rt, loose])

        files, detail = liveness._glob_server_pid_files()
        states, inventory_warning = liveness.enumerate_server_liveness_inventory()
        state = liveness.check_server_liveness(Path("/tmp/store/memtomem.db"))

        assert files == []
        assert states == []
        assert detail == f"skipped: {liveness.scrub_text(str(loose))} (unsafe permissions 0o755)"
        assert inventory_warning == detail
        assert "\x1b" not in detail
        assert "\\x1b" in detail
        assert state.alive is False
        assert state.probe_error is None
        assert state.probe_warning == detail

    def test_generic_skip_detail_is_bounded_without_splitting_scrub_escapes(self):
        import memtomem.cli._liveness as liveness

        candidate = Path("/tmp/speculative-runtime")
        detail = liveness._runtime_candidate_skip_detail(
            candidate,
            OSError("\x1b" * 31),
        )
        reason = detail.removeprefix(f"skipped: {candidate} (OSError: ").removesuffix(")")

        assert "\x1b" not in detail
        assert reason == "\\x1b" * 29 + "..."
        assert len(reason) <= liveness._SKIP_DETAIL_MAX_CHARS

    @pytest.mark.skipif(os.name == "nt", reason="POSIX runtime permission policy")
    def test_loose_current_runtime_candidate_fails_closed_and_scrubs_path(
        self, rt: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        loose = tmp_path / "loose-\x1b-runtime"
        loose.mkdir(mode=0o755)
        loose.chmod(0o755)
        monkeypatch.setattr(liveness, "runtime_dir", lambda: loose)
        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [loose])

        state = liveness.check_server_liveness(Path("/tmp/store/memtomem.db"))

        assert state.alive is True
        assert state.pid is None
        assert state.probe_error is not None
        assert "PermissionError" in state.probe_error
        assert "unsafe permissions" in state.probe_error
        assert "\x1b" not in state.probe_error
        assert "\\x1b" in state.probe_error

    def test_store_agnostic_probe_fails_closed_on_non_directory_candidate(
        self, rt: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        candidate = rt / "not-a-directory"
        candidate.write_text("occupied", encoding="utf-8")
        monkeypatch.setattr(liveness, "runtime_dir", lambda: candidate)
        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [candidate])

        files, detail = liveness._glob_server_pid_files()
        states, _warning = liveness.enumerate_server_liveness_inventory()
        state = liveness.check_server_liveness()

        assert files is None
        assert str(candidate) in detail
        assert len(states) == 1
        assert states[0].alive is True
        assert states[0].pid_file is None
        assert states[0].probe_error is not None
        assert str(candidate) in states[0].probe_error
        assert state.alive is True
        assert state.pid_file is None
        assert state.probe_error is not None
        assert str(candidate) in state.probe_error

    def test_store_pid_scan_surfaces_permission_error(
        self, rt: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [rt])
        real_scandir = os.scandir

        def _deny_scan(path):
            if Path(path) != rt:
                return real_scandir(path)
            raise PermissionError("unsearchable runtime dir")

        monkeypatch.setattr(liveness.os, "scandir", _deny_scan)

        files, detail = liveness._glob_server_pid_files()

        assert files is None
        assert str(rt) in detail
        assert "unsearchable runtime dir" in detail

    @pytest.mark.skipif(
        os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
        reason="requires permission bits enforced for a non-root POSIX user",
    )
    def test_store_pid_scan_fails_closed_on_real_permission_error(
        self, rt: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        pid_file = rt / "server-aaaaaaaaaaaaaaaa.pid"
        pid_file.write_text("4242", encoding="utf-8")
        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [rt])

        os.chmod(rt, 0o000)
        try:
            files, detail = liveness._glob_server_pid_files()
            states, _warning = liveness.enumerate_server_liveness_inventory()
            state = liveness.check_server_liveness()
        finally:
            os.chmod(rt, 0o700)

        assert files is None
        assert str(rt) in detail
        assert len(states) == 1
        assert states[0].alive is True
        assert states[0].pid_file is None
        assert states[0].probe_error is not None
        assert state.alive is True
        assert state.pid_file is None
        assert state.probe_error is not None
        assert pid_file.exists(), "the hidden pid file must not be mistaken for an absent file"

    def test_store_pid_scan_fails_closed_during_iteration(
        self, rt: Path, monkeypatch: pytest.MonkeyPatch
    ):
        import memtomem.cli._liveness as liveness

        class _Entry:
            name = "server-aaaaaaaaaaaaaaaa.pid"

        real_scandir = os.scandir

        @contextlib.contextmanager
        def _broken_scan(path):
            if Path(path) != rt:
                with real_scandir(path) as entries:
                    yield entries
                return

            def _entries():
                yield _Entry()
                raise PermissionError("runtime dir changed during scan")

            yield _entries()

        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [rt])
        monkeypatch.setattr(liveness.os, "scandir", _broken_scan)

        files, detail = liveness._glob_server_pid_files()

        assert files is None
        assert str(rt) in detail
        assert "runtime dir changed during scan" in detail

    def test_missing_runtime_candidate_is_empty(self, rt: Path, monkeypatch: pytest.MonkeyPatch):
        import memtomem.cli._liveness as liveness

        missing = rt / "missing"
        monkeypatch.setattr(liveness, "candidate_runtime_dirs", lambda: [missing])

        files, detail = liveness._glob_server_pid_files()
        states, warning = liveness.enumerate_server_liveness_inventory()
        state = liveness.check_server_liveness()

        assert files == []
        assert detail == ""
        assert states == []
        assert state.alive is False
        assert state.pid_file is None
        assert state.probe_error is None
        assert warning is None
        assert not missing.exists(), "read-only liveness probes must not create runtime dirs"


# ------------------------------------------------- portalocker version pin


#: The exact portalocker releases whose lock backends have been read (#2358).
#: ``_lock_errors`` names this set twice in prose, and its
#: ``isinstance(exc, AlreadyLocked)`` primary gate is only as good as the
#: reading, so the set is releases rather than minor series: a patch bump is
#: a source the classifier has not been checked against, and admitting it
#: would defeat the pin at exactly the moment it should fire.
#:
#: What was read, and how far the claim goes. In each release's *syscall
#: handlers*, contention becomes ``AlreadyLocked``: POSIX on
#: ``EACCES``/``EAGAIN``, msvcrt on errnos 13/16/33/36, Win32 on
#: ``ERROR_LOCK_VIOLATION``. It is not the wider claim that nothing else can
#: escape those calls — ``_lock_errors`` records the counter-case itself, that
#: 3.x re-raises a non-lock-violation ``pywintypes.error`` raw, which is why
#: ``LOCK_CALL_ERRORS_WIDE`` exists — and preparation work outside the
#: translating ``try`` can raise on its own terms.
#:
#: 4.2.0 and 4.3.0 were read directly for #2358: their
#: ``portalocker/portalocker.py`` and ``exceptions.py`` are byte-identical,
#: and 4.3.0's changes are confined to typing in ``types.py`` and
#: ``utils.py``. The 3.x and 4.0/4.1 entries are inherited from the narrower
#: claim this range replaces, not re-read here.
#:
#: 4.3.2 was checked against 4.3.0 in the published wheels: every module
#: except ``__main__.py`` and ``redis.py`` is byte-identical, lockers
#: included. ``import portalocker`` does import ``redis.py``, but its
#: top-level changes are docstring prose; the executable ones sit inside
#: ``RedisLock`` methods, which the file-lock path never calls. 4.3.1 was
#: never read on its own, so it stays out.
#:
#: 4.4.0 was checked against 4.3.2 the same way: every module except
#: ``utils.py`` is byte-identical, lockers and ``redis.py`` included. The
#: ``utils.py`` changes are docstring prose plus a bool-argument
#: ``DeprecationWarning`` inside ``LockBase.__init__``; memtomem calls the
#: module-level ``portalocker.lock``/``unlock`` and never constructs a
#: ``LockBase`` subclass (``Lock``, ``RLock``, ``BoundedSemaphore``, ...).
#:
#: 4.4.1 and 4.4.2 were checked against 4.4.0 the same way: every module
#: except ``utils.py`` is byte-identical, lockers and ``redis.py`` included,
#: and the two are byte-identical to each other in every module. The
#: ``utils.py`` changes are docstring prose plus ``path = path.absolute()``
#: inside ``open_atomic``, which memtomem never calls. Installing 4.3.1 to
#: confirm this pin still rejects it is not a reading of its backend.
#:
#: 4.5.0 was checked against 4.4.2 the same way: ``__init__.py``,
#: ``portalocker.py`` (all the lockers), ``exceptions.py``, ``constants.py``
#: and ``types.py`` are byte-identical, so the module-level ``lock`` and
#: ``unlock`` that memtomem's production code calls did not change.
#: ``utils.py`` and ``redis.py`` did, inside and outside their classes: the
#: semaphores no longer ask for the temporary directory at import, and the
#: fork hook, registered as before, now also calls a method of each live lock
#: object. Only a test constructs one (``portalocker.Lock``).
VERIFIED_PORTALOCKER_RELEASES = (
    "3.0.0",
    "3.1.0",
    "3.1.1",
    "3.2.0",
    "4.0.0",
    "4.1.0",
    "4.2.0",
    "4.3.0",
    "4.3.2",
    "4.4.0",
    "4.4.1",
    "4.4.2",
    "4.5.0",
)

#: A run of releases as the prose spells them: slash-joined within a major
#: series, the series joined by " and ".
_RANGE_RUN = re.compile(
    r"\d+\.\d+\.\d+(?:/\d+\.\d+\.\d+)*(?: and \d+\.\d+\.\d+(?:/\d+\.\d+\.\d+)*)*"
)


def _documented_range_phrase(releases: tuple[str, ...]) -> str:
    """Render *releases* the way ``_lock_errors`` spells the range in prose."""
    by_major: dict[str, list[str]] = {}
    for release in releases:
        by_major.setdefault(release.split(".")[0], []).append(release)
    return " and ".join("/".join(series) for series in by_major.values())


def _stated_range(text: str) -> str:
    """The longest release run *text* states, whitespace- and ``#``-collapsed.

    Longest rather than first, and compared whole by the caller: a substring
    search accepts prose naming a range that merely *starts* the same, in
    either direction — a set short of ``4.3.0`` renders a prefix of the
    documented phrase, and prose extended with " and 5.0.0" still contains
    the phrase. Taking the maximal run and comparing it for equality is what
    makes both fail.
    """
    flattened = re.sub(r"[\s#]+", " ", text)
    runs = _RANGE_RUN.findall(flattened)
    return max(runs, key=len) if runs else ""


class TestPortalockerVerifiedRange:
    """The verified-range claim in ``_lock_errors`` is a pin, not a memory.

    Both sites had drifted two releases behind the lockfile before #2358 —
    the comment said "3.0 through 4.1" while CI ran 4.3.0, so the paragraph
    telling the next reader how far the ``isinstance`` gate had been checked
    was, by its own words, describing an unverified install. Nothing caught
    it because nothing asserted it. These assertions lock the claim, the set
    behind it, and the installed release to each other, so a dependency bump
    fails here instead of quietly making the prose staler.
    """

    def test_installed_portalocker_is_a_verified_release(self):
        import portalocker

        assert portalocker.__version__ in VERIFIED_PORTALOCKER_RELEASES, (
            f"portalocker {portalocker.__version__} is not one of the releases "
            f"`_lock_errors.py` claims to have source-verified "
            f"({_documented_range_phrase(VERIFIED_PORTALOCKER_RELEASES)}). "
            "Read that release's lockers — the POSIX errno mapping, the msvcrt "
            "errno set, and the Win32 else-branch that must wrap in "
            "LockException — then extend VERIFIED_PORTALOCKER_RELEASES and the "
            "two range claims in `_lock_errors.py` together. Do not widen the "
            "range without reading the backend: the claim is what the pin "
            "protects. An exact match is deliberate — a patch release is a "
            "source nobody has checked."
        )

    def test_both_range_claims_name_the_verified_releases(self):
        """Each site is extracted and compared whole, not counted.

        ``_lock_errors`` states the range twice — a module-level comment
        above ``CONTENTION_ERRNOS`` and the ``is_lock_contention`` docstring
        — and only one is reachable through ``__doc__``. Counting matches
        across the module would pass with both in one site and none in the
        other, so each is read on its own and its whole stated range compared
        against the one derived from ``VERIFIED_PORTALOCKER_RELEASES``.
        """
        import inspect

        import memtomem._lock_errors as lock_errors

        expected = _documented_range_phrase(VERIFIED_PORTALOCKER_RELEASES)
        source = inspect.getsource(lock_errors)
        comment = source[: source.index("CONTENTION_ERRNOS")].rsplit("\n\n", 1)[-1]

        assert _stated_range(comment) == expected, (
            f"the comment above CONTENTION_ERRNOS states "
            f"{_stated_range(comment)!r}, not {expected!r}. It and the "
            "is_lock_contention docstring must move together with "
            "VERIFIED_PORTALOCKER_RELEASES."
        )
        docstring = lock_errors.is_lock_contention.__doc__ or ""
        assert _stated_range(docstring) == expected, (
            f"the is_lock_contention docstring states "
            f"{_stated_range(docstring)!r}, not {expected!r}. It and the "
            "comment above CONTENTION_ERRNOS must move together with "
            "VERIFIED_PORTALOCKER_RELEASES."
        )


_POSIX_ONLY = pytest.mark.skipif(
    os.name == "nt", reason="deletes or replaces a file another handle has open"
)


def _is_lifecycle_barrier(fp: object) -> bool:
    """The helper takes the shared lifecycle barrier through the same
    ``portalocker.lock`` before it locks the pid file."""
    return str(getattr(fp, "name", "")).endswith("lifecycle.lock")


class TestUnlinkStalePidFile:
    """``unlink_stale_pid_file`` deletes a pid file only after locking it, and
    only the file it locked (#2595). POSIX deletes while the lock is held;
    Windows just after releasing it (#2610)."""

    def test_unlocked_file_is_removed(self, tmp_path: Path) -> None:
        from memtomem.cli._liveness import unlink_stale_pid_file

        pid_file = tmp_path / "web.pid"
        pid_file.write_text("4242\n")
        assert unlink_stale_pid_file(pid_file) == "removed"
        assert not pid_file.exists()

    def test_missing_file(self, tmp_path: Path) -> None:
        from memtomem.cli._liveness import unlink_stale_pid_file

        assert unlink_stale_pid_file(tmp_path / "web.pid") == "missing"
        assert unlink_stale_pid_file(tmp_path / "absent-dir" / "web.pid") == "missing"

    def test_file_locked_by_another_process_is_kept(self, tmp_path: Path) -> None:
        from memtomem.cli._liveness import unlink_stale_pid_file

        pid_file = tmp_path / "server.pid"
        q = _CTX.Queue()
        release = _CTX.Event()
        p = _CTX.Process(target=_hold_pid_lock_until_released, args=(str(pid_file), release, q))
        p.start()
        try:
            assert q.get(timeout=10) == "locked"
            assert unlink_stale_pid_file(pid_file) == "held"
            assert pid_file.exists()
        finally:
            release.set()
            p.join(timeout=10)
            if p.is_alive():
                p.terminate()
                p.join(timeout=5)
        assert p.exitcode == 0
        # Read after the holder let go: Windows blocks reads through a locked range.
        assert pid_file.read_text() == "4242"

    @_POSIX_ONLY
    def test_holds_the_lifecycle_barrier_while_deleting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``mm uninstall`` moves server pid files away while it holds the
        lifecycle barrier exclusive, without their locks. Holding the barrier
        shared across the check and the delete keeps that move, and a new file
        at the same name, out of the gap between them."""
        from memtomem import _instance_registry
        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_text("4242\n")
        real_unlink = os.unlink
        excluded: list[bool] = []

        def unlink_and_try_the_barrier(path: object, *args: object, **kwargs: object) -> None:
            if Path(os.fspath(path)) == pid_file:  # type: ignore[arg-type]
                try:
                    held = _instance_registry.acquire_uninstall_lifecycle_barrier(timeout_s=0)
                except _instance_registry.BarrierTimeout:
                    excluded.append(True)
                else:
                    held.release()
                    excluded.append(False)
            real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

        with monkeypatch.context() as m:
            m.setattr(_liveness.os, "unlink", unlink_and_try_the_barrier)
            outcome = _liveness.unlink_stale_pid_file(pid_file)

        assert outcome == "removed"
        assert excluded == [True]

    @_POSIX_ONLY
    def test_waits_out_an_uninstall_then_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem import _instance_registry
        from memtomem.cli import _liveness

        pid_file = tmp_path / "server.pid"
        pid_file.write_text("4242\n")
        monkeypatch.setattr(_instance_registry, "_BARRIER_TIMEOUT_S", 0.2)
        uninstall = _instance_registry.acquire_uninstall_lifecycle_barrier()
        try:
            with pytest.raises(_instance_registry.BarrierTimeout):
                _liveness.unlink_stale_pid_file(pid_file)
        finally:
            uninstall.release()
        assert pid_file.read_text() == "4242\n"

    @_POSIX_ONLY
    def test_unlinks_while_still_holding_the_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The delete must happen before the lock is released. Once released,
        a replacement can lock this same file, and the delete would remove the
        file it holds. At the moment of the delete, a second lock attempt must
        still be refused."""
        import portalocker

        from memtomem.cli import _liveness

        pid_file = tmp_path / "web.pid"
        pid_file.write_text("4242\n")
        real_unlink = os.unlink
        refused: list[bool] = []

        def unlink_and_try_to_lock(path: object, *args: object, **kwargs: object) -> None:
            if Path(os.fspath(path)) == pid_file:  # type: ignore[arg-type]
                with open(pid_file, "rb+") as rival:
                    try:
                        portalocker.lock(rival, portalocker.LOCK_EX | portalocker.LOCK_NB)
                    except (portalocker.AlreadyLocked, BlockingIOError):
                        refused.append(True)
                    else:
                        portalocker.unlock(rival)
                        refused.append(False)
            real_unlink(path, *args, **kwargs)  # type: ignore[arg-type]

        with monkeypatch.context() as m:
            m.setattr(_liveness.os, "unlink", unlink_and_try_to_lock)
            outcome = _liveness.unlink_stale_pid_file(pid_file)

        assert outcome == "removed"
        assert refused == [True]
        assert not pid_file.exists()

    @_POSIX_ONLY
    @pytest.mark.parametrize("recreate", [True, False], ids=["recreated", "deleted"])
    def test_path_that_changed_after_the_lock_is_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recreate: bool
    ) -> None:
        """A replacement deleted the locked file and (maybe) created its own
        before this checked. Only the replacement's file may remain."""
        import portalocker

        from memtomem.cli import _liveness

        pid_file = tmp_path / "web.pid"
        pid_file.write_text("4242\n")
        real_lock = portalocker.lock

        def lock_then_replace(fp: object, flags: object) -> None:
            real_lock(fp, flags)  # type: ignore[arg-type]
            if _is_lifecycle_barrier(fp):
                return
            pid_file.unlink()
            if recreate:
                pid_file.write_text("5151\n")

        monkeypatch.setattr(_liveness.portalocker, "lock", lock_then_replace)
        assert _liveness.unlink_stale_pid_file(pid_file) == "replaced"
        if recreate:
            assert pid_file.read_text() == "5151\n"
        else:
            assert not pid_file.exists()

    @_POSIX_ONLY
    @pytest.mark.parametrize("with_pid_file", [False, True], ids=["empty", "own-pid-file"])
    def test_swapped_parent_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_pid_file: bool
    ) -> None:
        """A parent directory swapped after the lock must raise, not read as
        "replaced": the caller would then trust the new directory."""
        import portalocker

        from memtomem.cli import _liveness

        runtime = tmp_path / "runtime"
        runtime.mkdir()
        pid_file = runtime / "web.pid"
        pid_file.write_text("4242\n")
        moved = tmp_path / "moved"
        real_lock = portalocker.lock

        def lock_then_swap_parent(fp: object, flags: object) -> None:
            real_lock(fp, flags)  # type: ignore[arg-type]
            if _is_lifecycle_barrier(fp):
                return
            runtime.rename(moved)
            runtime.mkdir()
            if with_pid_file:
                pid_file.write_text("5151\n")

        monkeypatch.setattr(_liveness.portalocker, "lock", lock_then_swap_parent)
        with pytest.raises(_liveness.UnsafeProbePathError):
            _liveness.unlink_stale_pid_file(pid_file)
        assert (moved / "web.pid").read_text() == "4242\n"
        if with_pid_file:
            assert pid_file.read_text() == "5151\n"

    @pytest.mark.requires_symlinks
    def test_symlink_is_refused_and_its_target_kept(self, tmp_path: Path) -> None:
        from memtomem.cli._liveness import UnsafeProbePathError, unlink_stale_pid_file

        target = tmp_path / "elsewhere"
        target.write_text("keep\n")
        pid_file = tmp_path / "web.pid"
        pid_file.symlink_to(target)
        with pytest.raises(UnsafeProbePathError):
            unlink_stale_pid_file(pid_file)
        assert pid_file.is_symlink()
        assert target.read_text() == "keep\n"

    def test_lock_call_failure_raises_oserror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import portalocker

        from memtomem.cli import _liveness

        pid_file = tmp_path / "web.pid"
        pid_file.write_text("4242\n")

        real_lock = portalocker.lock

        def failing_lock(fp: object, flags: object) -> None:
            if _is_lifecycle_barrier(fp):
                real_lock(fp, flags)  # type: ignore[arg-type]
                return
            raise portalocker.LockException("backend failure")

        monkeypatch.setattr(_liveness.portalocker, "lock", failing_lock)
        with pytest.raises(OSError):
            _liveness.unlink_stale_pid_file(pid_file)
        assert pid_file.read_text() == "4242\n"

    def test_raw_non_oserror_lock_failure_is_normalized(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """portalocker 3.x can re-raise a raw ``pywintypes.error`` on Windows
        (``_lock_errors.LOCK_CALL_ERRORS_WIDE``). It must reach callers as
        ``OSError``, which ``mm web`` and ``mm upgrade`` handle."""
        import portalocker

        from memtomem.cli import _liveness

        class RawWin32Error(Exception):
            winerror = 5  # ERROR_ACCESS_DENIED, not a lock violation

        pid_file = tmp_path / "web.pid"
        pid_file.write_text("4242\n")
        real_lock = portalocker.lock

        def raw_failure(fp: object, flags: object) -> None:
            if _is_lifecycle_barrier(fp):
                real_lock(fp, flags)  # type: ignore[arg-type]
                return
            raise RawWin32Error("access denied")

        monkeypatch.setattr(
            _liveness, "LOCK_CALL_ERRORS_WIDE", (*_liveness.LOCK_CALL_ERRORS_WIDE, RawWin32Error)
        )
        monkeypatch.setattr(_liveness.portalocker, "lock", raw_failure)
        with pytest.raises(OSError, match="stale pid lock failed"):
            _liveness.unlink_stale_pid_file(pid_file)
        assert pid_file.read_text() == "4242\n"

    @pytest.mark.skipif(os.name != "nt", reason="Windows sharing-violation semantics")
    def test_windows_file_opened_after_the_release_reads_as_held(self, tmp_path: Path) -> None:
        """On Windows the lock is released just before the delete. A new owner
        that has the file open by then makes the delete fail with a sharing
        violation; the file must be kept and reported as ``held``."""
        from memtomem.cli._liveness import unlink_stale_pid_file

        pid_file = tmp_path / "web.pid"
        pid_file.write_text("4242\n")
        with open(pid_file, "rb+"):  # open, not locked: our lock succeeds
            assert unlink_stale_pid_file(pid_file) == "held"
        assert pid_file.read_text() == "4242\n"


class _SharingViolation(PermissionError):
    """``PermissionError`` shaped like Windows ``ERROR_SHARING_VIOLATION``."""

    winerror = 32


class TestDeleteReleasedPidFile:
    """The Windows delete step of ``unlink_stale_pid_file`` (#2610), which runs
    after the lock is released. Mapped on every platform through a stand-in
    ``os.unlink``, because only the Windows shard can raise the real errors."""

    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (None, "removed"),
            (FileNotFoundError(2, "No such file or directory"), "replaced"),
            (_SharingViolation(13, "The process cannot access the file"), "held"),
        ],
        ids=["deleted", "gone", "sharing-violation"],
    )
    def test_outcomes(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        error: BaseException | None,
        expected: str,
    ) -> None:
        from memtomem.cli import _liveness

        calls: list[object] = []

        def fake_unlink(path: object) -> None:
            calls.append(path)
            if error is not None:
                raise error

        monkeypatch.setattr(_liveness.os, "unlink", fake_unlink)
        pid_file = tmp_path / "web.pid"
        assert _liveness._delete_released_pid_file(pid_file) == expected
        assert calls == [pid_file]

    def test_other_permission_errors_propagate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An ACL or read-only refusal is not a new owner: it must not read as
        ``held``, which would tell the user a Web UI is starting."""
        from memtomem.cli import _liveness

        def denied(path: object) -> None:
            raise PermissionError(13, "Access is denied")

        monkeypatch.setattr(_liveness.os, "unlink", denied)
        with pytest.raises(PermissionError):
            _liveness._delete_released_pid_file(tmp_path / "web.pid")
