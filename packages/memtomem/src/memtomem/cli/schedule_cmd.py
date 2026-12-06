"""CLI: mm schedule — direct-cron registration for scheduled jobs (P2 Phase A).

Mirrors the shape of ``cli/watchdog_cmd.py``. Direct-cron only —
natural-language ``--spec`` lands in Phase B.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import click

from memtomem.scheduler.cron import new_cron_problem
from memtomem.scheduler.jobs import (
    JOB_KINDS,
    run_job,
    run_outcome,
    stored_params,
    validate_new_params,
)


class _JobChoice(click.Choice):
    """Dynamic click.Choice reflecting available JOB_KINDS at command execution time.

    Avoids freezing choices at module import time when JOB_KINDS is patched in tests (#3439).
    """

    def __init__(self) -> None:
        super().__init__(choices=(), case_sensitive=True)

    @property
    def choices(self) -> tuple[Any, ...]:
        from memtomem.scheduler import jobs

        return tuple(sorted(jobs.JOB_KINDS))

    @choices.setter
    def choices(self, _value: object) -> None:
        pass


@click.group()
def schedule() -> None:
    """Scheduled jobs — register, list, run, and delete cron schedules (UTC)."""


# The ``\b`` line stops Click from rewrapping the examples into one paragraph.
# Click adds its own two columns to the epilog, on top of the two-space indent of
# the example lines below, so the longest one (dedup_scan) renders at exactly 80
# columns. That is why its --params JSON has no space after the colon.
SCHEDULE_ADD_EPILOG = """\
Cron times are UTC. Schedules fire only while an MCP server is running with
scheduler.enabled and health_watchdog.enabled both true (both default to false);
run-now runs one immediately.

Examples:

\b
  mm schedule add --cron "0 3 * * 0" --job compaction
  mm schedule add --cron "0 4 1 * *" --job importance_decay
  mm schedule add --cron "30 2 * * 1" --job dedup_scan --params '{"limit":20}'
  mm schedule run-now <id>
"""


@schedule.command("add", epilog=SCHEDULE_ADD_EPILOG)
@click.option(
    "--cron",
    "cron_expr",
    required=True,
    help=(
        "Cron expression in UTC. Use the standard 5 fields, with an optional 6th field "
        "(seconds) and then an optional 7th field (year) when supported by the installed croniter."
    ),
)
@click.option(
    "--job",
    "job_kind",
    required=True,
    type=_JobChoice(),
    help="Job kind to run",
)
@click.option("--params", "params_json", default=None, help="JSON-encoded params dict")
def schedule_add(cron_expr: str, job_kind: str, params_json: str | None) -> None:
    """Register a new schedule."""
    cron_problem = new_cron_problem(cron_expr)
    if cron_problem is not None:
        raise click.ClickException(cron_problem)
    try:
        params = json.loads(params_json) if params_json else {}
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"--params must be valid JSON: {exc}") from exc
    if not isinstance(params, dict):
        raise click.ClickException("--params must decode to a JSON object")

    from memtomem.scheduler import jobs

    spec = jobs.JOB_KINDS[job_kind]
    try:
        validate_new_params(spec, params)
    except Exception as exc:
        raise click.ClickException(f"invalid params: {exc}") from exc

    from memtomem.cli._errors import raise_cli_error

    try:
        sched_id = asyncio.run(_insert(cron_expr, job_kind, params))
    except Exception as e:
        raise_cli_error(e)
    click.echo(f"Registered {sched_id}  {cron_expr}  {job_kind}")


@schedule.command("list")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def schedule_list(as_json: bool) -> None:
    """List all registered schedules."""
    from memtomem.cli._errors import exit_json_failure, raise_cli_error

    try:
        rows = asyncio.run(_list_all())
    except Exception as e:
        if as_json:
            exit_json_failure(e, shape="error")
        raise_cli_error(e)

    if as_json:
        click.echo(json.dumps(rows, indent=2, default=str))
        return

    if not rows:
        click.echo("No schedules registered.  Use 'mm schedule add' to create one.")
        return

    blocked = 0
    unaddressable = 0
    for r in rows:
        status = r.get("last_run_status") or "—"
        reason = (r.get("last_run_result") or {}).get("skipped_reason")
        if status == "skipped" and reason:
            # A stored JSON escape can spell a lone surrogate, which cannot be encoded.
            shown = str(reason).encode("utf-8", "backslashreplace").decode("utf-8")
            status = f"skipped: {shown}"
        last = r.get("last_run_at") or "never"
        enabled = "on" if r["enabled"] else "off"
        cron_error = r.get("cron_error")
        marker = ""
        sched_id = r["id"]
        if cron_error and cron_error.startswith("unreadable id: "):
            marker = "  (automatic runs blocked: stored id unreadable)"
            sched_id = "<unreadable>"
            unaddressable += 1
        elif cron_error and cron_error.startswith("unchecked: "):
            marker = "  (cron check failed)"
        elif cron_error and cron_error.startswith("unparsable "):
            marker = "  (automatic runs blocked: stored timestamp unreadable)"
            blocked += 1
        elif cron_error:
            marker = "  (automatic runs blocked: cron not accepted)"
            blocked += 1
        click.echo(
            f"  {sched_id}  [{enabled}]  {r['cron_expr']:<15}  "
            f"{r['job_kind']:<24}  last={last} ({status}){marker}"
        )
    if blocked:
        click.echo(
            f"\n{blocked} schedule(s) are not run automatically: the dispatcher cannot "
            "schedule them (see cron_error in 'mm schedule list --json'). Replace each with "
            "'mm schedule add', then remove it with 'mm schedule delete <id>'."
        )
    if unaddressable:
        click.echo(
            f"\n{unaddressable} schedule(s) have an id that cannot be read, so they cannot be "
            "addressed by any command and are never run. If one is still wanted, add a "
            "replacement with 'mm schedule add'; then remove each from the schedules table "
            "with a SQLite client, as the automation guide describes."
        )


@schedule.command("run-now")
@click.argument("sched_id")
def schedule_run_now(sched_id: str) -> None:
    """Run a scheduled job synchronously (out-of-band)."""
    from memtomem.cli._errors import raise_cli_error

    try:
        result = asyncio.run(_run_now(sched_id))
    except Exception as e:
        raise_cli_error(e)
    if not result["ok"]:
        raise click.ClickException(result["reason"])
    click.echo(f"OK  {sched_id}  {json.dumps(result.get('result', {}))}")


@schedule.command("delete")
@click.argument("sched_id")
def schedule_delete(sched_id: str) -> None:
    """Delete a schedule by id."""
    from memtomem.cli._errors import raise_cli_error

    try:
        deleted = asyncio.run(_delete(sched_id))
    except Exception as e:
        raise_cli_error(e)
    if not deleted:
        raise click.ClickException(f"schedule {sched_id!r} not found")
    click.echo(f"Deleted {sched_id}")


# ── Async helpers ────────────────────────────────────────────────────


async def _insert(cron_expr: str, job_kind: str, params: dict) -> str:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        return await comp.storage.schedule_insert(cron_expr, job_kind, params)


async def _list_all() -> list[dict]:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        return await comp.storage.schedule_list_all()


async def _delete(sched_id: str) -> bool:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        return await comp.storage.schedule_delete(sched_id)


async def _run_now(sched_id: str) -> dict:
    """Run a schedule synchronously through the same path the dispatcher uses.

    Mirrors ``mem_schedule_run_now`` (validation, ``schedule_mark_run``,
    timeout) but bypasses the MCP context plumbing — CLI commands run
    against a bootstrapped ``Components`` directly.
    """
    from memtomem.cli._bootstrap import cli_components
    from memtomem.server.context import AppContext

    async with cli_components() as comp:
        app = AppContext.from_components(comp)
        await app.ensure_initialized()

        sched = await app.storage.schedule_get(sched_id)
        if sched is None:
            return {"ok": False, "reason": f"schedule {sched_id!r} not found"}

        spec = JOB_KINDS.get(sched["job_kind"])
        if spec is None:
            reason = f"unknown job_kind: {sched['job_kind']}"
            await app.storage.schedule_mark_run(sched_id, "error", error=reason)
            return {"ok": False, "reason": reason}

        try:
            validated = stored_params(spec, sched)
        except Exception as exc:
            reason = f"invalid params: {exc}"
            await app.storage.schedule_mark_run(sched_id, "error", error=reason)
            return {"ok": False, "reason": reason}

        from memtomem.server.tools.schedule import _run_now_timeout

        timeout = _run_now_timeout(app)

        try:
            result, state_update = await asyncio.wait_for(
                run_job(spec, app, validated, sched.get("state")),
                timeout=timeout,
            )
            status, recorded = run_outcome(result)
            await app.storage.schedule_mark_run(
                sched_id, status, result=recorded, state=state_update
            )
            return {"ok": True, "reason": "ran", "result": result}
        except asyncio.TimeoutError:
            reason = f"exceeded {timeout}s"
            await app.storage.schedule_mark_run(sched_id, "timeout", error=reason)
            return {"ok": False, "reason": f"timeout: {reason}"}
        except Exception as exc:
            await app.storage.schedule_mark_run(sched_id, "error", error=str(exc))
            return {"ok": False, "reason": f"runner failed: {exc}"}
