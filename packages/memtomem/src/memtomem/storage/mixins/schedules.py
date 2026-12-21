"""Schedule storage mixin — CRUD for the ``schedules`` table (P2 Phase A).

Phase A is direct-cron only (no NL parser). Cron expressions are
interpreted in UTC; ``created_at`` and ``last_run_at`` are stored as
UTC ISO strings. ``schedule_list_due`` returns at-most-once catch-up
semantics — if multiple cron slots elapsed since ``last_run_at``, the
schedule fires exactly once on the next dispatcher tick (no backfill).

Dispatch is also at-most-once **per slot** across processes and crashes:
``schedule_try_claim`` does a compare-and-set on ``last_run_at`` so a
second dispatcher (a concurrent MCP-server process on the same DB) or a
post-crash restart that reads the same due row loses the claim and skips
it. A crash between the claim and the terminal ``schedule_mark_run``
skips the slot rather than re-running it — deliberate, because job
bodies aren't all idempotent. See issue #1564.

A job that continues between runs keeps its position in ``job_state``
(#3432). A claim leaves it alone, and ``schedule_mark_run`` writes it with
the outcome of the run that moved it.
"""

from __future__ import annotations

import enum
import json
import logging
from datetime import datetime, timezone
from typing import Any, Final
from uuid import uuid4

from croniter import CroniterBadCronError, CroniterBadDateError, croniter  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)


class _KeepState(enum.Enum):
    KEEP = "keep"


KEEP_STATE: Final = _KeepState.KEEP
"""``schedule_mark_run``'s default for ``state``: leave ``job_state`` as stored.

Distinct from ``None``, which clears the column. An enum member, so it is
not JSON: it cannot be stored by mistake.
"""

StateUpdate = dict[str, Any] | None | _KeepState
"""What a run does to the stored state: replace it, clear it, or keep it."""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _run_stamp(when: datetime | None) -> str:
    """Format a ``last_run_at`` value written by this binary.

    Always microsecond precision, even when zero (``.000000``). Binaries from
    before ``last_run_result`` existed write whole seconds, so a stamp they
    write never equals one written here, even within the same second. That
    inequality is what hides a result an older binary's later run left behind
    (see ``_decode_result``). Readers parse both forms, and the claim CAS
    compares the token the caller read, so mixing them is safe.
    """
    ts = (when or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return ts.isoformat(timespec="microseconds")


def _parse_iso_utc(value: str) -> datetime:
    """Parse an ISO timestamp; assume UTC if naive."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _schedule_base(created_at: str, last_run_at: str | None) -> tuple[str, str]:
    """The column the next slot is computed from, and its stored value.

    ``last_run_at`` when set, else ``created_at``. Selected on ``None``, not
    on truthiness: a stored empty ``last_run_at`` is not "never run", and
    falling back to ``created_at`` would keep such a row due on every tick.
    """
    if last_run_at is not None:
        return "last_run_at", last_run_at
    return "created_at", created_at


def _cron_error(cron_expr: str, created_at: str, last_run_at: str | None) -> str | None:
    """Why the dispatcher cannot schedule this row, or ``None`` when it can.

    Repeats the next-slot computation ``schedule_list_due`` makes, from the
    same base (``_schedule_base``), once.

    A base timestamp that does not parse is ``"unparsable <column>: <error
    class>: <message>"``. ``schedule_list_due`` skips such a row on every
    tick, so it is as blocked as an expression croniter cannot parse.

    ``CroniterBadCronError`` (and its subclasses) is ``"<error class>:
    <message>"``: croniter cannot parse the expression. croniter 7 refuses
    non-ASCII digits and spaces that 6 accepted, so a row stored under 6 lands
    here, and the dispatcher skips it on every tick. One exception reaches
    this branch on a single draw: under croniter 6 a random field whose range
    leaves the field's bounds (``R(0-60)`` for minutes) fails to parse only on
    the out-of-range draws; croniter 7 refuses such an expression every time.

    Everything else is prefixed ``"unchecked: "``, returned rather than
    raised so it never fails the listing that carries it.
    ``CroniterBadDateError`` ("failed to find next date") is one of these: it
    comes both from a date that never occurs (``0 0 30 2 *``) and from one
    draw of croniter's random ``R`` field that the next draw may not repeat
    (``0 0 R(28-30) 2 *`` fails only on the 30th), and croniter offers no
    public way to tell the two apart. Adding a schedule refuses an expression
    that ``scheduler/cron.py:_is_deterministic`` admits and that finds no date
    (``new_cron_problem``), so such a row is one that check does not probe (a
    random field, six or seven fields, or a character outside its allowlist),
    one with no slot within croniter's search horizon, or one stored before
    the check existed.
    """
    column, stored = _schedule_base(created_at, last_run_at)
    try:
        base = _parse_iso_utc(stored)
    except (ValueError, TypeError) as exc:
        return f"unparsable {column}: {type(exc).__name__}: {exc}"
    try:
        croniter(cron_expr, base).get_next(datetime)
    except CroniterBadCronError as exc:
        return f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        return f"unchecked: {type(exc).__name__}: {exc}"
    return None


class ScheduleMixin:
    """Mixin providing scheduled-job CRUD. Requires self._get_db()."""

    async def schedule_insert(
        self,
        cron_expr: str,
        job_kind: str,
        params: dict[str, Any] | None = None,
    ) -> str:
        """Insert a new schedule and return its id.

        ``cron_expr`` must be a valid cron expression (validated by
        callers via ``scheduler.cron.new_cron_problem`` before reaching here);
        ``job_kind`` must be a registered ``JOB_KINDS`` key (validated
        by callers).
        """
        db = self._get_db()
        sched_id = str(uuid4())
        with self._rolls_back_if_standalone(db):
            db.execute(
                "INSERT INTO schedules "
                "(id, cron_expr, job_kind, params_json, enabled, created_at) "
                "VALUES (?, ?, ?, ?, 1, ?)",
                (
                    sched_id,
                    cron_expr,
                    job_kind,
                    json.dumps(params or {}),
                    _utcnow_iso(),
                ),
            )
            self._commit_if_standalone(db)
        return sched_id

    async def schedule_get(self, sched_id: str) -> dict | None:
        db = self._get_db()
        codec = _text_codec(db)
        row = db.execute(
            f"SELECT {_ROW_COLUMNS} FROM schedules WHERE schedules.id=?",  # nosec B608
            (sched_id,),
        ).fetchone()
        return _row_to_dict(_decode_row(row, codec)) if row else None

    async def schedule_list_all(self) -> list[dict]:
        db = self._get_db()
        codec = _text_codec(db)
        rows = db.execute(
            f"SELECT {_ROW_COLUMNS} FROM schedules ORDER BY schedules.created_at"  # nosec B608
        ).fetchall()
        return [_row_to_dict(_decode_row(r, codec)) for r in rows]

    async def schedule_list_due(self, now: datetime | None = None) -> list[dict]:
        """Return enabled schedules with at least one elapsed cron slot.

        Catch-up semantics: a schedule that missed N slots fires
        **once** on the next call, not N times. The base for the next
        slot is ``last_run_at`` if set, else ``created_at``
        (``_schedule_base``).

        ``now`` defaults to ``datetime.now(timezone.utc)``; tests pass
        a frozen value.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        db = self._get_db()
        codec = _text_codec(db)
        rows = db.execute(
            f"SELECT {_ROW_COLUMNS} FROM schedules WHERE schedules.enabled=1"  # nosec B608
        ).fetchall()

        # One row never stops the others: every failure below skips its own
        # row with a warning. The dispatcher's ``except`` around this call
        # gives up on the whole tick, which is the wrong reach for one row.
        # ``_decode_row`` and ``_row_to_dict`` do not raise for any stored value.
        due: list[dict] = []
        for r in rows:
            decoded = _decode_row(r, codec)
            if decoded.id_class is not None:
                # No ``str`` matches the stored id, so the claim could not
                # address the row. Decided here, before any claim is tried.
                logger.warning(
                    "schedule %s has an unreadable id (stored as %s); skipping",
                    decoded.label,
                    decoded.id_class,
                )
                continue
            sched = _row_to_dict(decoded)
            column, stored = _schedule_base(sched["created_at"], sched["last_run_at"])
            try:
                base = _parse_iso_utc(stored)
            except (ValueError, TypeError) as exc:
                logger.warning(
                    "schedule %s has an unparsable %s %.80r; skipping (%s)",
                    sched["id"],
                    column,
                    stored,
                    type(exc).__name__,
                )
                continue
            try:
                next_fire = croniter(sched["cron_expr"], base).get_next(datetime)
            except CroniterBadCronError as exc:
                # Invalid cron stored — skip rather than crash dispatcher.
                # Loud (warning, not debug) per feedback_silent_except_log_level:
                # this is the most-likely operational footgun (downgrade /
                # bad migration leaving a phantom row), and silent skips
                # would be invisible in production.
                logger.warning(
                    "schedule %s has invalid cron_expr %r; skipping (%s)",
                    sched["id"],
                    sched["cron_expr"],
                    exc,
                )
                continue
            except CroniterBadDateError:
                # The expression parses but croniter found no date: one that
                # never occurs, an unlucky draw of a random field, or a base so
                # late the search runs past ``datetime.max``. croniter 8
                # reports that last case this way (it raised ``OverflowError``
                # before), so this is not called an invalid expression.
                logger.warning(
                    "schedule %s: no next slot for %r from %s %.80r; skipping",
                    sched["id"],
                    sched["cron_expr"],
                    column,
                    stored,
                )
                continue
            except Exception:
                # What the named errors miss: before croniter 8 a base that
                # parses can still be out of croniter's range
                # (``9999-12-31T23:59:30+00:00`` raises ``OverflowError``), and
                # on Windows it raises ``OSError`` under every version.
                logger.warning(
                    "schedule %s: no next slot for %r from %s %.80r; skipping",
                    sched["id"],
                    sched["cron_expr"],
                    column,
                    stored,
                    exc_info=True,
                )
                continue
            if next_fire.tzinfo is None:
                next_fire = next_fire.replace(tzinfo=timezone.utc)
            if next_fire <= now:
                due.append(sched)
        return due

    async def schedule_set_enabled(self, sched_id: str, enabled: bool) -> bool:
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            cur = db.execute(
                "UPDATE schedules SET enabled=? WHERE id=?",
                (1 if enabled else 0, sched_id),
            )
            self._commit_if_standalone(db)
        return cur.rowcount > 0

    async def schedule_delete(self, sched_id: str) -> bool:
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            cur = db.execute("DELETE FROM schedules WHERE id=?", (sched_id,))
            self._commit_if_standalone(db)
        return cur.rowcount > 0

    async def schedule_try_claim(
        self,
        sched_id: str,
        prev_last_run_at: str | None,
        when: datetime | None = None,
    ) -> bool:
        """Atomically claim a due schedule for this dispatcher.

        Compare-and-set on ``last_run_at``: advance it to ``when`` (now)
        and set status='running' only if the row's ``last_run_at`` still
        equals the value the caller read in ``schedule_list_due``
        (``prev_last_run_at`` — possibly None on first run, hence ``IS``
        not ``=``). Returns True iff this call won the claim
        (``rowcount == 1``). See issue #1564.

        ``last_run_error`` and ``last_run_result`` are cleared here so the
        prior run's outcome doesn't linger while the new run is in flight;
        the terminal ``schedule_mark_run`` repopulates them. ``job_state``
        is not touched: it is where the claimed run starts from. WAL +
        ``busy_timeout`` on the write connection serializes the racing
        UPDATEs, so a single conditional statement is self-atomic — no
        explicit transaction needed.
        """
        # At-most-once depends on the winning claim being durable before
        # the job runs. Joining a caller's transaction would let a rollback
        # make an already-executing slot claimable again (#1564, #2162), so
        # the claim and its terminal record own their own durability.
        self._require_transaction_idle("schedule_try_claim")
        db = self._get_db()
        with self._rolls_back_if_standalone(db):
            cur = db.execute(
                "UPDATE schedules SET last_run_at=?, last_run_status='running', "
                "last_run_error=NULL, last_run_result=NULL "
                "WHERE id=? AND last_run_at IS ?",
                (_run_stamp(when), sched_id, prev_last_run_at),
            )
            self._commit_if_standalone(db)
        return cur.rowcount == 1

    async def schedule_mark_run(
        self,
        sched_id: str,
        status: str,
        error: str | None = None,
        when: datetime | None = None,
        result: dict[str, Any] | None = None,
        state: StateUpdate = KEEP_STATE,
    ) -> None:
        """Record a run outcome. ``status`` ∈ {'ok','skipped','error','timeout'}.

        ``result`` is the runner's returned summary. It is stored with the
        ``last_run_at`` written by the same statement, so a reader can tell
        whether it still describes the latest run.

        ``state`` is what the run does to ``job_state``: a dict replaces it,
        ``None`` clears it, and ``KEEP_STATE`` (the default) leaves it out of
        the statement. A run that did not finish passes nothing, so the next
        run starts where this one did. The state is written by the statement
        that writes ``last_run_at``, so a claim that still matches
        ``last_run_at`` also matches the state its caller read.
        """
        stamp = _run_stamp(when)
        payload = (
            None if result is None else json.dumps({"run_at": stamp, "result": result}, default=str)
        )
        state_json = None if state is KEEP_STATE or state is None else json.dumps(state)
        db = self._get_db()
        # Terminal record for a claim that owns its durability: rolling it
        # back would leave the schedule stuck in 'running' forever.
        self._require_transaction_idle("schedule_mark_run")
        with self._rolls_back_if_standalone(db):
            if state is KEEP_STATE:
                db.execute(
                    "UPDATE schedules SET last_run_at=?, last_run_status=?, last_run_error=?, "
                    "last_run_result=? WHERE id=?",
                    (stamp, status, error, payload, sched_id),
                )
            else:
                db.execute(
                    "UPDATE schedules SET last_run_at=?, last_run_status=?, last_run_error=?, "
                    "last_run_result=?, job_state=? WHERE id=?",
                    (stamp, status, error, payload, state_json, sched_id),
                )
            self._commit_if_standalone(db)


_MAX_STORED_DEPTH: Final = 100
"""Deepest nesting a stored JSON value may have and still be read.

Every value memtomem writes is one or two levels deep. The limit exists
because Python 3.14 parses text nested 100,000 levels deep (3.12 and 3.13
raise ``RecursionError`` below 10,000), and serialising such a value fails,
or emits hundreds of millions of characters, in the listings that carry it.
At 100 levels ``json.dumps(..., indent=2)`` of the value is about 21,000
characters.
"""


def _too_deep(value: object) -> bool:
    """Whether *value* nests dicts and lists past ``_MAX_STORED_DEPTH``.

    Iterative, because the values it rejects are the ones a recursive walk
    cannot finish.
    """
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        children: Any
        if isinstance(node, dict):
            children = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if depth > _MAX_STORED_DEPTH:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def _load_object(raw: Any) -> tuple[dict | None, tuple[str, str] | None]:
    """Decode a stored JSON column that must hold an object.

    Returns ``(value, None)``, or ``(None, (kind, detail))``: *kind* is
    ``"unreadable"`` when the text does not parse and ``"malformed"`` when
    it parses to anything but an object at most ``_MAX_STORED_DEPTH`` deep.

    Never raises. Every schedule read decodes every row it returns, so one
    value that raised would fail the listings and the due check for the
    whole store. Text nested too deeply to parse raises ``RecursionError``,
    which is not a ``ValueError``.
    """
    if isinstance(raw, _Unreadable):
        return None, ("unreadable", raw.detail)
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError) as exc:
        return None, ("unreadable", f"{type(exc).__name__}: {exc}")
    if not isinstance(value, dict):
        return None, ("malformed", f"a JSON {type(value).__name__}, not an object")
    if _too_deep(value):
        return None, ("malformed", f"nested deeper than {_MAX_STORED_DEPTH} levels")
    return value, None


def _warn_ignored(sched_id: str, column: str, kind: str) -> None:
    article = "an" if kind == "unreadable" else "a"
    logger.warning("schedule %s has %s %s %s; ignoring", sched_id, article, kind, column)


def _decode_params(sched_id: str, raw: Any) -> tuple[dict | None, str | None]:
    """Return ``(params, None)``, or ``(None, reason)`` when they cannot be used.

    Unlike the other two columns, an unusable value is not read as empty:
    ``{}`` would run the job with its defaults, which for
    ``importance_decay`` is a deletion at ``max_age_days=90``. The reason is
    the row's ``params_error``, and every run path records the run as an
    error with it (``scheduler.jobs.stored_params``). Empty text, ``null``
    and ``[]`` are unusable too; they used to run with the defaults.
    """
    params, problem = _load_object(raw)
    if problem is None:
        return params, None
    kind, detail = problem
    reason = f"{kind} params_json ({detail})"
    logger.warning("schedule %s has %s; its runs record an error", sched_id, reason)
    return None, reason


_COLUMNS: Final = (
    "id",
    "cron_expr",
    "job_kind",
    "params_json",
    "enabled",
    "created_at",
    "last_run_at",
    "last_run_status",
    "last_run_error",
    "last_run_result",
    "job_state",
)
_JSON_COLUMNS: Final = frozenset({"params_json", "last_run_result", "job_state"})


def _fetched(column: str) -> str:
    """Fetch *column* without letting ``sqlite3`` decode it, plus its storage class.

    ``sqlite3`` decodes TEXT while fetching, so one value that is not valid in
    the database's encoding raised before any per-row code ran, for every
    schedule read (#3466). TEXT comes back as its bytes instead, decoded by
    ``_decode_value``; numbers, BLOBs and NULL come back as they are stored.
    Qualified, so a ``WHERE`` or ``ORDER BY`` on ``schedules.<column>`` reads
    the stored value, not this expression.
    """
    qualified = f"schedules.{column}"
    return (
        f"CASE typeof({qualified}) WHEN 'text' THEN CAST({qualified} AS BLOB) "
        f"ELSE {qualified} END, typeof({qualified})"
    )


# The projection every schedule read fetches, built from the fixed ``_COLUMNS``
# names only. Each read spells its own ``SELECT`` so the statement starts with
# its verb (``test_mixin_commit_guard`` reads an f-string's leading literal).
_ROW_COLUMNS: Final = ", ".join(_fetched(c) for c in _COLUMNS)

_CODECS: Final = {"UTF-8": "utf-8", "UTF-16le": "utf-16-le", "UTF-16be": "utf-16-be"}


def _text_codec(db: Any) -> str:
    """The codec TEXT is stored in on *db*: the cast to BLOB keeps those bytes."""
    (encoding,) = db.execute("PRAGMA encoding").fetchone()
    return _CODECS.get(encoding, "utf-8")


class _Unreadable:
    """A JSON column's stored value that does not decode as text."""

    def __init__(self, detail: str) -> None:
        self.detail = detail


class _DecodedRow:
    """A fetched row, decoded: every value a ``str``, a number, ``None`` or a stand-in.

    A value that is not text in the database's encoding (invalid text, or any
    BLOB outside a JSON column) is shown as the ``repr`` of its bytes, the
    string ``mm schedule list --json`` already printed for a BLOB. That string
    is for display: nothing compares it with a stored value. An unreadable
    ``id`` is ``None`` instead, since its ``repr`` could be another row's id.

    ``id_class`` is set when no ``str`` can address the row (``WHERE id=?``
    and the claim match none): its ``id`` is NULL, which the schema's ``TEXT
    PRIMARY KEY`` admits, or not text that can be read. It is the storage
    class, and ``id_shown`` what the row is called in warnings and
    ``cron_error``.
    """

    def __init__(
        self,
        values: dict[str, Any],
        unreadable: set[str],
        id_class: str | None,
        id_shown: str | None,
    ):
        self.values = values
        self.unreadable = frozenset(unreadable)
        self.id_class = id_class
        # A readable id is a ``str``; an unaddressable one is named by ``id_shown``.
        self.label: str = str(id_shown if id_class is not None else values["id"])

    @property
    def id_error(self) -> str | None:
        """The ``cron_error`` of a row no command can address, else ``None``."""
        if self.id_class is None:
            return None
        if self.id_class == "null":
            return "unreadable id: stored as NULL"
        return f"unreadable id: stored as {self.id_class} {self.label}"


def _decode_value(column: str, raw: Any, storage_class: str, codec: str) -> tuple[Any, bool]:
    """Return ``(value, readable)`` for one fetched column. Never raises.

    Text is read only when it decodes strictly in the database's encoding.
    A BLOB is unreadable outside the JSON columns even when its bytes are
    text: ``WHERE id=?`` and the claim's ``last_run_at IS ?`` compare with
    text, which a BLOB never equals, and a BLOB ``cron_expr``, ``job_kind`` or
    ``created_at`` was never run before either. In a JSON column a BLOB is
    read as strict UTF-8, with a leading BOM removed, as ``json.loads`` read
    it before; one in another encoding is no longer guessed at.
    """
    if storage_class not in ("text", "blob") or column == "enabled":
        # NULL, a number, or ``enabled``, which is only ever read with
        # ``bool()``: the same truth value as before.
        return raw, True
    data = bytes(raw)
    try:
        if storage_class == "text":
            return data.decode(codec), True
        if column in _JSON_COLUMNS:
            return data.decode("utf-8").removeprefix("\ufeff"), True
    except UnicodeDecodeError as exc:
        if column in _JSON_COLUMNS:
            return _Unreadable(f"{type(exc).__name__}: {exc}"), False
    return repr(data), False


def _decode_row(row: tuple, codec: str) -> _DecodedRow:
    values: dict[str, Any] = {}
    unreadable: set[str] = set()
    id_class = id_shown = None
    for index, column in enumerate(_COLUMNS):
        raw, storage_class = row[2 * index], row[2 * index + 1]
        value, readable = _decode_value(column, raw, storage_class, codec)
        if not readable:
            unreadable.add(column)
            if column == "id":
                id_class, id_shown = storage_class, value
                value = None
        elif column == "id" and value is None:
            id_class, id_shown = "null", "NULL"
        values[column] = value
    return _DecodedRow(values, unreadable, id_class, id_shown)


def _row_to_dict(row: _DecodedRow) -> dict:
    v = row.values
    params, params_error = _decode_params(row.label, v["params_json"])
    last_run_result = _decode_result(
        row.label,
        v["last_run_at"],
        v["last_run_result"],
        stamp_readable="last_run_at" not in row.unreadable,
    )
    cron_error: str | None
    if row.id_error is not None:
        cron_error = row.id_error
    else:
        cron_error = _cron_error(v["cron_expr"], v["created_at"], v["last_run_at"])
    return {
        "id": v["id"],
        "cron_expr": v["cron_expr"],
        "job_kind": v["job_kind"],
        "params": params,
        "params_error": params_error,
        "enabled": bool(v["enabled"]),
        "created_at": v["created_at"],
        "last_run_at": v["last_run_at"],
        "last_run_status": v["last_run_status"],
        "last_run_error": v["last_run_error"],
        "last_run_result": last_run_result,
        "state": _decode_state(row.label, v["job_state"]),
        "cron_error": cron_error,
    }


def _decode_state(sched_id: str, raw: Any) -> dict | None:
    """Return the stored job state, or ``None`` when there is none to use.

    NULL is the ordinary value: a job that keeps no state, a schedule that
    has not run, or a walk that starts over. A value ``_load_object``
    refuses is logged and read as ``None``; what an object has to hold is
    the job's own check.
    """
    if raw is None:
        return None
    state, problem = _load_object(raw)
    if problem is not None:
        _warn_ignored(sched_id, "job_state", problem[0])
        return None
    return state


def _decode_result(
    sched_id: str, last_run_at: str | None, raw: Any, *, stamp_readable: bool = True
) -> dict | None:
    """Return the stored result only if it was written with the current ``last_run_at``.

    An older binary's claim or completion advances ``last_run_at`` without
    touching ``last_run_result``, so an envelope whose ``run_at`` differs
    describes an earlier run. Compare the raw strings: as parsed datetimes, a
    ``.000000`` stamp would equal the whole-second stamp such a binary writes.

    With ``stamp_readable`` false, ``last_run_at`` holds the shown bytes of a
    value that could not be read, which is no stamp: the result is ``None``
    whatever its ``run_at`` says, after the same checks and warnings.
    """
    if raw is None:
        return None
    envelope, problem = _load_object(raw)
    if problem is not None:
        _warn_ignored(sched_id, "last_run_result", problem[0])
        return None
    if envelope is None or not isinstance(envelope.get("result"), dict):
        logger.warning("schedule %s has a malformed last_run_result; ignoring", sched_id)
        return None
    if not stamp_readable or envelope.get("run_at") != last_run_at:
        return None
    return envelope["result"]
