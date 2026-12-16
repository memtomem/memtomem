"""Health watchdog — periodic background health monitoring and auto-maintenance."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from memtomem.scheduler.jobs import JOB_KINDS, run_job, run_outcome, stored_params
from memtomem.server.background import loop_task_error_cb, stop_loop_task
from memtomem.server.health_checks import (
    DEEP_CHECKS,
    DIAGNOSTIC_CHECKS,
    HEARTBEAT_CHECKS,
    check_trend_comparison,
)
from memtomem.server.health_maintenance import MaintenanceExecutor
from memtomem.server.health_store import HealthSnapshot, HealthStore

if TYPE_CHECKING:
    from memtomem.config import HealthWatchdogConfig, SchedulerConfig
    from memtomem.server.context import AppContext

logger = logging.getLogger(__name__)

_CHECK_TIMEOUT = 30.0  # per-check timeout

# Checks whose highest tier is "warning" by design, so auto-maintenance has to act
# there or never act at all. ``check_search_cache_size`` tops out at "warning"
# above 40 entries, and the search pipeline self-evicts above 50, leaving no room
# for a critical threshold that a live process would ever reach.
_WARNING_TIER_MAINTENANCE = frozenset({"search_cache_size"})


class HealthWatchdog:
    """Coordinates periodic health checks and auto-maintenance."""

    def __init__(
        self,
        app: AppContext,
        config: HealthWatchdogConfig,
        scheduler_config: SchedulerConfig | None = None,
    ) -> None:
        self._app = app
        self._config = config
        self._scheduler_config = scheduler_config
        self._store: HealthStore | None = None
        self._maintenance: MaintenanceExecutor | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if not self._config.enabled:
            return

        from memtomem.storage.sqlite_helpers import open_storage_db_path

        try:
            storage: object | None = self._app.storage
        except RuntimeError:
            storage = None
        db_path = open_storage_db_path(storage, self._app.config.storage.sqlite_path)
        self._store = HealthStore(db_path, self._config.max_snapshots)
        self._store.initialize()
        self._maintenance = MaintenanceExecutor(self._app, self._config)
        self._task = asyncio.create_task(self._run_loop(), name="memtomem-health-watchdog")
        self._task.add_done_callback(loop_task_error_cb)
        logger.info(
            "Health watchdog started (heartbeat: %.0fs, diagnostic: %.0fs, deep: %.0fs)",
            self._config.heartbeat_interval_seconds,
            self._config.diagnostic_interval_seconds,
            self._config.deep_interval_seconds,
        )

    async def stop(self) -> None:
        # ``finally``: ``stop_loop_task`` propagates a cancellation aimed at the
        # caller (#2213), and this watchdog's own cleanup — dropping the task
        # handle, closing the health store — must still finish before that
        # cancellation travels on, or shutdown leaks an open SQLite connection.
        try:
            if self._task:
                await stop_loop_task(self._task)
        finally:
            self._task = None
            if self._store:
                try:
                    self._store.close()
                except Exception:
                    # Raising out of a ``finally`` would *replace* a propagating
                    # cancellation with an ordinary exception, which
                    # ``_stop_quietly`` then swallows — turning a cancelled
                    # shutdown back into one that looks orderly. Log and let the
                    # cancellation carry on.
                    logger.warning("Health store close failed", exc_info=True)
                self._store = None

    async def _run_loop(self) -> None:
        last_heartbeat = 0.0
        last_diagnostic = 0.0
        last_deep = 0.0

        while True:
            now = time.monotonic()

            if now - last_heartbeat >= self._config.heartbeat_interval_seconds:
                await self._run_tier("heartbeat", HEARTBEAT_CHECKS)
                last_heartbeat = now

            if now - last_diagnostic >= self._config.diagnostic_interval_seconds:
                await self._run_tier("diagnostic", DIAGNOSTIC_CHECKS)
                last_diagnostic = now

            if now - last_deep >= self._config.deep_interval_seconds:
                await self._run_tier("deep", DEEP_CHECKS)
                # Trend comparison needs store
                if self._store:
                    await self._run_check(lambda app: check_trend_comparison(app, self._store))
                # Periodic session cleanup (idempotent, safe)
                if self._maintenance:
                    try:
                        await self._maintenance.cleanup_old_sessions()
                    except Exception:
                        logger.error("Session cleanup failed", exc_info=True)
                last_deep = now

            try:
                await self._dispatch_schedules()
            except Exception:
                logger.error("Schedule dispatch failed", exc_info=True)

            await asyncio.sleep(min(self._config.heartbeat_interval_seconds, 10.0))

    async def _dispatch_schedules(self) -> None:
        """Fire any due schedules. No-op when scheduler disabled.

        Catch-up is at-most-once (see ``ScheduleMixin.schedule_list_due``).
        Each runner is wrapped in ``asyncio.wait_for`` with the configured
        timeout so a hung job cannot stall the watchdog loop.

        Phase A runs schedules sequentially per tick — at-most-once means
        the queue per tick is small, sqlite ``schedule_mark_run`` writes
        contend if parallelized, and ``max_concurrent_jobs`` is fixed at
        1 in the default config. The field is kept on ``SchedulerConfig``
        so Phase C can lift this limit by switching to a Semaphore-gated
        ``asyncio.gather`` here without a config-shape change.
        """
        if self._scheduler_config is None or not self._scheduler_config.enabled:
            return

        try:
            due = await self._app.storage.schedule_list_due(datetime.now(timezone.utc))
        except Exception:
            logger.error("schedule_list_due failed", exc_info=True)
            return

        timeout = self._scheduler_config.runner_timeout_seconds
        for sched in due:
            await self._run_schedule(sched, timeout)

    async def _run_schedule(self, sched: dict, timeout: float) -> None:
        # Atomic run-claim before any work: a concurrent dispatcher (a
        # second MCP-server process on the same DB) or a post-crash restart
        # that reads the same due row loses the CAS and skips. At-most-once
        # per slot — a crash between here and the terminal mark_run skips
        # the slot rather than re-running it (job bodies aren't all
        # idempotent). Claim before the JOB_KINDS lookup so unknown-kind /
        # invalid-params error marks are single-fire too. Known limit: this
        # guards a *slot*, not job-kind mutual exclusion — a job that runs
        # past its next cron slot can overlap a fresh claim from another
        # process (pre-existing Phase A behavior). See issue #1564.
        if not await self._app.storage.schedule_try_claim(sched["id"], sched["last_run_at"]):
            logger.debug("schedule %s already claimed by another dispatcher; skipping", sched["id"])
            return

        spec = JOB_KINDS.get(sched["job_kind"])
        if spec is None:
            logger.warning(
                "schedule %s references unknown job_kind %r; marking error",
                sched["id"],
                sched["job_kind"],
            )
            await self._app.storage.schedule_mark_run(
                sched["id"], "error", error=f"unknown job_kind: {sched['job_kind']}"
            )
            return
        try:
            params = stored_params(spec, sched)
        except Exception as exc:
            logger.warning(
                "schedule %s params invalid for %s: %s",
                sched["id"],
                sched["job_kind"],
                exc,
            )
            await self._app.storage.schedule_mark_run(
                sched["id"], "error", error=f"invalid params: {exc}"
            )
            return

        try:
            # The state read with the due row is still the stored one: only
            # ``schedule_mark_run`` writes it, with a new ``last_run_at``,
            # and the claim above matched the ``last_run_at`` of that read.
            result, state_update = await asyncio.wait_for(
                run_job(spec, self._app, params, sched.get("state")),
                timeout=timeout,
            )
            status, recorded = run_outcome(result)
            await self._app.storage.schedule_mark_run(
                sched["id"], status, result=recorded, state=state_update
            )
        except asyncio.TimeoutError:
            logger.warning(
                "schedule %s (%s) exceeded %.1fs timeout",
                sched["id"],
                sched["job_kind"],
                timeout,
            )
            await self._app.storage.schedule_mark_run(
                sched["id"], "timeout", error=f"exceeded {timeout}s"
            )
        except Exception as exc:
            logger.error(
                "schedule %s (%s) raised: %s",
                sched["id"],
                sched["job_kind"],
                exc,
                exc_info=True,
            )
            await self._app.storage.schedule_mark_run(sched["id"], "error", error=str(exc))

    async def _run_tier(self, tier: str, checks: list) -> None:
        for check_fn in checks:
            await self._run_check(check_fn)

    async def _run_check(self, check_fn) -> None:
        if not self._store:
            return
        try:
            snapshot = await asyncio.wait_for(check_fn(self._app), timeout=_CHECK_TIMEOUT)
            self._store.record(snapshot)

            if snapshot.status == "critical":
                logger.warning(
                    "Health check CRITICAL: %s — %s", snapshot.check_name, snapshot.value
                )
            elif snapshot.status == "warning":
                logger.info("Health check WARNING: %s — %s", snapshot.check_name, snapshot.value)

            if self._should_auto_maintain(snapshot) and self._maintenance:
                await self._auto_maintain(snapshot)
        except asyncio.TimeoutError:
            logger.warning("Health check timed out: %s", getattr(check_fn, "__name__", "?"))
        except Exception:
            logger.error(
                "Health check failed: %s", getattr(check_fn, "__name__", "?"), exc_info=True
            )

    def _should_auto_maintain(self, snapshot: HealthSnapshot) -> bool:
        if not self._config.auto_maintenance:
            return False
        if snapshot.status == "critical":
            return True
        return snapshot.status == "warning" and snapshot.check_name in _WARNING_TIER_MAINTENANCE

    async def _auto_maintain(self, snapshot: HealthSnapshot) -> None:
        if not self._maintenance:
            return

        try:
            if snapshot.check_name == "orphan_count":
                orphaned = snapshot.value.get("orphaned", 0)
                if orphaned >= self._config.orphan_cleanup_threshold:
                    result = await self._maintenance.cleanup_orphans()
                    logger.info("Auto-maintenance orphan cleanup: %s", result)

            elif snapshot.check_name == "wal_status":
                result = await self._maintenance.checkpoint_wal()
                logger.info("Auto-maintenance WAL checkpoint: %s", result)

            elif snapshot.check_name == "search_cache_size":
                result = await self._maintenance.trim_search_cache()
                logger.info("Auto-maintenance cache trim: %s", result)
        except Exception:
            logger.error("Auto-maintenance failed for %s", snapshot.check_name, exc_info=True)

    async def run_now(self) -> dict:
        """Force immediate execution of all checks. Returns results dict."""
        if not self._store:
            return {"error": "watchdog not initialized"}

        results: dict[str, dict] = {}
        all_checks = [
            ("heartbeat", HEARTBEAT_CHECKS),
            ("diagnostic", DIAGNOSTIC_CHECKS),
            ("deep", DEEP_CHECKS),
        ]
        for _tier, checks in all_checks:
            for check_fn in checks:
                try:
                    snap = await asyncio.wait_for(check_fn(self._app), timeout=_CHECK_TIMEOUT)
                    self._store.record(snap)
                    results[snap.check_name] = {"status": snap.status, "value": snap.value}
                except Exception as exc:
                    name = getattr(check_fn, "__name__", "unknown")
                    results[name] = {"status": "error", "value": {"error": str(exc)}}

        # Trend comparison
        try:
            snap = await check_trend_comparison(self._app, self._store)
            self._store.record(snap)
            results[snap.check_name] = {"status": snap.status, "value": snap.value}
        except Exception as exc:
            results["trend_comparison"] = {"status": "error", "value": {"error": str(exc)}}

        return results

    def get_status(self) -> dict:
        if not self._store:
            return {"enabled": False}
        return {
            "enabled": True,
            "running": self._task is not None and not self._task.done(),
            "checks": self._store.get_summary(),
        }

    def get_trends(self, check_name: str, hours: float = 24.0) -> list[dict]:
        if not self._store:
            return []
        return [
            {"check": s.check_name, "status": s.status, "value": s.value, "at": s.created_at}
            for s in self._store.get_trend(check_name, hours)
        ]
