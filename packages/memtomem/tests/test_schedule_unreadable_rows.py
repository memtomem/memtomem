"""One schedule row the scheduler cannot read stops no other schedule (#3440).

Every schedule read decodes every row it returns, so one stored value that
raised failed ``schedule_list_all`` and ``schedule_list_due`` for the whole
store, and the dispatcher, which logs a failed due scan and returns, ran no
schedule at all. Reaching it needs a write from outside memtomem; the rows
here are corrupted with a direct ``UPDATE``, as the issue reproduced them.

An unreadable ``params_json`` is never read as ``{}``: that would run the job
with its defaults, and ``importance_decay``'s are a deletion.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.cli.schedule_cmd import schedule
from memtomem.config import HealthWatchdogConfig, SchedulerConfig
from memtomem.scheduler.jobs import JOB_KINDS
from memtomem.server.context import AppContext
from memtomem.server.health_watchdog import HealthWatchdog
from memtomem.server.tools import schedule as schedule_tools
from memtomem.storage.mixins import schedules as schedules_mod

LOGGER = "memtomem.storage.mixins.schedules"
LIMIT = schedules_mod._MAX_STORED_DEPTH
LATER = datetime(2030, 1, 1, tzinfo=timezone.utc)


def nested(depth: int) -> dict:
    """An object *depth* levels deep, alternating dicts and lists below the root."""
    value: object = 1
    for level in range(depth - 1):
        value = [value] if level % 2 else {"k": value}
    return {"k": value}


def depth_of(value: object) -> int:
    if isinstance(value, dict):
        return 1 + max((depth_of(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((depth_of(v) for v in value), default=0)
    return 0


def test_the_fixture_depths_are_what_they_say():
    assert depth_of(nested(LIMIT)) == LIMIT
    assert depth_of(nested(LIMIT + 1)) == LIMIT + 1


class _Rows:
    def __init__(self, storage):
        self.storage = storage

    def add(self, job_kind="dead_chunk_link_cleanup", params=None) -> str:
        return asyncio.run(self.storage.schedule_insert("* * * * *", job_kind, params or {}))

    def set(self, sid, column, value) -> None:
        db = self.storage._get_db()
        db.execute(f"UPDATE schedules SET {column}=? WHERE id=?", (value, sid))
        db.commit()

    def get(self, sid) -> dict:
        return asyncio.run(self.storage.schedule_get(sid))

    def listed(self) -> dict[str, dict]:
        return {r["id"]: r for r in asyncio.run(self.storage.schedule_list_all())}

    def due(self) -> list[str]:
        return [r["id"] for r in asyncio.run(self.storage.schedule_list_due(LATER))]


@pytest.fixture
def rows(storage):
    return _Rows(storage)


# ── The three JSON columns ────────────────────────────────────────────


def _result_envelope(run_at: str, result: object) -> str:
    # A valid envelope written with the row's own stamp, so only the nesting
    # inside ``result`` can make the read refuse it.
    return json.dumps({"run_at": run_at, "result": result})


DEEP_TEXT = '{"k":' * 10_000 + "1" + "}" * 10_000


def _parses(text: str) -> bool:
    try:
        json.loads(text)
    except RecursionError:
        return False
    return True


# 10,000 levels raise ``RecursionError`` on 3.12 and 3.13 and parse on 3.14,
# where the depth limit refuses them instead.
CORRUPT = {
    "not json": "unreadable",
    "10,000 levels": "malformed" if _parses(DEEP_TEXT) else "unreadable",
    "past the depth limit": "malformed",
    "an array": "malformed",
}


def _corrupt_text(case: str) -> str:
    return {
        "not json": "{not json",
        "10,000 levels": DEEP_TEXT,
        "past the depth limit": json.dumps(nested(LIMIT + 1)),
        "an array": "[]",
    }[case]


def _store_corrupt(rows: _Rows, sid: str, column: str, case: str) -> None:
    if column == "last_run_result":
        stamp = "2026-01-01T00:00:00.000000+00:00"
        rows.set(sid, "last_run_at", stamp)
        if case == "past the depth limit":
            text = _result_envelope(stamp, nested(LIMIT))  # LIMIT + 1 with the envelope
        elif case == "10,000 levels":
            text = '{"run_at": "%s", "result": %s}' % (stamp, DEEP_TEXT)
        else:
            text = _corrupt_text(case)
        rows.set(sid, column, text)
    else:
        rows.set(sid, column, _corrupt_text(case))


READ_AS = {"params_json": "params", "job_state": "state", "last_run_result": "last_run_result"}


@pytest.mark.parametrize("column", list(READ_AS))
@pytest.mark.parametrize("case", list(CORRUPT))
def test_every_listing_survives_one_unreadable_value(rows, column, case):
    bad = rows.add()
    good = rows.add()
    _store_corrupt(rows, bad, column, case)

    listed = rows.listed()

    assert set(listed) == {bad, good}
    assert listed[bad][READ_AS[column]] is None
    assert rows.get(bad)[READ_AS[column]] is None
    assert sorted(rows.due()) == sorted([bad, good])
    # Both shapes the listing surfaces serialise (CLI --json, mem_schedule_list).
    assert json.loads(json.dumps(list(listed.values()), indent=2, default=str))
    assert json.loads(json.dumps({"schedules": list(listed.values())}))


@pytest.mark.parametrize("column", ["job_state", "last_run_result"])
@pytest.mark.parametrize("case", list(CORRUPT))
def test_state_and_result_are_ignored_with_a_warning(rows, caplog, column, case):
    sid = rows.add()
    _store_corrupt(rows, sid, column, case)
    kind = CORRUPT[case]
    article = "an" if kind == "unreadable" else "a"

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        rows.get(sid)

    assert [r.getMessage() for r in caplog.records] == [
        f"schedule {sid} has {article} {kind} {column}; ignoring"
    ]


def test_values_at_the_depth_limit_are_read_as_written(rows):
    sid = rows.add()
    stamp = "2026-01-01T00:00:00.000000+00:00"
    rows.set(sid, "last_run_at", stamp)
    # The envelope adds one level above ``result``.
    rows.set(sid, "last_run_result", _result_envelope(stamp, nested(LIMIT - 1)))
    rows.set(sid, "job_state", json.dumps(nested(LIMIT)))
    rows.set(sid, "params_json", json.dumps(nested(LIMIT)))

    got = rows.get(sid)

    assert got["last_run_result"] == nested(LIMIT - 1)
    assert got["state"] == nested(LIMIT)
    assert (got["params"], got["params_error"]) == (nested(LIMIT), None)


def test_a_parser_that_gives_up_on_params_is_a_params_error(rows, monkeypatch):
    """``RecursionError`` is unreadable on every interpreter, not only 3.12 and 3.13.

    3.14 parses 100,000 levels, so the parser is replaced for the stored text.
    """
    stored = '{"max_age_days": 30}'
    sid = rows.add("importance_decay")
    rows.set(sid, "params_json", stored)
    parse = json.loads

    def give_up_on(raw, *args, **kwargs):
        if raw == stored:
            raise RecursionError("maximum recursion depth exceeded")
        return parse(raw, *args, **kwargs)

    monkeypatch.setattr(json, "loads", give_up_on)

    got = rows.get(sid)

    assert got["params"] is None
    assert got["params_error"] == (
        "unreadable params_json (RecursionError: maximum recursion depth exceeded)"
    )


# ── params_json: never the defaults ──────────────────────────────────

UNUSABLE_PARAMS = {
    "": "unreadable params_json (JSONDecodeError: ",
    "null": "malformed params_json (a JSON NoneType, not an object)",
    "[]": "malformed params_json (a JSON list, not an object)",
    "{not json": "unreadable params_json (JSONDecodeError: ",
    json.dumps(nested(LIMIT + 1)): f"malformed params_json (nested deeper than {LIMIT} levels)",
}


@pytest.mark.parametrize("stored", list(UNUSABLE_PARAMS), ids=lambda s: repr(s[:12]))
def test_unusable_params_are_an_error_on_the_row(rows, caplog, stored):
    sid = rows.add("importance_decay", {"max_age_days": 30})
    rows.set(sid, "params_json", stored)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        got = rows.get(sid)

    assert got["params"] is None
    assert got["params_error"].startswith(UNUSABLE_PARAMS[stored]), got["params_error"]
    assert [r.getMessage() for r in caplog.records] == [
        f"schedule {sid} has {got['params_error']}; its runs record an error"
    ]


SURFACES = ["dispatcher", "mcp", "cli"]


@pytest.fixture
def run_through(components, monkeypatch):
    """Run a schedule through one of the three paths; record runner calls."""
    app = AppContext.from_components(components)

    @asynccontextmanager
    async def fake_components():
        yield components

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_components)
    monkeypatch.setattr(schedule_tools, "_get_app_initialized", AsyncMock(return_value=app))
    monkeypatch.setattr(schedule_tools, "_run_now_timeout", lambda app: 5.0)
    calls: list[dict] = []

    async def spy(app, **kwargs):
        calls.append(kwargs)
        return {"deleted_chunks": 0}

    spec = JOB_KINDS["importance_decay"]
    monkeypatch.setitem(JOB_KINDS, "importance_decay", dataclasses.replace(spec, runner=spy))

    def run(surface: str, sid: str):
        if surface == "dispatcher":

            async def go():
                sched = await components.storage.schedule_get(sid)
                watchdog = HealthWatchdog(
                    app,
                    HealthWatchdogConfig(enabled=True),
                    SchedulerConfig(enabled=True, runner_timeout_seconds=5.0),
                )
                await watchdog._run_schedule(sched, 5.0)

            asyncio.run(go())
            return None
        if surface == "mcp":
            return json.loads(asyncio.run(schedule_tools.mem_schedule_run_now(sid)))
        return CliRunner().invoke(cli, ["schedule", "run-now", sid])

    run.calls = calls  # type: ignore[attr-defined]
    run.app = app  # type: ignore[attr-defined]
    return run


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("stored", ["", "null", "[]", "{not json"], ids=repr)
def test_no_run_path_runs_unusable_params_with_the_defaults(rows, run_through, surface, stored):
    sid = rows.add("importance_decay", {"max_age_days": 30})
    rows.set(sid, "params_json", stored)
    reason = rows.get(sid)["params_error"]

    returned = run_through(surface, sid)

    assert run_through.calls == []
    after = rows.get(sid)
    assert after["last_run_status"] == "error"
    # The decoder's reason, not pydantic's complaint about ``None``.
    assert after["last_run_error"] == f"invalid params: {reason}"
    if surface == "mcp":
        assert returned == {"ok": False, "reason": f"invalid params: {reason}"}
    elif surface == "cli":
        assert returned.exit_code != 0
        assert f"invalid params: {reason}" in returned.output


def test_the_reason_is_in_the_json_listing_and_the_plain_one_shows_the_error(rows, run_through):
    sid = rows.add("importance_decay", {"max_age_days": 30})
    rows.set(sid, "params_json", "[]")
    run_through("dispatcher", sid)
    reason = "malformed params_json (a JSON list, not an object)"

    plain = CliRunner().invoke(cli, ["schedule", "list"])
    as_json = CliRunner().invoke(cli, ["schedule", "list", "--json"])

    assert plain.exit_code == 0, plain.output
    (line,) = [ln for ln in plain.output.splitlines() if sid in ln]
    assert line.endswith("(error)"), line
    (row,) = [r for r in json.loads(as_json.stdout) if r["id"] == sid]
    assert (row["params"], row["params_error"]) == (None, reason)
    assert row["last_run_error"] == f"invalid params: {reason}"


@pytest.mark.parametrize("surface", SURFACES)
def test_readable_params_still_run(rows, run_through, surface):
    sid = rows.add("importance_decay", {"max_age_days": 30})

    run_through(surface, sid)

    assert run_through.calls == [{"max_age_days": 30.0, "source_filter": None}]
    assert rows.get(sid)["last_run_status"] == "ok"


def test_the_dispatcher_runs_the_healthy_row_beside_an_unusable_one(rows, run_through):
    bad = rows.add("importance_decay", {"max_age_days": 30})
    good = rows.add("importance_decay", {"max_age_days": 7})
    rows.set(bad, "params_json", "{not json")
    for sid in (bad, good):  # due now: a slot has passed since creation
        rows.set(sid, "created_at", "2026-01-01T00:00:00+00:00")

    async def tick():
        watchdog = HealthWatchdog(
            run_through.app,
            HealthWatchdogConfig(enabled=True),
            SchedulerConfig(enabled=True, runner_timeout_seconds=5.0),
        )
        await watchdog._dispatch_schedules()

    asyncio.run(tick())

    assert run_through.calls == [{"max_age_days": 7.0, "source_filter": None}]
    assert rows.get(good)["last_run_status"] == "ok"
    assert rows.get(bad)["last_run_status"] == "error"


# ── Bytes that are not text (#3466) ───────────────────────────────────
#
# ``sqlite3`` decodes TEXT while fetching, so one stored value that is not
# valid in the database's encoding failed the fetch, before any per-row code,
# for every schedule read. A BLOB in a text column reached the row dict as
# ``bytes``, which ``mem_schedule_list``'s ``json.dumps`` cannot serialise.

TEXT_COLUMNS = [
    "id",
    "cron_expr",
    "job_kind",
    "params_json",
    "created_at",
    "last_run_at",
    "last_run_status",
    "last_run_error",
    "last_run_result",
    "job_state",
]
BAD_BYTES = b"\x80"
STORED_AS = {"invalid text": "CAST(? AS TEXT)", "blob": "?"}
SHOWN = repr(BAD_BYTES)  # "b'\\x80'"
STAMP = "2026-01-01T00:00:00.000000+00:00"


def _store_bytes(rows: _Rows, sid: str, column: str, value: bytes, form: str) -> None:
    db = rows.storage._get_db()
    db.execute(f"UPDATE schedules SET {column}={STORED_AS[form]} WHERE id=?", (value, sid))
    db.commit()


def _listed_by_position(rows: _Rows) -> list[dict]:
    return asyncio.run(rows.storage.schedule_list_all())


def _expected_bad(column: str, form: str, before: dict) -> dict:
    """The bad row's dict: *before* with the one column's reading changed."""
    want = dict(before)
    if column == "id":
        want["id"] = None
        want["cron_error"] = f"unreadable id: stored as {form.split()[-1]} {SHOWN}"
    elif column == "enabled":
        want["enabled"] = True
    elif column == "params_json":
        want["params"] = None
    elif column == "job_state":
        want["state"] = None
    elif column == "last_run_result":
        want["last_run_result"] = None
    else:
        want[column] = SHOWN
    if column in ("last_run_at", "created_at"):
        want["cron_error"] = None  # compared by prefix below
    if column == "last_run_at":
        want["last_run_result"] = None
    if column == "cron_expr":
        want["cron_error"] = None  # compared by kind below
    return want


@pytest.mark.parametrize("form", list(STORED_AS))
@pytest.mark.parametrize("column", TEXT_COLUMNS + ["enabled"])
def test_one_undecodable_value_stops_no_other_read(rows, column, form):
    bad = rows.add()
    good = rows.add()
    for sid in (bad, good):
        rows.set(sid, "created_at", "2026-01-01T00:00:00+00:00")
    if column == "last_run_result":
        rows.set(bad, "last_run_at", STAMP)
    before_bad, before_good = rows.get(bad), rows.get(good)
    _store_bytes(rows, bad, column, BAD_BYTES, form)

    listed = _listed_by_position(rows)

    assert len(listed) == 2
    (got_good,) = [r for r in listed if r["id"] == good]
    (got_bad,) = [r for r in listed if r is not got_good]
    assert got_good == before_good
    assert rows.get(good) == before_good

    want = _expected_bad(column, form, before_bad)
    for key in ("cron_error", "params_error"):
        want.pop(key)
    got = {k: v for k, v in got_bad.items() if k not in ("cron_error", "params_error")}
    assert got == want
    error = got_bad["cron_error"]
    if column == "id":
        assert error == f"unreadable id: stored as {form.split()[-1]} {SHOWN}"
    elif column in ("last_run_at", "created_at"):
        assert error.startswith(f"unparsable {column}: "), error
    elif column == "cron_expr":
        assert error is not None and not error.startswith(("unchecked: ", "unparsable ")), error
    else:
        assert error is None
    if column == "params_json":
        assert got_bad["params_error"].startswith("unreadable params_json (UnicodeDecodeError: "), (
            got_bad["params_error"]
        )
    else:
        assert got_bad["params_error"] is None
    if column != "id":
        assert rows.get(bad) == got_bad

    # Both shapes the listing surfaces serialise (CLI --json, mem_schedule_list).
    assert json.loads(json.dumps(listed, indent=2, default=str))
    assert json.loads(json.dumps({"schedules": listed}))

    blocks = {"id", "cron_expr", "created_at", "last_run_at", "enabled"}
    due = asyncio.run(rows.storage.schedule_list_due(LATER))
    assert [r["id"] for r in due if r["id"] == good] == [good]
    assert len(due) == (1 if column in blocks else 2)


def test_an_undecodable_id_is_named_in_the_warnings_and_never_due(rows, caplog):
    bad = rows.add()
    rows.set(bad, "created_at", "2026-01-01T00:00:00+00:00")
    _store_bytes(rows, bad, "id", BAD_BYTES, "invalid text")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        due = asyncio.run(rows.storage.schedule_list_due(LATER))

    assert due == []
    assert [r.getMessage() for r in caplog.records] == [
        f"schedule {SHOWN} has an unreadable id (stored as text); skipping"
    ]


VALID_TEXT_BLOBS = {
    "cron_expr": b"* * * * *",
    "created_at": b"2026-01-01T00:00:00+00:00",
    "last_run_at": STAMP.encode(),
    "job_kind": b"importance_decay",
}


@pytest.fixture
def claims(rows, monkeypatch):
    """Every ``schedule_try_claim`` call's schedule id, in order."""
    seen: list[str] = []
    claim = rows.storage.schedule_try_claim

    async def spy(sched_id, *args, **kwargs):
        seen.append(sched_id)
        return await claim(sched_id, *args, **kwargs)

    monkeypatch.setattr(rows.storage, "schedule_try_claim", spy)
    return seen


def _tick(app) -> None:
    async def go():
        watchdog = HealthWatchdog(
            app,
            HealthWatchdogConfig(enabled=True),
            SchedulerConfig(enabled=True, runner_timeout_seconds=5.0),
        )
        await watchdog._dispatch_schedules()

    asyncio.run(go())


@pytest.mark.parametrize("column", list(VALID_TEXT_BLOBS))
def test_a_blob_of_valid_text_runs_nothing(rows, run_through, claims, column):
    """A BLOB is unreadable even when its bytes are text: nothing it held ran before.

    A healthy row due in the same tick, after the bad one, still runs.
    """
    bad = rows.add("importance_decay", {"max_age_days": 30})
    healthy = rows.add("importance_decay", {"max_age_days": 7})
    for sid in (bad, healthy):
        rows.set(sid, "created_at", "2026-01-01T00:00:00+00:00")
    _store_bytes(rows, bad, column, VALID_TEXT_BLOBS[column], "blob")
    listed = rows.get(bad)

    _tick(run_through.app)

    assert run_through.calls == [{"max_age_days": 7.0, "source_filter": None}]
    assert rows.get(healthy)["last_run_status"] == "ok"
    claims = [sid for sid in claims if sid != healthy]
    if column in ("created_at", "last_run_at"):
        assert listed["cron_error"].startswith(f"unparsable {column}: "), listed["cron_error"]
        assert claims == []
    elif column == "cron_expr":
        assert claims == []
    else:  # an unknown kind: claimed, then recorded as an error
        assert claims == [bad]
        assert rows.get(bad)["last_run_status"] == "error"


def test_a_blob_id_is_not_read_as_the_text_id_it_spells(rows, run_through, claims):
    """A decoder that turned ``b'healthy'`` into ``'healthy'`` would claim the other row."""
    blob_row = rows.add("importance_decay", {"max_age_days": 30})
    text_row = rows.add("importance_decay", {"max_age_days": 7})
    repr_row = rows.add("importance_decay", {"max_age_days": 3})
    for sid in (blob_row, text_row, repr_row):
        rows.set(sid, "created_at", "2026-01-01T00:00:00+00:00")
    rows.set(text_row, "enabled", 0)
    rows.set(repr_row, "enabled", 0)
    _store_bytes(rows, blob_row, "id", b"healthy", "blob")
    rows.set(text_row, "id", "healthy")
    rows.set(repr_row, "id", repr(b"healthy"))
    before = rows.get("healthy")

    listed = _listed_by_position(rows)
    _tick(run_through.app)

    ids = sorted(str(r["id"]) for r in listed)
    assert ids == sorted(["None", "healthy", repr(b"healthy")])
    (corrupt,) = [r for r in listed if r["id"] is None]
    assert corrupt["cron_error"] == f"unreadable id: stored as blob {repr(b'healthy')}"
    assert claims == []
    assert run_through.calls == []
    assert rows.get("healthy") == before
    assert rows.get(repr(b"healthy"))["last_run_status"] is None


def test_an_unreadable_last_run_at_never_matches_a_result_envelope(rows):
    sid = rows.add()
    _store_bytes(rows, sid, "last_run_at", BAD_BYTES, "invalid text")
    rows.set(sid, "last_run_result", _result_envelope(SHOWN, {"deleted": 1}))

    got = rows.get(sid)

    assert got["last_run_at"] == SHOWN
    assert got["last_run_result"] is None


def test_an_unreadable_last_run_at_still_reports_an_unreadable_result(rows, caplog):
    sid = rows.add()
    _store_bytes(rows, sid, "last_run_at", STAMP.encode(), "blob")
    _store_bytes(rows, sid, "last_run_result", BAD_BYTES, "invalid text")

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        got = rows.get(sid)

    assert got["last_run_result"] is None
    assert [r.getMessage() for r in caplog.records] == [
        f"schedule {sid} has an unreadable last_run_result; ignoring"
    ]


def test_an_unreadable_created_at_blocks_nothing_once_the_row_has_run(rows):
    """``created_at`` is the base only before the first run (``_schedule_base``)."""
    sid = rows.add()
    rows.set(sid, "last_run_at", STAMP)
    _store_bytes(rows, sid, "created_at", BAD_BYTES, "invalid text")

    got = rows.get(sid)

    assert got["created_at"] == SHOWN
    assert got["cron_error"] is None
    assert rows.due() == [sid]


def test_run_now_replaces_an_unreadable_last_run_at(rows, run_through):
    sid = rows.add("importance_decay", {"max_age_days": 30})
    _store_bytes(rows, sid, "last_run_at", BAD_BYTES, "invalid text")

    run_through("cli", sid)

    after = rows.get(sid)
    assert after["last_run_status"] == "ok"
    assert after["cron_error"] is None
    _parse = schedules_mod._parse_iso_utc
    assert _parse(after["last_run_at"])


# A valid object whose one string holds a byte that is not UTF-8. A lossy or
# replacing decoder parses it; only a strict one refuses it.
IN_STRING = b'{"max_age_days": 30, "source_filter": "a\x80b"}'


@pytest.mark.parametrize("form", list(STORED_AS))
def test_params_with_a_bad_byte_inside_a_string_never_run(rows, run_through, form):
    sid = rows.add("importance_decay", {"max_age_days": 30})
    rows.set(sid, "created_at", "2026-01-01T00:00:00+00:00")
    _store_bytes(rows, sid, "params_json", IN_STRING, form)

    got = rows.get(sid)
    _tick(run_through.app)

    assert got["params"] is None
    assert got["params_error"].startswith("unreadable params_json (UnicodeDecodeError: ")
    assert run_through.calls == []
    after = rows.get(sid)
    assert after["last_run_status"] == "error"
    assert after["last_run_error"] == f"invalid params: {got['params_error']}"


@pytest.mark.parametrize("form", list(STORED_AS))
def test_state_with_a_bad_byte_inside_a_string_is_ignored(rows, caplog, form):
    sid = rows.add()
    _store_bytes(rows, sid, "job_state", b'{"after": "a\x80b"}', form)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        got = rows.get(sid)

    assert got["state"] is None
    assert [r.getMessage() for r in caplog.records] == [
        f"schedule {sid} has an unreadable job_state; ignoring"
    ]


@pytest.mark.parametrize("form", list(STORED_AS))
def test_a_result_with_a_bad_byte_inside_a_string_is_ignored(rows, caplog, form):
    sid = rows.add()
    rows.set(sid, "last_run_at", STAMP)
    envelope = b'{"run_at": "' + STAMP.encode() + b'", "result": {"k": "a\x80b"}}'
    _store_bytes(rows, sid, "last_run_result", envelope, form)

    with caplog.at_level(logging.WARNING, logger=LOGGER):
        got = rows.get(sid)

    assert got["last_run_result"] is None
    assert [r.getMessage() for r in caplog.records] == [
        f"schedule {sid} has an unreadable last_run_result; ignoring"
    ]


BOM = b"\xef\xbb\xbf"


@pytest.mark.parametrize("bom", [b"", BOM], ids=["plain", "bom"])
def test_a_blob_of_utf8_json_is_still_read_in_every_json_column(rows, bom):
    sid = rows.add()
    rows.set(sid, "last_run_at", STAMP)
    envelope = json.dumps({"run_at": STAMP, "result": {"k": "é"}}).encode()
    _store_bytes(rows, sid, "params_json", bom + '{"k": "é"}'.encode(), "blob")
    _store_bytes(rows, sid, "job_state", bom + '{"after": "é"}'.encode(), "blob")
    _store_bytes(rows, sid, "last_run_result", bom + envelope, "blob")

    got = rows.get(sid)

    assert (got["params"], got["params_error"]) == ({"k": "é"}, None)
    assert got["state"] == {"after": "é"}
    assert got["last_run_result"] == {"k": "é"}


def test_text_that_starts_with_a_bom_stays_unreadable(rows):
    sid = rows.add()
    rows.set(sid, "last_run_at", STAMP)
    rows.set(sid, "params_json", '\ufeff{"k": 1}')
    rows.set(sid, "job_state", '\ufeff{"after": 1}')
    rows.set(sid, "last_run_result", "\ufeff" + _result_envelope(STAMP, {"k": 1}))

    got = rows.get(sid)

    assert got["params"] is None
    assert got["params_error"].startswith("unreadable params_json (JSONDecodeError: ")
    assert got["state"] is None
    assert got["last_run_result"] is None


def test_a_utf16_json_blob_is_unreadable_params(rows, run_through):
    """``json.loads(bytes)`` guesses UTF-16; a guessed ``{}`` would run the defaults."""
    sid = rows.add("importance_decay", {"max_age_days": 30})
    rows.set(sid, "created_at", "2026-01-01T00:00:00+00:00")
    _store_bytes(rows, sid, "params_json", "{}".encode("utf-16-le"), "blob")

    got = rows.get(sid)
    _tick(run_through.app)

    assert got["params"] is None
    # ``{}`` in UTF-16 is NULs between ASCII: valid UTF-8, then not JSON.
    assert got["params_error"].startswith("unreadable params_json (JSONDecodeError: ")
    assert run_through.calls == []


def test_the_listing_keeps_its_order_around_a_blob_created_at(rows):
    first = rows.add()
    second = rows.add()
    third = rows.add()
    rows.set(first, "created_at", "2026-01-01T00:00:00+00:00")
    rows.set(third, "created_at", "2026-03-01T00:00:00+00:00")
    _store_bytes(rows, second, "created_at", b"", "blob")
    db = rows.storage._get_db()
    stored_order = [
        r[0] for r in db.execute("SELECT id FROM schedules ORDER BY created_at").fetchall()
    ]

    listed = [r["id"] for r in _listed_by_position(rows)]

    assert listed == stored_order
    assert listed == [first, third, second]  # SQLite sorts TEXT before BLOB


# ── The plain listing and the cleanup the guide gives ─────────────────


@pytest.mark.parametrize("with_blocked", [True, False], ids=["beside-blocked", "alone"])
def test_the_plain_listing_names_an_unreadable_id(rows, components, monkeypatch, with_blocked):
    @asynccontextmanager
    async def fake_components():
        yield components

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_components)
    good = rows.add()
    if with_blocked:
        bad = rows.add()
        rows.set(bad, "cron_expr", "not cron")  # a readable row that is blocked
    corrupt = rows.add()
    _store_bytes(rows, corrupt, "id", BAD_BYTES, "invalid text")

    plain = CliRunner().invoke(cli, ["schedule", "list"])

    assert plain.exit_code == 0, plain.output
    lines = plain.output.splitlines()
    (row,) = [ln for ln in lines if "<unreadable>" in ln]
    assert row.endswith("(automatic runs blocked: stored id unreadable)"), row
    assert [ln for ln in lines if good in ln]
    blocked_lines = [ln for ln in lines if ln.startswith("1 schedule(s) are not run")]
    assert len(blocked_lines) == (1 if with_blocked else 0), plain.output
    assert all("delete <id>" in ln for ln in blocked_lines)
    if not with_blocked:
        assert "delete <id>" not in plain.output
    (closing,) = [ln for ln in lines if "cannot be addressed" in ln]
    assert closing.startswith("1 schedule(s) have an id that cannot be read"), closing
    assert "delete <id>" not in closing
    assert "mm schedule add" in closing and "SQLite" in closing


def test_the_plain_listing_escapes_a_surrogate_in_a_skipped_reason(rows, components, monkeypatch):
    @asynccontextmanager
    async def fake_components():
        yield components

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_components)
    damaged = rows.add()
    healthy = rows.add()
    rows.set(damaged, "created_at", "2026-01-01T00:00:00+00:00")
    rows.set(healthy, "created_at", "2026-01-01T00:00:01+00:00")
    stamp = "2026-01-01T00:00:00.000000+00:00"
    rows.set(damaged, "last_run_at", stamp)
    rows.set(damaged, "last_run_status", "skipped")
    # Stored as JSON escapes; reading them back gives a str holding U+D800.
    envelope = _result_envelope(stamp, {"skipped_reason": "a\ud800b é"})
    rows.set(damaged, "last_run_result", envelope)

    # The group itself, not the root ``cli``: on win32 the root reconfigures
    # stdout to ``errors="replace"``, which would hide an unescaped surrogate.
    runner = CliRunner(charset="utf-8")
    plain = runner.invoke(schedule, ["list"])
    as_json = runner.invoke(schedule, ["list", "--json"])

    assert plain.exit_code == 0, plain.exception
    first, second = [ln for ln in plain.output.splitlines() if damaged in ln or healthy in ln]
    assert damaged in first and r"(skipped: a\ud800b é)" in first, first
    assert healthy in second, second
    assert as_json.exit_code == 0, as_json.exception


def _cleanup_statements() -> tuple[str, str]:
    """The SELECT and DELETE the automation guide gives, as written there."""
    import re
    from pathlib import Path

    guide = Path(__file__).resolve().parents[3] / "docs/guides/reference/automation.md"
    text = guide.read_text(encoding="utf-8")
    select = re.search(r"`(SELECT typeof\(id\)[^`]*)`", text)
    delete = re.search(r"`(DELETE FROM schedules WHERE[^`]*)`", text)
    assert select and delete, "the guide no longer gives the cleanup statements"
    return select.group(1), delete.group(1)


def test_the_guides_cleanup_removes_only_the_unreadable_row(rows):
    select, delete = _cleanup_statements()
    corrupt = rows.add()
    same_bytes_blob = rows.add()
    healthy = rows.add()
    _store_bytes(rows, corrupt, "id", BAD_BYTES, "invalid text")
    _store_bytes(rows, same_bytes_blob, "id", BAD_BYTES, "blob")
    db = rows.storage._get_db()

    found = [r for r in db.execute(select).fetchall() if r[0] == "text" and r[1] == "80"]
    assert len(found) == 1
    statement = delete.replace("<type>", found[0][0]).replace("<HEX>", found[0][1])
    db.execute(statement)
    db.commit()

    left = db.execute("SELECT typeof(id), hex(id) FROM schedules").fetchall()
    assert sorted(left) == sorted([("blob", "80"), ("text", healthy.encode().hex().upper())])
    # A schedule added after the cleanup survives the same statement run again.
    replacement = rows.add()
    db.execute(statement)
    db.commit()
    assert rows.get(replacement) is not None


# ── A database in UTF-16 ──────────────────────────────────────────────


@pytest.fixture(params=["UTF-16le", "UTF-16be"])
async def utf16_storage(request, tmp_path, monkeypatch):
    import sqlite3

    from memtomem.config import Mem2MemConfig
    from memtomem.server.component_factory import close_components, create_components

    db_path = tmp_path / "utf16.db"
    conn = sqlite3.connect(db_path)
    conn.execute(f"PRAGMA encoding='{request.param}'")
    conn.execute("CREATE TABLE _encoding_fixed(a)")  # the encoding is set by the first table
    conn.commit()
    conn.close()
    (tmp_path / "memories").mkdir(exist_ok=True)
    config = Mem2MemConfig()
    config.storage.sqlite_path = db_path
    config.embedding.model = "bge-m3"
    config.embedding.dimension = 1024
    config.indexing.memory_dirs = [tmp_path / "memories"]
    comp = await create_components(config, load_ambient_config=False)
    assert comp.storage._get_db().execute("PRAGMA encoding").fetchone()[0] == request.param
    yield comp
    await close_components(comp)


async def test_a_utf16_database_reads_valid_rows_as_before(utf16_storage):
    storage = utf16_storage.storage
    sid = await storage.schedule_insert("*/5 * * * *", "importance_decay", {"max_age_days": 30})
    db = storage._get_db()
    db.execute(
        "UPDATE schedules SET id=?, created_at=?, last_run_at=?, last_run_status='ok', "
        "last_run_result=?, job_state=?, params_json=? WHERE id=?",
        (
            "café-ünïcode",
            "2026-01-01T00:00:00+00:00",
            STAMP,
            _result_envelope(STAMP, {"k": "é"}),
            json.dumps({"after": "ü"}),
            json.dumps({"max_age_days": 30, "source_filter": "ö"}),
            sid,
        ),
    )
    db.commit()

    (listed,) = await storage.schedule_list_all()
    got = await storage.schedule_get("café-ünïcode")
    due = await storage.schedule_list_due(LATER)

    assert listed == got
    assert got["id"] == "café-ünïcode"
    assert got["cron_expr"] == "*/5 * * * *"
    assert got["job_kind"] == "importance_decay"
    assert (got["params"], got["params_error"]) == (
        {"max_age_days": 30, "source_filter": "ö"},
        None,
    )
    assert got["last_run_at"] == STAMP
    assert got["last_run_status"] == "ok"
    assert got["last_run_result"] == {"k": "é"}
    assert got["state"] == {"after": "ü"}
    assert got["cron_error"] is None
    assert [r["id"] for r in due] == ["café-ünïcode"]


async def test_a_utf16_database_still_runs_a_valid_row(utf16_storage, monkeypatch):
    """Through the claim and the terminal record: a claim bound with a stamp that
    did not equal the stored text would lose its compare-and-set and run nothing."""
    storage = utf16_storage.storage
    sid = await storage.schedule_insert("*/5 * * * *", "importance_decay", {"max_age_days": 30})
    db = storage._get_db()
    db.execute(
        "UPDATE schedules SET id=?, last_run_at=?, params_json=? WHERE id=?",
        ("café-ünïcode", STAMP, json.dumps({"max_age_days": 30, "source_filter": "ö"}), sid),
    )
    db.commit()
    calls: list[dict] = []

    async def spy(app, **kwargs):
        calls.append(kwargs)
        return {"deleted_chunks": 0}

    spec = JOB_KINDS["importance_decay"]
    monkeypatch.setitem(JOB_KINDS, "importance_decay", dataclasses.replace(spec, runner=spy))
    watchdog = HealthWatchdog(
        AppContext.from_components(utf16_storage),
        HealthWatchdogConfig(enabled=True),
        SchedulerConfig(enabled=True, runner_timeout_seconds=5.0),
    )

    await watchdog._dispatch_schedules()

    assert calls == [{"max_age_days": 30.0, "source_filter": "ö"}]
    after = await storage.schedule_get("café-ünïcode")
    assert after["last_run_status"] == "ok"
    assert after["last_run_at"] != STAMP
    assert after["cron_error"] is None


@pytest.mark.parametrize("bom", [b"", BOM], ids=["plain", "bom"])
async def test_a_utf16_database_reads_utf8_json_blobs(utf16_storage, bom):
    """JSON BLOBs are UTF-8 whatever the database's text encoding."""
    storage = utf16_storage.storage
    sid = await storage.schedule_insert("* * * * *", "importance_decay", {"max_age_days": 30})
    envelope = json.dumps({"run_at": STAMP, "result": {"k": "é"}}).encode()
    db = storage._get_db()
    db.execute(
        "UPDATE schedules SET last_run_at=?, params_json=?, job_state=?, last_run_result=? "
        "WHERE id=?",
        (
            STAMP,
            bom + '{"k": "é"}'.encode(),
            bom + '{"after": "é"}'.encode(),
            bom + envelope,
            sid,
        ),
    )
    db.commit()

    got = await storage.schedule_get(sid)

    assert (got["params"], got["params_error"]) == ({"k": "é"}, None)
    assert got["state"] == {"after": "é"}
    assert got["last_run_result"] == {"k": "é"}


# ── A NULL id ─────────────────────────────────────────────────────────
# ``id TEXT PRIMARY KEY`` admits NULL, and ``WHERE id=?`` matches no NULL, so
# such a row is as unaddressable as one whose id cannot be decoded.


def test_a_null_id_is_unaddressable_and_never_claimed(rows, run_through, claims, caplog):
    bad = rows.add("importance_decay", {"max_age_days": 30})
    healthy = rows.add("importance_decay", {"max_age_days": 7})
    for sid in (bad, healthy):
        rows.set(sid, "created_at", "2026-01-01T00:00:00+00:00")
    rows.set(bad, "id", None)

    (listed,) = [r for r in _listed_by_position(rows) if r["id"] != healthy]
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        due = [r["id"] for r in asyncio.run(rows.storage.schedule_list_due(LATER))]
        warnings = [r.getMessage() for r in caplog.records]
    _tick(run_through.app)

    assert listed["id"] is None
    assert listed["cron_error"] == "unreadable id: stored as NULL"
    assert due == [healthy]
    assert warnings == ["schedule NULL has an unreadable id (stored as null); skipping"]
    assert claims == [healthy]
    assert run_through.calls == [{"max_age_days": 7.0, "source_filter": None}]


def test_the_plain_listing_and_the_guides_cleanup_handle_a_null_id(rows, components, monkeypatch):
    @asynccontextmanager
    async def fake_components():
        yield components

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_components)
    null_row = rows.add()
    empty_text = rows.add()
    healthy = rows.add()
    rows.set(null_row, "id", None)
    rows.set(empty_text, "id", "")

    plain = CliRunner().invoke(cli, ["schedule", "list"])

    assert plain.exit_code == 0, plain.output
    (row,) = [ln for ln in plain.output.splitlines() if "<unreadable>" in ln]
    assert row.endswith("(automatic runs blocked: stored id unreadable)"), row
    assert "1 schedule(s) have an id that cannot be read" in plain.output

    select, delete = _cleanup_statements()
    db = rows.storage._get_db()
    (found,) = [r for r in db.execute(select).fetchall() if r[0] == "null"]
    db.execute(delete.replace("<type>", found[0]).replace("<HEX>", found[1]))
    db.commit()
    left = sorted(r[0] for r in db.execute("SELECT id FROM schedules").fetchall())
    assert left == sorted(["", healthy])
