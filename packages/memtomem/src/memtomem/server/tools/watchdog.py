"""Tool: mem_watchdog — health watchdog status, history, and manual trigger."""

from __future__ import annotations

import json

from memtomem.embedding.identity import (
    STALE_PROCESS_FIX,
    embedding_identity_complete,
    embedding_mismatch_config_fix,
)
from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register


@mcp.tool()
@tool_handler
@register("maintenance")
async def mem_watchdog(
    command: str = "status",
    check: str | None = None,
    hours: float = 24.0,
    ctx: CtxType = None,
) -> str:
    """Health watchdog: view status, trends, or force a check run.

    Args:
        command: "status" (default), "history", "run"
        check: Filter by check name (for history command)
        hours: Hours of history to return (default 24)
    """
    app = await _get_app_initialized(ctx)
    watchdog = app.health_watchdog
    if watchdog is None:
        # A missing handle has three causes, and reporting all of them as
        # "not enabled" sends a user to the config for a problem that is not
        # there (#2181). The mismatch is read live off storage — the startup
        # snapshot on Components is cleared by recovery, so it cannot tell
        # "still degraded" from "recovered but the start failed".
        if not app.config.health_watchdog.enabled:
            return "Health watchdog is not enabled. Set MEMTOMEM_HEALTH_WATCHDOG__ENABLED=true"
        mismatch = getattr(app.storage, "embedding_mismatch", None)
        if mismatch is not None and mismatch.get("changed_while_open"):
            # Not "started in degraded mode", and not the revert: the mismatch
            # appeared after startup, in a server whose settings the store has
            # moved away from (#4444).
            return f"Health watchdog is enabled but not running. To recover, {STALE_PROCESS_FIX}."
        if mismatch is not None:
            suppressed = (
                "Health watchdog is enabled but suppressed: the server started in "
                "degraded embedding mode. "
            )
            config_fix = embedding_mismatch_config_fix(mismatch)
            stored = mismatch["stored"]
            can_revert = embedding_identity_complete(stored.get("provider"), stored.get("model"))
            if config_fix:
                revert = ', or run mem_embedding_reset(mode="revert_to_stored")'
                return f"{suppressed}To recover, {config_fix}{revert if can_revert else ''}."
            if not can_revert:
                return (
                    f"{suppressed}The store does not record which model its vectors were built "
                    "with, so they cannot be kept by reverting. Restore that record from a "
                    'known-good backup, or run mem_embedding_reset(mode="apply_current"), which '
                    "deletes all vectors, then re-index with mem_index(force=true) — the "
                    "watchdog starts as part of that recovery."
                )
            return (
                f'{suppressed}Run mem_embedding_reset(mode="revert_to_stored"), which keeps the '
                'vectors, or mem_embedding_reset(mode="apply_current"), which deletes all '
                "vectors, to recover — the watchdog starts as part of that recovery."
            )
        # Name the mode: ``mem_embedding_reset`` defaults to ``mode="status"``,
        # which only prints a report and would never retry the start. The
        # non-destructive mode is the right retry here — the mismatch is
        # already gone, so it swaps nothing and just re-runs recovery.
        return (
            "Health watchdog is enabled but not running — a recovery start likely "
            "failed. Check the server log for the failure, then run "
            'mem_embedding_reset(mode="revert_to_stored") to retry '
            "(or restart the server)."
        )

    if command == "status":
        data = watchdog.get_status()
        return _format_status(data)

    elif command == "history":
        if not check:
            return "Please specify a check name. Use command='status' to see available checks."
        trends = watchdog.get_trends(check, hours)
        if not trends:
            return f"No history found for '{check}' in the last {hours}h."
        lines = [f"History for '{check}' (last {hours}h): {len(trends)} snapshots\n"]
        for t in trends[-20:]:  # last 20 entries
            lines.append(f"  [{t['status']}] {_fmt_time(t['at'])} — {json.dumps(t['value'])}")
        return "\n".join(lines)

    elif command == "run":
        results = await watchdog.run_now()
        lines = ["Health check results:\n"]
        for name, info in sorted(results.items()):
            marker = "✓" if info["status"] == "ok" else "⚠" if info["status"] == "warning" else "✗"
            lines.append(f"  {marker} {name}: {info['status']} — {json.dumps(info['value'])}")
        return "\n".join(lines)

    return f"Unknown command '{command}'. Use: status, history, run"


def _format_status(data: dict) -> str:
    if not data.get("enabled"):
        return "Health watchdog is not enabled."
    running = "running" if data.get("running") else "stopped"
    lines = [f"Health watchdog: {running}\n"]
    checks = data.get("checks", {})
    if not checks:
        lines.append("  No checks recorded yet.")
    else:
        for name, info in sorted(checks.items()):
            marker = "✓" if info["status"] == "ok" else "⚠" if info["status"] == "warning" else "✗"
            lines.append(
                f"  {marker} {name} [{info['tier']}]: {info['status']} — {json.dumps(info['value'])}"
            )
    return "\n".join(lines)


def _fmt_time(ts: float) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%H:%M:%S")
