"""Shielded settlement variants (#1803, #1806, #1936).

Three helpers differ only in what they *raise* versus *hand back*:

===========================  ==================  ====================
variant                      worker failure      cancellation
===========================  ==================  ====================
``settle_shielded``          raises              raises
``settle_shielded_result``   logs, returns None  returns
``settle_shielded_value``    raises              returns (with value)
===========================  ==================  ====================

The distinction is load-bearing rather than cosmetic: the lifecycle
barrier (#1936) fails closed, so an acquisition failure reaching it as
``None`` — the ``_result`` variant's contract — would let server startup
continue past an in-flight uninstall and reopen the TOCTOU the barrier
exists to close.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import anyio
import pytest

from memtomem._settlement import (
    drain_thread_write,
    settle_async_outcome,
    settle_shielded,
    settle_shielded_result,
    settle_shielded_value,
    settle_thread_write,
)


async def _ok(value: object) -> object:
    return value


async def _boom(exc: BaseException) -> object:
    raise exc


class TestFailurePolarity:
    """The axis that separates the three variants."""

    @pytest.mark.asyncio
    async def test_value_variant_raises_the_original_failure(self) -> None:
        """Fail-closed callers need the actionable error itself — a
        ``PermissionError`` naming the unusable path, not ``None``."""
        boom = PermissionError(13, "runtime dir is not writable")
        future = asyncio.ensure_future(_boom(boom))
        with pytest.raises(PermissionError) as excinfo:
            await settle_shielded_value(future, what="probe")
        assert excinfo.value is boom

    @pytest.mark.asyncio
    async def test_result_variant_swallows_the_failure(self) -> None:
        """Contrast pin: this is why the barrier cannot use it."""
        future = asyncio.ensure_future(_boom(RuntimeError("nope")))
        result, cancelled = await settle_shielded_result(future, what="probe")
        assert result is None
        assert cancelled is None

    @pytest.mark.asyncio
    async def test_value_variant_returns_the_result_on_success(self) -> None:
        future = asyncio.ensure_future(_ok("handle"))
        result, cancelled = await settle_shielded_value(future, what="probe")
        assert result == "handle"
        assert cancelled is None


class TestCancellationPrecedence:
    @pytest.mark.asyncio
    async def test_success_plus_cancellation_hands_back_both(self) -> None:
        """The #1936 case: a handle acquired just as cancellation lands
        must reach the caller so it can be stored (and later released)
        *before* the caller re-raises the cancellation itself."""

        async def slow() -> str:
            await asyncio.sleep(0.2)
            return "handle"

        future = asyncio.ensure_future(slow())

        async def settle() -> tuple[object, asyncio.CancelledError | None]:
            return await settle_shielded_value(future, what="probe")

        task = asyncio.create_task(settle())
        await asyncio.sleep(0.05)
        task.cancel()
        result, cancelled = await task
        assert result == "handle", "the acquired value was dropped on the floor"
        assert isinstance(cancelled, asyncio.CancelledError)

    @pytest.mark.asyncio
    async def test_cancellation_wins_over_a_failure(self) -> None:
        """Shutdown paths rely on observing ``CancelledError``; a surprise
        teardown exception there would masquerade as a crash."""

        async def slow_boom() -> object:
            await asyncio.sleep(0.2)
            raise RuntimeError("worker failed")

        future = asyncio.ensure_future(slow_boom())

        async def settle() -> tuple[object, asyncio.CancelledError | None]:
            return await settle_shielded_value(future, what="probe")

        task = asyncio.create_task(settle())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_repeated_cancellation_preserves_the_first_instance(self) -> None:
        """A ``task.cancel(msg)`` message must survive settlement rather
        than being overwritten by a later bare cancel."""

        async def slow() -> str:
            await asyncio.sleep(0.3)
            return "handle"

        future = asyncio.ensure_future(slow())

        async def settle() -> tuple[object, asyncio.CancelledError | None]:
            return await settle_shielded_value(future, what="probe")

        task = asyncio.create_task(settle())
        await asyncio.sleep(0.05)
        task.cancel("first")
        await asyncio.sleep(0.05)
        task.cancel("second")
        _, cancelled = await task
        assert cancelled is not None
        assert cancelled.args == ("first",)


class TestSharedShieldContract:
    @pytest.mark.asyncio
    async def test_worker_is_never_cancelled_by_the_awaiter(self) -> None:
        """The shield is the whole point: a worker that cannot be
        interrupted must finish even when its awaiter is cancelled."""
        finished: list[str] = []

        async def slow() -> str:
            await asyncio.sleep(0.2)
            finished.append("done")
            return "handle"

        future = asyncio.ensure_future(slow())

        async def settle() -> tuple[object, asyncio.CancelledError | None]:
            return await settle_shielded_value(future, what="probe")

        task = asyncio.create_task(settle())
        await asyncio.sleep(0.05)
        task.cancel()
        await task
        assert finished == ["done"]

    @pytest.mark.asyncio
    async def test_strict_variant_still_raises_both(self) -> None:
        """Guard against the three variants drifting into each other."""
        future = asyncio.ensure_future(_boom(RuntimeError("nope")))
        with pytest.raises(RuntimeError):
            await settle_shielded(future, what="probe")


class TestThreadWriteSettlement:
    """Contract for ``settle_thread_write`` and ``drain_thread_write`` (#4038)."""

    @pytest.mark.asyncio
    async def test_returns_none_result_when_cancelled_while_running(self) -> None:
        """A worker returning ``None`` must still report completion rather than
        being confused with a dropped or failed run."""
        entered = threading.Event()
        release = threading.Event()

        def worker() -> None:
            entered.set()
            assert release.wait(10)
            return None

        async def run() -> tuple[None, asyncio.CancelledError | None]:
            return await settle_thread_write("none return", worker)

        task = asyncio.create_task(run())
        assert await asyncio.to_thread(entered.wait, 10)
        task.cancel("stop")
        await asyncio.wait({task}, timeout=0.05)
        assert not task.done()
        release.set()
        result, cancelled = await task
        assert result is None
        assert isinstance(cancelled, asyncio.CancelledError)
        assert cancelled.args == ("stop",)

    @pytest.mark.asyncio
    async def test_settle_thread_write_drops_queued_work_on_cancel(self) -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        blocker_release = threading.Event()
        blocker_entered = threading.Event()
        ran: list[str] = []

        def occupy() -> None:
            blocker_entered.set()
            assert blocker_release.wait(10)

        blocker = loop.run_in_executor(None, occupy)
        while not blocker_entered.is_set():
            await asyncio.sleep(0.005)

        task = asyncio.create_task(settle_thread_write("queued write", lambda: ran.append("ran")))
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.wait({task}, timeout=0.05)
        assert not task.done()
        blocker_release.set()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            await blocker
        assert ran == []

    @pytest.mark.asyncio
    async def test_drain_thread_write_runs_queued_work_on_cancel(self) -> None:
        """Rollbacks must still run even if cancelled before reaching a worker."""
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        blocker_release = threading.Event()
        blocker_entered = threading.Event()
        ran: list[str] = []

        def occupy() -> None:
            blocker_entered.set()
            assert blocker_release.wait(10)

        blocker = loop.run_in_executor(None, occupy)
        while not blocker_entered.is_set():
            await asyncio.sleep(0.005)

        task = asyncio.create_task(
            drain_thread_write("queued rollback", lambda: (ran.append("ran"), "ok")[1])
        )
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.wait({task}, timeout=0.05)
        assert not task.done()
        blocker_release.set()
        try:
            result, cancelled = await task
        finally:
            await blocker
        assert ran == ["ran"]
        assert result == "ok"
        assert isinstance(cancelled, asyncio.CancelledError)

    @pytest.mark.asyncio
    async def test_redelivered_anyio_cancel_does_not_spin(self, monkeypatch) -> None:
        entered = threading.Event()
        release = threading.Event()
        waits: list[None] = []
        real_shield = asyncio.shield

        def counting_shield(*args, **kwargs):
            waits.append(None)
            return real_shield(*args, **kwargs)

        def worker() -> str:
            entered.set()
            assert release.wait(10)
            return "ok"

        scope = anyio.CancelScope()

        async def run() -> tuple[str, asyncio.CancelledError | None]:
            with scope:
                return await settle_thread_write("scoped", worker)
            raise AssertionError("unreachable")

        task = asyncio.create_task(run())
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            monkeypatch.setattr(asyncio, "shield", counting_shield)
            scope.cancel()
            await asyncio.wait({task}, timeout=0.1)
            assert not task.done()
            assert len(waits) == 1
            release.set()
            result, cancelled = await task
            assert result == "ok"
            assert isinstance(cancelled, asyncio.CancelledError)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_worker_exception_without_cancel_propagates(self) -> None:
        boom = ValueError("bad span")

        def worker() -> None:
            raise boom

        with pytest.raises(ValueError) as excinfo:
            await settle_thread_write("failing write", worker)
        assert excinfo.value is boom

    @pytest.mark.asyncio
    async def test_cancellation_wins_when_worker_raises_and_logs(self, caplog) -> None:
        entered = threading.Event()
        release = threading.Event()

        def worker() -> None:
            entered.set()
            assert release.wait(10)
            raise RuntimeError("boom")

        task = asyncio.create_task(settle_thread_write("failing write", worker))
        assert await asyncio.to_thread(entered.wait, 10)
        task.cancel("first")
        await asyncio.wait({task}, timeout=0.05)
        release.set()
        with pytest.raises(asyncio.CancelledError) as excinfo:
            await task
        assert excinfo.value.args == ("first",)
        assert any(
            r.name == "memtomem._settlement" and r.exc_info and r.exc_info[0] is RuntimeError
            for r in caplog.records
        )


class TestAsyncOutcomeSettlement:
    """Contract for ``settle_async_outcome`` (#4275)."""

    @pytest.mark.asyncio
    async def test_survives_anyio_cancel_and_repeated_task_cancel(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def work() -> str:
            started.set()
            await release.wait()
            return "done"

        scope = anyio.CancelScope()

        async def runner():
            with scope:
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    return await settle_async_outcome("async work", work())
            raise AssertionError("unreachable")

        task = asyncio.create_task(runner())
        try:
            await asyncio.sleep(0.01)
            scope.cancel()
            await started.wait()
            task.cancel("first")
            await asyncio.sleep(0.01)
            task.cancel("second")
            await asyncio.sleep(0.01)
            assert not task.done()
            release.set()
            outcome = await asyncio.wait_for(task, timeout=5)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert outcome.ok
        assert outcome.value == "done"
        assert outcome.error is None
        assert isinstance(outcome.cancelled, asyncio.CancelledError)
        assert outcome.cancelled.args == ("first",)

    @pytest.mark.asyncio
    async def test_preserves_error_alongside_cancellation(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        boom = RuntimeError("writer busy")

        async def work() -> str:
            started.set()
            await release.wait()
            raise boom

        async def runner():
            return await settle_async_outcome("failing async work", work())

        task = asyncio.create_task(runner())
        try:
            await started.wait()
            task.cancel("cancel-msg")
            await asyncio.sleep(0.01)
            assert not task.done()
            release.set()
            outcome = await asyncio.wait_for(task, timeout=5)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

        assert not outcome.ok
        assert outcome.value is None
        assert outcome.error is boom
        assert isinstance(outcome.cancelled, asyncio.CancelledError)
        assert outcome.cancelled.args == ("cancel-msg",)
