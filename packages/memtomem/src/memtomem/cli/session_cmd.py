"""CLI: mm session — manage agent sessions and activity logging."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

import click

from memtomem.cli._errors import exit_json_failure, raise_cli_error

# Re-exported for this module's own use: the state-file helpers moved to
# ``cli/_session_state.py`` so ``mm add`` can resolve the active session's
# write scope without importing the command module (#1991).
from memtomem.cli._session_state import (
    _clear_current_session,
    _read_current_session,
    _write_current_session,
)
from memtomem.constants import (
    AGENT_NAMESPACE_PREFIX,
    InvalidNameError,
    normalize_bound_agent_id,
    validate_agent_id,
    validate_namespace,
)

logger = logging.getLogger(__name__)


_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.IGNORECASE)
_DURATION_UNITS = {
    "s": "seconds",
    "m": "minutes",
    "h": "hours",
    "d": "days",
}

# Per-call cap on ``--auto-end-stale``'s cleanup work. Keeps a SessionStart
# hook's blocking window bounded when an incident leaves hundreds of orphans.
# Truncated runs leave the remainder for the next hook fire — see
# ``find_stale_active_sessions`` for the drain math.
_STALE_CLEANUP_BATCH = 100


def _parse_duration(spec: str) -> timedelta:
    """Parse a short duration like ``24h``, ``7d``, ``30m``, ``45s``.

    Raises ``click.BadParameter`` on unparseable input so the CLI surfaces
    a useful message instead of a stack trace. Backs ``--auto-end-stale``.
    """
    match = _DURATION_RE.match(spec)
    if not match:
        raise click.BadParameter(f"invalid duration {spec!r}; expected like '30m', '24h', '7d'.")
    n = int(match.group(1))
    unit = _DURATION_UNITS[match.group(2).lower()]
    try:
        duration = timedelta(**{unit: n})
        # The caller subtracts the duration from now; check that here so an
        # oversized value is a parameter error, not an OverflowError later.
        datetime.now(timezone.utc) - duration
    except OverflowError:
        raise click.BadParameter(f"duration {spec!r} is too large.") from None
    return duration


def _derive_session_namespace(agent_id: str, namespace: str | None) -> str:
    """Resolve the namespace stored on a CLI-created session record.

    Mirrors the priority chain documented on ``mem_session_start``, with
    the ``app.current_namespace`` step omitted: each ``mm`` invocation is
    a fresh process and has no in-memory session state to consult. The
    sentinel is resolved through :func:`normalize_bound_agent_id` so the
    ``"default"`` rule lives in one place instead of being re-declared as
    a literal — the same producer that keeps an unbound session from
    capturing writes (#1875).

    This value is what the session *row* stores and what ``start`` echoes.
    It is not the write-routing input: ``mm add`` re-derives its scope
    from the row's ``agent_id`` per invocation, via
    :func:`memtomem.cli._session_state.resolve_session_write_namespace`,
    so an explicit ``--namespace`` on a session that bound no agent
    labels the session without redirecting writes — matching MCP (#1991).
    """
    if namespace:
        return namespace
    bound_agent_id = normalize_bound_agent_id(agent_id)
    if bound_agent_id:
        return f"{AGENT_NAMESPACE_PREFIX}{bound_agent_id}"
    return "default"


# ---------------------------------------------------------------------------
# mm session
# ---------------------------------------------------------------------------


# ``\b`` is Click's raw-paragraph marker: without it Click rewraps the epilog as
# prose and the examples collapse into one run-on paragraph, which is exactly
# what makes them useless to copy-paste (#1667).
SESSION_EPILOG = """\
Examples:

\b
  mm session start --agent-id planner --title "Release prep"
  mm session end --auto
  mm session list --since 2026-10-01 --limit 10
"""


@click.group(epilog=SESSION_EPILOG)
def session() -> None:
    """Manage agent sessions — start, end, list, events."""


@session.command()
@click.option("--agent-id", "-a", default="default", help="Agent identifier")
@click.option("--title", "-t", default=None, help="Session title")
@click.option("--namespace", "-n", default=None, help="Namespace for session")
@click.option(
    "--idempotent",
    is_flag=True,
    help=(
        "Return the active session for the same --agent-id if one exists, "
        "otherwise start a new one. Designed for SessionStart hooks."
    ),
)
@click.option(
    "--auto-end-stale",
    "auto_end_stale",
    default=None,
    metavar="DURATION",
    help=(
        "Before resolving idempotency, end any active session whose started_at "
        "is older than DURATION (e.g. 24h, 7d). Off by default — opt in for hooks."
    ),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help='Emit one JSON line: {"session_id":..., "resumed":bool, "auto_ended":[...]}',
)
def start(
    agent_id: str,
    title: str | None,
    namespace: str | None,
    idempotent: bool,
    auto_end_stale: str | None,
    as_json: bool,
) -> None:
    """Start a new session and save its ID to ~/.memtomem/.current_session.

    With ``--idempotent``, return the active session for the same ``--agent-id``
    if one exists; with ``--auto-end-stale=<duration>``, first close any active
    sessions older than the duration. Both flags exist for SessionStart hooks;
    see ``docs/guides/reference/data-config-cli.md`` (Sessions) for worked
    invocations. The bundled Claude Code hooks plugin deliberately does not
    create episodic sessions (see ``docs/guides/integrations/claude-code.md``);
    wire these flags into a hook yourself if you want that.

    ``--idempotent`` is safe for serial callers but not for concurrent ones.
    Two parallel ``mm session start --idempotent`` invocations can both
    observe a missing/stale state file and both create a session — neither
    the read-then-create sequence nor the state-file write is locked or
    atomic. Do not assume SessionStart implies serialization: it also fires
    on resume, ``/clear``, and context compaction, and matching hooks from
    different settings tiers or Claude Code processes may run concurrently.
    Callers that can overlap must serialize themselves.
    """
    try:
        validate_agent_id(agent_id)
        if namespace is not None:
            validate_namespace(namespace)
    except InvalidNameError as e:
        raise click.ClickException(str(e)) from e
    stale_cutoff = _parse_duration(auto_end_stale) if auto_end_stale else None

    from memtomem.observability.session_tracing import trace_session

    initial_payload = {
        "agent_id": agent_id,
        "title": title,
        "namespace": namespace,
        "idempotent": idempotent,
        "auto_end_stale": auto_end_stale,
        "as_json": as_json,
    }

    with trace_session(
        command="session_start",
        event_type="session_start",
        agent_id=agent_id,
        initial_payload=initial_payload,
    ) as trace_ctx:
        try:
            session_id, resumed, auto_ended = asyncio.run(
                _start(
                    agent_id,
                    title,
                    namespace,
                    idempotent=idempotent,
                    stale_cutoff=stale_cutoff,
                    stale_label=auto_end_stale,
                    as_json=as_json,
                )
            )
            trace_ctx["session_id"] = session_id
            trace_ctx["metadata"] = {
                "resumed": resumed,
                "auto_ended_count": len(auto_ended),
            }
            trace_ctx["payload"].update(
                {
                    "session_id": session_id,
                    "resumed": resumed,
                    "auto_ended": auto_ended,
                }
            )
        except Exception as e:
            trace_ctx["exit_code"] = 1
            if as_json:
                exit_json_failure(e, shape="error")
            raise_cli_error(e)


async def _start(
    agent_id: str,
    title: str | None,
    namespace: str | None,
    *,
    idempotent: bool = False,
    stale_cutoff: timedelta | None = None,
    stale_label: str | None = None,
    as_json: bool = False,
) -> tuple[str, bool, list[str]]:
    from memtomem.cli._bootstrap import cli_components

    # JSON exposes a flat ``auto_ended`` list of UUIDs; the per-reason counters
    # below feed the text-mode breakdown so an interactive operator still sees
    # whether the cleanup came from cutoff age (stale) or a cross-agent
    # forced-end. ``sessions.metadata.reason`` carries the same information
    # row-by-row for JSON consumers that need it (queryable via SQL).
    auto_ended: list[str] = []
    n_stale = 0
    n_cross_agent = 0
    resumed = False
    session_id: str | None = None
    ns = _derive_session_namespace(agent_id, namespace)

    async with cli_components() as comp:
        if stale_cutoff is not None:
            cutoff_iso = (datetime.now(timezone.utc) - stale_cutoff).isoformat(timespec="seconds")
            stale_rows = await comp.storage.find_stale_active_sessions(
                cutoff_iso, limit=_STALE_CLEANUP_BATCH
            )
            for row in stale_rows:
                # This process cannot drain the owner's writes, so a marked row
                # is ended flagged incomplete (#3895) — and only if it is still
                # open: the owner may have ended it since it was selected.
                if not await comp.storage.end_session(
                    row["id"],
                    f"auto-ended after {stale_label} inactivity",
                    {"auto_ended": True, "reason": "stale"},
                    bypasses_drain=True,
                ):
                    continue
                auto_ended.append(row["id"])
                n_stale += 1
            if len(stale_rows) >= _STALE_CLEANUP_BATCH:
                logger.warning(
                    "auto-end-stale truncated to %d sessions; rerun the hook "
                    "or invoke `mm session start --auto-end-stale %s` again to "
                    "drain the rest",
                    _STALE_CLEANUP_BATCH,
                    stale_label,
                )

        if idempotent:
            current = _read_current_session()
            if current:
                current_row = await comp.storage.get_session(current)
                if current_row and current_row["ended_at"] is None:
                    # Compares the *stored literal*, so "default" is a real
                    # key here — the #1875 sentinel applies to runtime
                    # bindings, not to the session row (see
                    # ``normalize_bound_agent_id``).
                    if current_row["agent_id"] == agent_id:
                        session_id = current
                        resumed = True
                    else:
                        # Cross-agent collision: end the old session here and
                        # leave session_id=None so the create branch below
                        # mints a fresh ID and rewrites the state file.
                        if await comp.storage.end_session(
                            current,
                            f"auto-ended on cross-agent resume to {agent_id}",
                            {"auto_ended": True, "reason": "cross_agent"},
                            bypasses_drain=True,
                        ):
                            auto_ended.append(current)
                            n_cross_agent += 1

        if session_id is None:
            session_id = str(uuid.uuid4())
            metadata = {"title": title} if title else {}
            await comp.storage.create_session(session_id, agent_id, ns, metadata)
            _write_current_session(session_id)

    if as_json:
        click.echo(
            json.dumps(
                {
                    "session_id": session_id,
                    "resumed": resumed,
                    "auto_ended": auto_ended,
                }
            )
        )
        return session_id, resumed, auto_ended

    if resumed:
        click.echo(f"Session resumed: {session_id}")
    else:
        click.echo(f"Session started: {session_id}")
        if title:
            click.echo(f"  Title: {title}")
    click.echo(f"  Agent: {agent_id}")
    click.echo(f"  Namespace: {ns}")
    if auto_ended:
        bits = []
        if n_stale:
            bits.append(f"{n_stale} stale")
        if n_cross_agent:
            bits.append(f"{n_cross_agent} cross-agent")
        click.echo(f"  Auto-ended {len(auto_ended)} session(s) ({', '.join(bits)})")
    return session_id, resumed, auto_ended


@session.command()
@click.option("--summary", "-s", default=None, help="Session summary")
@click.option("--auto", "auto_summary", is_flag=True, help="Generate summary from events")
@click.option("--json", "as_json", is_flag=True, help="Output a JSON ack for scripting.")
def end(summary: str | None, auto_summary: bool, *, as_json: bool = False) -> None:
    """End the current session."""
    session_id = _read_current_session()
    if not session_id:
        no_session = click.ClickException("No active session. Run `mm session start` first.")
        if as_json:
            exit_json_failure(no_session, shape="ok")
        raise no_session

    from memtomem.observability.session_tracing import trace_session

    initial_payload = {
        "session_id": session_id,
        "summary": summary,
        "auto_summary": auto_summary,
        "as_json": as_json,
    }

    with trace_session(
        command="session_end",
        event_type="session_end",
        session_id=session_id,
        initial_payload=initial_payload,
    ) as trace_ctx:
        try:
            final_summary, event_count = asyncio.run(
                _end(session_id, summary, auto_summary, as_json=as_json)
            )
            trace_ctx["metadata"] = {
                "event_count": event_count,
                "summary": final_summary,
            }
            trace_ctx["payload"].update(
                {
                    "final_summary": final_summary,
                    "event_count": event_count,
                }
            )
        except Exception as e:
            trace_ctx["exit_code"] = 1
            if as_json:
                exit_json_failure(e, shape="ok")
            raise_cli_error(e)


async def _end(
    session_id: str, summary: str | None, auto_summary: bool, *, as_json: bool = False
) -> tuple[str | None, int]:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        events = await comp.storage.get_session_events(session_id)

        if auto_summary and not summary:
            # Build summary from events
            type_counts: dict[str, int] = {}
            for ev in events:
                t = ev["event_type"]
                type_counts[t] = type_counts.get(t, 0) + 1
            parts = [f"{v}x {k}" for k, v in sorted(type_counts.items(), key=lambda x: -x[1])]
            summary = (
                f"Session had {len(events)} events: {', '.join(parts)}"
                if parts
                else "Session ended (no events)"
            )

        metadata: dict = {"event_count": len(events)}
        # A summary here is caller-supplied (``--summary``) or CLI-synthesized
        # from the event counts (``--auto``) — either way not the server's
        # write-provenance selection, so it is recorded as ``manual``. Stamp
        # only when there is text: ending with neither flag leaves the origin
        # absent (unknown), never a marker without a summary.
        if summary:
            from memtomem.server.tools._provenance import SUMMARY_PROVENANCE_MANUAL

            metadata["summary_provenance"] = SUMMARY_PROVENANCE_MANUAL
        await comp.storage.end_session(session_id, summary, metadata)

    _clear_current_session()
    if as_json:
        click.echo(
            json.dumps(
                {
                    "ok": True,
                    "session_id": session_id,
                    "summary": summary,
                    "event_count": len(events),
                }
            )
        )
        return summary, len(events)
    click.echo(f"Session ended: {session_id}")
    if summary:
        click.echo(f"  Summary: {summary}")
    return summary, len(events)


@session.command("list")
@click.option("--agent-id", "-a", default=None, help="Filter by agent ID")
@click.option("--since", default=None, help="Filter by start date (YYYY-MM-DD)")
@click.option("--limit", "-l", default=20, help="Max results")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON for scripting.")
def list_sessions(
    agent_id: str | None, since: str | None, limit: int, *, as_json: bool = False
) -> None:
    """List sessions."""
    from memtomem.observability.session_tracing import trace_session

    initial_payload = {
        "agent_id": agent_id,
        "since": since,
        "limit": limit,
        "as_json": as_json,
    }

    with trace_session(
        command="session_list",
        event_type="session_list",
        initial_payload=initial_payload,
    ) as trace_ctx:
        try:
            count = asyncio.run(_list_sessions(agent_id, since, limit, as_json=as_json))
            trace_ctx["metadata"] = {"count": count}
            trace_ctx["payload"]["count"] = count
        except Exception as e:
            trace_ctx["exit_code"] = 1
            if as_json:
                exit_json_failure(e, shape="error")
            raise_cli_error(e)


def _no_sessions_message(agent_id: str | None, since: str | None) -> str:
    """Empty-list text that names the filters, so a wrong filter is visible (#2850).

    Truthiness matches ``storage.list_sessions``: an empty ``--agent-id`` or
    ``--since`` filters nothing there, so it is not named here either.
    """
    if not agent_id and not since:
        return "No sessions found. Start one with `mm session start`."
    parts = ["No sessions found"]
    if agent_id:
        parts.append(f"for --agent-id '{agent_id}'")
    if since:
        parts.append(f"since {since}")
    return " ".join(parts) + "."


async def _list_sessions(
    agent_id: str | None, since: str | None, limit: int, *, as_json: bool = False
) -> int:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        sessions = await comp.storage.list_sessions(agent_id=agent_id, since=since, limit=limit)

    if as_json:
        payload = [
            {
                "id": s["id"],
                "agent_id": s["agent_id"],
                "started_at": s["started_at"],
                "ended_at": s["ended_at"],
                "status": "ended" if s["ended_at"] else "active",
            }
            for s in sessions
        ]
        click.echo(json.dumps({"sessions": payload, "count": len(payload)}, indent=2))
        return len(sessions)

    if not sessions:
        click.echo(_no_sessions_message(agent_id, since))
        return 0

    click.echo(f"{'ID':<38}{'Agent':<15}{'Started':<22}{'Status'}")
    click.echo("-" * 85)
    for s in sessions:
        status = "ended" if s["ended_at"] else "active"
        started = s["started_at"][:19] if s["started_at"] else ""
        click.echo(f"{s['id']:<38}{s['agent_id']:<15}{started:<22}{status}")
    click.echo(f"\n{len(sessions)} session(s)")
    return len(sessions)


@session.command()
@click.argument("session_id", default="")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON for scripting.")
def events(session_id: str, *, as_json: bool = False) -> None:
    """Show events for a session. Uses current session if no ID given."""
    explicit_id = bool(session_id)
    resolved_session_id = session_id or _read_current_session() or ""
    if not resolved_session_id:
        # JSON callers get a parseable error shape on stdout and exit 1 like
        # the text path: no session is a handled failure (CONTRIBUTING
        # "JSON error shape", #2596). The ``no_session`` code stays as-is for
        # scripts that match on it.
        if as_json:
            click.echo(json.dumps({"error": "no_session"}))
            raise click.exceptions.Exit(1)
        raise click.ClickException(
            "No session ID provided and no active session.\n"
            "Pass an ID from mm session list, or start one with mm session start."
        )

    from memtomem.observability.session_tracing import trace_session

    initial_payload = {
        "session_id": resolved_session_id,
        "as_json": as_json,
    }

    with trace_session(
        command="session_events",
        event_type="session_events",
        session_id=resolved_session_id,
        initial_payload=initial_payload,
    ) as trace_ctx:
        try:
            count = asyncio.run(
                _events(resolved_session_id, as_json=as_json, explicit_id=explicit_id)
            )
            trace_ctx["metadata"] = {"count": count}
            trace_ctx["payload"]["count"] = count
        except Exception as e:
            trace_ctx["exit_code"] = 1
            if as_json:
                exit_json_failure(e, shape="error")
            raise_cli_error(e)


async def _events(session_id: str, *, as_json: bool = False, explicit_id: bool = False) -> int:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        evts = await comp.storage.get_session_events(session_id)

    if as_json:
        payload = [
            {
                "created_at": ev["created_at"],
                "event_type": ev["event_type"],
                "content": ev["content"],
            }
            for ev in evts
        ]
        click.echo(
            json.dumps(
                {"session_id": session_id, "events": payload, "count": len(payload)},
                indent=2,
            )
        )
        return len(evts)

    if not evts:
        click.echo("No events for this session.")
        if explicit_id:
            click.echo("Check the ID with: mm session list")
        return 0

    click.echo(f"{'Time':<22}{'Type':<18}{'Content'}")
    click.echo("-" * 70)
    for ev in evts:
        ts = ev["created_at"][:19] if ev["created_at"] else ""
        content = ev["content"][:40].replace("\n", " ")
        click.echo(f"{ts:<22}{ev['event_type']:<18}{content}")
    click.echo(f"\n{len(evts)} event(s)")
    return len(evts)


# ---------------------------------------------------------------------------
# mm activity
# ---------------------------------------------------------------------------


@click.group()
def activity() -> None:
    """Log agent activity events to the current session."""


@activity.command("log")
@click.option(
    "--type",
    "event_type",
    type=click.Choice(["tool_call", "subagent_start", "subagent_stop", "decision", "error"]),
    default="tool_call",
    help="Event type",
)
@click.option("--content", "-c", required=True, help="Event description")
@click.option("--meta", default=None, help="JSON metadata")
@click.option("--json", "as_json", is_flag=True, help="Output a JSON ack for scripting.")
def log_event(event_type: str, content: str, meta: str | None, *, as_json: bool = False) -> None:
    """Log an activity event to the current session.

    Silent by default so hook callers never fail: without ``--json`` a
    missing session or a failed write exits 0 with nothing on stdout (a
    failed write is still logged as a warning). ``--json``
    emits an ack shape on stdout: ``{"ok": true, ...}`` on success,
    ``{"ok": false, "reason": ...}`` otherwise. Under ``--json`` the
    ``no_active_session`` skip is a valid no-op and exits 0, while
    ``invalid_meta`` and ``write_failed`` are failures and exit 1 (#2596).
    """
    session_id = _read_current_session()

    from memtomem.observability.session_tracing import trace_session

    initial_payload = {
        "session_id": session_id,
        "event_type": event_type,
        "content": content,
        "meta": meta,
        "as_json": as_json,
    }

    with trace_session(
        command="activity_log",
        event_type="activity_log",
        session_id=session_id,
        initial_payload=initial_payload,
    ) as trace_ctx:
        if not session_id:
            # No active session — silently skip (hooks should not fail).
            # --json callers get a parseable skip ack so pipelines can tell
            # "no session" apart from "event written".
            trace_ctx["metadata"] = {"status": "skipped", "reason": "no_active_session"}
            if as_json:
                click.echo(json.dumps({"ok": False, "reason": "no_active_session"}))
            return
        try:
            metadata = json.loads(meta) if meta else None
        except json.JSONDecodeError:
            # Malformed --meta: under --json emit the error ack (exit 1) so
            # scripts can distinguish "bad input" from "write failed". Under
            # text path, let Click surface the traceback — a hook author
            # mistyping meta wants to see why.
            trace_ctx["metadata"] = {"status": "error", "reason": "invalid_meta"}
            trace_ctx["exit_code"] = 1
            if as_json:
                click.echo(json.dumps({"ok": False, "reason": "invalid_meta"}))
                raise click.exceptions.Exit(1)
            raise
        try:
            asyncio.run(_log_event(session_id, event_type, content, metadata))
            trace_ctx["metadata"] = {"status": "success"}
            if as_json:
                click.echo(
                    json.dumps({"ok": True, "session_id": session_id, "event_type": event_type})
                )
        except Exception as exc:
            trace_ctx["metadata"] = {"status": "error", "reason": "write_failed"}
            # One line for hook runners that surface stderr on every call; the
            # traceback is for whoever turns on debug logging (#2605).
            logger.warning("Activity hook failed: %s", str(exc) or type(exc).__name__)
            logger.debug("Activity hook failure detail", exc_info=True)
            if as_json:
                # A failed write exits 1 under --json; the text path keeps
                # stdout empty and exits 0 for hook callers.
                trace_ctx["exit_code"] = 1
                click.echo(json.dumps({"ok": False, "reason": "write_failed"}))
                raise click.exceptions.Exit(1)
            return


async def _log_event(session_id: str, event_type: str, content: str, metadata: dict | None) -> None:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        await comp.storage.add_session_event(session_id, event_type, content, metadata=metadata)


# ---------------------------------------------------------------------------
# mm session wrap
# ---------------------------------------------------------------------------


@session.command()
@click.option("--agent-id", "-a", default="headless", help="Agent identifier")
@click.option("--title", "-t", default=None, help="Session title")
@click.argument("command", nargs=-1, required=True)
def wrap(agent_id: str, title: str | None, command: tuple[str, ...]) -> None:
    """Wrap a command with session start/end.

    Usage: mm session wrap -- claude -p "run tests"
    """
    import subprocess
    import sys

    try:
        validate_agent_id(agent_id)
    except InvalidNameError as e:
        raise click.ClickException(str(e)) from e

    # Start session
    session_id = str(uuid.uuid4())
    cmd_str = " ".join(command)
    effective_title = title or f"Headless: {cmd_str[:60]}"

    from memtomem.observability.session_tracing import trace_session

    initial_payload = {
        "agent_id": agent_id,
        "title": title,
        "command": command,
    }

    with trace_session(
        command="session_wrap",
        event_type="session_wrap",
        agent_id=agent_id,
        session_id=session_id,
        initial_payload=initial_payload,
    ) as trace_ctx:
        try:
            asyncio.run(_wrap_start(session_id, agent_id, effective_title))
        except Exception as e:
            click.echo(f"Warning: session start failed: {e}", err=True)

        _write_current_session(session_id)

        # Run the wrapped command
        exit_code = 1
        try:
            result = subprocess.run(command, check=False)
            exit_code = result.returncode
        except KeyboardInterrupt:
            exit_code = 130
        except Exception as e:
            click.echo(f"Command failed: {e}", err=True)
            exit_code = 1
        finally:
            trace_ctx["exit_code"] = exit_code
            trace_ctx["metadata"] = {
                "exit_code": exit_code,
                "command": cmd_str,
            }
            trace_ctx["payload"].update(
                {
                    "exit_code": exit_code,
                    "command": cmd_str,
                }
            )

        # End session
        summary = f"Command: {cmd_str[:100]}. Exit code: {exit_code}"
        try:
            asyncio.run(_wrap_end(session_id, summary, exit_code))
        except Exception as e:
            click.echo(f"Warning: session end failed: {e}", err=True)

        _clear_current_session()
        sys.exit(exit_code)


async def _wrap_start(session_id: str, agent_id: str, title: str) -> None:
    from memtomem.cli._bootstrap import cli_components

    ns = _derive_session_namespace(agent_id, None)
    async with cli_components() as comp:
        await comp.storage.create_session(session_id, agent_id, ns, {"title": title})


async def _wrap_end(session_id: str, summary: str, exit_code: int) -> None:
    from memtomem.cli._bootstrap import cli_components

    async with cli_components() as comp:
        events = await comp.storage.get_session_events(session_id)
        metadata: dict = {"event_count": len(events), "exit_code": exit_code}
        # ``summary`` is always the synthesized "Command: … Exit code: …"
        # line, never empty here — a CLI-authored summary, recorded manual.
        if summary:
            from memtomem.server.tools._provenance import SUMMARY_PROVENANCE_MANUAL

            metadata["summary_provenance"] = SUMMARY_PROVENANCE_MANUAL
        await comp.storage.end_session(session_id, summary, metadata)
